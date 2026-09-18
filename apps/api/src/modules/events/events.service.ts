import { Injectable, Logger, NotFoundException } from '@nestjs/common';
import { SIGNED_URL_TTL_SECONDS } from '@visionpilot/shared';
import { getPreset } from '@visionpilot/presets';
import { PrismaService } from '../../common/prisma/prisma.service';
import { StorageService } from '../../common/storage/storage.service';
import type { AuthUser } from '../auth/auth.types';
import type { ListEventsDto, SubmitFeedbackDto } from './events.dto';

@Injectable()
export class EventsService {
  private readonly logger = new Logger(EventsService.name);

  constructor(
    private readonly prisma: PrismaService,
    private readonly storage: StorageService,
  ) {}

  /**
   * Event feed, cursor-paginated.
   *
   * Cursor rather than offset: the feed is append-heavy and constantly growing, and
   * OFFSET both degrades on deep pages and silently skips rows when new events land
   * between requests.
   */
  async list(user: AuthUser, query: ListEventsDto) {
    const events = await this.prisma.event.findMany({
      where: {
        orgId: user.orgId,
        ...(query.sourceId ? { sourceId: query.sourceId } : {}),
        ...(query.triggerId ? { triggerId: query.triggerId } : {}),
        ...(query.status ? { status: query.status } : {}),
        ...(query.since ? { detectedAt: { gte: new Date(query.since) } } : {}),
        ...(query.minConfidence !== undefined
          ? { confidence: { gte: query.minConfidence } }
          : {}),
      },
      include: {
        source: { select: { id: true, name: true, location: true } },
        trigger: { select: { id: true, name: true, presetId: true } },
        media: {
          select: { id: true, kind: true, status: true, storageKey: true },
        },
        _count: { select: { deliveries: true, feedback: true } },
      },
      orderBy: { detectedAt: 'desc' },
      take: query.limit + 1,
      ...(query.cursor ? { cursor: { id: query.cursor }, skip: 1 } : {}),
    });

    const hasMore = events.length > query.limit;
    const page = hasMore ? events.slice(0, query.limit) : events;

    const items = await Promise.all(
      page.map(async (event) => {
        const thumb =
          event.media.find((m) => m.kind === 'THUMBNAIL' && m.status === 'READY') ??
          event.media.find((m) => m.kind === 'FRAME' && m.status === 'READY');

        return {
          id: event.id,
          status: event.status,
          stage: event.stage,
          confidence: event.confidence,
          summary: event.summary,
          capturedAt: event.capturedAt,
          detectedAt: event.detectedAt,
          source: event.source,
          trigger: {
            ...event.trigger,
            // Users see the preset's label, never a model name.
            presetLabel: getPreset(event.trigger.presetId)?.label ?? 'Detection',
          },
          thumbnailUrl: thumb?.storageKey
            ? await this.storage.signedGetUrl(thumb.storageKey)
            : null,
          hasClip: event.media.some(
            (m) => m.kind === 'CLIP' && m.status === 'READY',
          ),
          clipPending: event.media.some(
            (m) => m.kind === 'CLIP' && m.status === 'PENDING',
          ),
          deliveryCount: event._count.deliveries,
          hasFeedback: event._count.feedback > 0,
        };
      }),
    );

    return {
      items,
      nextCursor: hasMore ? page[page.length - 1]?.id ?? null : null,
    };
  }

  async get(user: AuthUser, id: string) {
    const event = await this.prisma.event.findFirst({
      where: { id, orgId: user.orgId },
      include: {
        source: true,
        trigger: { include: { zones: true } },
        media: true,
        deliveries: {
          include: {
            triggerAction: { select: { type: true, tier: true } },
            confirmedBy: { select: { id: true, name: true, email: true } },
          },
        },
        feedback: {
          include: { user: { select: { id: true, name: true, email: true } } },
        },
        modelBinding: {
          // Deliberately narrow: exposes that *a* model version was used, never
          // which provider or checkpoint. Platform admins see that via /admin.
          select: { id: true, capability: true, version: true },
        },
      },
    });
    if (!event) throw new NotFoundException('Event not found');

    const media = await Promise.all(
      event.media.map(async (m) => ({
        id: m.id,
        kind: m.kind,
        status: m.status,
        durationMs: m.durationMs,
        width: m.width,
        height: m.height,
        failReason: m.failReason,
        url:
          m.status === 'READY' && m.storageKey
            ? await this.storage.signedGetUrl(
                m.storageKey,
                m.kind === 'CLIP' ? 3600 : SIGNED_URL_TTL_SECONDS,
              )
            : null,
      })),
    );

    const { encryptedUrl: _omit, ...source } = event.source;

    return {
      ...event,
      source,
      media,
      presetLabel: getPreset(event.trigger.presetId)?.label ?? 'Detection',
    };
  }

  /**
   * Record a true/false-positive verdict.
   *
   * This is the training corpus for the per-preset fine-tuning in ARCHITECTURE.md §2,
   * and the reason feedback is captured from day one rather than added later: you
   * cannot retroactively label events whose clips have aged out of retention.
   */
  async submitFeedback(user: AuthUser, eventId: string, dto: SubmitFeedbackDto) {
    const event = await this.prisma.event.findFirst({
      where: { id: eventId, orgId: user.orgId },
      select: { id: true, status: true },
    });
    if (!event) throw new NotFoundException('Event not found');

    const feedback = await this.prisma.feedback.upsert({
      where: { eventId_userId: { eventId, userId: user.id } },
      update: { verdict: dto.verdict, note: dto.note },
      create: {
        eventId,
        userId: user.id,
        verdict: dto.verdict,
        note: dto.note,
      },
    });

    // A false positive marks the event dismissed so it drops out of the active feed.
    if (dto.verdict === 'FALSE_POSITIVE' && event.status !== 'DISMISSED') {
      await this.prisma.event.update({
        where: { id: eventId },
        data: { status: 'DISMISSED' },
      });
    }

    return feedback;
  }

  /** Rolling counts for the dashboard. */
  async stats(user: AuthUser, days = 7) {
    const since = new Date(Date.now() - days * 86_400_000);

    const [byStatus, byTrigger, falsePositives, total] = await Promise.all([
      this.prisma.event.groupBy({
        by: ['status'],
        where: { orgId: user.orgId, detectedAt: { gte: since } },
        _count: true,
      }),
      this.prisma.event.groupBy({
        by: ['triggerId'],
        where: { orgId: user.orgId, detectedAt: { gte: since } },
        _count: true,
        orderBy: { _count: { triggerId: 'desc' } },
        take: 10,
      }),
      this.prisma.feedback.count({
        where: {
          verdict: 'FALSE_POSITIVE',
          event: { orgId: user.orgId, detectedAt: { gte: since } },
        },
      }),
      this.prisma.event.count({
        where: { orgId: user.orgId, detectedAt: { gte: since } },
      }),
    ]);

    const triggerNames = await this.prisma.trigger.findMany({
      where: { id: { in: byTrigger.map((t) => t.triggerId) } },
      select: { id: true, name: true, presetId: true },
    });

    return {
      windowDays: days,
      total,
      byStatus: Object.fromEntries(byStatus.map((s) => [s.status, s._count])),
      topTriggers: byTrigger.map((t) => ({
        triggerId: t.triggerId,
        name: triggerNames.find((n) => n.id === t.triggerId)?.name ?? 'Unknown',
        count: t._count,
      })),
      falsePositives,
      // The number to watch. A precision figure that drifts down means a trigger
      // needs its threshold, zone, or context tightened.
      precisionEstimate:
        total > 0 ? Number((1 - falsePositives / total).toFixed(3)) : null,
    };
  }
}
