import {
  BadRequestException,
  Injectable,
  Logger,
  NotFoundException,
} from '@nestjs/common';
import { ZodError } from 'zod';
import { STREAMS } from '@visionpilot/shared';
import { requirePreset, parsePresetConfig } from '@visionpilot/presets';
import {
  parseActionConfig,
  requireActionHandler,
  type ActionTypeId,
} from '@visionpilot/actions';
import { PrismaService } from '../../common/prisma/prisma.service';
import { RedisService } from '../../common/redis/redis.service';
import { AuditService } from '../../common/audit/audit.service';
import type { AuthUser } from '../auth/auth.types';
import type {
  CreateActionDto,
  CreateTriggerDto,
  UpdateActionDto,
  UpdateTriggerDto,
} from './triggers.dto';

@Injectable()
export class TriggersService {
  private readonly logger = new Logger(TriggersService.name);

  constructor(
    private readonly prisma: PrismaService,
    private readonly redis: RedisService,
    private readonly audit: AuditService,
  ) {}

  async list(user: AuthUser, sourceId?: string) {
    return this.prisma.trigger.findMany({
      where: { orgId: user.orgId, ...(sourceId ? { sourceId } : {}) },
      include: {
        source: { select: { id: true, name: true, status: true } },
        zones: { select: { id: true, name: true, color: true } },
        actions: { orderBy: { position: 'asc' } },
        _count: { select: { events: true } },
      },
      orderBy: { createdAt: 'desc' },
    });
  }

  async get(user: AuthUser, id: string) {
    const trigger = await this.prisma.trigger.findFirst({
      where: { id, orgId: user.orgId },
      include: {
        source: { select: { id: true, name: true, status: true, timezone: true } },
        zones: true,
        actions: { orderBy: { position: 'asc' } },
      },
    });
    if (!trigger) throw new NotFoundException('Trigger not found');
    return trigger;
  }

  async create(user: AuthUser, dto: CreateTriggerDto) {
    const preset = requirePreset(dto.presetId);

    const source = await this.prisma.cameraSource.findFirst({
      where: { id: dto.sourceId, orgId: user.orgId },
      select: { id: true },
    });
    if (!source) throw new NotFoundException('Camera source not found');

    const config = this.validateConfig(dto.presetId, dto.config);
    const zoneIds = await this.validateZones(dto.sourceId, dto.zoneIds, dto.presetId);

    if (dto.contextPrompt?.trim() && !preset.supportsContext) {
      throw new BadRequestException(
        `The "${preset.label}" preset does not use added context`,
      );
    }

    const trigger = await this.prisma.trigger.create({
      data: {
        orgId: user.orgId,
        sourceId: dto.sourceId,
        name: dto.name,
        presetId: dto.presetId,
        contextPrompt: dto.contextPrompt?.trim() || null,
        config: config as object,
        // Fall back to the preset's recommendations rather than arbitrary globals —
        // a fall detector and an intrusion rule want very different defaults.
        confidenceThreshold:
          dto.confidenceThreshold ?? preset.defaultConfidenceThreshold,
        cooldownSeconds: dto.cooldownSeconds ?? preset.defaultCooldownSeconds,
        schedule: dto.schedule ?? undefined,
        enabled: dto.enabled,
        zones: { connect: zoneIds.map((id) => ({ id })) },
      },
      include: { zones: true, actions: true },
    });

    await this.audit.record({
      orgId: user.orgId,
      actorId: user.id,
      action: 'trigger.created',
      targetType: 'trigger',
      targetId: trigger.id,
      metadata: { presetId: dto.presetId, sourceId: dto.sourceId },
    });

    await this.reloadIngest(dto.sourceId, user.orgId);
    return trigger;
  }

  async update(user: AuthUser, id: string, dto: UpdateTriggerDto) {
    const existing = await this.prisma.trigger.findFirst({
      where: { id, orgId: user.orgId },
      select: { id: true, sourceId: true, presetId: true },
    });
    if (!existing) throw new NotFoundException('Trigger not found');

    const preset = requirePreset(existing.presetId);
    const data: Record<string, unknown> = {};

    if (dto.name !== undefined) data.name = dto.name;
    if (dto.enabled !== undefined) data.enabled = dto.enabled;
    if (dto.confidenceThreshold !== undefined) {
      data.confidenceThreshold = dto.confidenceThreshold;
    }
    if (dto.cooldownSeconds !== undefined) {
      data.cooldownSeconds = dto.cooldownSeconds;
    }
    if (dto.schedule !== undefined) data.schedule = dto.schedule ?? null;

    if (dto.contextPrompt !== undefined) {
      if (dto.contextPrompt?.trim() && !preset.supportsContext) {
        throw new BadRequestException(
          `The "${preset.label}" preset does not use added context`,
        );
      }
      data.contextPrompt = dto.contextPrompt?.trim() || null;
    }

    if (dto.config !== undefined) {
      data.config = this.validateConfig(existing.presetId, dto.config) as object;
    }

    if (dto.zoneIds !== undefined) {
      const zoneIds = await this.validateZones(
        existing.sourceId,
        dto.zoneIds,
        existing.presetId,
      );
      // `set` rather than `connect`: this is a replace, and connect would only add.
      data.zones = { set: zoneIds.map((zid) => ({ id: zid })) };
    }

    const trigger = await this.prisma.trigger.update({
      where: { id },
      data,
      include: { zones: true, actions: { orderBy: { position: 'asc' } } },
    });

    // Config changed, so a cooldown claimed under the old rule should not suppress
    // the first event under the new one.
    await this.redis.clearCooldown(id);

    await this.audit.record({
      orgId: user.orgId,
      actorId: user.id,
      action: 'trigger.updated',
      targetType: 'trigger',
      targetId: id,
      metadata: { fields: Object.keys(data) },
    });

    await this.reloadIngest(existing.sourceId, user.orgId);
    return trigger;
  }

  async remove(user: AuthUser, id: string) {
    const existing = await this.prisma.trigger.findFirst({
      where: { id, orgId: user.orgId },
      select: { sourceId: true },
    });
    if (!existing) throw new NotFoundException('Trigger not found');

    await this.prisma.trigger.delete({ where: { id } });
    await this.redis.clearCooldown(id);

    await this.audit.record({
      orgId: user.orgId,
      actorId: user.id,
      action: 'trigger.deleted',
      targetType: 'trigger',
      targetId: id,
    });

    await this.reloadIngest(existing.sourceId, user.orgId);
    return { ok: true };
  }

  // ---------------- actions ----------------

  async addAction(user: AuthUser, triggerId: string, dto: CreateActionDto) {
    const trigger = await this.prisma.trigger.findFirst({
      where: { id: triggerId, orgId: user.orgId },
      select: { id: true, sourceId: true },
    });
    if (!trigger) throw new NotFoundException('Trigger not found');

    const handler = this.requireAvailableHandler(dto.type);
    const config = this.validateActionConfig(dto.type, dto.config);

    if (dto.includeClip && !handler.supportsClip) {
      throw new BadRequestException(
        `${handler.label} cannot carry a video clip`,
      );
    }
    if (dto.includeThumbnail && !handler.supportsThumbnail) {
      throw new BadRequestException(
        `${handler.label} cannot carry a snapshot`,
      );
    }

    const position =
      dto.position ??
      (await this.prisma.triggerAction.count({ where: { triggerId } }));

    const action = await this.prisma.triggerAction.create({
      data: {
        triggerId,
        type: dto.type,
        // Tier comes from the handler, never from the request — otherwise a client
        // could downgrade a lock action to NOTIFY and skip human confirmation.
        tier: handler.tier,
        config: config as object,
        includeThumbnail: dto.includeThumbnail,
        includeClip: dto.includeClip,
        escalateAfterSeconds: dto.escalateAfterSeconds ?? null,
        position,
        enabled: dto.enabled,
      },
    });

    await this.audit.record({
      orgId: user.orgId,
      actorId: user.id,
      action: 'trigger_action.created',
      targetType: 'trigger_action',
      targetId: action.id,
      metadata: { triggerId, type: dto.type, tier: handler.tier },
    });

    return action;
  }

  async updateAction(
    user: AuthUser,
    triggerId: string,
    actionId: string,
    dto: UpdateActionDto,
  ) {
    const action = await this.prisma.triggerAction.findFirst({
      where: { id: actionId, triggerId, trigger: { orgId: user.orgId } },
    });
    if (!action) throw new NotFoundException('Trigger action not found');

    const data: Record<string, unknown> = {};
    if (dto.config !== undefined) {
      data.config = this.validateActionConfig(
        action.type as ActionTypeId,
        dto.config,
      ) as object;
    }
    if (dto.includeThumbnail !== undefined) {
      data.includeThumbnail = dto.includeThumbnail;
    }
    if (dto.includeClip !== undefined) data.includeClip = dto.includeClip;
    if (dto.enabled !== undefined) data.enabled = dto.enabled;
    if (dto.position !== undefined) data.position = dto.position;
    if (dto.escalateAfterSeconds !== undefined) {
      data.escalateAfterSeconds = dto.escalateAfterSeconds ?? null;
    }

    const updated = await this.prisma.triggerAction.update({
      where: { id: actionId },
      data,
    });

    await this.audit.record({
      orgId: user.orgId,
      actorId: user.id,
      action: 'trigger_action.updated',
      targetType: 'trigger_action',
      targetId: actionId,
      metadata: { fields: Object.keys(data) },
    });

    return updated;
  }

  async removeAction(user: AuthUser, triggerId: string, actionId: string) {
    const action = await this.prisma.triggerAction.findFirst({
      where: { id: actionId, triggerId, trigger: { orgId: user.orgId } },
      select: { id: true },
    });
    if (!action) throw new NotFoundException('Trigger action not found');

    await this.prisma.triggerAction.delete({ where: { id: actionId } });

    await this.audit.record({
      orgId: user.orgId,
      actorId: user.id,
      action: 'trigger_action.deleted',
      targetType: 'trigger_action',
      targetId: actionId,
    });

    return { ok: true };
  }

  // ---------------- internals ----------------

  /** Re-throws Zod issues as a 400 the web form can map onto fields. */
  private validateConfig(presetId: string, config: unknown): unknown {
    try {
      return parsePresetConfig(presetId, config ?? {});
    } catch (error) {
      throw this.toBadRequest(error, 'Invalid preset configuration');
    }
  }

  private validateActionConfig(type: ActionTypeId, config: unknown): unknown {
    try {
      return parseActionConfig(type, config ?? {});
    } catch (error) {
      throw this.toBadRequest(error, 'Invalid action configuration');
    }
  }

  private toBadRequest(error: unknown, message: string): BadRequestException {
    if (error instanceof ZodError) {
      return new BadRequestException({
        message,
        errors: error.issues.map((i) => ({
          field: i.path.join('.') || '(root)',
          message: i.message,
        })),
      });
    }
    return new BadRequestException(
      error instanceof Error ? error.message : message,
    );
  }

  private requireAvailableHandler(type: ActionTypeId) {
    try {
      return requireActionHandler(type);
    } catch {
      throw new BadRequestException(
        `The "${type}" action is not available yet. Implemented: EMAIL, SMS.`,
      );
    }
  }

  /**
   * Zones must belong to the trigger's own camera, and a preset that declares
   * zoneRequirement REQUIRED cannot be saved without one — otherwise it silently
   * becomes a whole-frame rule that fires constantly.
   */
  private async validateZones(
    sourceId: string,
    zoneIds: string[],
    presetId: string,
  ): Promise<string[]> {
    const preset = requirePreset(presetId);
    const unique = [...new Set(zoneIds)];

    if (preset.zoneRequirement === 'REQUIRED' && unique.length === 0) {
      throw new BadRequestException(
        `The "${preset.label}" preset needs at least one zone`,
      );
    }
    if (preset.zoneRequirement === 'UNUSED' && unique.length > 0) {
      throw new BadRequestException(
        `The "${preset.label}" preset does not use zones`,
      );
    }
    if (unique.length === 0) return [];

    const found = await this.prisma.zone.findMany({
      where: { id: { in: unique }, sourceId },
      select: { id: true },
    });
    if (found.length !== unique.length) {
      throw new BadRequestException(
        'One or more zones do not exist on this camera',
      );
    }
    return unique;
  }

  private async reloadIngest(sourceId: string, orgId: string): Promise<void> {
    try {
      await this.redis.publish(STREAMS.SOURCE_CONTROL, {
        v: 1,
        action: 'RELOAD_TRIGGERS',
        sourceId,
        orgId,
      });
    } catch (error) {
      this.logger.warn(
        `Trigger reload nudge failed for source ${sourceId}: ${
          error instanceof Error ? error.message : error
        }`,
      );
    }
  }
}
