import assert from 'node:assert/strict';
import test from 'node:test';
import { createEtagFetch } from '../src/lib/etag-fetch.ts';

test('etagFetch caches JSON ETag per viewer, turns 304 into 200, and clears on account switch', async () => {
  let user = '1';
  const calls = [];
  const baseFetch = async (input, init) => {
    const url = input instanceof Request ? input.url : String(input);
    const headers = new Headers(input instanceof Request ? input.headers : init?.headers);
    const inm = headers.get('if-none-match');
    calls.push({ url, inm });
    if (inm === 'W/"abc123"') {
      return new Response(null, {
        status: 304,
        headers: { ETag: 'W/"abc123"', 'Cache-Control': 'private, no-store' },
      });
    }
    return new Response(JSON.stringify({ items: [1, 2, 3], user }), {
      status: 200,
      headers: {
        'Content-Type': 'application/json',
        ETag: 'W/"abc123"',
        'Cache-Control': 'private, no-store',
      },
    });
  };

  const client = createEtagFetch(baseFetch, () => user, () => 'https://anylist.test');

  const r1 = await client.fetch('/api/proxy/tracking/notifications', { cache: 'no-store' });
  assert.equal(r1.status, 200);
  assert.deepEqual(await r1.json(), { items: [1, 2, 3], user: '1' });
  assert.equal(calls[0].inm, null);

  // Second request sends If-None-Match and transparently turns 304 into 200 from RAM.
  const r2 = await client.fetch('/api/proxy/tracking/notifications', { cache: 'no-store' });
  assert.equal(r2.status, 200);
  assert.equal(r2.headers.get('X-AnyList-ETag-Cache'), '304');
  assert.deepEqual(await r2.json(), { items: [1, 2, 3], user: '1' });
  assert.equal(calls[1].inm, 'W/"abc123"');
  assert.equal(client.stats().hits304, 1);

  // Switching viewer immediately clears cached ETags (zero cross-user leakage).
  user = '2';
  const r3 = await client.fetch('/api/proxy/tracking/notifications', { cache: 'no-store' });
  assert.equal(calls[2].inm, null);
  assert.deepEqual(await r3.json(), { items: [1, 2, 3], user: '2' });
});

test('etagFetch skips streaming endpoints, auth routes, POSTs, and caller-managed If-None-Match', async () => {
  const seen = [];
  const baseFetch = async (input, init) => {
    const url = input instanceof Request ? input.url : String(input);
    const headers = new Headers(input instanceof Request ? input.headers : init?.headers);
    seen.push({ url, inm: headers.get('if-none-match') });
    return new Response('{"ok":true}', {
      status: 200,
      headers: { 'Content-Type': 'application/json', ETag: 'W/"skip"' },
    });
  };
  const client = createEtagFetch(baseFetch, () => '1', () => 'https://anylist.test');

  await client.fetch('/api/proxy/tracking/browse/sections?media_type=movie&stream=true');
  await client.fetch('/api/proxy/tracking/browse/sections?media_type=movie&stream=true');
  await client.fetch('/api/proxy/auth/me');
  await client.fetch('/api/proxy/auth/me');
  await client.fetch('/api/proxy/tracking/browse/context', { method: 'POST', body: '{}' });
  await client.fetch('/api/proxy/tracking/notifications', { headers: { 'If-None-Match': 'W/"caller"' } });

  assert.equal(client.stats().entries, 0);
  assert.equal(seen[5].inm, 'W/"caller"');
});
