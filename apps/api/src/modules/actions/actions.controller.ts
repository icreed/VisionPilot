import { Controller, Get, Param, Post, Query } from '@nestjs/common';
import { PrismaService } from '../../common/prisma/prisma.service';
import { CurrentUser, Public } from '../auth/decorators';
import type { AuthUser } from '../auth/auth.types';
import { ActionOrchestratorService } from './action-orchestrator.service';

@Controller('deliveries')
export class ActionsController {
  constructor(
    private readonly prisma: PrismaService,
    private readonly orchestrator: ActionOrchestratorService,
  ) {}

  /** Delivery log — the answer to "was I actually notified?". */
  @Get()
  async list(
    @CurrentUser() user: AuthUser,
    @Query('eventId') eventId?: string,
    @Query('status') status?: string,
  ) {
    return this.prisma.actionDelivery.findMany({
      where: {
        event: { orgId: user.orgId },
        ...(eventId ? { eventId } : {}),
        ...(status ? { status: status as never } : {}),
      },
      include: {
        triggerAction: { select: { type: true, tier: true, position: true } },
        event: { select: { id: true, summary: true, detectedAt: true } },
        confirmedBy: { select: { id: true, name: true, email: true } },
      },
      orderBy: { createdAt: 'desc' },
      take: 200,
    });
  }

  /** Queue of HIGH_CONSEQUENCE actions waiting on a human. */
  @Get('awaiting-confirmation')
  async awaiting(@CurrentUser() user: AuthUser) {
    return this.prisma.actionDelivery.findMany({
      where: {
        status: 'AWAITING_CONFIRMATION',
        event: { orgId: user.orgId },
      },
      include: {
        triggerAction: { select: { type: true, tier: true, config: true } },
        event: {
          select: {
            id: true,
            summary: true,
            confidence: true,
            capturedAt: true,
            source: { select: { name: true, location: true } },
          },
        },
      },
      orderBy: { createdAt: 'asc' },
    });
  }

  /**
   * Authorise a high-consequence action. Requires an authenticated user because the
   * audit trail must name the person who took responsibility.
   */
  @Post(':id/confirm')
  confirm(@CurrentUser() user: AuthUser, @Param('id') id: string) {
    return this.orchestrator.confirmDelivery(id, {
      id: user.id,
      orgId: user.orgId,
    });
  }

  /**
   * Acknowledge an alert, stopping escalation.
   *
   * Public because the link is opened from an email or SMS on a phone that may not
   * have a session. The delivery id is a cuid and acknowledging is a non-destructive,
   * idempotent act, so unguessability is adequate protection here — a stolen link
   * can silence one alert, not read footage or change configuration.
   */
  @Public()
  @Post(':id/ack')
  ack(@Param('id') id: string) {
    return this.orchestrator.acknowledge(id);
  }
}
