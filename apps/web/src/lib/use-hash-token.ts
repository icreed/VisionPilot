'use client';

import { useEffect, useState } from 'react';

/**
 * Reads `#token=...` from an emailed link, then removes it from the address bar and history.
 * The token sits in the fragment so it never reaches server logs or a Referer header.
 */
export function useHashToken(): { token: string | null; ready: boolean } {
  const [token, setToken] = useState<string | null>(null);
  const [ready, setReady] = useState(false);

  useEffect(() => {
    const params = new URLSearchParams(window.location.hash.replace(/^#/, ''));
    setToken(params.get('token'));
    if (window.location.hash) {
      window.history.replaceState(null, '', window.location.pathname);
    }
    setReady(true);
  }, []);

  return { token, ready };
}
