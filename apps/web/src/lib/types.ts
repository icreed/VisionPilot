/** API response shapes. Mirrors what apps/api actually returns. */

export type UserRole = 'OWNER' | 'ADMIN' | 'MEMBER';
export type PlatformRole = 'NONE' | 'PLATFORM_ADMIN';

export interface AuthUser {
  id: string;
  orgId: string;
  email: string;
  role: UserRole;
  platformRole: PlatformRole;
}

export interface Zone {
  id: string;
  sourceId: string;
  name: string;
  color: string;
  polygon: { x: number; y: number }[];
}

export type SourceStatus =
  | 'PENDING'
  | 'CONNECTING'
  | 'ONLINE'
  | 'OFFLINE'
  | 'ERROR'
  | 'DISABLED';

export interface CameraSource {
  id: string;
  name: string;
  location: string | null;
  kind: 'RTSP_DIRECT' | 'CONNECTOR' | 'EDGE_AGENT';
  status: SourceStatus;
  /** Credentials stripped. The real URL never leaves the API. */
  redactedUrl: string;
  width: number | null;
  height: number | null;
  sampleFps: number;
  burstFps: number;
  timezone: string;
  lastFrameAt: string | null;
  lastErrorText: string | null;
  zones?: Zone[];
  _count?: { triggers: number };
}

export type ActionTypeId =
  | 'EMAIL'
  | 'SMS'
  | 'VOICE'
  | 'PUSH'
  | 'WEBHOOK'
  | 'RELAY';
export type ActionTier = 'NOTIFY' | 'PHYSICAL' | 'HIGH_CONSEQUENCE';

export interface TriggerAction {
  id: string;
  triggerId: string;
  type: ActionTypeId;
  tier: ActionTier;
  enabled: boolean;
  position: number;
  config: Record<string, unknown>;
  includeThumbnail: boolean;
  includeClip: boolean;
  escalateAfterSeconds: number | null;
}

export interface Schedule {
  tz?: string;
  days?: number[];
  ranges?: { from: string; to: string }[];
}

export interface Trigger {
  id: string;
  sourceId: string;
  name: string;
  presetId: string;
  enabled: boolean;
  contextPrompt: string | null;
  config: Record<string, unknown>;
  confidenceThreshold: number;
  cooldownSeconds: number;
  schedule: Schedule | null;
  zones: Zone[];
  actions: TriggerAction[];
  source?: { id: string; name: string; status: SourceStatus };
  _count?: { events: number };
}

export interface PresetDescriptor {
  id: string;
  label: string;
  description: string;
  category: 'INTRUSION' | 'SAFETY' | 'OPERATIONS' | 'ASSET';
  capability: string;
  supportsContext: boolean;
  zoneRequirement: 'REQUIRED' | 'OPTIONAL' | 'UNUSED';
  defaultConfig: Record<string, unknown>;
  defaultConfidenceThreshold: number;
  defaultCooldownSeconds: number;
  configJsonSchema: JsonSchema;
}

export interface ActionDescriptor {
  type: ActionTypeId;
  label: string;
  description: string;
  tier: ActionTier;
  supportsThumbnail: boolean;
  supportsClip: boolean;
  defaultConfig: Record<string, unknown>;
  configJsonSchema: JsonSchema;
  available: boolean;
}

/** Subset of JSON Schema that `zodToJsonSchema` emits for our config schemas. */
export interface JsonSchema {
  type?: string;
  properties?: Record<string, JsonSchema>;
  required?: string[];
  items?: JsonSchema;
  enum?: unknown[];
  default?: unknown;
  description?: string;
  minimum?: number;
  maximum?: number;
  minItems?: number;
  maxItems?: number;
  format?: string;
  pattern?: string;
}

export type EventStatus = 'CANDIDATE' | 'CONFIRMED' | 'SUPPRESSED' | 'DISMISSED';

export interface EventListItem {
  id: string;
  status: EventStatus;
  stage: string;
  confidence: number;
  summary: string;
  capturedAt: string;
  detectedAt: string;
  source: { id: string; name: string; location: string | null };
  trigger: { id: string; name: string; presetId: string; presetLabel: string };
  thumbnailUrl: string | null;
  hasClip: boolean;
  clipPending: boolean;
  deliveryCount: number;
  hasFeedback: boolean;
}

export interface EventMedia {
  id: string;
  kind: 'FRAME' | 'THUMBNAIL' | 'CLIP';
  status: 'PENDING' | 'READY' | 'FAILED';
  durationMs: number | null;
  width: number | null;
  height: number | null;
  failReason: string | null;
  url: string | null;
}

export interface DeliveryRecord {
  id: string;
  status: string;
  target: string;
  attempts: number;
  error: string | null;
  sentAt: string | null;
  ackedAt: string | null;
  confirmedAt: string | null;
  triggerAction: { type: ActionTypeId; tier: ActionTier };
  confirmedBy?: { id: string; name: string | null; email: string } | null;
}

export interface EventDetail {
  id: string;
  status: EventStatus;
  stage: string;
  confidence: number;
  summary: string;
  capturedAt: string;
  detectedAt: string;
  presetLabel: string;
  detections: Record<string, unknown>;
  source: CameraSource;
  trigger: Trigger;
  media: EventMedia[];
  deliveries: DeliveryRecord[];
  feedback: {
    id: string;
    verdict: string;
    note: string | null;
    user: { id: string; name: string | null; email: string };
  }[];
  /** Capability and version only — never the provider or checkpoint. */
  modelBinding: { id: string; capability: string; version: number } | null;
}

export interface EventStats {
  windowDays: number;
  total: number;
  byStatus: Record<string, number>;
  topTriggers: { triggerId: string; name: string; count: number }[];
  falsePositives: number;
  precisionEstimate: number | null;
}

export interface ResolvedBinding {
  presetId: string;
  presetLabel: string;
  capability: string;
  bindingId: string | null;
  provider: string | null;
  modelRef: string | null;
  version: number | null;
  source: 'PRESET_OVERRIDE' | 'DEFAULT' | 'UNBOUND';
  healthy: boolean;
}

export interface ModelBinding {
  id: string;
  presetId: string | null;
  presetLabel: string | null;
  capability: string;
  provider: string;
  modelRef: string;
  params: Record<string, unknown>;
  isActive: boolean;
  version: number;
  notes: string | null;
  scope: 'PRESET' | 'CAPABILITY_DEFAULT';
  _count: { events: number };
}

/** Payload pushed over the /live socket. */
export interface LiveEvent {
  id: string;
  status: string;
  summary: string;
  confidence: number;
  capturedAt: string;
  sourceId: string;
  sourceName: string;
  triggerId: string;
  triggerName: string;
  presetId: string;
}
