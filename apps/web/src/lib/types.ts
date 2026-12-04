/** API response shapes. Mirrors what apps/api actually returns. */

export type UserRole = 'OWNER' | 'ADMIN' | 'MEMBER';
export type PlatformRole = 'NONE' | 'PLATFORM_ADMIN' | 'SUPPORT' | 'BILLING';

export interface AuthUser {
  id: string;
  orgId: string;
  email: string;
  role: UserRole;
  platformRole: PlatformRole;
  emailVerified?: boolean;
  twoFactorEnabled?: boolean;
  /** An admin role that must enrol in two-factor before using the rest of the app. */
  twoFactorRequired?: boolean;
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
  kind:
    | 'RTSP_DIRECT'
    | 'CONNECTOR'
    | 'EDGE_AGENT'
    | 'BROWSER_CAMERA'
    | 'HTTP_MJPEG'
    | 'HLS';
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
  triggerCount?: number;
  /** Online with a frame in the last 30 seconds. */
  streaming?: boolean;
}

export interface PublishToken {
  token: string;
  expiresAt: string;
  whipUrl: string;
}

export interface DiscoveredCamera {
  address: string;
  xaddrs: string[];
  urn: string | null;
  name: string | null;
  hardware: string | null;
  location: string | null;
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
  eventCount?: number;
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
  /** Pydantic emits `anyOf: [X, {type: 'null'}]` for optional fields. */
  anyOf?: JsonSchema[];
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
  eventCount: number;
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

// ---------------- Admin console ----------------

export interface Page<T> {
  items: T[];
  nextCursor: string | null;
}

export type FlagKind = 'feature' | 'ui_component' | 'kill_switch' | 'experiment';

export interface AdminFlag {
  key: string;
  kind: FlagKind;
  description: string;
  enabled: boolean;
  critical: boolean;
  rolloutPercent: number;
  overrideCount: number;
  updatedBy: string | null;
  updatedAt: string;
}

export interface FlagRule {
  id: string;
  scope: 'user' | 'org' | 'plan';
  scopeRef: string;
  enabled: boolean;
  rolloutPercent: number;
  reason: string | null;
  updatedBy: string | null;
  updatedAt: string;
}

export interface FlagHistoryEntry {
  id: string;
  createdAt: string;
  action: string;
  actorId: string | null;
  metadata: Record<string, unknown>;
}

export interface AdminFlagDetail extends AdminFlag {
  rules: FlagRule[];
  history: FlagHistoryEntry[];
}

export interface AdminUser {
  id: string;
  orgId: string;
  email: string;
  name: string | null;
  role: UserRole;
  platformRole: PlatformRole;
  isActive: boolean;
  isSuspended: boolean;
  suspendedReason: string | null;
  lastLoginAt: string | null;
  createdAt: string;
}

export interface ActivityEntry {
  id: string;
  createdAt: string;
  feature: string;
  action: string;
  actorId: string | null;
  orgId: string | null;
  targetType: string;
  targetId: string | null;
  ip: string | null;
  metadata: Record<string, unknown>;
}

export interface FeatureUsage {
  feature: string;
  count: number;
}

// ---------------- devices ----------------

export type DeviceKind = 'RELAY' | 'SHELLY' | 'TASMOTA' | 'HOME_ASSISTANT' | 'WEBHOOK';
export type DeviceStatus = 'UNPROVISIONED' | 'ONLINE' | 'OFFLINE' | 'ERROR' | 'REVOKED';
export type CommandStatus = 'PENDING' | 'SENT' | 'ACKED' | 'FAILED' | 'EXPIRED';

export interface Page<T> {
  items: T[];
  nextCursor: string | null;
}

export interface Device {
  id: string;
  name: string;
  kind: DeviceKind;
  status: DeviceStatus;
  trustTier: 'own' | 'third_party';
  address: string;
  failSafeState: boolean;
  failSafeConfigured: boolean;
  maxOnSeconds: number;
  requiresConfirmation: boolean;
  firmwareVersion: string | null;
  connectorId: string | null;
  hasCredentials: boolean;
  lastSeenAt: string | null;
  lastStateOn: boolean | null;
  lastPowerW: number | null;
  lastStateAt: string | null;
  createdAt: string;
  notice: string;
}

export interface DeviceCommand {
  id: string;
  commandId: string;
  deviceId: string;
  desiredState: boolean;
  durationS: number | null;
  status: CommandStatus;
  attempts: number;
  expiresAt: string;
  eventId: string | null;
  ackedAt: string | null;
  error: string | null;
  createdAt: string;
}

export interface DeviceStateEntry {
  id: string;
  reportedState: boolean | null;
  online: boolean;
  powerW: number | null;
  at: string;
}

export interface DeviceTestResult {
  ok: boolean;
  error: string | null;
  command: DeviceCommand | null;
}

export interface DeviceProvision {
  token: string;
  expiresAt: string;
}

export interface DeviceCredentials {
  deviceId: string;
  orgId: string;
  mqttUsername: string;
  mqttPassword: string;
  signingKey: string;
  brokerUrl: string;
  commandTopic: string;
  publishTopics: string[];
}

// ---------------- Notifications (push, voice) ----------------

export interface PushSubscriptionRecord {
  id: string;
  userId: string;
  service: string;
  userAgent: string | null;
  createdAt: string;
  lastSuccessAt: string | null;
}

export interface VoiceConsent {
  id: string;
  phone: string;
  holderName: string;
  evidence: string;
  grantedAt: string;
  grantedById: string | null;
  revokedAt: string | null;
}

// ---------------- On-site connectors ----------------

export type ConnectorStatus = 'PENDING' | 'ACTIVE' | 'REVOKED';

export interface Connector {
  id: string;
  name: string;
  status: ConnectorStatus;
  /** Derived from the last heartbeat, not stored. */
  online: boolean;
  version: string | null;
  /** Device state reports waiting on the site box. Commands are never queued. */
  queueDepth: number;
  capabilities: string[];
  lastHeartbeatAt: string | null;
  claimedAt: string | null;
  createdAt: string;
}

export interface ConnectorCreated {
  connector: Connector;
  /** Shown once. Exchange it on the site box with `visionpilot-connector claim`. */
  token: string;
  expiresAt: string;
}

// ---------------- Rules engine ----------------

export type ArmingMode = 'HOME' | 'AWAY' | 'NIGHT';
export const ARMING_MODES: ArmingMode[] = ['HOME', 'AWAY', 'NIGHT'];

export interface ArmingState {
  mode: ArmingMode;
  changedAt: string;
  changedBySource: 'APP' | 'SCHEDULE' | 'DEVICE';
  changedById: string | null;
}

export interface RuleSchedule {
  tz?: string | null;
  /** ISO weekdays, 1 = Monday .. 7 = Sunday. Empty or missing = every day. */
  days?: number[] | null;
  ranges?: { from: string; to: string }[] | null;
}

export interface Rule {
  id: string;
  name: string;
  expression: string;
  enabled: boolean;
  triggerId: string | null;
  actionTriggerId: string | null;
  modes: ArmingMode[];
  schedule: RuleSchedule | null;
  confidenceBoost: number;
  cooldownSeconds: number;
  lastFiredAt: string | null;
  createdAt: string;
}

export interface RuleValidation {
  valid: boolean;
  error: string | null;
  windowSeconds: number;
}

export interface Sensor {
  id: string;
  deviceId: string;
  name: string;
  kind: 'CONTACT' | 'MOTION' | 'SMOKE';
  active: boolean;
  lastChangedAt: string | null;
  lastActiveAt: string | null;
  lastSeenAt: string | null;
  armingModeOnActive: ArmingMode | null;
}

export interface SensorHistoryItem {
  id: string;
  active: boolean;
  at: string;
}

// ---------------- Notifications and on-call ----------------

export type AlertSeverity = 'INFO' | 'WARNING' | 'CRITICAL';
export type NotificationChannel = 'EMAIL' | 'SMS' | 'VOICE' | 'PUSH';

export interface NotificationPrefs {
  channels: Record<AlertSeverity, NotificationChannel[]>;
  defaults: Record<AlertSeverity, NotificationChannel[]>;
  quietEnabled: boolean;
  quietStart: string;
  quietEnd: string;
  quietTz: string;
  criticalBypass: boolean;
  quietMode: 'HOLD' | 'PUSH';
  channelPrefsEnabled: boolean;
  quietHoursEnabled: boolean;
}

export interface OnCallSchedule {
  id: string;
  name: string;
  timezone: string;
  escalateAfterSeconds: number;
  enabled: boolean;
  createdAt: string;
}

export interface OnCallShift {
  id: string;
  scheduleId: string;
  userId: string;
  userEmail: string | null;
  tier: number;
  startsAt: string;
  endsAt: string;
}

export interface OnCallCurrent {
  tier: number | null;
  users: { id: string; email: string; name: string | null }[];
}

export type PageStatus = 'OPEN' | 'ACKED' | 'EXHAUSTED';

export interface OnCallPage {
  id: string;
  scheduleId: string;
  sourceId: string | null;
  severity: AlertSeverity;
  title: string;
  body: string;
  url: string | null;
  status: PageStatus;
  tier: number;
  notifiedUserIds: string[];
  nextEscalationAt: string | null;
  escalationCount: number;
  ackedAt: string | null;
  createdAt: string;
}

// ---------------- Camera onboarding and health ----------------

export interface OnvifProfile {
  token: string;
  name: string;
  codec: string | null;
  width: number | null;
  height: number | null;
  fps: number | null;
  streamUri: string | null;
}

export interface ConnectionTestResult {
  ok: boolean;
  codec: string | null;
  width: number | null;
  height: number | null;
  latencyMs: number | null;
  snapshotBase64: string | null;
  error: string | null;
}

export type CameraAlertKind =
  | 'OFFLINE'
  | 'RECOVERED'
  | 'BLOCKED_LENS'
  | 'MOVED'
  | 'TAMPER_CLEARED';

export interface CameraAlert {
  id: string;
  sourceId: string;
  sourceName: string | null;
  kind: CameraAlertKind;
  severity: AlertSeverity;
  summary: string;
  createdAt: string;
  resolvedAt: string | null;
}

// ---------------- Plans, usage, billing, cost ----------------

export interface UsageMetric {
  metric: string;
  used: number;
  limit: number | null;
  state: 'ok' | 'warn' | 'blocked';
  limitSource: 'plan' | 'override' | 'none';
  dimensions: Record<string, number>;
}

export interface UsageSummary {
  period: string;
  plan: string;
  quotasEnabled: boolean;
  metrics: UsageMetric[];
}

export interface PlanInfo {
  key: string;
  name: string;
  priceCents: number;
  softThresholdPct: number;
  limits: Record<string, number | null>;
  purchasable: boolean;
}

export interface PlanState {
  planKey: string;
  status: string;
  provider: string | null;
  currentPeriodEnd: string | null;
  hasCustomer: boolean;
}

export interface AdminPlan {
  key: string;
  name: string;
  priceCents: number;
  softThresholdPct: number;
  limits: Record<string, number | null>;
  processorPriceId: string | null;
  active: boolean;
  updatedAt: string;
}

export interface QuotaOverride {
  id: string;
  orgId: string;
  metric: string;
  limitValue: number | null;
  expiresAt: string | null;
  reason: string;
  createdAt: string;
}

export interface BillingEventRow {
  id: string;
  provider: string;
  eventId: string;
  type: string;
  orgId: string | null;
  outcome: string;
  receivedAt: string;
}

export interface MarginRow {
  orgId: string;
  orgName: string;
  plan: string;
  revenueMicros: number;
  costMicros: number;
  marginMicros: number;
}

// ---- public API, webhooks, compliance (phase 5)

export interface PublicApiKey {
  id: string;
  name: string;
  keyPrefix: string;
  scopes: string[];
  rateLimitPerMinute: number | null;
  lastUsedAt: string | null;
  revokedAt: string | null;
  createdAt: string;
}

export interface WebhookEndpoint {
  id: string;
  url: string;
  description: string | null;
  eventTypes: string[];
  active: boolean;
  consecutiveFailures: number;
  disabledReason: string | null;
  rotatingUntil: string | null;
  createdAt: string;
}

export interface WebhookDeliveryRow {
  id: string;
  endpointId: string;
  eventType: string;
  status: 'pending' | 'delivered' | 'failed';
  attempts: number;
  nextAttemptAt: string | null;
  lastStatusCode: number | null;
  lastError: string | null;
  deliveredAt: string | null;
  createdAt: string;
}

export interface RetentionSettings {
  mediaDays: number;
  eventDays: number;
  minDays: number;
  mediaMaxDays: number;
  eventMaxDays: number;
  onHold: boolean;
}

export interface CameraRetention {
  id: string;
  name: string;
  retentionDays: number | null;
  effectiveDays: number;
}

export interface DataExportRow {
  id: string;
  status: 'pending' | 'running' | 'ready' | 'failed' | 'expired';
  sizeBytes: number | null;
  counts: Record<string, number>;
  error: string | null;
  createdAt: string;
  completedAt: string | null;
  expiresAt: string | null;
}

export interface DeletionStatus {
  status: 'none' | 'scheduled';
  scheduledFor: string | null;
  onHold: boolean;
  graceDays: number;
}

export interface ComplianceStatus {
  audioEnabled: boolean;
  faceRecognition: boolean;
  consentNotices: boolean;
  signageText: string;
  notices: string[];
}

export interface PrivacyMask {
  id: string;
  mode: 'black' | 'blur';
  polygon: { x: number; y: number }[];
}

export interface LegalHold {
  id: string;
  orgId: string;
  reason: string;
  createdAt: string;
  releasedAt: string | null;
}

export interface DeletionAdminRow {
  id: string;
  orgId: string;
  status: string;
  scheduledFor: string;
  completedAt: string | null;
  receipt: Record<string, unknown>;
}

// ---------------- Incidents ----------------

export interface Incident {
  id: string;
  title: string;
  status: 'open' | 'closed';
  eventCount: number;
  openedAt: string;
  closedAt: string | null;
  summary: string | null;
  summaryStatus: 'none' | 'suggested' | 'accepted' | 'rejected';
  summaryProvider: string | null;
  summaryAt: string | null;
  summaryIsSuggestion: boolean;
  warnings: string[];
  createdBy: string | null;
}

export interface TimelineItem {
  id: string;
  at: string;
  kind: string;
  title: string;
  eventId: string | null;
  detail: Record<string, unknown>;
}
