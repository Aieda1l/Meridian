export function createOpenSessionPoller<T>(
  request: (signal: AbortSignal) => Promise<T>,
  onResult: (result: T) => void,
  timeoutMs = 10_000,
) {
  let stopped = false;
  let inFlight: Promise<void> | undefined;
  let controller: AbortController | undefined;

  async function run() {
    const current = new AbortController();
    controller = current;
    const timeout = setTimeout(() => current.abort(), timeoutMs);
    try {
      const aborted = new Promise<never>((_, reject) => {
        current.signal.addEventListener('abort', () => reject(new Error('Attendance poll cancelled')), { once: true });
      });
      const result = await Promise.race([request(current.signal), aborted]);
      if (!stopped && !current.signal.aborted) onResult(result);
    } catch {
      // Retain the last successful attendance state on a transient failure.
    } finally {
      clearTimeout(timeout);
      controller = undefined;
    }
  }

  function poll(): Promise<void> {
    if (stopped) return Promise.resolve();
    if (!inFlight) {
      inFlight = run().finally(() => { inFlight = undefined; });
    }
    return inFlight;
  }

  return {
    poll,
    async refresh() {
      // A user-initiated mutation needs a read started after that mutation.
      if (inFlight) await inFlight;
      await poll();
    },
    stop() {
      stopped = true;
      controller?.abort();
    },
  };
}
