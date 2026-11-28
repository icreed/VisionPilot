'use client';

import { useEffect } from 'react';

/** Registers the service worker in production builds. Renders nothing. */
export function PwaRegister() {
  useEffect(() => {
    if (!('serviceWorker' in navigator)) return;
    // In development a service worker hides code changes, so only register built apps.
    if (process.env.NODE_ENV !== 'production') return;
    navigator.serviceWorker.register('/sw.js', { scope: '/' }).catch(() => {
      // Not installable or blocked: the site works the same without it.
    });
  }, []);
  return null;
}
