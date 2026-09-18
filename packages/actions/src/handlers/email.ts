import { z } from 'zod';
import type { ActionContext, ActionResult } from '@visionpilot/shared';
import {
  formatCapturedAt,
  formatConfidence,
  isRetryableStatus,
  type ActionHandler,
} from '../types';

const configSchema = z.object({
  recipients: z
    .array(z.string().email())
    .min(1, 'Add at least one email address')
    .max(25, 'Maximum 25 recipients per action'),
  subjectPrefix: z.string().max(40).default('[VisionPilot]'),
  /** Include the evidence thumbnail inline in the body. */
  embedThumbnail: z.boolean().default(true),
});

type Config = z.infer<typeof configSchema>;

/**
 * Email alerts via Resend's REST API.
 *
 * Called directly with fetch rather than through the SDK: one less dependency, and
 * the failure surface stays explicit so retry semantics are visible here rather
 * than buried in a client library.
 */
export const emailActionHandler: ActionHandler<Config> = {
  type: 'EMAIL',
  label: 'Send an email',
  description:
    'Emails one or more addresses with the detection summary, a snapshot, and a link to the clip.',
  tier: 'NOTIFY',
  configSchema,
  defaultConfig: configSchema.parse({ recipients: ['security@example.com'] }),
  supportsThumbnail: true,
  supportsClip: true,

  resolveTargets(config) {
    // Deduplicate and normalise: the orchestrator derives idempotency keys from
    // these, so "A@x.com" and "a@x.com" must not become two deliveries.
    return [...new Set(config.recipients.map((r) => r.trim().toLowerCase()))];
  },

  async execute({ ctx, config, target, dryRun }): Promise<ActionResult> {
    const subject = `${config.subjectPrefix} ${ctx.presetLabel} — ${ctx.sourceName}`.trim();
    const html = renderHtml(ctx, config);
    const text = renderText(ctx);

    if (dryRun) {
      console.log(
        `[email:dry-run] to=${target} subject="${subject}"\n${text}`,
      );
      return { ok: true, providerMessageId: `dry-run-${ctx.eventId}` };
    }

    const apiKey = process.env.RESEND_API_KEY;
    const from = process.env.ALERT_FROM_EMAIL;
    if (!apiKey || !from) {
      // Configuration gap, not a transient fault — do not waste retries.
      return {
        ok: false,
        error: 'RESEND_API_KEY or ALERT_FROM_EMAIL is not configured',
        retryable: false,
      };
    }

    try {
      const response = await fetch('https://api.resend.com/emails', {
        method: 'POST',
        headers: {
          Authorization: `Bearer ${apiKey}`,
          'Content-Type': 'application/json',
          // Resend honours this for at-least-once safety on its side too.
          'Idempotency-Key': `${ctx.eventId}:${target}`,
        },
        body: JSON.stringify({ from, to: [target], subject, html, text }),
        signal: AbortSignal.timeout(15_000),
      });

      if (!response.ok) {
        const body = await response.text().catch(() => '');
        return {
          ok: false,
          error: `Resend ${response.status}: ${body.slice(0, 300)}`,
          retryable: isRetryableStatus(response.status),
        };
      }

      const payload = (await response.json()) as { id?: string };
      return { ok: true, providerMessageId: payload.id };
    } catch (error) {
      // Network error or timeout — always worth another attempt.
      return {
        ok: false,
        error: error instanceof Error ? error.message : String(error),
        retryable: true,
      };
    }
  },
};

function renderText(ctx: ActionContext): string {
  const lines = [
    `${ctx.presetLabel} — ${ctx.summary}`,
    '',
    `Camera:     ${ctx.sourceName}${ctx.sourceLocation ? ` (${ctx.sourceLocation})` : ''}`,
    `Trigger:    ${ctx.triggerName}`,
    `Detected:   ${formatCapturedAt(ctx.capturedAt)}`,
    `Confidence: ${formatConfidence(ctx.confidence)}`,
    '',
    `View event: ${ctx.eventUrl}`,
  ];
  if (ctx.clipUrl) lines.push(`Clip:       ${ctx.clipUrl}`);
  if (ctx.ackUrl) lines.push('', `Acknowledge: ${ctx.ackUrl}`);
  lines.push('', 'Analysed by VisionPilot AI.');
  return lines.join('\n');
}

function renderHtml(ctx: ActionContext, config: Config): string {
  // Inline styles and a table-free layout: broadest client support with the least
  // markup. Deliberately plain — an alert email is read in three seconds on a phone.
  const thumb =
    config.embedThumbnail && ctx.thumbnailUrl
      ? `<img src="${escapeAttr(ctx.thumbnailUrl)}" alt="Detection snapshot"
             style="width:100%;max-width:560px;border-radius:8px;display:block;margin:0 0 20px" />`
      : '';

  const clipButton = ctx.clipUrl
    ? `<a href="${escapeAttr(ctx.clipUrl)}"
          style="display:inline-block;padding:10px 18px;background:#111827;color:#fff;
                 border-radius:6px;text-decoration:none;font-size:14px;margin-right:8px">
         Watch clip
       </a>`
    : '';

  const ackButton = ctx.ackUrl
    ? `<a href="${escapeAttr(ctx.ackUrl)}"
          style="display:inline-block;padding:10px 18px;background:#059669;color:#fff;
                 border-radius:6px;text-decoration:none;font-size:14px">
         Acknowledge
       </a>`
    : '';

  return `<!doctype html>
<html><body style="margin:0;padding:24px;background:#f3f4f6;
                   font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif">
  <div style="max-width:600px;margin:0 auto;background:#fff;border-radius:12px;padding:28px">
    <p style="margin:0 0 6px;font-size:12px;letter-spacing:.08em;text-transform:uppercase;color:#6b7280">
      ${escapeHtml(ctx.presetLabel)}
    </p>
    <h1 style="margin:0 0 20px;font-size:20px;line-height:1.35;color:#111827">
      ${escapeHtml(ctx.summary)}
    </h1>
    ${thumb}
    <div style="font-size:14px;color:#374151;line-height:1.9;margin-bottom:22px">
      <div><strong style="color:#111827">Camera</strong> &nbsp;${escapeHtml(ctx.sourceName)}${
        ctx.sourceLocation ? ` — ${escapeHtml(ctx.sourceLocation)}` : ''
      }</div>
      <div><strong style="color:#111827">Trigger</strong> &nbsp;${escapeHtml(ctx.triggerName)}</div>
      <div><strong style="color:#111827">Detected</strong> &nbsp;${escapeHtml(
        formatCapturedAt(ctx.capturedAt),
      )}</div>
      <div><strong style="color:#111827">Confidence</strong> &nbsp;${formatConfidence(
        ctx.confidence,
      )}</div>
    </div>
    <div style="margin-bottom:24px">
      <a href="${escapeAttr(ctx.eventUrl)}"
         style="display:inline-block;padding:10px 18px;background:#2563eb;color:#fff;
                border-radius:6px;text-decoration:none;font-size:14px;margin-right:8px">
        Open event
      </a>
      ${clipButton}${ackButton}
    </div>
    <p style="margin:0;padding-top:18px;border-top:1px solid #e5e7eb;font-size:12px;color:#9ca3af">
      Analysed by VisionPilot AI.
    </p>
  </div>
</body></html>`;
}

// Summaries can contain model-authored text, so everything interpolated into the
// markup is escaped.
function escapeHtml(value: string): string {
  return value
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

function escapeAttr(value: string): string {
  return escapeHtml(value).replace(/'/g, '&#39;');
}
