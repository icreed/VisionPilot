import { z } from 'zod';
import type { ActionContext, ActionResult } from '@visionpilot/shared';
import {
  formatConfidence,
  isRetryableStatus,
  type ActionHandler,
} from '../types';

/** E.164: leading +, country code, up to 15 digits total. */
const e164 = z
  .string()
  .regex(/^\+[1-9]\d{6,14}$/, 'Use international format, e.g. +2348012345678');

const configSchema = z.object({
  recipients: z
    .array(e164)
    .min(1, 'Add at least one phone number')
    .max(10, 'Maximum 10 numbers per action'),
  /** Append a link to the event. Costs characters but is usually worth it. */
  includeLink: z.boolean().default(true),
  /**
   * Send as MMS with the snapshot attached where the carrier supports it.
   * Off by default: MMS is several times the price of SMS and silently fails on
   * some carriers.
   */
  attachSnapshot: z.boolean().default(false),
});

type Config = z.infer<typeof configSchema>;

/** One GSM-7 segment. Past this, carriers bill per additional segment. */
const SMS_SEGMENT_LIMIT = 160;

/**
 * SMS alerts via Twilio's REST API.
 *
 * Twilio is form-encoded with basic auth, so fetch is sufficient and avoids
 * pulling the SDK (and its transitive tree) into the API image.
 */
export const smsActionHandler: ActionHandler<Config> = {
  type: 'SMS',
  label: 'Send an SMS',
  description:
    'Texts one or more phone numbers with a short summary and a link to the event.',
  tier: 'NOTIFY',
  configSchema,
  defaultConfig: configSchema.parse({ recipients: ['+15550000000'] }),
  supportsThumbnail: true, // via MMS, when attachSnapshot is on
  supportsClip: false, // link only — never attach video to a text

  resolveTargets(config) {
    return [...new Set(config.recipients.map((r) => r.trim()))];
  },

  async execute({ ctx, config, target, dryRun }): Promise<ActionResult> {
    const body = renderBody(ctx, config);

    if (dryRun) {
      console.log(
        `[sms:dry-run] to=${target} (${body.length} chars, ` +
          `${Math.ceil(body.length / SMS_SEGMENT_LIMIT)} segment(s))\n${body}`,
      );
      return { ok: true, providerMessageId: `dry-run-${ctx.eventId}` };
    }

    const sid = process.env.TWILIO_ACCOUNT_SID;
    const token = process.env.TWILIO_AUTH_TOKEN;
    const from = process.env.TWILIO_FROM_NUMBER;
    if (!sid || !token || !from) {
      return {
        ok: false,
        error: 'Twilio credentials are not configured',
        retryable: false,
      };
    }

    const form = new URLSearchParams({ To: target, From: from, Body: body });
    if (config.attachSnapshot && ctx.thumbnailUrl) {
      form.append('MediaUrl', ctx.thumbnailUrl);
    }

    try {
      const response = await fetch(
        `https://api.twilio.com/2010-04-01/Accounts/${sid}/Messages.json`,
        {
          method: 'POST',
          headers: {
            Authorization: `Basic ${Buffer.from(`${sid}:${token}`).toString('base64')}`,
            'Content-Type': 'application/x-www-form-urlencoded',
          },
          body: form,
          signal: AbortSignal.timeout(15_000),
        },
      );

      const payload = (await response.json().catch(() => ({}))) as {
        sid?: string;
        message?: string;
        code?: number;
      };

      if (!response.ok) {
        return {
          ok: false,
          error: `Twilio ${response.status}${payload.code ? ` (${payload.code})` : ''}: ${
            payload.message ?? 'unknown error'
          }`,
          retryable: isRetryableStatus(response.status),
        };
      }

      return { ok: true, providerMessageId: payload.sid };
    } catch (error) {
      return {
        ok: false,
        error: error instanceof Error ? error.message : String(error),
        retryable: true,
      };
    }
  },
};

/**
 * Compose the message, budgeting characters so the common case stays one segment.
 *
 * The link is reserved for first and the summary is truncated around it — losing
 * the tail of a sentence is far better than losing the link that lets someone
 * actually look at the camera.
 */
function renderBody(ctx: ActionContext, config: Config): string {
  const prefix = 'VisionPilot: ';
  const suffix = config.includeLink && ctx.eventUrl ? `\n${ctx.eventUrl}` : '';
  const meta = ` (${ctx.sourceName}, ${formatConfidence(ctx.confidence)})`;

  const available = SMS_SEGMENT_LIMIT - prefix.length - suffix.length - meta.length;
  const summary =
    ctx.summary.length <= Math.max(available, 20)
      ? ctx.summary
      : `${ctx.summary.slice(0, Math.max(available - 1, 19))}…`;

  return `${prefix}${summary}${meta}${suffix}`;
}
