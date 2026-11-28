'use client';

import { useEffect, useRef, useState } from 'react';
import { io, type Socket } from 'socket.io-client';
import { API_URL, fetchSocketTicket, session } from './api';
import type { LiveEvent } from './types';

const WS_URL = process.env.NEXT_PUBLIC_WS_URL ?? API_URL;

interface LiveFeedState {
  events: LiveEvent[];
  connected: boolean;
  /** Event ids whose clip finished muxing, so the UI can reveal a play button. */
  clipsReady: Set<string>;
}

/**
 * Subscribes to the `/live` namespace.
 *
 * The socket joins a room named after the organisation server-side, so a client cannot
 * ask for another tenant's events — isolation is structural rather than filtered here.
 */
export function useLiveEvents(maxEvents = 50): LiveFeedState {
  const [events, setEvents] = useState<LiveEvent[]>([]);
  const [connected, setConnected] = useState(false);
  const [clipsReady, setClipsReady] = useState<Set<string>>(new Set());
  const socketRef = useRef<Socket | null>(null);

  useEffect(() => {
    if (!session.access) return;
    // Each (re)connect asks the API for a fresh single-use ticket, so the access token is
    // never placed in the socket handshake.
    const socket = io(`${WS_URL}/live`, {
      auth: (callback) => {
        fetchSocketTicket()
          .then((ticket) => callback({ ticket }))
          .catch(() => callback({}));
      },
      transports: ['websocket'],
      reconnectionDelay: 1000,
      reconnectionDelayMax: 10_000,
    });
    socketRef.current = socket;

    socket.on('connect', () => setConnected(true));
    socket.on('disconnect', () => setConnected(false));
    socket.on('connect_error', () => setConnected(false));

    socket.on('event.created', (payload: LiveEvent) => {
      setEvents((current) => {
        // The API is at-least-once on the stream side, so a duplicate can reach us.
        if (current.some((e) => e.id === payload.id)) return current;
        return [payload, ...current].slice(0, maxEvents);
      });
    });

    socket.on('event.clip_ready', ({ eventId }: { eventId: string }) => {
      setClipsReady((current) => new Set(current).add(eventId));
    });

    return () => {
      socket.removeAllListeners();
      socket.disconnect();
      socketRef.current = null;
    };
  }, [maxEvents]);

  return { events, connected, clipsReady };
}
