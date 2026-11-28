'use client';

import { useCallback, useEffect, useState } from 'react';
import Link from 'next/link';
import { useParams } from 'next/navigation';
import { api } from '@/lib/api';
import { FlagGate } from '@/components/flag-gate';
import { MaskEditor } from '@/components/mask-editor';
import { Alert, Card, CardHeader, Spinner } from '@/components/ui';
import type { CameraSource, Page, PrivacyMask } from '@/lib/types';

export default function MasksPage() {
  const { id } = useParams<{ id: string }>();
  return (
    <div className="space-y-6">
      <div>
        <Link href={`/cameras/${id}`} className="text-sm text-blue-700 hover:underline">
          Back to camera
        </Link>
        <h1 className="mt-1 text-xl font-semibold text-slate-900">Privacy masks</h1>
        <p className="mt-1 text-sm text-slate-500">
          Hide areas such as a neighbour&apos;s window before any frame is analysed or stored.
        </p>
      </div>
      <FlagGate
        flag="feature.privacy_masking"
        fallback={<Alert tone="info">Privacy masking is not enabled for this organisation.</Alert>}
      >
        <Editor id={id} />
      </FlagGate>
    </div>
  );
}

function Editor({ id }: { id: string }) {
  const [masks, setMasks] = useState<PrivacyMask[] | null>(null);
  const [source, setSource] = useState<CameraSource | null>(null);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      const all: PrivacyMask[] = [];
      let cursor: string | null = null;
      do {
        const params = new URLSearchParams({ limit: '200' });
        if (cursor) params.set('cursor', cursor);
        const page: Page<PrivacyMask> = await api.get(`/sources/${id}/masks?${params}`);
        all.push(...page.items);
        cursor = page.nextCursor;
      } while (cursor);
      setMasks(all);
      setSource(await api.get<CameraSource>(`/sources/${id}`));
    } catch (exception) {
      setError(exception instanceof Error ? exception.message : 'Could not load masks.');
    }
  }, [id]);

  useEffect(() => {
    void load();
  }, [load]);

  if (error) return <Alert tone="danger">{error}</Alert>;
  if (!masks || !source) return <Spinner />;

  return (
    <Card>
      <CardHeader title={source.name} />
      <div className="px-5 py-4">
        <MaskEditor
          masks={masks}
          aspectRatio={source.width && source.height ? source.width / source.height : 16 / 9}
          onSave={async (next) => {
            await api.put(`/sources/${id}/masks`, { masks: next });
          }}
        />
      </div>
    </Card>
  );
}
