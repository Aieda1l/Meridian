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
  let pending: { reading: GeofenceReading; observedAt: number } | undefined;
  let stopped = false;
  let inFlight = false;
  let latestObservedAt = -Infinity;
  let retryTimer: ReturnType<typeof setTimeout> | undefined;
  let controller: AbortController | undefined;

  async function drain() {
    if (stopped || inFlight || retryTimer !== undefined || !pending) return;
    const observation = pending;
    pending = undefined;
    const { outside, ...location } = observation.reading;
    if (Date.now() - observation.observedAt > 30_000) return;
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
    } catch {
      if (stopped) return;
      // A lost response may mean the transition committed. Reconcile using the
      // newest observation, even if it matches the previous acknowledged state.
      pending ??= observation;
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
      if (!Number.isFinite(observedAt) || observedAt < latestObservedAt) return;
      latestObservedAt = observedAt;
      pending = { reading, observedAt };
      void drain();
    },
    stop() {
      stopped = true;
      controller?.abort();
      pending = undefined;
      if (retryTimer !== undefined) clearTimeout(retryTimer);
    },
  };
}
