import { useEffect, useLayoutEffect, useRef } from "react";

// Runs `load` now and then every `intervalMs` while the page is open, so
// what's on screen keeps up with jobs running in the background. Skips a
// tick if the previous request hasn't finished yet.
export function usePolling(load: () => Promise<unknown>, intervalMs: number, deps: unknown[] = []) {
  // Always call the latest `load` (it closes over current state), without
  // restarting the timer every render.
  const loadRef = useRef(load);
  useLayoutEffect(() => {
    loadRef.current = load;
  });

  useEffect(() => {
    let inFlight = false;
    const tick = async () => {
      if (inFlight) return;
      inFlight = true;
      try {
        await loadRef.current();
      } finally {
        inFlight = false;
      }
    };
    tick();
    const id = setInterval(tick, intervalMs);
    return () => clearInterval(id);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [intervalMs, ...deps]);
}
