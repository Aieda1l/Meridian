export interface GraceState {
  session_id: string;
  grace_deadline_at: string | null;
  grace_period_remaining_seconds: number;
}

export interface GeofenceReading {
  latitude: number;
  longitude: number;
  accuracy_meters: number;
  outside: boolean;
}

interface ReporterOptions {
  memberId: string;
  sessionId: string;
  report: (action: 'exit' | 'return', body: Omit<GeofenceReading, 'outside'> & {
    member_id: string;
    session_id: string;
    observed_at: string;
  }, signal: AbortSignal) => Promise<GraceState>;
  onState: (state: GraceState) => void;
  onFailure: () => void;
  retryMs?: number;
  requestTimeoutMs?: number;
}

export function createGeofenceReporter({ memberId, sessionId, report, onState, onFailure, retryMs = 2000, requestTimeoutMs = 10_000 }: ReporterOptions) {
  const pending: { reading: GeofenceReading; observedAt: number }[] = [];
  let stopped = false;
  let inFlight = false;
  let latestObservedAt = -Infinity;
  let lastWallTime = Date.now();
  let lastMonotonicTime = performance.now();
  let clockGeneration = 0;
  let retryTimer: ReturnType<typeof setTimeout> | undefined;
  let controller: AbortController | undefined;

  async function drain() {
    if (stopped || inFlight || retryTimer !== undefined) return;
    const now = Date.now();
    while (pending.length && now - pending[0].observedAt > 30_000) pending.shift();
    const observation = pending.shift();
    if (!observation) return;
    const { outside, ...location } = observation.reading;
    const generation = clockGeneration;
    inFlight = true;
    controller = new AbortController();
    const requestController = controller;
    const timeout = setTimeout(() => requestController.abort(), requestTimeoutMs);
    try {
      const aborted = new Promise<never>((_, reject) => {
        requestController.signal.addEventListener('abort', () => reject(new Error('Location report cancelled')), { once: true });
      });
      const state = await Promise.race([
        report(outside ? 'exit' : 'return', {
          ...location, member_id: memberId, session_id: sessionId,
          observed_at: new Date(observation.observedAt).toISOString(),
        }, requestController.signal),
        aborted,
      ]);
      if (stopped || generation !== clockGeneration) return;
      if (state.session_id !== sessionId) throw new Error('Geofence session changed');
      onState(state);
    } catch {
      if (stopped || generation !== clockGeneration) return;
      // A later return can reconcile an uncertain exit. An uncertain return
      // must precede a subsequent exit so it can cancel the original deadline.
      if (!pending.length || (!outside && pending[0].reading.outside)) {
        pending.unshift(observation);
      }
      onFailure();
      retryTimer = setTimeout(() => {
        retryTimer = undefined;
        void drain();
      }, retryMs);
    } finally {
      clearTimeout(timeout);
      controller = undefined;
      inFlight = false;
      void drain();
    }
  }

  return {
    observe(reading: GeofenceReading, observedAt = Date.now()) {
      if (stopped) return;
      const now = Date.now();
      const monotonic = performance.now();
      if (now < lastWallTime || now - lastWallTime < monotonic - lastMonotonicTime - 1000) {
        // Discard observations from the old clock epoch, including a failed
        // in-flight request, rather than suppressing newly acquired fixes.
        clockGeneration++;
        latestObservedAt = -Infinity;
        pending.length = 0;
        if (retryTimer !== undefined) clearTimeout(retryTimer);
        retryTimer = undefined;
        controller?.abort();
      }
      lastWallTime = now;
      lastMonotonicTime = monotonic;
      if (observedAt < now - 30_000 || observedAt > now + 5_000) return;
      if (!Number.isFinite(observedAt) || observedAt < latestObservedAt) return;
      latestObservedAt = observedAt;
      // Coalesce repeated readings on one side, retaining each transition.
      while (pending.length && now - pending[0].observedAt > 30_000) pending.shift();
      if (pending[pending.length - 1]?.reading.outside === reading.outside) pending.pop();
      pending.push({ reading, observedAt });
      void drain();
    },
    stop() {
      stopped = true;
      controller?.abort();
      pending.length = 0;
      if (retryTimer !== undefined) clearTimeout(retryTimer);
    },
  };
}
