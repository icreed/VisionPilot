import { Injectable, Logger } from '@nestjs/common';
import { ConfigService } from '@nestjs/config';
import {
  backoffDelayMs,
  buildIdempotencyKey,
  SIGNED_URL_TTL_SECONDS,
  type ActionContext,
} from '@visionpilot/shared';
import {
  isDryRun,
  requireActionHandler,
  requiresHumanConfirmation,
  type ActionTypeId,
} from '@visionpilot/actions';
import { requirePreset } from '@visionpilot/presets';
import { PrismaService } from '../../common/prisma/prisma.service';
import { StorageService } from '../../common/storage/storage.service';
import { AuditService } from '../../common/audit/audit.service';

/**
 * Turns a confirmed Event into deliveries.
 *
 * Two-phase on purpose:
 *   1. plan — create one ActionDelivery row per (action, target) inside a
 *      transaction, with a unique idempotency key;
 *   2. execute — send each row, recording attempts and backoff.
 *
 * Persisting before sending is what makes at-least-once delivery safe. If the
 * process dies between the phases, the retry sweep finds PENDING rows and resumes;
 * if it dies mid-send, the unique key stops the resumed attempt from duplicating a
 * message that already went out.
 */
@Injectable()
export class ActionOrchestratorService {
  private readonly logger = new Logger(ActionOrchestratorService.name);

  constructor(
    private readonly prisma: PrismaService,
    private readonly storage: StorageService,
    private readonly audit: AuditService,
    private readonly config: ConfigService,
  ) {}

  /** Phase 1: expand a confirmed event into delivery rows. */
  async planDeliveries(eventId: string): Promise<number> {
    const event = await this.prisma.event.findUnique({
      where: { id: eventId },
      include: {
        trigger: { include: { actions: { orderBy: { position: 'asc' } } } },
      },
    });
    if (!event) {
      this.logger.warn(`planDeliveries: event ${eventId} disappeared`);
      return 0;
    }

    const rows: {
      eventId: string;
      triggerActionId: string;
      target: string;
      idempotencyKey: string;
      status: 'PENDING' | 'AWAITING_CONFIRMATION';
    }[] = [];

    for (const action of event.trigger.actions) {
      if (!action.enabled) continue;

      let handler;
      try {
        handler = requireActionHandler(action.type as ActionTypeId);
      } catch {
        // Registered in the schema but not implemented yet. Skip rather than fail
        // the whole event — the other actions must still fire.
        this.logger.warn(
          `No handler for action type ${action.type} (action ${action.id}); skipping`,
        );
        continue;
      }

      let targets: string[];
      try {
        const config = handler.configSchema.parse(action.config);
        targets = handler.resolveTargets(config);
      } catch (error) {
        this.logger.error(
          `Action ${action.id} has invalid config; skipping: ${
            error instanceof Error ? error.message : error
          }`,
        );
        continue;
      }

      // Anything hard to reverse waits for a human. This is the enforcement point
      // for the tier policy — not the UI, which can be bypassed.
      const needsConfirmation = requiresHumanConfirmation(action.tier);

      for (const target of targets) {
        rows.push({
          eventId,
          triggerActionId: action.id,
          target,
          idempotencyKey: buildIdempotencyKey(eventId, action.id, target),
          status: needsConfirmation ? 'AWAITING_CONFIRMATION' : 'PENDING',
        });
      }
    }

    if (rows.length === 0) return 0;

    // skipDuplicates makes replanning the same event a no-op, which is what lets
    // the event consumer be safely at-least-once.
    const result = await this.prisma.actionDelivery.createMany({
      data: rows,
      skipDuplicates: true,
    });

    this.logger.log(
      `Planned ${result.count} delivery(ies) for event ${eventId}` +
        `${rows.some((r) => r.status === 'AWAITING_CONFIRMATION') ? ' (some awaiting confirmation)' : ''}`,
    );
    return result.count;
  }

  /** Phase 2: send everything currently due for this event. */
  async executePending(eventId: string): Promise<void> {
    const deliveries = await this.prisma.actionDelivery.findMany({
      where: { eventId, status: 'PENDING' },
      include: { triggerAction: true },
    });
    for (const delivery of deliveries) {
      await this.executeDelivery(delivery.id);
    }
  }

  /**
   * Send one delivery.
   *
   * Claims the row with a conditional update first: `updateMany` filtered on the
   * current attempt count means two workers racing the same delivery cannot both
   * proceed — the loser updates zero rows and returns.
   */
  async executeDelivery(deliveryId: string): Promise<void> {
    const delivery = await this.prisma.actionDelivery.findUnique({
      where: { id: deliveryId },
      include: {
        triggerAction: true,
        event: {
          include: {
            trigger: { select: { id: true, name: true } },
            source: {
              select: { id: true, name: true, location: true, timezone: true },
            },
            media: true,
          },
        },
      },
    });

    if (!delivery) return;
    if (delivery.status !== 'PENDING') return;
    if (delivery.attempts >= delivery.maxAttempts) {
      await this.prisma.actionDelivery.update({
        where: { id: deliveryId },
        data: { status: 'FAILED', error: 'Maximum attempts exhausted' },
      });
      return;
    }

    const claim = await this.prisma.actionDelivery.updateMany({
      where: { id: deliveryId, status: 'PENDING', attempts: delivery.attempts },
      data: { attempts: delivery.attempts + 1, nextAttemptAt: null },
    });
    if (claim.count === 0) return; // another worker took it

    const action = delivery.triggerAction;
    let handler;
    try {
      handler = requireActionHandler(action.type as ActionTypeId);
    } catch (error) {
      await this.prisma.actionDelivery.update({
        where: { id: deliveryId },
        data: {
          status: 'FAILED',
          error: `No handler for ${action.type}`,
        },
      });
      return;
    }

    const ctx = await this.buildContext(delivery.event, action);

    try {
      const config = handler.configSchema.parse(action.config);
      const result = await handler.execute({
        ctx,
        config,
        target: delivery.target,
        dryRun: isDryRun(),
      });

      if (result.ok) {
        await this.prisma.actionDelivery.update({
          where: { id: deliveryId },
          data: {
            status: 'SENT',
            sentAt: new Date(),
            providerMessageId: result.providerMessageId ?? null,
            error: null,
          },
        });
        return;
      }

      const attempts = delivery.attempts + 1;
      const retryable = result.retryable !== false;
      const exhausted = attempts >= delivery.maxAttempts;

      await this.prisma.actionDelivery.update({
        where: { id: deliveryId },
        data: {
          status: !retryable || exhausted ? 'FAILED' : 'PENDING',
          error: result.error ?? 'Unknown provider error',
          nextAttemptAt:
            !retryable || exhausted
              ? null
              : new Date(Date.now() + backoffDelayMs(attempts)),
        },
      });

      this.logger.warn(
        `Delivery ${deliveryId} (${action.type} -> ${delivery.target}) failed: ${result.error}` +
          `${!retryable ? ' [permanent]' : ` [retry ${attempts}/${delivery.maxAttempts}]`}`,
      );
    } catch (error) {
      const attempts = delivery.attempts + 1;
      const exhausted = attempts >= delivery.maxAttempts;
      await this.prisma.actionDelivery.update({
        where: { id: deliveryId },
        data: {
          status: exhausted ? 'FAILED' : 'PENDING',
          error: error instanceof Error ? error.message : String(error),
          nextAttemptAt: exhausted
            ? null
            : new Date(Date.now() + backoffDelayMs(attempts)),
        },
      });
      this.logger.error(
        `Delivery ${deliveryId} threw: ${error instanceof Error ? error.message : error}`,
      );
    }
  }

  /**
   * Authorise a HIGH_CONSEQUENCE delivery.
   *
   * Flips AWAITING_CONFIRMATION to PENDING and records who authorised it. The audit
   * entry is the point of the whole tier mechanism — for a physical action there
   * must always be a named person accountable.
   */
  async confirmDelivery(
    deliveryId: string,
    user: { id: string; orgId: string },
  ): Promise<{ ok: boolean }> {
    const delivery = await this.prisma.actionDelivery.findFirst({
      where: {
        id: deliveryId,
        status: 'AWAITING_CONFIRMATION',
        event: { orgId: user.orgId },
      },
      include: { triggerAction: true },
    });
    if (!delivery) return { ok: false };

    await this.prisma.actionDelivery.update({
      where: { id: deliveryId },
      data: {
        status: 'PENDING',
        confirmedById: user.id,
        confirmedAt: new Date(),
      },
    });

    await this.audit.record({
      orgId: user.orgId,
      actorId: user.id,
      action: 'action.confirmed',
      targetType: 'action_delivery',
      targetId: deliveryId,
      metadata: {
        actionType: delivery.triggerAction.type,
        tier: delivery.triggerAction.tier,
        target: delivery.target,
      },
    });

    await this.executeDelivery(deliveryId);
    return { ok: true };
  }

  /** Record a recipient acknowledgement, which stops escalation. */
  async acknowledge(deliveryId: string): Promise<{ ok: boolean }> {
    const result = await this.prisma.actionDelivery.updateMany({
      where: { id: deliveryId, ackedAt: null },
      data: { status: 'ACKED', ackedAt: new Date() },
    });
    return { ok: result.count > 0 };
  }

  // ---------------- context ----------------

  private async buildContext(
    event: {
      id: string;
      orgId: string;
      summary: string;
      confidence: number;
      capturedAt: Date;
      trigger: { id: string; name: string };
      source: {
        id: string;
        name: string;
        location: string | null;
        timezone: string;
      };
      media: { kind: string; status: string; storageKey: string | null }[];
      triggerId: string;
      sourceId: string;
    },
    action: { includeThumbnail: boolean; includeClip: boolean },
  ): Promise<ActionContext> {
    const webBase =
      this.config.get<string>('WEB_BASE_URL') ?? 'http://localhost:3000';

    const findReady = (kind: string) =>
      event.media.find(
        (m) => m.kind === kind && m.status === 'READY' && m.storageKey,
      );

    // Media URLs are signed on demand and short-lived, so an alert forwarded to a
    // third party does not become a permanent window into someone's premises.
    let thumbnailUrl: string | null = null;
    if (action.includeThumbnail) {
      const thumb = findReady('THUMBNAIL') ?? findReady('FRAME');
      if (thumb?.storageKey) {
        thumbnailUrl = await this.storage.signedGetUrl(
          thumb.storageKey,
          SIGNED_URL_TTL_SECONDS,
        );
      }
    }

    let clipUrl: string | null = null;
    if (action.includeClip) {
      const clip = findReady('CLIP');
      if (clip?.storageKey) {
        // Longer than the default: someone may open an email minutes later.
        clipUrl = await this.storage.signedGetUrl(clip.storageKey, 3600);
      }
    }

    let presetLabel = 'Detection';
    try {
      const trigger = await this.prisma.trigger.findUnique({
        where: { id: event.triggerId },
        select: { presetId: true },
      });
      if (trigger) presetLabel = requirePreset(trigger.presetId).label;
    } catch {
      // A renamed or removed preset must not block the alert itself.
    }

    return {
      eventId: event.id,
      orgId: event.orgId,
      triggerId: event.trigger.id,
      triggerName: event.trigger.name,
      sourceId: event.source.id,
      sourceName: event.source.name,
      sourceLocation: event.source.location,
      presetLabel,
      summary: event.summary,
      confidence: event.confidence,
      capturedAt: event.capturedAt,
      thumbnailUrl,
      clipUrl,
      eventUrl: `${webBase}/events/${event.id}`,
      ackUrl: null,
    };
  }
}
