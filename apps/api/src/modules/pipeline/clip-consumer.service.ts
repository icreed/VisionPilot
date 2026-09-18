import {
  Injectable,
  Logger,
  OnApplicationShutdown,
  OnModuleInit,
} from '@nestjs/common';
import { randomUUID } from 'node:crypto';
import {
  clipReadySchema,
  decodeStreamMessage,
  STREAMS,
  type ClipReady,
} from '@visionpilot/shared';
import { PrismaService } from '../../common/prisma/prisma.service';
import { RedisService } from '../../common/redis/redis.service';
import { ActionOrchestratorService } from '../actions/action-orchestrator.service';
import { EventsGateway } from '../events/events.gateway';

/**
 * Marks clips READY once ingest has muxed and uploaded them.
 *
 * Clips arrive after the event, because the 5 seconds *following* the detection have
 * to elapse before the clip can exist. Notifications therefore fire first, and this
 * consumer retries any delivery that was waiting on video — which is why
 * `includeClip` deliveries are worth a retry rather than sending clipless.
 */
@Injectable()
export class ClipConsumerService implements OnModuleInit, OnApplicationShutdown {
  private readonly logger = new Logger(ClipConsumerService.name);
  private readonly consumerName = `api-clip-${process.pid}-${randomUUID().slice(0, 8)}`;
  private running = false;
  private loopPromise?: Promise<void>;

  constructor(
    private readonly prisma: PrismaService,
    private readonly redis: RedisService,
    private readonly orchestrator: ActionOrchestratorService,
    private readonly gateway: EventsGateway,
  ) {}

  async onModuleInit(): Promise<void> {
    await this.redis.ensureGroup(
      STREAMS.CLIPS_READY,
      this.redis.groups.API_CLIPS,
    );
    this.running = true;
    this.loopPromise = this.consumeLoop();
    this.logger.log(`Clip consumer started as ${this.consumerName}`);
  }

  async onApplicationShutdown(): Promise<void> {
    this.running = false;
    await this.loopPromise?.catch(() => undefined);
  }

  private async consumeLoop(): Promise<void> {
    while (this.running) {
      try {
        const messages = await this.redis.readGroup({
          stream: STREAMS.CLIPS_READY,
          group: this.redis.groups.API_CLIPS,
          consumer: this.consumerName,
          count: 16,
          blockMs: 5000,
        });

        for (const message of messages) {
          try {
            const payload = decodeStreamMessage(clipReadySchema, message.fields);
            await this.handle(payload);
          } catch (error) {
            this.logger.error(
              `Dropping malformed clip-ready message ${message.id}: ${
                error instanceof Error ? error.message : error
              }`,
            );
          } finally {
            await this.redis.ack(
              STREAMS.CLIPS_READY,
              this.redis.groups.API_CLIPS,
              message.id,
            );
          }
        }
      } catch (error) {
        this.logger.error(
          `Clip consume loop error: ${error instanceof Error ? error.message : error}`,
        );
        await new Promise((resolve) => setTimeout(resolve, 2000));
      }
    }
  }

  private async handle(payload: ClipReady): Promise<void> {
    const media = await this.prisma.eventMedia.findFirst({
      where: { eventId: payload.eventId, kind: 'CLIP' },
      orderBy: { createdAt: 'desc' },
    });

    if (!media) {
      this.logger.warn(
        `Clip ready for event ${payload.eventId} but no CLIP media row exists`,
      );
      return;
    }

    if (!payload.ok) {
      await this.prisma.eventMedia.update({
        where: { id: media.id },
        data: {
          status: 'FAILED',
          failReason: payload.error ?? 'Clip extraction failed',
        },
      });
      this.logger.warn(
        `Clip failed for event ${payload.eventId}: ${payload.error ?? 'unknown'}`,
      );
      // Deliberately not retried here: the ring buffer has moved on, so the frames
      // are gone. Alerts still carry the snapshot.
      return;
    }

    await this.prisma.eventMedia.update({
      where: { id: media.id },
      data: {
        status: 'READY',
        storageKey: payload.storageKey ?? media.storageKey,
        durationMs: payload.durationMs,
        bytes: payload.bytes,
        width: payload.width ?? null,
        height: payload.height ?? null,
        failReason: null,
      },
    });

    const event = await this.prisma.event.findUnique({
      where: { id: payload.eventId },
      select: { orgId: true },
    });
    if (event) {
      this.gateway.emitClipReady(event.orgId, payload.eventId);
    }

    // Any delivery still pending can now include the clip.
    await this.orchestrator.executePending(payload.eventId);
  }
}
