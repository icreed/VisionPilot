import { zodToJsonSchema } from 'zod-to-json-schema';
import type { DetectorPreset, PresetDescriptor } from './types';
import { personInZonePreset } from './presets/person-in-zone';
import { loiteringPreset } from './presets/loitering';
import { fallDetectedPreset } from './presets/fall-detected';

/**
 * The preset catalog.
 *
 * Adding a detectable activity is: write one file implementing DetectorPreset,
 * append it here. The API exposes it, the trigger builder renders its config form
 * from `configSchema`, and the ModelRouter resolves its capability. No other file
 * changes.
 *
 * Presets are registered by their stable `id`, which is persisted on
 * Trigger.presetId — so ids must never be renamed once shipped.
 */
const PRESET_LIST: DetectorPreset<any>[] = [
  personInZonePreset,
  loiteringPreset,
  fallDetectedPreset,
];

const registry = new Map<string, DetectorPreset<any>>();

for (const preset of PRESET_LIST) {
  if (registry.has(preset.id)) {
    throw new Error(`Duplicate preset id: ${preset.id}`);
  }
  registry.set(preset.id, preset);
}

export function getPreset(id: string): DetectorPreset<any> | undefined {
  return registry.get(id);
}

/** Throwing variant for paths where an unknown preset is a bug, not user input. */
export function requirePreset(id: string): DetectorPreset<any> {
  const preset = registry.get(id);
  if (!preset) {
    throw new Error(
      `Unknown preset "${id}". Registered: ${[...registry.keys()].join(', ')}`,
    );
  }
  return preset;
}

export function listPresets(): DetectorPreset<any>[] {
  return [...registry.values()];
}

/** Serialisable catalog for the web app's preset picker. */
export function describePresets(): PresetDescriptor[] {
  return listPresets().map(toDescriptor);
}

export function toDescriptor(preset: DetectorPreset<any>): PresetDescriptor {
  return {
    id: preset.id,
    label: preset.label,
    description: preset.description,
    category: preset.category,
    capability: preset.capability,
    supportsContext: preset.supportsContext,
    zoneRequirement: preset.zoneRequirement,
    defaultConfig: preset.defaultConfig,
    defaultConfidenceThreshold: preset.defaultConfidenceThreshold,
    defaultCooldownSeconds: preset.defaultCooldownSeconds,
    configJsonSchema: zodToJsonSchema(preset.configSchema as never, {
      target: 'jsonSchema7',
      $refStrategy: 'none',
    }),
  };
}

/**
 * Validate and normalise a trigger's config against its preset.
 * Applies schema defaults, so a partial config from the UI is stored complete.
 */
export function parsePresetConfig(presetId: string, config: unknown): unknown {
  return requirePreset(presetId).configSchema.parse(config ?? {});
}
