/**
 * Seeds a working demo tenant plus the default model bindings.
 *
 * Doubles as a reference for how the pieces fit: one source, three triggers (one
 * per MVP preset), each with email + SMS actions, and a zone the triggers reference.
 *
 * Run: pnpm db:seed
 */
import bcrypt from 'bcryptjs';
import { encryptSecret, redactStreamUrl } from '@visionpilot/shared';
import { PrismaClient } from '../generated/client';

const prisma = new PrismaClient();

// Points at the synthetic RTSP camera from docker-compose, so the pipeline is
// exercisable with no hardware. Override with SEED_RTSP_URL for a real camera.
const RTSP_URL = process.env.SEED_RTSP_URL ?? 'rtsp://localhost:8554/test';

async function main() {
  console.log('Seeding VisionPilot…');

  // ---------------------------------------------------------------
  // Model bindings (global, platform-admin owned).
  // Users never see these names — presets resolve through them.
  // ---------------------------------------------------------------
  const bindings = [
    {
      presetId: null,
      capability: 'OBJECT_DETECTION' as const,
      provider: 'INTERNAL_YOLO' as const,
      modelRef: process.env.YOLO_DETECT_WEIGHTS ?? 'yolo11n.pt',
      params: { imgsz: 640, iou: 0.45, halfPrecision: true },
      notes: 'Default Stage 1 gate for every preset.',
    },
    {
      presetId: null,
      capability: 'POSE_ESTIMATION' as const,
      provider: 'INTERNAL_POSE' as const,
      modelRef: process.env.YOLO_POSE_WEIGHTS ?? 'yolo11n-pose.pt',
      params: { imgsz: 640 },
      notes: 'Stage 2 specialist, used by fall_detected.',
    },
    {
      presetId: null,
      capability: 'VISION_LANGUAGE' as const,
      provider: 'VLM_ANTHROPIC' as const,
      modelRef: 'claude-sonnet-4-20250514',
      params: { maxTokens: 512, temperature: 0 },
      notes: 'Stage 3 default. Serves every "Add Context" evaluation.',
    },
    {
      // Example of a preset-specific override taking precedence over the default.
      presetId: 'fall_detected',
      capability: 'VISION_LANGUAGE' as const,
      provider: 'VLM_ANTHROPIC' as const,
      modelRef: 'claude-sonnet-4-20250514',
      params: {
        maxTokens: 512,
        temperature: 0,
        // Falls are high-stakes: bias toward recall, a human reviews the clip.
        confidenceFloor: 0.45,
      },
      notes: 'Tuned for recall over precision — a missed fall is worse than a false alarm.',
    },
  ];

  // Not an upsert: `presetId` is nullable, and Postgres treats NULL as distinct
  // from NULL in a unique index, so the compound unique cannot match the
  // capability-default rows. findFirst + branch is the correct pattern here.
  for (const b of bindings) {
    const existing = await prisma.modelBinding.findFirst({
      where: { presetId: b.presetId, capability: b.capability, version: 1 },
    });

    if (existing) {
      await prisma.modelBinding.update({
        where: { id: existing.id },
        data: { modelRef: b.modelRef, params: b.params, notes: b.notes },
      });
    } else {
      await prisma.modelBinding.create({
        data: { ...b, version: 1, isActive: true },
      });
    }
  }
  console.log(`  ✓ ${bindings.length} model bindings`);

  // ---------------------------------------------------------------
  // Demo tenant
  // ---------------------------------------------------------------
  const org = await prisma.organization.upsert({
    where: { slug: 'demo' },
    update: {},
    create: {
      name: 'Demo Facility',
      slug: 'demo',
      timezone: 'Africa/Lagos',
      maxCameras: 5,
      mediaRetentionDays: 30,
    },
  });

  const passwordHash = await bcrypt.hash('visionpilot-dev', 12);

  const owner = await prisma.user.upsert({
    where: { email: 'owner@demo.test' },
    update: {},
    create: {
      orgId: org.id,
      email: 'owner@demo.test',
      passwordHash,
      name: 'Demo Owner',
      role: 'OWNER',
      phoneE164: '+15550000001',
    },
  });

  // Platform staff. Separate platformRole is what keeps model bindings out of
  // reach of tenant admins.
  await prisma.user.upsert({
    where: { email: 'admin@visionpilot.test' },
    update: { platformRole: 'PLATFORM_ADMIN' },
    create: {
      orgId: org.id,
      email: 'admin@visionpilot.test',
      passwordHash,
      name: 'Platform Admin',
      role: 'ADMIN',
      platformRole: 'PLATFORM_ADMIN',
    },
  });
  console.log('  ✓ org + users (password: visionpilot-dev)');

  // ---------------------------------------------------------------
  // Camera source + zone
  // ---------------------------------------------------------------
  const existing = await prisma.cameraSource.findFirst({
    where: { orgId: org.id, name: 'Front Gate' },
  });

  const source =
    existing ??
    (await prisma.cameraSource.create({
      data: {
        orgId: org.id,
        name: 'Front Gate',
        location: 'Main entrance, north side',
        kind: 'RTSP_DIRECT',
        status: 'PENDING',
        encryptedUrl: encryptSecret(RTSP_URL),
        redactedUrl: redactStreamUrl(RTSP_URL),
        timezone: 'Africa/Lagos',
        sampleFps: 3,
        burstFps: 10,
      },
    }));

  const zoneExists = await prisma.zone.findFirst({
    where: { sourceId: source.id, name: 'Driveway' },
  });

  // Normalised 0..1 coords: lower-middle of the frame.
  const zone =
    zoneExists ??
    (await prisma.zone.create({
      data: {
        sourceId: source.id,
        name: 'Driveway',
        color: '#f59e0b',
        polygon: [
          { x: 0.15, y: 0.45 },
          { x: 0.85, y: 0.45 },
          { x: 0.95, y: 0.95 },
          { x: 0.05, y: 0.95 },
        ],
      },
    }));
  console.log('  ✓ camera source + zone');

  // ---------------------------------------------------------------
  // One trigger per MVP preset
  // ---------------------------------------------------------------
  const triggerSpecs = [
    {
      name: 'After-hours driveway intrusion',
      presetId: 'person_in_zone',
      contextPrompt:
        'Ignore delivery couriers who stay on the paved path and leave within a minute.',
      config: { classes: ['person'], minZoneOverlap: 0.2, useVlmContext: true },
      confidenceThreshold: 0.6,
      cooldownSeconds: 180,
      schedule: {
        tz: 'Africa/Lagos',
        ranges: [{ from: '19:00', to: '06:00' }],
      },
    },
    {
      name: 'Loitering near the gate',
      presetId: 'loitering',
      contextPrompt: null,
      config: { dwellSeconds: 45, classes: ['person'], minZoneOverlap: 0.2 },
      confidenceThreshold: 0.55,
      cooldownSeconds: 300,
      schedule: null,
    },
    {
      name: 'Person down — fall detected',
      presetId: 'fall_detected',
      contextPrompt:
        'The maintenance crew kneels to work on the gate motor; that is not a fall.',
      config: { minAspectRatio: 1.2, groundProximity: 0.75, useVlmContext: true },
      // Lower bar on purpose: missing a real fall is far worse than a false alarm.
      confidenceThreshold: 0.45,
      cooldownSeconds: 60,
      schedule: null,
    },
  ];

  for (const spec of triggerSpecs) {
    const already = await prisma.trigger.findFirst({
      where: { orgId: org.id, name: spec.name },
    });
    if (already) continue;

    const trigger = await prisma.trigger.create({
      data: {
        orgId: org.id,
        sourceId: source.id,
        name: spec.name,
        presetId: spec.presetId,
        contextPrompt: spec.contextPrompt,
        config: spec.config,
        confidenceThreshold: spec.confidenceThreshold,
        cooldownSeconds: spec.cooldownSeconds,
        schedule: spec.schedule ?? undefined,
        zones: { connect: { id: zone.id } },
      },
    });

    await prisma.triggerAction.createMany({
      data: [
        {
          triggerId: trigger.id,
          type: 'EMAIL',
          tier: 'NOTIFY',
          position: 0,
          includeThumbnail: true,
          includeClip: true,
          config: {
            recipients: [owner.email, 'security@demo.test'],
            subjectPrefix: '[VisionPilot]',
          },
        },
        {
          triggerId: trigger.id,
          type: 'SMS',
          tier: 'NOTIFY',
          position: 1,
          includeThumbnail: false,
          includeClip: false,
          // No ack within 2 min -> escalate (once a voice handler exists).
          escalateAfterSeconds: 120,
          config: { recipients: ['+15550000001'], includeLink: true },
        },
      ],
    });
  }
  console.log(`  ✓ ${triggerSpecs.length} triggers, each with email + SMS actions`);

  console.log('\nDone. Log in as owner@demo.test / visionpilot-dev');
  console.log(`Camera source points at: ${redactStreamUrl(RTSP_URL)}`);
}

main()
  .catch((err) => {
    console.error('Seed failed:', err);
    process.exit(1);
  })
  .finally(() => prisma.$disconnect());
