import { Injectable, Logger } from '@nestjs/common';
import { Cron, CronExpression } from '@nestjs/schedule';
import { PrismaService } from '../../common/prisma/prisma.service';
import { ActionOrchestratorService } from './action-orchestrator.service';

/**
 * Background sweeps that make delivery durable rather than best-effort.
 *
 * Retries live here, on a timer reading the database, instead of as in-process
 * timers. An in-memory retry vanishes with the process; a row with `nextAttemptAt`
 * survives a deploy, a crash, and a scale-down, and any replica can pick it up.
 */
@Injectable()
export class DeliveryRetryService {
  private readonly logger = new Logger(DeliveryRetryService.name);

  /** Guards against a slow sweep overlapping the next tick. */
  private retrySweepRunning = false;
  private escalationSweepRunning = false;

  constructor(
    private readonly prisma: PrismaService,
    private readonly orchestrator: ActionOrchestratorService,
  ) {}

  @Cron(CronExpression.EVERY_30_SECONDS)
  async retryDueDeliveries(): Promise<void> {
    if (this.retrySweepRunning) return;
    this.retrySweepRunning = true;

    try {
      const due = await this.prisma.actionDelivery.findMany({
        where: {
          status: 'PENDING',
          OR: [
            { nextAttemptAt: { lte: new Date() } },
            // Planned but never attempted — the common case after a crash between
            // the plan and execute phases.
            { nextAttemptAt: null, attempts: 0 },
          ],
        },
        select: { id: true },
        // Bounded so one backlog burst cannot monopolise the worker.
        take: 100,
        orderBy: { createdAt: 'asc' },
      });

      if (due.length === 0) return;
      this.logger.log(`Retrying ${due.length} pending delivery(ies)`);

      for (const { id } of due) {
        await this.orchestrator.executeDelivery(id);
      }
    } catch (error) {
      this.logger.error(
        `Retry sweep failed: ${error instanceof Error ? error.message : error}`,
      );
    } finally {
      this.retrySweepRunning = false;
    }
  }

  /**
   * Escalation: a sent alert nobody acknowledged moves to the next action in the
   * chain. This is what turns "we sent an SMS" into "somebody actually responded",
   * which for a fall alert is the entire value of the product.
   */
  @Cron(CronExpression.EVERY_MINUTE)
  async escalateUnacknowledged(): Promise<void> {
    if (this.escalationSweepRunning) return;
    this.escalationSweepRunning = true;

    try {
      const candidates = await this.prisma.actionDelivery.findMany({
        where: {
          status: 'SENT',
          ackedAt: null,
          sentAt: { not: null },
          triggerAction: { escalateAfterSeconds: { not: null } },
        },
        include: {
          triggerAction: true,
          event: { select: { id: true, triggerId: true } },
        },
        take: 100,
      });

      const now = Date.now();

      for (const delivery of candidates) {
        const window = delivery.triggerAction.escalateAfterSeconds;
        if (!window || !delivery.sentAt) continue;
        if (now - delivery.sentAt.getTime() < window * 1000) continue;

        const next = await this.prisma.triggerAction.findFirst({
          where: {
            triggerId: delivery.triggerAction.triggerId,
            position: { gt: delivery.triggerAction.position },
            enabled: true,
          },
          orderBy: { position: 'asc' },
        });

        if (!next) continue;

        // Already escalated to this action for this event? Skip — otherwise the
        // sweep re-escalates every minute forever.
        const existing = await this.prisma.actionDelivery.count({
          where: { eventId: delivery.eventId, triggerActionId: next.id },
        });
        if (existing > 0) continue;

        this.logger.warn(
          `Escalating event ${delivery.eventId}: ${delivery.triggerAction.type} unacknowledged ` +
            `after ${window}s, escalating to ${next.type}`,
        );

        await this.orchestrator.planDeliveries(delivery.eventId);
        await this.orchestrator.executePending(delivery.eventId);
      }
    } catch (error) {
      this.logger.error(
        `Escalation sweep failed: ${error instanceof Error ? error.message : error}`,
      );
    } finally {
      this.escalationSweepRunning = false;
    }
  }
}
