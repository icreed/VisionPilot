import { createHash } from 'node:crypto';
import { DEDUP_BUCKET_SECONDS } from './constants';

/**
 * Two different jobs, often conflated:
 *
 *  - dedupKey collapses many frames of ONE occurrence into ONE Event. A person
 *    walking through a zone at 3fps produces dozens of matching frames; users
 *    want one alert.
 *
 *  - idempotencyKey guarantees one delivery per (event, action, target) even if
 *    the queue redelivers or a worker crashes mid-send. Without it, an at-least-once
 *    bus turns into duplicate 3am phone calls.
 */

export function timeBucket(
  atMs: number,
  bucketSeconds = DEDUP_BUCKET_SECONDS,
): number {
  return Math.floor(atMs / (bucketSeconds * 1000));
}

export function buildDedupKey(
  triggerId: string,
  capturedAtMs: number,
  bucketSeconds = DEDUP_BUCKET_SECONDS,
): string {
  const bucket = timeBucket(capturedAtMs, bucketSeconds);
  return createHash('sha256')
    .update(`${triggerId}:${bucket}`)
    .digest('hex')
    .slice(0, 32);
}

export function buildIdempotencyKey(
  eventId: string,
  triggerActionId: string,
  target: string,
): string {
  return createHash('sha256')
    .update(`${eventId}:${triggerActionId}:${target}`)
    .digest('hex');
}

/**
 * Exponential backoff with full jitter.
 *
 * Jitter matters here specifically: a provider outage fails every pending delivery
 * at once, and without jitter they all retry in lockstep and hammer the provider
 * the moment it recovers.
 */
export function backoffDelayMs(
  attempt: number,
  baseMs = 2_000,
  capMs = 5 * 60_000,
): number {
  const exponential = Math.min(capMs, baseMs * 2 ** Math.max(0, attempt - 1));
  return Math.floor(Math.random() * exponential);
}
