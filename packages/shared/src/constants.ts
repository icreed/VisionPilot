/**
 * Redis Stream names. The only coupling between the TypeScript control plane and
 * the Python workers. Mirrored in each worker's `contracts.py` — change both or
 * neither.
 */
export const STREAMS = {
  /** ingest -> inference: frames that survived Stage 0 motion gating. */
  CANDIDATES: 'vp:candidates',
  /** inference -> api: raw cascade output, awaiting preset interpretation. */
  EVENTS: 'vp:events',
  /** api -> ingest: cut a clip from the ring buffer. */
  CLIP_REQUESTS: 'vp:clips:requests',
  /** ingest -> api: clip muxed and uploaded. */
  CLIPS_READY: 'vp:clips:ready',
  /** api -> ingest: source added/updated/removed, so workers can rebalance. */
  SOURCE_CONTROL: 'vp:sources:control',
} as const;

/** Consumer group names, one per logical consumer of a stream. */
export const CONSUMER_GROUPS = {
  INFERENCE: 'inference-workers',
  API_EVENTS: 'api-event-consumer',
  API_CLIPS: 'api-clip-consumer',
  /** API's own view of source-control, used to refresh the cached bundle. */
  API_CONTROL: 'api-control-consumer',
  INGEST_CLIPS: 'ingest-clip-workers',
  INGEST_CONTROL: 'ingest-control-workers',
} as const;

/** Redis key builders for non-stream state. */
export const REDIS_KEYS = {
  /** Cooldown gate. TTL = trigger.cooldownSeconds. */
  triggerCooldown: (triggerId: string) => `vp:cooldown:${triggerId}`,
  /** Dwell tracking for the loitering preset, per trigger + track id. */
  dwell: (triggerId: string, trackId: string) => `vp:dwell:${triggerId}:${trackId}`,
  /** Tells ingest to sample a source at burst rate. TTL-based. */
  burstMode: (sourceId: string) => `vp:burst:${sourceId}`,
  /** Liveness heartbeat written by the ingest worker owning a source. */
  sourceHeartbeat: (sourceId: string) => `vp:heartbeat:${sourceId}`,
  /** Stage 3 spend counter per org, for budget alarms. */
  vlmSpendWindow: (orgId: string, bucket: string) => `vp:spend:${orgId}:${bucket}`,
  /**
   * Cached TriggerBundle for a source — the config contract both Python workers
   * read. Written by the API on every configuration change.
   */
  triggerBundle: (sourceId: string) => `vp:bundle:${sourceId}`,
  /** Set of source ids the fleet should currently be watching. */
  activeSources: 'vp:sources:active',
  /** Active ModelRouting table, read by the inference workers. */
  modelRouting: 'vp:model-routing',
} as const;

/**
 * Dedup bucket width. Frames of the same real-world occurrence inside one bucket
 * collapse into a single Event. Narrower = more events; wider = risk of merging
 * two genuinely distinct incidents.
 */
export const DEDUP_BUCKET_SECONDS = 10;

/** Signed media URL lifetime. Short by design — clips are sensitive. */
export const SIGNED_URL_TTL_SECONDS = 300;

/** Object key layout in S3/R2. Prefixed by org for lifecycle rules per tenant. */
export const STORAGE_KEYS = {
  frame: (orgId: string, sourceId: string, eventId: string) =>
    `${orgId}/${sourceId}/frames/${eventId}.jpg`,
  thumbnail: (orgId: string, sourceId: string, eventId: string) =>
    `${orgId}/${sourceId}/thumbs/${eventId}.jpg`,
  clip: (orgId: string, sourceId: string, eventId: string) =>
    `${orgId}/${sourceId}/clips/${eventId}.mp4`,
  candidateFrame: (sourceId: string, capturedAtMs: number) =>
    `_candidates/${sourceId}/${capturedAtMs}.jpg`,
} as const;
