'use client';

import { useCallback, useRef, useState } from 'react';
import { Alert, Button, Field, Input } from './ui';
import type { Zone } from '@/lib/types';

interface Point {
  x: number;
  y: number;
}

/**
 * Draw and edit zone polygons over a camera still.
 *
 * Coordinates are stored normalised (0..1) rather than in pixels, which is why a zone
 * survives someone changing the camera's resolution — a pixel polygon would silently
 * point at the wrong part of the scene after a 1080p to 4K swap.
 *
 * An SVG overlay rather than canvas: the points stay real DOM nodes, so dragging a vertex
 * and keyboard access come almost free, and the shape scales with the container without
 * redraw bookkeeping.
 */
export function ZoneEditor({
  zones,
  backgroundUrl,
  aspectRatio = 16 / 9,
  onCreate,
  onDelete,
  readOnly,
}: {
  zones: Zone[];
  /** A recent frame from the camera. Absent until the first frame arrives. */
  backgroundUrl?: string | null;
  aspectRatio?: number;
  onCreate?: (name: string, polygon: Point[]) => Promise<void>;
  onDelete?: (zoneId: string) => Promise<void>;
  readOnly?: boolean;
}) {
  const svgRef = useRef<SVGSVGElement>(null);
  const [drawing, setDrawing] = useState(false);
  const [draft, setDraft] = useState<Point[]>([]);
  const [name, setName] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const toNormalised = useCallback((event: React.MouseEvent): Point | null => {
    const svg = svgRef.current;
    if (!svg) return null;
    const rect = svg.getBoundingClientRect();
    return {
      // Clamped: a drag that leaves the element would otherwise produce coordinates
      // outside 0..1, which the API rejects.
      x: Math.min(1, Math.max(0, (event.clientX - rect.left) / rect.width)),
      y: Math.min(1, Math.max(0, (event.clientY - rect.top) / rect.height)),
    };
  }, []);

  const handleClick = (event: React.MouseEvent) => {
    if (!drawing || readOnly) return;
    const point = toNormalised(event);
    if (point) setDraft((current) => [...current, point]);
  };

  const reset = () => {
    setDrawing(false);
    setDraft([]);
    setName('');
    setError(null);
  };

  const save = async () => {
    if (!onCreate) return;
    if (draft.length < 3) {
      setError('A zone needs at least 3 points.');
      return;
    }
    if (!name.trim()) {
      setError('Give the zone a name.');
      return;
    }

    setBusy(true);
    setError(null);
    try {
      await onCreate(name.trim(), draft);
      reset();
    } catch (exception) {
      setError(
        exception instanceof Error ? exception.message : 'Could not save the zone.',
      );
    } finally {
      setBusy(false);
    }
  };

  const toPercent = (points: Point[]) =>
    points.map((p) => `${p.x * 100},${p.y * 100}`).join(' ');

  return (
    <div className="space-y-4">
      <div
        className="relative overflow-hidden rounded-lg border border-slate-300 bg-slate-900"
        style={{ aspectRatio }}
      >
        {backgroundUrl ? (
          // Plain img, not next/image: these are short-lived signed URLs and the
          // optimiser would cache them past expiry.
          // eslint-disable-next-line @next/next/no-img-element
          <img
            src={backgroundUrl}
            alt="Recent camera frame"
            className="absolute inset-0 size-full object-cover"
          />
        ) : (
          <div className="absolute inset-0 grid place-items-center text-center text-sm text-slate-400">
            <div>
              <p>No frame captured yet.</p>
              <p className="mt-1 text-xs">
                Zones can still be drawn — the grid below is to scale.
              </p>
            </div>
          </div>
        )}

        <svg
          ref={svgRef}
          viewBox="0 0 100 100"
          preserveAspectRatio="none"
          onClick={handleClick}
          className={`absolute inset-0 size-full ${
            drawing ? 'cursor-crosshair' : ''
          }`}
        >
          {/* Reference grid, so a zone can be placed sensibly even with no frame yet. */}
          <defs>
            <pattern id="vp-grid" width="10" height="10" patternUnits="userSpaceOnUse">
              <path
                d="M 10 0 L 0 0 0 10"
                fill="none"
                stroke="rgba(255,255,255,0.12)"
                strokeWidth="0.3"
              />
            </pattern>
          </defs>
          <rect width="100" height="100" fill="url(#vp-grid)" />

          {zones.map((zone) => (
            <g key={zone.id}>
              <polygon
                points={toPercent(zone.polygon)}
                fill={zone.color}
                fillOpacity="0.25"
                stroke={zone.color}
                strokeWidth="0.6"
              />
              {zone.polygon[0] && (
                <text
                  x={zone.polygon[0].x * 100}
                  y={Math.max(3, zone.polygon[0].y * 100 - 1.5)}
                  fill="white"
                  fontSize="3.2"
                  className="select-none"
                  style={{ paintOrder: 'stroke', stroke: 'rgba(0,0,0,0.6)', strokeWidth: 0.8 }}
                >
                  {zone.name}
                </text>
              )}
            </g>
          ))}

          {draft.length > 0 && (
            <g>
              {draft.length >= 3 && (
                <polygon
                  points={toPercent(draft)}
                  fill="#3b82f6"
                  fillOpacity="0.25"
                  stroke="#3b82f6"
                  strokeWidth="0.6"
                />
              )}
              {draft.length === 2 && (
                <line
                  x1={draft[0]!.x * 100}
                  y1={draft[0]!.y * 100}
                  x2={draft[1]!.x * 100}
                  y2={draft[1]!.y * 100}
                  stroke="#3b82f6"
                  strokeWidth="0.6"
                />
              )}
              {draft.map((point, index) => (
                <circle
                  key={index}
                  cx={point.x * 100}
                  cy={point.y * 100}
                  r="1.2"
                  fill="#ffffff"
                  stroke="#3b82f6"
                  strokeWidth="0.5"
                />
              ))}
            </g>
          )}
        </svg>
      </div>

      {!readOnly && (
        <>
          {error && <Alert tone="danger">{error}</Alert>}

          {drawing ? (
            <div className="space-y-3 rounded-lg border border-blue-200 bg-blue-50 p-4">
              <p className="text-sm text-blue-900">
                Click the image to place points ({draft.length} placed
                {draft.length < 3 ? `, ${3 - draft.length} more needed` : ''}).
              </p>
              <Field label="Zone name">
                <Input
                  value={name}
                  onChange={(event) => setName(event.target.value)}
                  placeholder="Driveway, Loading bay, Tills…"
                />
              </Field>
              <div className="flex gap-2">
                <Button onClick={save} loading={busy} disabled={draft.length < 3}>
                  Save zone
                </Button>
                <Button
                  variant="secondary"
                  onClick={() => setDraft((c) => c.slice(0, -1))}
                  disabled={draft.length === 0 || busy}
                >
                  Undo point
                </Button>
                <Button variant="ghost" onClick={reset} disabled={busy}>
                  Cancel
                </Button>
              </div>
            </div>
          ) : (
            <Button variant="secondary" onClick={() => setDrawing(true)}>
              + Draw a zone
            </Button>
          )}

          {zones.length > 0 && (
            <ul className="divide-y divide-slate-200 rounded-lg border border-slate-200">
              {zones.map((zone) => (
                <li
                  key={zone.id}
                  className="flex items-center justify-between px-4 py-2.5"
                >
                  <div className="flex items-center gap-2.5">
                    <span
                      className="size-3 rounded-sm"
                      style={{ backgroundColor: zone.color }}
                    />
                    <span className="text-sm text-slate-800">{zone.name}</span>
                    <span className="text-xs text-slate-400">
                      {zone.polygon.length} points
                    </span>
                  </div>
                  {onDelete && (
                    <Button
                      variant="ghost"
                      onClick={() => onDelete(zone.id)}
                      className="text-red-600 hover:bg-red-50"
                    >
                      Delete
                    </Button>
                  )}
                </li>
              ))}
            </ul>
          )}
        </>
      )}
    </div>
  );
}
