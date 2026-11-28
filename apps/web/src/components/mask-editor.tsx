'use client';

import { useRef, useState } from 'react';
import { Alert, Button, Select } from '@/components/ui';
import type { PrivacyMask } from '@/lib/types';

interface Point {
  x: number;
  y: number;
}

type Mode = 'black' | 'blur';

/**
 * Draw privacy masks over a camera still. Coordinates are normalised 0..1, the same space as
 * the on-site connector's mask file, so a mask survives a resolution change. Ingest applies
 * the masks before analysis and storage; this editor only edits the list.
 */
export function MaskEditor({
  masks,
  backgroundUrl,
  aspectRatio = 16 / 9,
  onSave,
}: {
  masks: Pick<PrivacyMask, 'mode' | 'polygon'>[];
  backgroundUrl?: string | null;
  aspectRatio?: number;
  onSave: (masks: Pick<PrivacyMask, 'mode' | 'polygon'>[]) => Promise<void>;
}) {
  const svgRef = useRef<SVGSVGElement>(null);
  const [list, setList] = useState(masks);
  const [draft, setDraft] = useState<Point[]>([]);
  const [mode, setMode] = useState<Mode>('black');
  const [dirty, setDirty] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const click = (event: React.MouseEvent) => {
    const svg = svgRef.current;
    if (!svg) return;
    const rect = svg.getBoundingClientRect();
    const point = {
      x: Math.min(1, Math.max(0, (event.clientX - rect.left) / rect.width)),
      y: Math.min(1, Math.max(0, (event.clientY - rect.top) / rect.height)),
    };
    setDraft((current) => [...current, point]);
  };

  const finish = () => {
    if (draft.length < 3) {
      setError('A mask needs at least 3 points.');
      return;
    }
    setError(null);
    setList((current) => [...current, { mode, polygon: draft }]);
    setDraft([]);
    setDirty(true);
  };

  const save = async () => {
    setBusy(true);
    setError(null);
    try {
      await onSave(list);
      setDirty(false);
    } catch (exception) {
      setError(exception instanceof Error ? exception.message : 'Could not save the masks.');
    } finally {
      setBusy(false);
    }
  };

  const points = (polygon: Point[]) => polygon.map((p) => `${p.x * 100},${p.y * 100}`).join(' ');

  return (
    <div className="space-y-4">
      <div
        className="relative overflow-hidden rounded-lg border border-slate-300 bg-slate-900"
        style={{ aspectRatio }}
      >
        {backgroundUrl && (
          // eslint-disable-next-line @next/next/no-img-element
          <img
            src={backgroundUrl}
            alt="Recent camera frame"
            className="absolute inset-0 size-full object-cover"
          />
        )}
        <svg
          ref={svgRef}
          viewBox="0 0 100 100"
          preserveAspectRatio="none"
          onClick={click}
          className="absolute inset-0 size-full cursor-crosshair"
        >
          {list.map((mask, index) => (
            <polygon
              key={index}
              points={points(mask.polygon)}
              fill={mask.mode === 'black' ? '#000000' : '#94a3b8'}
              fillOpacity={mask.mode === 'black' ? 0.85 : 0.6}
              stroke="#f43f5e"
              strokeWidth="0.5"
            />
          ))}
          {draft.length >= 3 && (
            <polygon
              points={points(draft)}
              fill="#3b82f6"
              fillOpacity="0.25"
              stroke="#3b82f6"
              strokeWidth="0.6"
            />
          )}
          {draft.map((p, index) => (
            <circle key={index} cx={p.x * 100} cy={p.y * 100} r="1.2" fill="#fff" stroke="#3b82f6" />
          ))}
        </svg>
      </div>

      {error && <Alert tone="danger">{error}</Alert>}

      <div className="flex flex-wrap items-end gap-3">
        <label className="text-sm text-slate-700">
          Fill
          <Select value={mode} onChange={(e) => setMode(e.target.value as Mode)}>
            <option value="black">Black</option>
            <option value="blur">Blur</option>
          </Select>
        </label>
        <Button variant="secondary" onClick={finish} disabled={draft.length < 3}>
          Add mask ({draft.length} points)
        </Button>
        <Button variant="secondary" onClick={() => setDraft([])} disabled={draft.length === 0}>
          Clear points
        </Button>
        <Button
          variant="secondary"
          onClick={() => {
            setList((current) => current.slice(0, -1));
            setDirty(true);
          }}
          disabled={list.length === 0}
        >
          Remove last mask
        </Button>
        <Button onClick={save} loading={busy} disabled={!dirty}>
          Save masks
        </Button>
      </div>
      <p className="text-xs text-slate-500">
        Click the image to place corners. Masks apply to live analysis and stored frames. Clips are
        not recorded for a camera that has masks, because copied video cannot be masked.
      </p>
    </div>
  );
}
