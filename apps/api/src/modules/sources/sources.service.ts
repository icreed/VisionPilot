import {
  BadRequestException,
  ForbiddenException,
  Injectable,
  Logger,
  NotFoundException,
} from '@nestjs/common';
import { ConfigService } from '@nestjs/config';
import {
  encryptSecret,
  redactStreamUrl,
  STREAMS,
  type Polygon,
  type SourceControl,
} from '@visionpilot/shared';
import { PrismaService } from '../../common/prisma/prisma.service';
import { RedisService } from '../../common/redis/redis.service';
import { AuditService } from '../../common/audit/audit.service';
import type { AuthUser } from '../auth/auth.types';
import type {
  CreateSourceDto,
  CreateZoneDto,
  UpdateSourceDto,
  UpdateZoneDto,
} from './sources.dto';

/**
 * Fields safe to return. `encryptedUrl` is never selected — the only way a stream
 * URL leaves this service is decrypted into the ingest worker, never over the API.
 */
const publicSelect = {
  id: true,
  name: true,
  location: true,
  kind: true,
  status: true,
  redactedUrl: true,
  width: true,
  height: true,
  sourceFps: true,
  codec: true,
  sampleFps: true,
  burstFps: true,
  timezone: true,
  lastFrameAt: true,
  lastErrorAt: true,
  lastErrorText: true,
  createdAt: true,
  updatedAt: true,
} as const;

@Injectable()
export class SourcesService {
  private readonly logger = new Logger(SourcesService.name);

  constructor(
    private readonly prisma: PrismaService,
    private readonly redis: RedisService,
    private readonly audit: AuditService,
    private readonly config: ConfigService,
  ) {}

  async list(user: AuthUser) {
    return this.prisma.cameraSource.findMany({
      where: { orgId: user.orgId },
      select: { ...publicSelect, zones: true, _count: { select: { triggers: true } } },
      orderBy: { createdAt: 'desc' },
    });
  }

  async get(user: AuthUser, id: string) {
    const source = await this.prisma.cameraSource.findFirst({
      // orgId in the WHERE, not checked afterwards — tenant scoping belongs in the
      // query so it cannot be forgotten on a later code path.
      where: { id, orgId: user.orgId },
      select: {
        ...publicSelect,
        zones: true,
        triggers: {
          select: { id: true, name: true, presetId: true, enabled: true },
        },
      },
    });
    if (!source) throw new NotFoundException('Camera source not found');
    return source;
  }

  async create(user: AuthUser, dto: CreateSourceDto) {
    const org = await this.prisma.organization.findUniqueOrThrow({
      where: { id: user.orgId },
      select: { maxCameras: true },
    });
    const current = await this.prisma.cameraSource.count({
      where: { orgId: user.orgId },
    });
    if (current >= org.maxCameras) {
      throw new ForbiddenException(
        `Camera limit reached (${org.maxCameras}). Contact support to raise it.`,
      );
    }

    const source = await this.prisma.cameraSource.create({
      data: {
        orgId: user.orgId,
        name: dto.name,
        location: dto.location,
        kind: dto.kind,
        encryptedUrl: encryptSecret(
          dto.streamUrl,
          this.config.getOrThrow<string>('CREDENTIAL_ENCRYPTION_KEY'),
        ),
        redactedUrl: redactStreamUrl(dto.streamUrl),
        timezone: dto.timezone,
        sampleFps: dto.sampleFps,
        burstFps: dto.burstFps,
        status: 'PENDING',
      },
      select: publicSelect,
    });

    await this.audit.record({
      orgId: user.orgId,
      actorId: user.id,
      action: 'source.created',
      targetType: 'camera_source',
      targetId: source.id,
      // Redacted form only — an audit log must never become the place a password leaks.
      metadata: { name: dto.name, kind: dto.kind, url: source.redactedUrl },
    });

    await this.notifyIngest({ action: 'UPSERT', sourceId: source.id, orgId: user.orgId });
    return source;
  }

  async update(user: AuthUser, id: string, dto: UpdateSourceDto) {
    await this.assertOwned(user, id);

    const data: Record<string, unknown> = {};
    if (dto.name !== undefined) data.name = dto.name;
    if (dto.location !== undefined) data.location = dto.location;
    if (dto.timezone !== undefined) data.timezone = dto.timezone;
    if (dto.sampleFps !== undefined) data.sampleFps = dto.sampleFps;
    if (dto.burstFps !== undefined) data.burstFps = dto.burstFps;

    if (dto.streamUrl !== undefined) {
      data.encryptedUrl = encryptSecret(
        dto.streamUrl,
        this.config.getOrThrow<string>('CREDENTIAL_ENCRYPTION_KEY'),
      );
      data.redactedUrl = redactStreamUrl(dto.streamUrl);
      // Credentials changed, so previous failures are no longer meaningful.
      data.status = 'PENDING';
      data.failureCount = 0;
      data.lastErrorText = null;
    }

    if (dto.enabled !== undefined) {
      data.status = dto.enabled ? 'PENDING' : 'DISABLED';
    }

    const source = await this.prisma.cameraSource.update({
      where: { id },
      data,
      select: publicSelect,
    });

    await this.audit.record({
      orgId: user.orgId,
      actorId: user.id,
      action: 'source.updated',
      targetType: 'camera_source',
      targetId: id,
      metadata: { fields: Object.keys(data) },
    });

    await this.notifyIngest({ action: 'UPSERT', sourceId: id, orgId: user.orgId });
    return source;
  }

  async remove(user: AuthUser, id: string) {
    await this.assertOwned(user, id);

    // Triggers, zones, and events cascade. Media objects are left to the retention
    // reaper rather than deleted inline: a source with months of clips would make
    // this request time out.
    await this.prisma.cameraSource.delete({ where: { id } });

    await this.audit.record({
      orgId: user.orgId,
      actorId: user.id,
      action: 'source.deleted',
      targetType: 'camera_source',
      targetId: id,
    });

    await this.notifyIngest({ action: 'REMOVE', sourceId: id, orgId: user.orgId });
    return { ok: true };
  }

  // ---------------- zones ----------------

  async createZone(user: AuthUser, sourceId: string, dto: CreateZoneDto) {
    await this.assertOwned(user, sourceId);
    this.assertSanePolygon(dto.polygon);

    const zone = await this.prisma.zone.create({
      data: {
        sourceId,
        name: dto.name,
        polygon: dto.polygon,
        color: dto.color,
      },
    });

    await this.audit.record({
      orgId: user.orgId,
      actorId: user.id,
      action: 'zone.created',
      targetType: 'zone',
      targetId: zone.id,
      metadata: { sourceId, name: dto.name },
    });

    await this.notifyIngest({
      action: 'RELOAD_TRIGGERS',
      sourceId,
      orgId: user.orgId,
    });
    return zone;
  }

  async updateZone(
    user: AuthUser,
    sourceId: string,
    zoneId: string,
    dto: UpdateZoneDto,
  ) {
    await this.assertOwned(user, sourceId);
    if (dto.polygon) this.assertSanePolygon(dto.polygon);

    const existing = await this.prisma.zone.findFirst({
      where: { id: zoneId, sourceId },
    });
    if (!existing) throw new NotFoundException('Zone not found');

    const zone = await this.prisma.zone.update({
      where: { id: zoneId },
      data: {
        ...(dto.name !== undefined ? { name: dto.name } : {}),
        ...(dto.polygon !== undefined ? { polygon: dto.polygon } : {}),
        ...(dto.color !== undefined ? { color: dto.color } : {}),
      },
    });

    await this.notifyIngest({
      action: 'RELOAD_TRIGGERS',
      sourceId,
      orgId: user.orgId,
    });
    return zone;
  }

  async removeZone(user: AuthUser, sourceId: string, zoneId: string) {
    await this.assertOwned(user, sourceId);

    const zone = await this.prisma.zone.findFirst({
      where: { id: zoneId, sourceId },
      include: { _count: { select: { triggers: true } } },
    });
    if (!zone) throw new NotFoundException('Zone not found');

    // Deleting a zone out from under a trigger that requires one would silently
    // convert it to whole-frame evaluation — a surprising and much noisier rule.
    if (zone._count.triggers > 0) {
      throw new BadRequestException(
        `This zone is used by ${zone._count.triggers} trigger(s). Detach it there first.`,
      );
    }

    await this.prisma.zone.delete({ where: { id: zoneId } });
    await this.notifyIngest({
      action: 'RELOAD_TRIGGERS',
      sourceId,
      orgId: user.orgId,
    });
    return { ok: true };
  }

  // ---------------- internals ----------------

  private async assertOwned(user: AuthUser, sourceId: string): Promise<void> {
    const count = await this.prisma.cameraSource.count({
      where: { id: sourceId, orgId: user.orgId },
    });
    if (count === 0) throw new NotFoundException('Camera source not found');
  }

  /**
   * Guards against degenerate polygons that would make zone tests meaningless —
   * a hairline sliver matches nothing and is almost always a drawing mistake.
   */
  private assertSanePolygon(polygon: Polygon): void {
    const xs = polygon.map((p) => p.x);
    const ys = polygon.map((p) => p.y);
    const width = Math.max(...xs) - Math.min(...xs);
    const height = Math.max(...ys) - Math.min(...ys);
    if (width < 0.02 || height < 0.02) {
      throw new BadRequestException(
        'Zone is too small to be useful — draw a larger area',
      );
    }
  }

  /** Tell ingest workers to pick up a change without waiting for a poll. */
  private async notifyIngest(payload: Omit<SourceControl, 'v'>): Promise<void> {
    try {
      await this.redis.publish(STREAMS.SOURCE_CONTROL, { v: 1, ...payload });
    } catch (error) {
      // Workers also reconcile on a timer, so a failed nudge delays a change
      // rather than losing it. Not worth failing the user's request over.
      this.logger.warn(
        `Could not notify ingest about ${payload.action} on ${payload.sourceId}: ${
          error instanceof Error ? error.message : error
        }`,
      );
    }
  }
}
