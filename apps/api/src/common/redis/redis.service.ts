import {
  Injectable,
  Logger,
  OnModuleDestroy,
  OnModuleInit,
} from '@nestjs/common';
import { ConfigService } from '@nestjs/config';
import Redis from 'ioredis';
import {
  CONSUMER_GROUPS,
  encodeStreamMessage,
  REDIS_KEYS,
  type PresetState,
} from '@visionpilot/shared';

@Injectable()
export class RedisService implements OnModuleInit, OnModuleDestroy {
  private readonly logger = new Logger(RedisService.name);

  /** Command connection: everything except blocking reads. */
  readonly client: Redis;

  /**
   * Separate connection for XREADGROUP with BLOCK. A blocking read occupies its
   * connection entirely, so sharing one would stall every other command in the
   * process for the duration of the block.
   */
  readonly blocking: Redis;

  constructor(config: ConfigService) {
    const url = config.getOrThrow<string>('REDIS_URL');
    this.client = new Redis(url, { maxRetriesPerRequest: null });
    this.blocking = new Redis(url, { maxRetriesPerRequest: null });
  }

  async onModuleInit(): Promise<void> {
    await this.client.ping();
    this.logger.log('Connected to Redis');
  }

  async onModuleDestroy(): Promise<void> {
    await Promise.allSettled([this.client.quit(), this.blocking.quit()]);
  }

  // ---------------- streams ----------------

  /**
   * Create a consumer group, tolerating the "already exists" error.
   * MKSTREAM so a consumer can start before its producer has ever published.
   */
  async ensureGroup(stream: string, group: string): Promise<void> {
    try {
      await this.client.xgroup('CREATE', stream, group, '0', 'MKSTREAM');
      this.logger.log(`Created consumer group ${group} on ${stream}`);
    } catch (error) {
      const message = error instanceof Error ? error.message : String(error);
      if (!message.includes('BUSYGROUP')) throw error;
    }
  }

  async publish(stream: string, payload: unknown): Promise<string | null> {
    const fields = encodeStreamMessage(payload);
    return this.client.xadd(stream, '*', 'data', fields.data);
  }

  /** Blocking batch read. Returns [] on timeout so callers can loop cleanly. */
  async readGroup(opts: {
    stream: string;
    group: string;
    consumer: string;
    count?: number;
    blockMs?: number;
  }): Promise<{ id: string; fields: Record<string, string> }[]> {
    const result = (await this.blocking.xreadgroup(
      'GROUP',
      opts.group,
      opts.consumer,
      'COUNT',
      opts.count ?? 16,
      'BLOCK',
      opts.blockMs ?? 5000,
      'STREAMS',
      opts.stream,
      '>',
    )) as [string, [string, string[]][]][] | null;

    if (!result || result.length === 0) return [];

    const entries = result[0]?.[1] ?? [];
    return entries.map(([id, flat]) => {
      const fields: Record<string, string> = {};
      for (let i = 0; i < flat.length; i += 2) {
        fields[flat[i]!] = flat[i + 1]!;
      }
      return { id, fields };
    });
  }

  async ack(stream: string, group: string, id: string): Promise<void> {
    await this.client.xack(stream, group, id);
  }

  // ---------------- cooldown ----------------

  /**
   * Claim the cooldown window for a trigger.
   *
   * SET NX EX is atomic, which is what makes this correct with several event
   * consumers running: exactly one of them wins the claim, so a burst arriving in
   * parallel cannot each decide it is the first.
   *
   * Returns true when the caller may proceed to fire actions.
   */
  async claimCooldown(
    triggerId: string,
    cooldownSeconds: number,
  ): Promise<boolean> {
    if (cooldownSeconds <= 0) return true;
    const result = await this.client.set(
      REDIS_KEYS.triggerCooldown(triggerId),
      Date.now().toString(),
      'EX',
      cooldownSeconds,
      'NX',
    );
    return result === 'OK';
  }

  async cooldownRemainingSeconds(triggerId: string): Promise<number> {
    const ttl = await this.client.ttl(REDIS_KEYS.triggerCooldown(triggerId));
    return ttl > 0 ? ttl : 0;
  }

  async clearCooldown(triggerId: string): Promise<void> {
    await this.client.del(REDIS_KEYS.triggerCooldown(triggerId));
  }

  // ---------------- burst mode ----------------

  /**
   * Ask ingest to sample a source faster for a short window. Set by presets that
   * reported `requestBurst` — e.g. loitering wants tighter dwell measurement once
   * it has seen someone standing still.
   */
  async requestBurst(sourceId: string, seconds = 20): Promise<void> {
    await this.client.set(REDIS_KEYS.burstMode(sourceId), '1', 'EX', seconds);
  }

  // ---------------- preset state ----------------

  /** Redis-backed PresetState, for dwell timers and other cross-frame memory. */
  presetState(): PresetState {
    const client = this.client;
    return {
      async get(key) {
        return client.get(key);
      },
      async set(key, value, ttlSeconds) {
        await client.set(key, value, 'EX', Math.max(1, Math.floor(ttlSeconds)));
      },
      async delete(key) {
        await client.del(key);
      },
    };
  }

  get groups() {
    return CONSUMER_GROUPS;
  }
}
