export interface GraceState {
  session_id: string;
  grace_deadline_at: string | null;
  grace_period_remaining_seconds: number;
  server_time?: string;
  last_observed_at: string | null;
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
    expected_last_observed_at: string | null;
  }, signal: AbortSignal) => Promise<GraceState>;
  onState: (state: GraceState) => void;
  onFailure: () => void;
  onReconcile: (state: GraceState) => void;
  initialState: GraceState;
  now?: () => number;
  toServerTime?: (observedAt: number) => number;
  retryMs?: number;
  requestTimeoutMs?: number;
}

// Keep acquisition ordering and retry age on the document's monotonic clock.
// The server sample at reception gives a conservative timestamp for freshness
// validation. Cross-document ordering is enforced by the server watermark.
export function createObservationClock(serverTime: string) {
  const now = () => Math.floor(performance.timeOrigin + performance.now());
  function offsetFrom(sample: string) {
    const serverNow = Date.parse(sample);
    if (!Number.isFinite(serverNow)) throw new Error('Invalid geofence server time');
    return serverNow - now();
  }
  let offset = offsetFrom(serverTime);
  return {
    now,
    toServerTime(observedAt: number) { return observedAt + offset; },
    synchronize(serverTime: string) {
      offset = offsetFrom(serverTime);
    },
    fromDeviceTime(deviceTime: number) {
      const age = Date.now() - deviceTime;
      if (!Number.isFinite(age) || age < -5000 || age > 30_000) return undefined;
      return now() - Math.max(0, age);
    },
  };
}

export function createGeofenceReporter({ memberId, sessionId, report, onState, onFailure, onReconcile, initialState, now = Date.now, toServerTime = (time) => time, retryMs = 2000, requestTimeoutMs = 10_000 }: ReporterOptions) {
  const pending: { reading: GeofenceReading; observedAt: number; serverObservedAt: number }[] = [];
  let lastState = initialState;
  let stopped = false;
  let inFlight = false;
  let latestObservedAt = -Infinity;
  let retryTimer: ReturnType<typeof setTimeout> | undefined;
  let controller: AbortController | undefined;

  function reconcile() {
    pending.length = 0;
    latestObservedAt = Math.max(latestObservedAt, now());
    onReconcile(lastState);
  }

  async function drain() {
    if (stopped || inFlight || retryTimer !== undefined) return;
    if (pending.length && now() - pending[0].observedAt > 30_000) {
      reconcile();
      return;
    }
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
          observed_at: new Date(observation.serverObservedAt).toISOString(),
          expected_last_observed_at: lastState.last_observed_at,
        }, requestController.signal),
        aborted,
      ]);
      if (stopped) return;
      if (state.session_id !== sessionId) throw new Error('Geofence session changed');
      lastState = state;
      onState(state);
      if (state.status === 'observation_conflict' || state.status === 'invalid_observation_clock' || state.status === 'stale_observation') {
        // Another document advanced the revision, or the timestamp cannot be
        // trusted. Queued fixes were acquired against the superseded state.
        reconcile();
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
      if (pending[pending.length - 1]?.reading.outside === reading.outside) pending.pop();
      pending.push({ reading, observedAt, serverObservedAt: toServerTime(observedAt) });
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
