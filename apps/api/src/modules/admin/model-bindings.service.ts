import {
  BadRequestException,
  Injectable,
  Logger,
  NotFoundException,
} from '@nestjs/common';
import { getPreset, listPresets } from '@visionpilot/presets';
import { PrismaService } from '../../common/prisma/prisma.service';
import { AuditService } from '../../common/audit/audit.service';
import { toJson } from '../../common/json';
import type { AuthUser } from '../auth/auth.types';
import type {
  CreateBindingDto,
  UpdateBindingDto,
} from './model-bindings.dto';

/**
 * Model routing, platform-staff only.
 *
 * This is the mechanism behind the white-label requirement: presets declare a
 * capability, bindings map capability (optionally per preset) onto a concrete model,
 * and nothing in the user-facing API ever returns `provider` or `modelRef`. It is
 * also how a fine-tuned checkpoint gets promoted later — a new binding version
 * rather than a code change.
 */
@Injectable()
export class ModelBindingsService {
  private readonly logger = new Logger(ModelBindingsService.name);

  constructor(
    private readonly prisma: PrismaService,
    private readonly audit: AuditService,
  ) {}

  async list() {
    const bindings = await this.prisma.modelBinding.findMany({
      orderBy: [{ capability: 'asc' }, { presetId: 'asc' }, { version: 'desc' }],
      include: { _count: { select: { events: true } } },
    });

    return bindings.map((b) => ({
      ...b,
      // Resolve the preset label so the admin UI does not need the registry.
      presetLabel: b.presetId
        ? getPreset(b.presetId)?.label ?? `${b.presetId} (unknown)`
        : null,
      scope: b.presetId ? 'PRESET' : 'CAPABILITY_DEFAULT',
    }));
  }

  /**
   * Effective routing table: what each preset would actually resolve to right now.
   * The single most useful admin view — it surfaces presets with no active binding,
   * which would otherwise fail silently at inference time.
   */
  async resolved() {
    const active = await this.prisma.modelBinding.findMany({
      where: { isActive: true },
      orderBy: { version: 'desc' },
    });

    return listPresets().map((preset) => {
      const specific = active.find(
        (b) => b.presetId === preset.id && b.capability === preset.capability,
      );
      const fallback = active.find(
        (b) => b.presetId === null && b.capability === preset.capability,
      );
      const chosen = specific ?? fallback;

      return {
        presetId: preset.id,
        presetLabel: preset.label,
        capability: preset.capability,
        bindingId: chosen?.id ?? null,
        provider: chosen?.provider ?? null,
        modelRef: chosen?.modelRef ?? null,
        version: chosen?.version ?? null,
        source: specific ? 'PRESET_OVERRIDE' : fallback ? 'DEFAULT' : 'UNBOUND',
        // A preset with no binding cannot run. Surfaced loudly on purpose.
        healthy: !!chosen,
      };
    });
  }

  async create(user: AuthUser, dto: CreateBindingDto) {
    if (dto.presetId) {
      const preset = getPreset(dto.presetId);
      if (!preset) {
        throw new BadRequestException(`Unknown preset "${dto.presetId}"`);
      }
    }

    const latest = await this.prisma.modelBinding.findFirst({
      where: { presetId: dto.presetId ?? null, capability: dto.capability },
      orderBy: { version: 'desc' },
      select: { version: true },
    });
    const version = (latest?.version ?? 0) + 1;

    const binding = await this.prisma.modelBinding.create({
      data: {
        presetId: dto.presetId ?? null,
        capability: dto.capability,
        provider: dto.provider,
        modelRef: dto.modelRef,
        params: toJson(dto.params ?? {}),
        notes: dto.notes,
        version,
        isActive: dto.activate ?? false,
      },
    });

    // New versions are created inactive by default so a checkpoint can be staged
    // before it starts serving traffic.
    if (dto.activate) {
      await this.deactivateSiblings(binding.id, dto.presetId ?? null, dto.capability);
    }

    await this.audit.record({
      orgId: null,
      actorId: user.id,
      action: 'model_binding.created',
      targetType: 'model_binding',
      targetId: binding.id,
      metadata: {
        presetId: dto.presetId ?? null,
        capability: dto.capability,
        provider: dto.provider,
        modelRef: dto.modelRef,
        version,
        activated: !!dto.activate,
      },
    });

    return binding;
  }

  async update(user: AuthUser, id: string, dto: UpdateBindingDto) {
    const existing = await this.prisma.modelBinding.findUnique({ where: { id } });
    if (!existing) throw new NotFoundException('Model binding not found');

    const binding = await this.prisma.modelBinding.update({
      where: { id },
      data: {
        ...(dto.modelRef !== undefined ? { modelRef: dto.modelRef } : {}),
        ...(dto.params !== undefined ? { params: toJson(dto.params) } : {}),
        ...(dto.notes !== undefined ? { notes: dto.notes } : {}),
        ...(dto.isActive !== undefined ? { isActive: dto.isActive } : {}),
      },
    });

    if (dto.isActive) {
      await this.deactivateSiblings(id, existing.presetId, existing.capability);
    }

    await this.audit.record({
      orgId: null,
      actorId: user.id,
      action: dto.isActive
        ? 'model_binding.activated'
        : 'model_binding.updated',
      targetType: 'model_binding',
      targetId: id,
      metadata: { fields: Object.keys(dto) },
    });

    return binding;
  }

  async remove(user: AuthUser, id: string) {
    const binding = await this.prisma.modelBinding.findUnique({
      where: { id },
      include: { _count: { select: { events: true } } },
    });
    if (!binding) throw new NotFoundException('Model binding not found');

    // Events reference the binding that produced them. Deleting one would erase the
    // provenance needed to compare model quality or justify a rollback.
    if (binding._count.events > 0) {
      throw new BadRequestException(
        `This binding produced ${binding._count.events} event(s) and cannot be deleted. Deactivate it instead.`,
      );
    }

    await this.prisma.modelBinding.delete({ where: { id } });

    await this.audit.record({
      orgId: null,
      actorId: user.id,
      action: 'model_binding.deleted',
      targetType: 'model_binding',
      targetId: id,
    });

    return { ok: true };
  }

  /** Exactly one active binding per (preset, capability). */
  private async deactivateSiblings(
    keepId: string,
    presetId: string | null,
    capability: 'OBJECT_DETECTION' | 'POSE_ESTIMATION' | 'VISION_LANGUAGE',
  ): Promise<void> {
    await this.prisma.modelBinding.updateMany({
      where: {
        id: { not: keepId },
        presetId,
        capability,
        isActive: true,
      },
      data: { isActive: false },
    });
  }
}
