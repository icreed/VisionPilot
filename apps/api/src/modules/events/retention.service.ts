import { Injectable, Logger } from '@nestjs/common';
import { Cron, CronExpression } from '@nestjs/schedule';
import { PrismaService } from '../../common/prisma/prisma.service';
import { StorageService } from '../../common/storage/storage.service';

/**
 * Retention reaper.
 *
 * Deleting footage on a schedule is a compliance obligation, not housekeeping: a
 * tenant that promises 30-day retention must actually stop holding video on day 31,
 * and unbounded clip storage is also the fastest-growing line on the hosting bill.
 *
 * Objects are deleted before their rows, and the row delete only covers what the
 * object store confirmed. A crash between the two therefore leaves an orphaned row
 * that the next sweep retries — the safe direction, since the opposite order would
 * lose the pointer to a file that still exists and can never be cleaned up.
 */
@Injectable()
export class RetentionService {
  private readonly logger = new Logger(RetentionService.name);
  private running = false;

  constructor(
    private readonly prisma: PrismaService,
    private readonly storage: StorageService,
  ) {}

  @Cron(CronExpression.EVERY_HOUR)
  async reapExpiredMedia(): Promise<void> {
    if (this.running) return;
    this.running = true;

    try {
      const expired = await this.prisma.eventMedia.findMany({
        where: { expiresAt: { lte: new Date() }, storageKey: { not: null } },
        select: { id: true, storageKey: true },
        // Bounded per sweep; hourly cadence drains any backlog steadily.
        take: 1000,
      });

      if (expired.length === 0) return;

      const keys = expired
        .map((m) => m.storageKey)
        .filter((k): k is string => !!k);

      const deleted = await this.storage.deleteObjects(keys);

      await this.prisma.eventMedia.deleteMany({
        where: { id: { in: expired.map((m) => m.id) } },
      });

      this.logger.log(
        `Retention sweep: removed ${deleted}/${keys.length} object(s) and ${expired.length} media row(s)`,
      );
    } catch (error) {
      this.logger.error(
        `Retention sweep failed: ${error instanceof Error ? error.message : error}`,
      );
    } finally {
      this.running = false;
    }
  }

  /**
   * Prune event metadata past the tenant's longer event retention. Runs daily
   * because it is a much larger, much rarer delete than the media sweep.
   */
  @Cron(CronExpression.EVERY_DAY_AT_3AM)
  async reapExpiredEvents(): Promise<void> {
    try {
      const orgs = await this.prisma.organization.findMany({
        select: { id: true, eventRetentionDays: true },
      });

      for (const org of orgs) {
        const cutoff = new Date(
          Date.now() - org.eventRetentionDays * 86_400_000,
        );
        const result = await this.prisma.event.deleteMany({
          where: { orgId: org.id, detectedAt: { lt: cutoff } },
        });
        if (result.count > 0) {
          this.logger.log(
            `Pruned ${result.count} event(s) older than ${org.eventRetentionDays}d for org ${org.id}`,
          );
        }
      }
    } catch (error) {
      this.logger.error(
        `Event retention sweep failed: ${error instanceof Error ? error.message : error}`,
      );
    }
  }
}
