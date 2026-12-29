import assert from 'node:assert/strict';
import test from 'node:test';
import {runWithConcurrency} from './concurrency.mjs';

test('runWithConcurrency bounds workers and preserves plan order', async () => {
  let active = 0;
  let peak = 0;
  const results = await runWithConcurrency(['a', 'b', 'c', 'd'], 2, async (item, index) => {
    active += 1;
    peak = Math.max(peak, active);
    await new Promise(resolve => setTimeout(resolve, [30, 5, 20, 1][index]));
    active -= 1;
    return `${item}:${index}`;
  });
  assert.equal(peak, 2);
  assert.deepEqual(results, ['a:0', 'b:1', 'c:2', 'd:3']);
});

test('runWithConcurrency waits for all workers before reporting an error', async () => {
  const completed = [];
  await assert.rejects(() => runWithConcurrency([1, 2, 3], 2, async value => {
    await new Promise(resolve => setTimeout(resolve, value === 1 ? 10 : 1));
    completed.push(value);
    if (value === 1) throw new Error('case failed');
    return value;
  }), /case failed/);
  assert.deepEqual(completed.sort(), [1, 2, 3]);
});

test('serial concurrency remains deterministic', async () => {
  const order = [];
  const results = await runWithConcurrency([3, 1, 2], 1, async value => {
    order.push(value);
    return value * 2;
  });
  assert.deepEqual(order, [3, 1, 2]);
  assert.deepEqual(results, [6, 2, 4]);
});
