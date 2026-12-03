import assert from 'node:assert/strict';
import test from 'node:test';
import { createGeofenceReporter, createObservationClock } from './geofenceReporter.ts';

const sessionId = 'synthetic-session';
const inside = { latitude: 1, longitude: 2, accuracy_meters: 0, outside: false };
const outside = { ...inside, latitude: 3, outside: true };
const state = (outside) => ({
  session_id: sessionId,
  grace_deadline_at: outside ? '2026-12-03T00:00:00Z' : null,
  grace_period_remaining_seconds: outside ? 90 : 0,
});
const tick = () => new Promise((resolve) => setImmediate(resolve));

function harness(options = {}) {
  const calls = [];
  const states = [];
  const failures = [];
  const reporter = createGeofenceReporter({
    memberId: 'synthetic-member', sessionId, retryMs: 1, ...options,
    report(action, body, signal) {
      return new Promise((resolve, reject) => calls.push({ action, body, signal, resolve, reject }));
    },
    onState: (value) => states.push(value),
    onFailure: () => failures.push(true),
  });
  return { reporter, calls, states, failures };
}

test('exit and return are serialized, session-scoped, and include actual coordinates', async (t) => {
  const { reporter, calls, states } = harness();
  t.after(() => reporter.stop());
  reporter.observe(outside);
  const returnTime = Date.now() + 1;
  reporter.observe(inside, returnTime);
  assert.equal(calls.length, 1);
  assert.equal(calls[0].action, 'exit');
  calls[0].resolve(state(true));
  await tick();
  assert.equal(calls.length, 2);
  assert.equal(calls[1].action, 'return');
  assert.deepEqual(calls[1].body, {
    latitude: 1, longitude: 2, accuracy_meters: 0,
    member_id: 'synthetic-member', session_id: sessionId,
    observed_at: new Date(returnTime).toISOString(),
  });
  calls[1].resolve(state(false));
  await tick();
  assert.deepEqual(states, [state(true), state(false)]);
  reporter.observe(outside, returnTime + 1);
  assert.equal(calls[2].action, 'exit');
});

test('lost exit acknowledgement reconciles using the newest reading', async (t) => {
  const { reporter, calls, failures } = harness();
  t.after(() => reporter.stop());
  reporter.observe(outside);
  reporter.observe(inside);
  calls[0].reject(new Error('network')); // the exit might have committed
  await tick();
  await new Promise((resolve) => setTimeout(resolve, 10));
  assert.equal(failures.length, 1);
  assert.equal(calls[1].action, 'return');
  calls[1].resolve(state(false));
  await tick();
  assert.equal(calls.length, 2);
});

test('first reading is sent after reload and failed return retries with its original observation', async (t) => {
  const { reporter, calls, states } = harness();
  t.after(() => reporter.stop());
  reporter.observe(inside);
  calls[0].reject(new Error('network'));
  await tick();
  await new Promise((resolve) => setTimeout(resolve, 10));
  assert.equal(calls[1].action, 'return');
  assert.deepEqual(calls[1].body, calls[0].body);
  calls[1].resolve(state(false));
  await tick();
  assert.deepEqual(states, [state(false)]);
});

test('independent documents report their first and repeated readings without local state suppression', async (t) => {
  const first = harness();
  const second = harness();
  t.after(() => { first.reporter.stop(); second.reporter.stop(); });
  const now = Date.now();
  second.reporter.observe(inside, now);
  second.calls[0].resolve(state(false));
  await tick();
  first.reporter.observe(outside, now + 1);
  first.calls[0].resolve(state(true));
  await tick();
  second.reporter.observe(inside, now + 2);
  assert.equal(second.calls[1].action, 'return');
  assert.equal(second.calls[1].body.observed_at, new Date(now + 2).toISOString());
});

test('timed-out request cannot prevent a newer reading from draining', async (t) => {
  const { reporter, calls, states } = harness({ requestTimeoutMs: 30 });
  t.after(() => reporter.stop());
  const now = Date.now();
  reporter.observe(outside, now);
  reporter.observe(inside, now + 1);
  reporter.observe(outside, now - 1);
  for (let i = 0; calls.length < 2 && i < 50; i++) {
    await new Promise((resolve) => setTimeout(resolve, 2));
  }
  assert.equal(calls[0].signal.aborted, true);
  assert.equal(calls[1].action, 'return');
  calls[0].resolve(state(true));
  calls[1].resolve(state(false));
  await tick();
  assert.deepEqual(states, [state(false)]);
});

test('stopping a stale session aborts its request and ignores delayed results', async () => {
  const { reporter, calls, states, failures } = harness();
  reporter.observe(outside);
  reporter.observe(inside);
  reporter.stop();
  assert.equal(calls[0].signal.aborted, true);
  calls[0].resolve(state(true));
  await tick();
  reporter.observe(inside);
  assert.equal(calls.length, 1);
  assert.deepEqual(states, []);
  assert.deepEqual(failures, []);
});

test('queued returns survive subsequent exits while a report is in flight', async (t) => {
  const { reporter, calls } = harness();
  t.after(() => reporter.stop());
  const now = Date.now();
  reporter.observe(outside, now);
  reporter.observe(inside, now + 1);
  reporter.observe(inside, now + 2);
  reporter.observe(outside, now + 3);
  reporter.observe(inside, now + 4);
  for (const expected of ['exit', 'return', 'exit', 'return']) {
    const call = calls.at(-1);
    assert.equal(call.action, expected);
    call.resolve(state(expected === 'exit'));
    await tick();
  }
  assert.equal(calls.length, 4);
  assert.equal(calls[1].body.observed_at, new Date(now + 2).toISOString());
});

test('a failed return is retried before a queued exit', async (t) => {
  const { reporter, calls } = harness();
  t.after(() => reporter.stop());
  const now = Date.now();
  reporter.observe(inside, now);
  reporter.observe(outside, now + 1);
  calls[0].reject(new Error('network'));
  for (let i = 0; calls.length < 2 && i < 50; i++) {
    await new Promise((resolve) => setTimeout(resolve, 2));
  }
  assert.equal(calls[1].action, 'return');
  assert.deepEqual(calls[1].body, calls[0].body);
  calls[1].resolve(state(false));
  await tick();
  assert.equal(calls[2].action, 'exit');
});

test('server-anchored observation time survives a backward device clock correction', async (t) => {
  const originalNow = Date.now;
  let offset = 4000;
  Date.now = () => originalNow() + offset;
  t.after(() => { Date.now = originalNow; });
  const clock = createObservationClock(new Date(originalNow()).toISOString());
  let watermark = -Infinity;
  let activeGrace = false;
  const states = [];
  const calls = [];
  const reporter = createGeofenceReporter({
    memberId: 'synthetic-member', sessionId, now: clock.now,
    async report(action, body) {
      calls.push(body);
      const observed = Date.parse(body.observed_at);
      assert.ok(observed <= originalNow() + 5000);
      if (observed <= watermark) return { ...state(activeGrace), status: 'stale_observation' };
      watermark = observed;
      activeGrace = action === 'exit';
      return state(activeGrace);
    },
    onState: (value) => states.push(value),
    onFailure: () => assert.fail('unexpected failure'),
  });
  t.after(() => reporter.stop());
  assert.equal(clock.fromDeviceTime(Date.now() + 60_000), undefined);
  assert.equal(clock.fromDeviceTime(Date.now() - 60_000), undefined);
  const exitDeviceTime = Date.now();
  reporter.observe(outside, clock.fromDeviceTime(exitDeviceTime));
  await tick();
  assert.equal(activeGrace, true);
  offset = 0;
  await new Promise((resolve) => setTimeout(resolve, 10));
  assert.ok(Date.now() < exitDeviceTime);
  reporter.observe(inside, clock.fromDeviceTime(Date.now()));
  await tick();
  assert.equal(calls.length, 2);
  assert.ok(Date.parse(calls[1].observed_at) > Date.parse(calls[0].observed_at));
  assert.equal(activeGrace, false);
  assert.deepEqual(states, [state(true), state(false)]);
});

test('a conflicting stale response requests a fresh fix without re-dating the rejected observation', async (t) => {
  const reconciliations = [];
  const { reporter, calls } = harness({ onReconcile: (value) => reconciliations.push(value) });
  t.after(() => reporter.stop());
  const now = Date.now();
  const conflict = { ...state(true), status: 'stale_observation' };
  reporter.observe(inside, now);
  calls[0].resolve(conflict);
  await tick();
  assert.deepEqual(reconciliations, [conflict]);
  assert.equal(calls.length, 1);
  reporter.observe(inside, now + 1);
  reporter.observe(outside, now + 2);
  calls[1].resolve(conflict);
  await tick();
  assert.equal(reconciliations.length, 1);
  assert.equal(calls[2].action, 'exit');
  calls[2].resolve(conflict);
  await tick();
  assert.equal(reconciliations.length, 1);
});

test('documents with a plausible common clock do not rebase observations on unequal configuration latency', () => {
  const fast = createObservationClock(new Date().toISOString());
  const slow = createObservationClock(new Date(Date.now() - 4000).toISOString(), performance.now() - 4000);
  assert.ok(Math.abs(fast.now() - slow.now()) < 100);
  const skewed = createObservationClock(new Date(Date.now() + 60_000).toISOString());
  assert.ok(skewed.now() - fast.now() > 59_000);
});
