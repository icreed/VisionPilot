import type { Prisma } from '@visionpilot/db';

/**
 * Bridge to Prisma's Json input type.
 *
 * `Prisma.InputJsonValue` rejects `Record<string, unknown>` because `unknown` is
 * wider than the JSON value union, even though every concrete value we pass is valid
 * JSON. Everything routed through here has already been validated by a Zod schema
 * (preset config, action config, preset evidence), so this narrows a shape the schema
 * already guarantees rather than papering over an unchecked value.
 *
 * Centralised deliberately: one reviewable place instead of an `as any` at each call
 * site, where a genuinely unsafe cast could hide unnoticed.
 */
export function toJson(value: unknown): Prisma.InputJsonValue {
  return value as Prisma.InputJsonValue;
}
