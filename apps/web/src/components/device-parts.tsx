'use client';

import { Alert, Badge } from './ui';
import type { Device } from '@/lib/types';

/** Contact rating shown wherever a relay is configured or controlled. */
export const CONTACT_RATING = '30 V DC, 1 A';

export function RelayStateBadge({ device }: { device: Device }) {
  if (device.lastStateOn === null) return <Badge>unknown</Badge>;
  return device.lastStateOn ? <Badge tone="warning">on</Badge> : <Badge>off</Badge>;
}

export function TrustBadge({ device }: { device: Device }) {
  return device.trustTier === 'third_party' ? (
    <Badge tone="warning">third party</Badge>
  ) : (
    <Badge tone="info">VisionPilot relay</Badge>
  );
}

/** Installer warnings required by HARDWARE.md. Always visible, never dismissible. */
export function InstallerWarnings({ device }: { device?: Pick<Device, 'trustTier'> }) {
  const third = device?.trustTier === 'third_party';
  return (
    <Alert tone="warning">
      {third ? (
        <p>
          Third-party device: lower trust, no signed acknowledgement. Mains loads must use a
          certified smart plug. Check what the switch controls before you attach an action.
        </p>
      ) : (
        <p>
          The VisionPilot relay is a dry contact for low voltage only (suggested rating{' '}
          {CONTACT_RATING}). Never connect mains. For bigger loads add a transistor stage or an
          extra relay.
        </p>
      )}
      <p className="mt-1">
        Decide what the output does on power or connection loss (fail-open or fail-secure for
        locks, according to local code). Not for life-safety functions.
      </p>
    </Alert>
  );
}
