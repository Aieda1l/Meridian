import assert from 'node:assert/strict';
import test from 'node:test';
import { createOpenSessionPoller } from './openSessionPoller.ts';

function harness(timeoutMs) {
  const calls = [];
  const results = [];
  const poller = createOpenSessionPoller(
    (signal) => new Promise((resolve, reject) => calls.push({ signal, resolve, reject })),
    (result) => results.push(result), timeoutMs,
  );
  return { calls, results, poller };
}

test('overlapping polls join an in-flight request and apply its result', async (t) => {
  const { calls, results, poller } = harness();
  t.after(() => poller.stop());
  const first = poller.poll();
  const second = poller.poll();
  assert.equal(first, second);
  assert.equal(calls.length, 1);
  calls[0].resolve('open');
  await first;
  assert.deepEqual(results, ['open']);
  const next = poller.poll();
  calls[1].resolve(null);
  await next;
  assert.deepEqual(results, ['open', null]);
});

test('explicit refresh starts a new read after an older poll', async (t) => {
  const { calls, results, poller } = harness();
  t.after(() => poller.stop());
  const first = poller.poll();
  const refresh = poller.refresh();
  calls[0].resolve('open');
  await first;
  assert.equal(calls.length, 2);
  calls[1].resolve(null);
  await refresh;
  assert.deepEqual(results, ['open', null]);
});

test('timeout permits recovery even if the request ignores abort', async (t) => {
  const { calls, results, poller } = harness(20);
  t.after(() => poller.stop());
  await poller.poll();
  assert.equal(calls[0].signal.aborted, true);
  const next = poller.poll();
  calls[0].resolve('stale');
  calls[1].resolve('current');
  await next;
  assert.deepEqual(results, ['current']);
  const failed = poller.poll();
  calls[2].reject(new Error('network'));
  await failed;
  assert.deepEqual(results, ['current']);
});

test('stop cancels pending requests and prevents late results or refreshes', async () => {
  const { calls, results, poller } = harness();
  const first = poller.poll();
  const refresh = poller.refresh();
  poller.stop();
  assert.equal(calls[0].signal.aborted, true);
  calls[0].resolve('stale');
  await Promise.all([first, refresh]);
  await poller.poll();
  assert.equal(calls.length, 1);
  assert.deepEqual(results, []);
});
