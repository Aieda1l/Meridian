export interface GraceState {
  session_id: string;
  grace_deadline_at: string | null;
  grace_period_remaining_seconds: number;
  server_time?: string;
  last_observed_at?: string | null;
  status?: string;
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
  onReconcile?: (state: GraceState) => void;
  now?: () => number;
  retryMs?: number;
  requestTimeoutMs?: number;
}

// Use the browser's shared monotonic time scale across documents. Calibrate
// against the server when it is implausibly far from server time, allowing for
// the configuration request's round-trip latency.
export function createObservationClock(serverTime: string, requestStartedAt = performance.now()) {
  const serverAtStart = Date.parse(serverTime);
  if (!Number.isFinite(serverAtStart)) throw new Error('Invalid geofence server time');
  const receivedAt = performance.now();
  const localAtStart = performance.timeOrigin + receivedAt;
  const roundTrip = Math.max(0, receivedAt - requestStartedAt);
  let offset = localAtStart < serverAtStart - 1000 || localAtStart > serverAtStart + roundTrip + 1000
    ? serverAtStart - localAtStart : 0;
  const now = () => Math.floor(performance.timeOrigin + performance.now() + offset);
  return {
    now,
    synchronize(serverTime: string) {
      const serverNow = Date.parse(serverTime);
      if (serverNow > now() + 1000) offset = serverNow - performance.timeOrigin - performance.now();
    },
    fromDeviceTime(deviceTime: number) {
      const age = Date.now() - deviceTime;
      if (!Number.isFinite(age) || age < -5000 || age > 30_000) return undefined;
      return now() - Math.max(0, age);
    },
  };
}

export function createGeofenceReporter({ memberId, sessionId, report, onState, onFailure, onReconcile, now = Date.now, retryMs = 2000, requestTimeoutMs = 10_000 }: ReporterOptions) {
  const pending: { reading: GeofenceReading; observedAt: number }[] = [];
  let stopped = false;
  let inFlight = false;
  let latestObservedAt = -Infinity;
  let retryTimer: ReturnType<typeof setTimeout> | undefined;
  let controller: AbortController | undefined;

  async function drain() {
    if (stopped || inFlight || retryTimer !== undefined) return;
    while (pending.length && now() - pending[0].observedAt > 30_000) pending.shift();
    const observation = pending.shift();
    if (!observation) return;
    const { outside, ...location } = observation.reading;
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
      if (stopped) return;
      if (state.session_id !== sessionId) throw new Error('Geofence session changed');
      onState(state);
      if (state.status === 'stale_observation' && !pending.length && outside !== (state.grace_deadline_at !== null)) {
        // Do not re-date the rejected fix. Obtain a fresh position if the
        // latest local reading disagrees with the authoritative state.
        onReconcile?.(state);
      }
    } catch {
      if (stopped) return;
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
    observe(reading: GeofenceReading, observedAt = now()) {
      if (stopped) return false;
      const currentTime = now();
      if (observedAt < currentTime - 30_000 || observedAt > currentTime + 5_000) return false;
      if (!Number.isFinite(observedAt) || observedAt < latestObservedAt) return false;
      latestObservedAt = observedAt;
      // Coalesce repeated readings on one side, retaining each transition.
      while (pending.length && currentTime - pending[0].observedAt > 30_000) pending.shift();
      if (pending[pending.length - 1]?.reading.outside === reading.outside) pending.pop();
      pending.push({ reading, observedAt });
      void drain();
      return true;
    },
    stop() {
      stopped = true;
      controller?.abort();
      pending.length = 0;
      if (retryTimer !== undefined) clearTimeout(retryTimer);
    },
  };
}
