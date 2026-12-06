'use client';

import { useEffect, useRef } from 'react';

const MIN_GAP_MS = 5000;

/**
 * Runs `refresh` on mount and again whenever the page becomes relevant
 * (tab shown, window focused, network back). No timers: a hidden or idle
 * tab makes no requests.
 */
export function useEventRefresh(refresh: () => void | Promise<void>): void {
  const latest = useRef(refresh);
  latest.current = refresh;

  useEffect(() => {
    let last = 0;
    const run = () => {
      if (document.visibilityState !== 'visible') return;
      const now = Date.now();
      if (now - last < MIN_GAP_MS) return;
      last = now;
      void latest.current();
    };
    run();
    document.addEventListener('visibilitychange', run);
    window.addEventListener('focus', run);
    window.addEventListener('online', run);
    return () => {
      document.removeEventListener('visibilitychange', run);
      window.removeEventListener('focus', run);
      window.removeEventListener('online', run);
    };
  }, []);
}
