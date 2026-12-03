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
  last_observed_at: null,
});
const tick = () => new Promise((resolve) => setImmediate(resolve));

function harness(options = {}) {
  const calls = [];
  const states = [];
  const failures = [];
  const reporter = createGeofenceReporter({
    memberId: 'synthetic-member', sessionId, retryMs: 1,
    initialState: state(false), onReconcile: () => {}, ...options,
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
    expected_last_observed_at: null,
  });
  calls[1].resolve(state(false));
  await tick();
  assert.deepEqual(states, [state(true), state(false)]);
  reporter.observe(outside, returnTime + 1);
  assert.equal(calls[2].action, 'exit');
});

test('lost committed exit acknowledgement conflicts, then reconciles using a fresh reading', async (t) => {
  let now = Date.now();
  const reconciliations = [];
  const { reporter, calls, failures } = harness({ now: () => now, onReconcile: (value) => reconciliations.push(value) });
  t.after(() => reporter.stop());
  reporter.observe(outside);
  reporter.observe(inside);
  calls[0].reject(new Error('network')); // the exit might have committed
  await tick();
  await new Promise((resolve) => setTimeout(resolve, 10));
  assert.equal(failures.length, 1);
  assert.equal(calls[1].action, 'return');
  assert.equal(calls[1].body.expected_last_observed_at, null);
  const committed = { ...state(true), last_observed_at: '2026-12-02T21:00:00.123456Z', status: 'observation_conflict' };
  now += 100;
  calls[1].resolve(committed);
  await tick();
  assert.equal(calls.length, 2);
  assert.deepEqual(reconciliations, [committed]);
  assert.equal(reporter.observe(inside, now - 1), false);
  assert.equal(reporter.observe(inside, now), true);
  assert.equal(calls[2].body.expected_last_observed_at, committed.last_observed_at);
  calls[2].resolve({ ...state(false), last_observed_at: '2026-12-02T21:00:01.123456Z' });
  await tick();
  assert.equal(calls.length, 3);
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
    initialState: state(false), toServerTime: clock.toServerTime,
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
    onReconcile: () => assert.fail('unexpected reconciliation'),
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
  assert.equal(clock.fromDeviceTime(Date.now()), undefined);
  const convertFresh = clock.beginFreshAcquisition();
  const freshTime = convertFresh(Date.now());
  assert.notEqual(freshTime, undefined);
  reporter.observe(inside, freshTime);
  await tick();
  assert.equal(calls.length, 2);
  assert.ok(Date.parse(calls[1].observed_at) > Date.parse(calls[0].observed_at));
  assert.equal(activeGrace, false);
  assert.deepEqual(states, [state(true), state(false)]);
});

test('a clock rollback cannot relabel a stale watcher fix as a fresh return', () => {
  let monotonic = 100_000;
  let wall = 200_000;
  const clock = createObservationClock(new Date(wall).toISOString(), () => monotonic, () => wall);
  const oldFix = wall;
  assert.equal(clock.fromDeviceTime(oldFix), monotonic);
  monotonic += 40_001;
  wall += 40_001;
  assert.equal(clock.fromDeviceTime(oldFix), undefined);
  wall -= 40_001;
  assert.equal(clock.fromDeviceTime(oldFix), undefined);
  assert.equal(clock.fromDeviceTime(wall), undefined);
  monotonic += 1000;
  wall += 1000;
  const convertFresh = clock.beginFreshAcquisition();
  assert.equal(convertFresh(oldFix), undefined);
  monotonic += 10;
  wall += 10;
  assert.equal(convertFresh(wall), monotonic);
  assert.equal(clock.fromDeviceTime(oldFix), undefined);
});

test('a second clock change during fresh acquisition invalidates its result', () => {
  let monotonic = 100_000;
  let wall = 200_000;
  const clock = createObservationClock(new Date(wall).toISOString(), () => monotonic, () => wall);
  const convertFresh = clock.beginFreshAcquisition();
  monotonic += 1000;
  wall += 10_000;
  assert.equal(convertFresh(wall), undefined);
  assert.equal(clock.fromDeviceTime(wall), undefined);
});

test('a superseded in-flight report cannot requeue its old fix after reconciliation', async (t) => {
  let now = Date.now();
  const { reporter, calls } = harness({ now: () => now });
  t.after(() => reporter.stop());
  reporter.observe(inside);
  now += 100;
  reporter.discardPending();
  reporter.observe(outside);
  calls[0].reject(new Error('network'));
  await tick();
  assert.equal(calls.length, 2);
  assert.equal(calls[1].action, 'exit');
  assert.equal(calls[1].body.observed_at, new Date(now).toISOString());
});

test('a server classification conflict requires reconciliation and drops queued fixes', async (t) => {
  const reconciliations = [];
  const { reporter, calls } = harness({ onReconcile: (value) => reconciliations.push(value) });
  t.after(() => reporter.stop());
  reporter.observe(outside);
  reporter.observe(inside);
  const conflict = { ...state(false), status: 'location_classification_conflict' };
  calls[0].resolve(conflict);
  await tick();
  assert.deepEqual(reconciliations, [conflict]);
  assert.equal(calls.length, 1);
});

test('a conflicting response discards superseded queued fixes and requires a new acquisition', async (t) => {
  const reconciliations = [];
  let now = Date.now();
  const { reporter, calls } = harness({ now: () => now, onReconcile: (value) => reconciliations.push(value) });
  t.after(() => reporter.stop());
  const conflict = { ...state(true), status: 'observation_conflict', last_observed_at: '2026-12-02T21:00:00.123456Z' };
  reporter.observe(inside, now);
  reporter.observe(outside, now + 1);
  now += 10;
  calls[0].resolve(conflict);
  await tick();
  assert.deepEqual(reconciliations, [conflict]);
  assert.equal(calls.length, 1);
  assert.equal(reporter.observe(outside, now - 1), false);
  reporter.observe(inside, now + 1);
  assert.equal(calls[1].action, 'return');
  assert.equal(calls[1].body.expected_last_observed_at, conflict.last_observed_at);
  calls[1].resolve(state(false));
  await tick();
  assert.equal(reconciliations.length, 1);
});

test('calibration never treats a delayed configuration response as evidence of a correct device clock', () => {
  const serverTime = Date.now() - 20_000;
  const clock = createObservationClock(new Date(serverTime).toISOString());
  const acquired = clock.now();
  assert.ok(Math.abs(clock.toServerTime(acquired) - serverTime) < 100);
  clock.synchronize(new Date().toISOString());
  assert.ok(Math.abs(clock.toServerTime(clock.now()) - Date.now()) < 100);
  assert.ok(clock.now() >= acquired);
});

test('unequal clock estimates cannot overwrite a newer accepted observation from another document', async (t) => {
  const first = harness({ toServerTime: (value) => value + 3000 });
  const second = harness();
  t.after(() => { first.reporter.stop(); second.reporter.stop(); });
  first.reporter.observe(outside);
  second.reporter.observe(inside);
  assert.equal(first.calls[0].body.expected_last_observed_at, null);
  assert.equal(second.calls[0].body.expected_last_observed_at, null);
  assert.ok(Date.parse(first.calls[0].body.observed_at) > Date.parse(second.calls[0].body.observed_at));
  const accepted = { ...state(false), last_observed_at: '2026-12-02T21:00:00.123456Z' };
  second.calls[0].resolve(accepted);
  first.calls[0].resolve({ ...accepted, status: 'observation_conflict' });
  await tick();
  assert.equal(first.calls.length, 1);
  // No retry of the old exit, and a new fix includes the exact server revision.
  first.reporter.observe(inside);
  assert.equal(first.calls[1].body.expected_last_observed_at, accepted.last_observed_at);
});

test('an invalid clock response requests a fresh acquisition after resynchronization', async (t) => {
  let now = Date.now();
  let offset = 20_000;
  const reconciliations = [];
  const { reporter, calls } = harness({ now: () => now, toServerTime: (value) => value + offset,
    initialState: state(true), onReconcile: (value) => { offset = 0; reconciliations.push(value); } });
  t.after(() => reporter.stop());
  reporter.observe(inside);
  const rejected = { ...state(true), status: 'invalid_observation_clock' };
  now += 10;
  calls[0].resolve(rejected);
  await tick();
  assert.deepEqual(reconciliations, [rejected]);
  assert.equal(calls.length, 1);
  reporter.observe(inside);
  assert.equal(calls[1].body.observed_at, new Date(now).toISOString());
});

test('an expired failed return requests a fresh position even without another watcher callback', async (t) => {
  let now = Date.now();
  const initialState = state(true);
  const reconciliations = [];
  const { reporter, calls } = harness({ now: () => now, initialState, onReconcile: (value) => reconciliations.push(value) });
  t.after(() => reporter.stop());
  reporter.observe(inside);
  calls[0].reject(new Error('network unavailable'));
  now += 31_000;
  for (let i = 0; !reconciliations.length && i < 50; i++) {
    await new Promise((resolve) => setTimeout(resolve, 2));
  }
  assert.deepEqual(reconciliations, [initialState]);
  assert.equal(calls.length, 1);
  assert.equal(reporter.observe(inside, now - 1000), false);
  reporter.observe(inside);
  assert.equal(calls[1].body.observed_at, new Date(now).toISOString());
});
