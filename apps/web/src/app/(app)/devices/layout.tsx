import type { ReactNode } from 'react';
import { FlagGate } from '@/components/flag-gate';
import { Card, EmptyState } from '@/components/ui';

/**
 * Every devices page sits behind the `feature.devices` flag. The API enforces the same flag,
 * so this only decides what an admin who switched it off sees instead of a page of errors.
 */
export default function DevicesLayout({ children }: { children: ReactNode }) {
  return (
    <FlagGate
      flag="feature.devices"
      fallback={
        <Card>
          <EmptyState
            title="Devices are switched off"
            description="An administrator has not enabled the device platform for this organisation."
          />
        </Card>
      }
    >
      {children}
    </FlagGate>
  );
}
