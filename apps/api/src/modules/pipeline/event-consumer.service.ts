import {
  Injectable,
  Logger,
  OnApplicationShutdown,
  OnModuleInit,
} from '@nestjs/common';
import { ConfigService } from '@nestjs/config';
import { randomUUID } from 'node:crypto';
import {
  buildDedupKey,
  decodeStreamMessage,
  inferenceResultSchema,
  isWithinSchedule,
  STORAGE_KEYS,
  STREAMS,
  type InferenceResult,
  type Polygon,
  type Schedule,
  type StageResults,
  type ZoneRef,
} from '@visionpilot/shared';
import { requirePreset } from '@visionpilot/presets';
import { PrismaService } from '../../common/prisma/prisma.service';
import { RedisService } from '../../common/redis/redis.service';
import { toJson } from '../../common/json';
import { ActionOrchestratorService } from '../actions/action-orchestrator.service';
import { EventsGateway } from '../events/events.gateway';

/**
 * Consumes raw cascade output and turns it into Events and deliveries.
 *
 * Order of operations matters and is the whole point of this class:
 *
 *   1. interpret  — run the preset's rule over the raw stage output
 *   2. threshold  — drop anything under the trigger's confidence bar
 *   3. schedule   — re-check the active window (ingest pre-filters; we verify)
 *   4. dedup      — collapse a burst of frames into one Event
 *   5. cooldown   — atomically claim the suppression window
 *   6. persist    — Event + media rows
 *   7. dispatch   — plan then execute deliveries
 *
 * Cooldown is claimed *after* dedup and *before* dispatch. Doing it earlier would
 * suppress the frames that establish the event; later would let a burst each fire
 * their own notifications.
 */
@Injectable()
export class EventConsumerService implements OnModuleInit, OnApplicationShutdown {
  private readonly logger = new Logger(EventConsumerService.name);
  private readonly consumerName = `api-${process.pid}-${randomUUID().slice(0, 8)}`;
  private running = false;
  private loopPromise?: Promise<void>;

  constructor(
    private readonly prisma: PrismaService,
    private readonly redis: RedisService,
    private readonly orchestrator: ActionOrchestratorService,
    private readonly gateway: EventsGateway,
    private readonly config: ConfigService,
  ) {}

  async onModuleInit(): Promise<void> {
    await this.redis.ensureGroup(STREAMS.EVENTS, this.redis.groups.API_EVENTS);
    this.running = true;
    // Not awaited: this is a long-lived loop and awaiting it would block bootstrap.
    this.loopPromise = this.consumeLoop();
    this.logger.log(`Event consumer started as ${this.consumerName}`);
  }

  async onApplicationShutdown(): Promise<void> {
    this.running = false;
    await this.loopPromise?.catch(() => undefined);
  }

  private async consumeLoop(): Promise<void> {
    while (this.running) {
      try {
        const messages = await this.redis.readGroup({
          stream: STREAMS.EVENTS,
          group: this.redis.groups.API_EVENTS,
          consumer: this.consumerName,
          count: 16,
          blockMs: 5000,
        });

        for (const message of messages) {
          try {
            const result = decodeStreamMessage(
              inferenceResultSchema,
              message.fields,
            );
            await this.handle(result);
          } catch (error) {
            // Log and ACK. Leaving a malformed message unacked would park it in the
            // pending list and have it redelivered forever — one bad payload must
            // not wedge the consumer group.
            this.logger.error(
              `Dropping malformed inference result ${message.id}: ${
                error instanceof Error ? error.message : error
              }`,
            );
          } finally {
            await this.redis.ack(
              STREAMS.EVENTS,
              this.redis.groups.API_EVENTS,
              message.id,
            );
          }
        }
      } catch (error) {
        this.logger.error(
          `Event consume loop error: ${error instanceof Error ? error.message : error}`,
        );
        // Back off so a Redis outage does not become a hot spin loop.
        await new Promise((resolve) => setTimeout(resolve, 2000));
      }
    }
  }

  private async handle(result: InferenceResult): Promise<void> {
    const trigger = await this.prisma.trigger.findUnique({
      where: { id: result.triggerId },
      include: {
        zones: true,
        source: { select: { id: true, name: true, timezone: true } },
        actions: { where: { enabled: true }, select: { id: true, includeClip: true } },
      },
    });

    if (!trigger || !trigger.enabled) return;

    const preset = requirePreset(trigger.presetId);
    const config = preset.configSchema.parse(trigger.config ?? {});

    const zones: ZoneRef[] = trigger.zones.map((z) => ({
      id: z.id,
      name: z.name,
      polygon: z.polygon as unknown as Polygon,
    }));

    const stageResults: StageResults = {
      motionScore: result.motionScore,
      detections: result.detections,
      poses: result.poses,
      vlm: result.vlm,
      capturedAtMs: result.capturedAtMs,
      frameWidth: result.frameWidth,
      frameHeight: result.frameHeight,
    };

    // 1. Preset rule.
    const verdict = await preset.interpret({
      triggerId: trigger.id,
      config,
      contextPrompt: trigger.contextPrompt,
      zones,
      results: stageResults,
      state: this.redis.presetState(),
    });

    // A preset can ask for a faster sample rate even on a non-match — loitering does
    // this while a dwell timer is still counting up.
    if (verdict.requestBurst) {
      await this.redis.requestBurst(result.sourceId);
    }

    if (!verdict.matched) return;

    // 2. Confidence bar.
    if (verdict.confidence < trigger.confidenceThreshold) {
      this.logger.debug(
        `Trigger ${trigger.id} matched at ${verdict.confidence.toFixed(2)} but ` +
          `threshold is ${trigger.confidenceThreshold}`,
      );
      return;
    }

    const capturedAt = new Date(result.capturedAtMs);

    // 3. Schedule. Ingest already filters, but a schedule edited mid-flight or a
    // clock skew between workers would otherwise leak an out-of-hours alert.
    const schedule = trigger.schedule as Schedule | null;
    if (!isWithinSchedule(schedule, capturedAt, trigger.source.timezone)) {
      this.logger.debug(
        `Trigger ${trigger.id} matched outside its active window; ignoring`,
      );
      return;
    }

    // 4. Dedup.
    const dedupKey = buildDedupKey(trigger.id, result.capturedAtMs);
    const existing = await this.prisma.event.findUnique({
      where: { triggerId_dedupKey: { triggerId: trigger.id, dedupKey } },
      select: { id: true },
    });
    if (existing) return;

    // 5. Cooldown — atomic claim, so concurrent consumers cannot both win.
    const claimed = await this.redis.claimCooldown(
      trigger.id,
      trigger.cooldownSeconds,
    );

    const bindingId =
      result.bindingIds?.VISION_LANGUAGE ??
      result.bindingIds?.POSE_ESTIMATION ??
      result.bindingIds?.OBJECT_DETECTION ??
      null;

    // 6. Persist. Suppressed events are still recorded — a user needs to see that
    // something happened and was intentionally not alerted on, otherwise cooldown
    // looks like a missed detection.
    let event;
    try {
      event = await this.prisma.event.create({
        data: {
          orgId: result.orgId,
          sourceId: result.sourceId,
          triggerId: trigger.id,
          status: claimed ? 'CONFIRMED' : 'SUPPRESSED',
          stage: result.deepestStage,
          confidence: verdict.confidence,
          summary: verdict.summary,
          capturedAt,
          dedupKey,
          modelBindingId: bindingId,
          detections: toJson({
            detections: result.detections ?? [],
            poses: result.poses ?? [],
            vlm: result.vlm ?? null,
            evidence: verdict.evidence ?? {},
            latencyMs: result.latencyMs ?? null,
            errors: result.errors ?? [],
          }),
        },
      });
    } catch (error) {
      // Unique violation on (triggerId, dedupKey): another consumer won the race.
      // Benign — the event exists, which is the outcome we wanted.
      this.logger.debug(
        `Event insert lost dedup race for trigger ${trigger.id}: ${
          error instanceof Error ? error.message : error
        }`,
      );
      return;
    }

    // Frame the cascade actually analysed, plus a thumbnail alias for the feed.
    await this.prisma.eventMedia.create({
      data: {
        eventId: event.id,
        kind: 'FRAME',
        status: 'READY',
        storageKey: result.frameKey,
        mimeType: 'image/jpeg',
        width: result.frameWidth,
        height: result.frameHeight,
        expiresAt: await this.mediaExpiry(result.orgId),
      },
    });

    this.gateway.emitEvent(result.orgId, {
      id: event.id,
      status: event.status,
      summary: event.summary,
      confidence: event.confidence,
      capturedAt: event.capturedAt.toISOString(),
      sourceId: result.sourceId,
      sourceName: trigger.source.name,
      triggerId: trigger.id,
      triggerName: trigger.name,
      presetId: trigger.presetId,
    });

    if (!claimed) {
      const remaining = await this.redis.cooldownRemainingSeconds(trigger.id);
      this.logger.log(
        `Event ${event.id} suppressed by cooldown (${remaining}s remaining)`,
      );
      return;
    }

    // Ask ingest for the clip before dispatching. Notifications that want video read
    // the media row when they run, and the retry path re-reads it — so a clip that
    // finishes muxing a second later still reaches the recipient.
    if (trigger.actions.some((a) => a.includeClip)) {
      await this.requestClip(event.id, result);
    }

    // 7. Dispatch.
    await this.orchestrator.planDeliveries(event.id);
    await this.orchestrator.executePending(event.id);

    this.logger.log(
      `Event ${event.id} confirmed: "${event.summary}" ` +
        `(${(verdict.confidence * 100).toFixed(0)}%, ${result.deepestStage})`,
    );
  }

  private async requestClip(
    eventId: string,
    result: InferenceResult,
  ): Promise<void> {
    const storageKey = STORAGE_KEYS.clip(
      result.orgId,
      result.sourceId,
      eventId,
    );

    await this.prisma.eventMedia.create({
      data: {
        eventId,
        kind: 'CLIP',
        status: 'PENDING',
        storageKey,
        mimeType: 'video/mp4',
        expiresAt: await this.mediaExpiry(result.orgId),
      },
    });

    await this.redis.publish(STREAMS.CLIP_REQUESTS, {
      v: 1,
      eventId,
      orgId: result.orgId,
      sourceId: result.sourceId,
      centerMs: result.capturedAtMs,
      preSeconds: this.config.get<number>('CLIP_PRE_SECONDS') ?? 5,
      postSeconds: this.config.get<number>('CLIP_POST_SECONDS') ?? 5,
      storageKey,
    });
  }

  /** Per-tenant retention drives object expiry; the reaper deletes on this date. */
  private async mediaExpiry(orgId: string): Promise<Date> {
    const org = await this.prisma.organization.findUnique({
      where: { id: orgId },
      select: { mediaRetentionDays: true },
    });
    const days = org?.mediaRetentionDays ?? 30;
    return new Date(Date.now() + days * 86_400_000);
  }
}
