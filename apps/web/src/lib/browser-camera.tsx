'use client';

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from 'react';
import { api } from './api';
import { startWhip, type WhipSession } from './whip';
import type { PublishToken } from './types';

/** Why the camera cannot be used here, or null when it can. */
export function cameraUnavailableReason(): string | null {
  if (typeof window === 'undefined') return 'Not available on the server.';
  // getUserMedia only exists on secure origins (https, or localhost).
  if (!window.isSecureContext) {
    return 'The camera needs a secure connection. Open this page over https.';
  }
  if (!navigator.mediaDevices?.getUserMedia) {
    return 'This browser cannot access a camera.';
  }
  if (typeof RTCPeerConnection === 'undefined') {
    return 'This browser does not support WebRTC.';
  }
  return null;
}

/** Ask for the camera. Must run before anything is created, so a denial leaves no source. */
export async function requestCameraStream(): Promise<MediaStream> {
  const reason = cameraUnavailableReason();
  if (reason) throw new Error(reason);
  try {
    return await navigator.mediaDevices.getUserMedia({
      video: { facingMode: 'environment', width: { ideal: 1280 }, height: { ideal: 720 } },
      audio: false,
    });
  } catch (error) {
    const name = error instanceof DOMException ? error.name : '';
    if (name === 'NotAllowedError') {
      throw new Error('Camera permission was denied. Allow it in the browser settings.');
    }
    if (name === 'NotFoundError') throw new Error('No camera was found on this device.');
    throw new Error('Could not start the camera.');
  }
}

interface Active {
  sourceId: string;
  name: string;
}

interface BrowserCameraState {
  active: Active | null;
  error: string | null;
  wakeLock: 'held' | 'unsupported' | 'released';
  start: (source: Active, stream: MediaStream) => Promise<void>;
  stop: () => Promise<void>;
}

const Context = createContext<BrowserCameraState | null>(null);

/**
 * Owns the one live publish session of this browser tab, so it survives page navigation
 * inside the app. Mount once, above the pages. Shows a banner for as long as it streams.
 */
export function BrowserCameraProvider({ children }: { children: ReactNode }) {
  const [active, setActive] = useState<Active | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [wakeLock, setWakeLock] = useState<BrowserCameraState['wakeLock']>('released');
  const streamRef = useRef<MediaStream | null>(null);
  const sessionRef = useRef<WhipSession | null>(null);
  const lockRef = useRef<WakeLockSentinel | null>(null);
  const activeRef = useRef<Active | null>(null);

  const acquireWakeLock = useCallback(async () => {
    if (!('wakeLock' in navigator)) {
      setWakeLock('unsupported');
      return;
    }
    try {
      lockRef.current = await navigator.wakeLock.request('screen');
      setWakeLock('held');
      lockRef.current.addEventListener('release', () => setWakeLock('released'));
    } catch {
      // Refused (for example low battery). Streaming continues, the screen may sleep.
      setWakeLock('released');
    }
  }, []);

  const teardown = useCallback(async () => {
    const session = sessionRef.current;
    const stream = streamRef.current;
    const current = activeRef.current;
    sessionRef.current = null;
    streamRef.current = null;
    activeRef.current = null;
    setActive(null);
    stream?.getTracks().forEach((track) => track.stop());
    try {
      await lockRef.current?.release();
    } catch {
      // Already released.
    }
    lockRef.current = null;
    setWakeLock('released');
    await session?.stop();
    if (current) {
      try {
        await api.post(`/sources/${current.sourceId}/stop-publish`);
      } catch {
        // The token is single use and expires on its own.
      }
    }
  }, []);

  const start = useCallback(
    async (source: Active, stream: MediaStream) => {
      await teardown();
      setError(null);
      try {
        const token = await api.post<PublishToken>(
          `/sources/${source.sourceId}/publish-token`,
        );
        const session = await startWhip(stream, token.whipUrl, token.token);
        session.onEnded(() => {
          setError('The connection to the media server was lost.');
          void teardown();
        });
        streamRef.current = stream;
        sessionRef.current = session;
        activeRef.current = source;
        setActive(source);
        void acquireWakeLock();
      } catch (exception) {
        stream.getTracks().forEach((track) => track.stop());
        const message =
          exception instanceof Error ? exception.message : 'Could not start streaming.';
        setError(message);
        throw exception;
      }
    },
    [teardown, acquireWakeLock],
  );

  // A wake lock is released when the tab is hidden; take it again on return.
  useEffect(() => {
    const onVisible = () => {
      if (document.visibilityState === 'visible' && activeRef.current) {
        void acquireWakeLock();
      }
    };
    document.addEventListener('visibilitychange', onVisible);
    return () => document.removeEventListener('visibilitychange', onVisible);
  }, [acquireWakeLock]);

  // Closing the tab drops the peer connection; the server notices through the closed session.
  useEffect(() => {
    const onUnload = () => streamRef.current?.getTracks().forEach((t) => t.stop());
    window.addEventListener('pagehide', onUnload);
    return () => window.removeEventListener('pagehide', onUnload);
  }, []);

  // Signing out unmounts the provider. Never leave a camera running without its indicator.
  useEffect(() => {
    return () => {
      void teardown();
    };
  }, [teardown]);

  const value = useMemo(
    () => ({ active, error, wakeLock, start, stop: teardown }),
    [active, error, wakeLock, start, teardown],
  );

  return (
    <Context.Provider value={value}>
      {children}
      {active && (
        <div
          role="status"
          aria-live="polite"
          className="fixed inset-x-0 bottom-0 z-50 flex items-center justify-between gap-3 bg-red-600 px-4 py-3 text-sm text-white shadow-lg"
        >
          <span className="flex min-w-0 items-center gap-2">
            <span className="size-2.5 shrink-0 animate-pulse rounded-full bg-white" />
            <span className="truncate">
              This device is streaming its camera as &ldquo;{active.name}&rdquo;
              {wakeLock === 'unsupported' && ' (keep the screen on, it may sleep)'}
            </span>
          </span>
          <button
            type="button"
            onClick={() => void teardown()}
            className="shrink-0 rounded-md bg-white px-3 py-1.5 font-medium text-red-700 hover:bg-red-50"
          >
            Stop
          </button>
        </div>
      )}
    </Context.Provider>
  );
}

export function useBrowserCamera(): BrowserCameraState {
  const context = useContext(Context);
  if (!context) throw new Error('useBrowserCamera must be used inside BrowserCameraProvider');
  return context;
}
