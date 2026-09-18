import {
  Injectable,
  Logger,
  OnApplicationShutdown,
  OnModuleInit,
} from '@nestjs/common';
import { ConfigService } from '@nestjs/config';
import { Cron, CronExpression } from '@nestjs/schedule';
import { randomUUID } from 'node:crypto';
import {
  decodeStreamMessage,
  decryptSecret,
  REDIS_KEYS,
  sourceControlSchema,
  STREAMS,
  type ModelRouting,
  type Polygon,
  type TriggerBundle,
  type TriggerBundleEntry,
} from '@visionpilot/shared';
import { requirePreset } from '@visionpilot/presets';
import { PrismaService } from '../../common/prisma/prisma.service';
import { RedisService } from '../../common/redis/redis.service';

/**
 * Publishes each camera's configuration to Redis for the Python workers.
 *
 * Why a cache rather than having workers query Postgres: at 1,000 cameras and 3fps,
 * the workers would otherwise issue thousands of config reads per second for data
 * that changes a few times a day. A Redis-cached bundle turns that into one read per
 * frame batch against an in-memory store.
 *
 * Crucially, this is where each preset's `buildInferencePlan` is called. The plan
 * travels to Python precomputed, which is what keeps preset logic in one language.
 */
@Injectable()
export class TriggerCacheService
  implements OnModuleInit, OnApplicationShutdown
{
  private readonly logger = new Logger(TriggerCacheService.name);
  private revision = Date.now();
  private readonly consumerName = `api-ctl-${process.pid}-${randomUUID().slice(0, 8)}`;
  private running = false;
  private loopPromise?: Promise<void>;

  constructor(
    private readonly prisma: PrismaService,
    private readonly redis: RedisService,
    private readonly config: ConfigService,
  ) {}

  async onModuleInit(): Promise<void> {
    await this.republishAll();
    await this.redis.ensureGroup(
      STREAMS.SOURCE_CONTROL,
      this.redis.groups.API_CONTROL,
    );
    this.running = true;
    this.loopPromise = this.controlLoop();
  }

  async onApplicationShutdown(): Promise<void> {
    this.running = false;
    await this.loopPromise?.catch(() => undefined);
  }

  /**
   * React to configuration changes immediately.
   *
   * Consuming the same control stream the ingest workers read, rather than having
   * SourcesService call this service directly: the API's HTTP modules stay free of a
   * dependency on the pipeline module, and the refresh path is identical whether the
   * change came from this replica or another one.
   */
  private async controlLoop(): Promise<void> {
    while (this.running) {
      try {
        const messages = await this.redis.readGroup({
          stream: STREAMS.SOURCE_CONTROL,
          group: this.redis.groups.API_CONTROL,
          consumer: this.consumerName,
          count: 32,
          blockMs: 5000,
        });

        for (const message of messages) {
          try {
            const control = decodeStreamMessage(
              sourceControlSchema,
              message.fields,
            );
            if (control.action === 'REMOVE') {
              await this.redis.client.del(
                REDIS_KEYS.triggerBundle(control.sourceId),
              );
              await this.redis.client.srem(
                REDIS_KEYS.activeSources,
                control.sourceId,
              );
            } else {
              await this.publish(control.sourceId);
            }
          } catch (error) {
            this.logger.error(
              `Bad source-control message ${message.id}: ${
                error instanceof Error ? error.message : error
              }`,
            );
          } finally {
            await this.redis.ack(
              STREAMS.SOURCE_CONTROL,
              this.redis.groups.API_CONTROL,
              message.id,
            );
          }
        }
      } catch (error) {
        this.logger.error(
          `Control loop error: ${error instanceof Error ? error.message : error}`,
        );
        await new Promise((resolve) => setTimeout(resolve, 2000));
      }
    }
  }

  /**
   * Safety net for the event-driven path.
   *
   * Source/trigger mutations nudge workers immediately, but a nudge can be lost if
   * Redis blips at the wrong moment. A periodic full reconcile means the worst case
   * is a minute of staleness rather than a camera silently running an old rule set
   * until someone notices.
   */
  @Cron(CronExpression.EVERY_MINUTE)
  async republishAll(): Promise<void> {
    try {
      const sources = await this.prisma.cameraSource.findMany({
        where: { status: { not: 'DISABLED' } },
        select: { id: true },
      });

      for (const { id } of sources) {
        await this.publish(id);
      }

      // Authoritative set of what should be watched, so a worker can notice a
      // source that was removed while it was disconnected.
      const key = REDIS_KEYS.activeSources;
      const pipeline = this.redis.client.multi();
      pipeline.del(key);
      if (sources.length > 0) {
        pipeline.sadd(key, ...sources.map((s) => s.id));
      }
      await pipeline.exec();

      await this.publishModelRouting();
    } catch (error) {
      this.logger.error(
        `Bundle reconcile failed: ${error instanceof Error ? error.message : error}`,
      );
    }
  }

  /**
   * Publish the active model routing table for the inference workers.
   *
   * Cached rather than queried so the GPU workers never need database credentials, and
   * so activating a new binding propagates to the whole fleet as one Redis write
   * instead of a rolling restart.
   */
  async publishModelRouting(): Promise<void> {
    const bindings = await this.prisma.modelBinding.findMany({
      where: { isActive: true },
      orderBy: { version: 'desc' },
      select: {
        id: true,
        presetId: true,
        capability: true,
        provider: true,
        modelRef: true,
        params: true,
      },
    });

    const routing: ModelRouting = {
      v: 1,
      revision: Date.now(),
      entries: bindings.map((b) => ({
        bindingId: b.id,
        presetId: b.presetId,
        capability: b.capability,
        provider: b.provider,
        modelRef: b.modelRef,
        params: (b.params ?? {}) as Record<string, unknown>,
      })),
    };

    await this.redis.client.set(
      REDIS_KEYS.modelRouting,
      JSON.stringify(routing),
    );

    // An unbound capability means those presets cannot run at all, so it is worth a
    // warning rather than a silent gap discovered when alerts stop arriving.
    const covered = new Set(
      routing.entries.filter((e) => e.presetId === null).map((e) => e.capability),
    );
    for (const capability of [
      'OBJECT_DETECTION',
      'POSE_ESTIMATION',
      'VISION_LANGUAGE',
    ]) {
      if (!covered.has(capability as ModelRouting['entries'][number]['capability'])) {
        this.logger.warn(
          `No active default ModelBinding for ${capability}; presets needing it cannot run`,
        );
      }
    }
  }

  /** Build and cache the bundle for one source. */
  async publish(sourceId: string): Promise<void> {
    const source = await this.prisma.cameraSource.findUnique({
      where: { id: sourceId },
      include: {
        triggers: {
          where: { enabled: true },
          include: { zones: true },
        },
      },
    });

    if (!source || source.status === 'DISABLED') {
      await this.redis.client.del(REDIS_KEYS.triggerBundle(sourceId));
      await this.redis.client.srem(REDIS_KEYS.activeSources, sourceId);
      return;
    }

    let streamUrl: string;
    try {
      streamUrl = decryptSecret(
        source.encryptedUrl,
        this.config.getOrThrow<string>('CREDENTIAL_ENCRYPTION_KEY'),
      );
    } catch (error) {
      // Almost always a rotated or mismatched encryption key. Surface it on the
      // source so the user sees a real reason instead of a camera that never connects.
      this.logger.error(
        `Cannot decrypt stream URL for source ${sourceId}: ${
          error instanceof Error ? error.message : error
        }`,
      );
      await this.prisma.cameraSource.update({
        where: { id: sourceId },
        data: {
          status: 'ERROR',
          lastErrorAt: new Date(),
          lastErrorText:
            'Stored credentials could not be decrypted. Re-enter the stream URL.',
        },
      });
      return;
    }

    const entries: TriggerBundleEntry[] = [];

    for (const trigger of source.triggers) {
      let preset;
      try {
        preset = requirePreset(trigger.presetId);
      } catch {
        // A trigger referencing a preset that no longer exists (e.g. rolled back
        // deploy). Skip it rather than poisoning the whole bundle.
        this.logger.warn(
          `Trigger ${trigger.id} references unknown preset "${trigger.presetId}"; skipped`,
        );
        continue;
      }

      try {
        const parsedConfig = preset.configSchema.parse(trigger.config ?? {});
        const plan = preset.buildInferencePlan({
          config: parsedConfig,
          contextPrompt: trigger.contextPrompt,
        });

        entries.push({
          id: trigger.id,
          presetId: trigger.presetId,
          enabled: trigger.enabled,
          confidenceThreshold: trigger.confidenceThreshold,
          cooldownSeconds: trigger.cooldownSeconds,
          contextPrompt: trigger.contextPrompt,
          config: parsedConfig as Record<string, unknown>,
          schedule: (trigger.schedule as TriggerBundleEntry['schedule']) ?? null,
          zones: trigger.zones.map((z) => ({
            id: z.id,
            name: z.name,
            polygon: z.polygon as unknown as Polygon,
          })),
          plan,
        });
      } catch (error) {
        this.logger.warn(
          `Trigger ${trigger.id} has an invalid config and was skipped: ${
            error instanceof Error ? error.message : error
          }`,
        );
      }
    }

    const bundle: TriggerBundle = {
      v: 1,
      sourceId: source.id,
      orgId: source.orgId,
      streamUrl,
      sampleFps: source.sampleFps,
      burstFps: source.burstFps,
      timezone: source.timezone,
      triggers: entries,
      revision: ++this.revision,
    };

    await this.redis.client.set(
      REDIS_KEYS.triggerBundle(source.id),
      JSON.stringify(bundle),
    );
    await this.redis.client.sadd(REDIS_KEYS.activeSources, source.id);
  }
}
