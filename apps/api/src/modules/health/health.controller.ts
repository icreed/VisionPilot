import { Controller, Get } from '@nestjs/common';
import { REDIS_KEYS, STREAMS } from '@visionpilot/shared';
import { PrismaService } from '../../common/prisma/prisma.service';
import { RedisService } from '../../common/redis/redis.service';
import { Public } from '../auth/decorators';

@Controller('health')
export class HealthController {
  constructor(
    private readonly prisma: PrismaService,
    private readonly redis: RedisService,
  ) {}

  /** Liveness. Intentionally dependency-free so it cannot fail a rolling deploy. */
  @Public()
  @Get()
  health() {
    return { status: 'ok', timestamp: new Date().toISOString() };
  }

  /**
   * Readiness plus pipeline depth.
   *
   * `pendingEvents` is the number to alert on: a growing backlog on vp:events means
   * inference is outrunning the API, and the first symptom users would otherwise see
   * is late alerts with no obvious cause.
   */
  @Public()
  @Get('ready')
  async ready() {
    const checks: Record<string, { ok: boolean; detail?: string }> = {};

    try {
      await this.prisma.$queryRaw`SELECT 1`;
      checks.database = { ok: true };
    } catch (error) {
      checks.database = {
        ok: false,
        detail: error instanceof Error ? error.message : 'unreachable',
      };
    }

    try {
      await this.redis.client.ping();
      checks.redis = { ok: true };
    } catch (error) {
      checks.redis = {
        ok: false,
        detail: error instanceof Error ? error.message : 'unreachable',
      };
    }

    let pipeline: Record<string, number | null> = {};
    try {
      const [events, candidates, clips, activeSources] = await Promise.all([
        this.redis.client.xlen(STREAMS.EVENTS).catch(() => null),
        this.redis.client.xlen(STREAMS.CANDIDATES).catch(() => null),
        this.redis.client.xlen(STREAMS.CLIPS_READY).catch(() => null),
        this.redis.client.scard(REDIS_KEYS.activeSources).catch(() => null),
      ]);
      pipeline = {
        pendingEvents: events,
        pendingCandidates: candidates,
        pendingClips: clips,
        activeSources,
      };
    } catch {
      pipeline = {};
    }

    const ok = Object.values(checks).every((c) => c.ok);
    return { status: ok ? 'ok' : 'degraded', checks, pipeline };
  }
}
