'use client';

import { useEffect, useState } from 'react';
import { api } from '@/lib/api';
import { Alert } from '@/components/ui';
import type { ComplianceStatus } from '@/lib/types';

/**
 * Recording consent and signage reminder, shown where cameras are added and managed.
 * Controlled by `feature.consent_notices`; the API answers `consentNotices: false` when off.
 */
export function ConsentNotice() {
  const [status, setStatus] = useState<ComplianceStatus | null>(null);

  useEffect(() => {
    api
      .get<ComplianceStatus>('/compliance/status')
      .then(setStatus)
      .catch(() => setStatus(null));
  }, []);

  if (!status || !status.consentNotices) return null;
  return (
    <Alert tone="warning">
      <p className="font-medium">Recording and signage</p>
      <ul className="mt-1 list-disc space-y-0.5 pl-5">
        {status.notices.map((notice) => (
          <li key={notice}>{notice}</li>
        ))}
      </ul>
      <p className="mt-2 text-xs">
        Suggested sign text: <em>{status.signageText}</em>
      </p>
    </Alert>
  );
}
