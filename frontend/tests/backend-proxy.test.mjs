import assert from 'node:assert/strict';
import test from 'node:test';
import { GET, HEAD, POST } from '../src/pages/api/proxy/[...path].ts';

function context(method = 'GET', headers = {}, query = '', locals = {}) {
  return { params: { path: 'media/example' }, request: new Request(`http://localhost/api/proxy/media/example${query}`, { method, headers }), locals };
}

test('only successful anonymous media preview JPEGs opt in to Cloudflare caching', async t => {
  const title = 'path=%2Ftitle%2F457';
  const cases = [
    { query: title, eligible: true },
    { query: 'path=%2Fgames%2F194&v=artwork-2', eligible: true },
    { query: 'path=%2Fuser%2Falex' },
    { query: 'path=%2Factor%2F123' },
    { query: `${title}&path=%2Fuser%2Falex` },
    { query: `${title}&v=first&v=second` },
    { query: `${title}&token=fixture` },
    { query: title, headers: { Cookie: 'theme=dark' } },
    { query: title, headers: { Authorization: 'Bearer fixture' } },
    { query: title, headers: { 'X-Api-Key': 'fixture' } },
    { query: title, locals: { token: 'fixture' } },
    { query: title, responseHeaders: { 'Set-Cookie': 'token=fixture' } },
    { query: title, responseHeaders: { 'Content-Type': 'text/html' } },
    { query: title, status: 404 },
    { query: title, status: 503 },
  ];
  let upstream;
  t.mock.method(globalThis, 'fetch', async () => upstream);
  for (const {query, eligible, headers, locals = {}, responseHeaders, status = 200} of cases) {
    const request = new Request(`https://anylist.test/api/proxy/sharing/image?${query}`, {headers});
    upstream = new Response('fixture', {status, headers: {
      'Content-Type': 'image/jpeg', 'Cache-Control': 'no-store', ...responseHeaders,
    }});
    const response = await GET({request, params: {path: 'sharing/image'}, locals});
    assert.equal(response.status, status);
    assert.equal(response.headers.get('Cache-Control'), 'no-store');
    assert.equal(response.headers.get('Cloudflare-CDN-Cache-Control'), eligible ? 'public, s-maxage=86400' : null,
      JSON.stringify({query, headers, locals, responseHeaders, status}));
  }
});

test('credit revision waits forward cancellation without changing ordinary proxy reads',async t=>{
  const controller=new AbortController();
  const request=new Request('http://localhost/api/proxy/tracking/games/works/7/credits?revision=known',{signal:controller.signal});
  let started;
  const entered=new Promise(resolve=>started=resolve);
  t.mock.method(globalThis,'fetch',async(_,options)=>{
    if(!options.signal)return new Response(null,{status:204});
    assert.equal(options.signal,request.signal);started();
    return await new Promise((resolve,reject)=>options.signal.addEventListener('abort',()=>reject(new DOMException('Aborted','AbortError')),{once:true}));
  });
  assert.equal((await GET(context())).status,204);
  const pending=GET({params:{path:'tracking/games/works/7/credits'},request,locals:{token:'fixture'}});
  await entered;controller.abort();assert.equal((await pending).status,499);
});

test('Browse viewport forwards cancellation before upstream headers arrive', async t => {
  const path = 'tracking/browse';
  const controller = new AbortController();
  const url = `http://localhost/api/proxy/${path}?q=sparse`;
  const request = new Request(`${url}&window_target=24`, {signal: controller.signal});
  let started;
  const entered = new Promise(resolve => { started = resolve; });
  t.mock.method(globalThis, 'fetch', async (_, options) => {
    if (!options.signal) return new Response(null, {status: 204});
    assert.equal(options.signal, request.signal);
    started();
    return new Promise((_, reject) => {
      options.signal.addEventListener('abort', () => reject(options.signal.reason), {once: true});
    });
  });
  assert.equal((await GET({params: {path}, request: new Request(url), locals: {}})).status, 204);
  const pending = GET({params: {path}, request, locals: {}});
  await entered;
  controller.abort();
  assert.equal((await pending).status, 499);
});

test('profile uploads reject oversized bodies before forwarding, including absent length headers',async t=>{
  const upstream=t.mock.method(globalThis,'fetch',async()=>new Response(null,{status:204}));
  for(const headers of [{},{'Content-Length':String(4*1024*1024)}]){
    const request=new Request('http://localhost/api/proxy/profile/me/avatar',{method:'POST',headers,body:new Uint8Array(4*1024*1024)});
    const response=await POST({params:{path:'profile/me/avatar'},request,locals:{token:'fixture'}});
    assert.equal(response.status,413);
  }
  assert.equal(upstream.mock.callCount(),0);
});

test('profile upload multipart bytes reach the backend unchanged',async t=>{
  const content=new Uint8Array([1,2,3,4]);
  t.mock.method(globalThis,'fetch',async(_,options)=>{assert.deepEqual(new Uint8Array(options.body),content);return new Response(null,{status:204});});
  const response=await POST({params:{path:'profile/me/background'},request:new Request('http://localhost/api/proxy/profile/me/background',{method:'POST',body:content}),locals:{token:'fixture'}});
  assert.equal(response.status,204);
});

test('proxy forwards only the middleware-selected token, never raw session cookies', async (t) => {
  const forwarded = [];
  t.mock.method(globalThis, 'fetch', async (_, options) => {
    forwarded.push(options.headers.get('Authorization'));
    return new Response(null, { status: 204 });
  });
  const cookies = 'token=production; anylist_beta_token=beta; anylist_development_1_token=feature';
  for (const token of ['beta', 'feature', 'production', undefined]) {
    await GET(context('GET', { Cookie: cookies }, '', token ? { token } : {}));
  }
  assert.deepEqual(forwarded, ['Bearer beta', 'Bearer feature', 'Bearer production', null]);
});

test('raw cookies are ignored and malformed query credentials return 400 before forwarding', async (t) => {
  const fetch = t.mock.method(globalThis, 'fetch', async (_, options) => {
    assert.equal(options.headers.get('Authorization'), null);
    return new Response(null, { status: 204 });
  });
  const response = await GET(context('GET', { Cookie: 'token=%ZZ' }));
  assert.equal(response.status, 204);
  assert.equal((await GET(context('GET', {}, '?token=invalid%0Aheader'))).status, 400);
  assert.equal(fetch.mock.callCount(), 1);
});

test('proxy forwards explicit credentials and download headers', async (t) => {
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    assert.equal(new URL(url).pathname, '/media/example');
    assert.equal(options.headers.get('Authorization'), 'Bearer explicit');
    assert.equal(options.headers.get('Range'), 'bytes=0-2');
    assert.equal(options.redirect, 'manual');
    return new Response('abc', { status: 206, headers: { 'Content-Range': 'bytes 0-2/3', 'Content-Type': 'video/x-matroska' } });
  });
  const response = await GET(context('GET', { Authorization: 'Bearer explicit', Cookie: 'token=cookie', Range: 'bytes=0-2' }, '?token=query'));
  assert.equal(response.status, 206);
  assert.equal(response.headers.get('Content-Range'), 'bytes 0-2/3');
  assert.equal(response.headers.get('Content-Type'), 'video/webm');
  assert.equal(await response.text(), 'abc');
});

test('redirects must use HTTPS artwork hosts without embedded credentials', async (t) => {
  t.mock.method(console, 'error', () => {});
  for (const [location, status] of [
    ['https://image.tmdb.org/t/p/w500/a.jpg', 302],
    ['https://artworks.thetvdb.com/banners/a.jpg', 302],
    ['https://cdn2.steamgriddb.com/hero/abc.png', 302],
    ['https://images.igdb.com/igdb/image/upload/t_original/ar123.jpg', 302],
    ['https://images.metahub.space/background/high/tt123/img', 302],
    ['https://cdn2.steamgriddb.com.evil.test/hero/abc.png', 502],
    ['http://image.tmdb.org/a.jpg', 502],
    ['https://user:secret@image.tmdb.org/a.jpg', 502],
    ['https://evil.test/a.jpg', 502],
    ['/relative', 502],
  ]) {
    t.mock.method(globalThis, 'fetch', async () => new Response(null, { status: 302, headers: { Location: location } }));
    const response = await GET(context());
    assert.equal(response.status, status, location);
    assert.equal(response.headers.get('Location'), status === 302 ? location : null);
  }
});

test('network failures return 502 without logging query credentials or error messages', async (t) => {
  const logs = [];
  t.mock.method(console, 'error', (...args) => logs.push(args));
  t.mock.method(globalThis, 'fetch', async () => { throw new Error('failed URL includes secret'); });
  const response = await GET(context('GET', {}, '?token=secret&api_key=secret'));
  assert.equal(response.status, 502);
  assert.equal(logs.length, 1);
  assert.equal(JSON.stringify(logs).includes('secret'), false);
});

test('HEAD forwards the method and headers with no response body', async (t) => {
  t.mock.method(globalThis, 'fetch', async (_, options) => {
    assert.equal(options.method, 'HEAD');
    return new Response('ignored', { headers: { 'Content-Length': '7' } });
  });
  const response = await HEAD(context('HEAD'));
  assert.equal(response.body, null);
  assert.equal(response.headers.get('Content-Length'), '7');
});

test('multipart bodies and their boundary reach the backend intact', async (t) => {
  const body = '--boundary\r\nexample\r\n--boundary--';
  t.mock.method(globalThis, 'fetch', async (_, options) => {
    assert.equal(options.headers.get('Content-Type'), 'multipart/form-data; boundary=boundary');
    assert.equal(new TextDecoder().decode(options.body), body);
    return new Response(null, { status: 204 });
  });
  const ctx = context('POST');
  ctx.request = new Request(ctx.request.url, { method: 'POST', body, headers: { 'Content-Type': 'multipart/form-data; boundary=boundary' } });
  assert.equal((await POST(ctx)).status, 204);
});

test('304 Not Modified responses forward ETag with null body and redirects preserve Cache-Control', async (t) => {
  t.mock.method(globalThis, 'fetch', async () => new Response(null, {
    status: 304,
    headers: { ETag: 'W/"abc"', 'Cache-Control': 'private, no-store' },
  }));
  const notModified = await GET(context('GET', { 'If-None-Match': 'W/"abc"' }));
  assert.equal(notModified.status, 304);
  assert.equal(notModified.body, null);
  assert.equal(notModified.headers.get('ETag'), 'W/"abc"');

  t.mock.method(globalThis, 'fetch', async () => new Response(null, {
    status: 307,
    headers: { Location: 'https://image.tmdb.org/t/p/w500/p.jpg', 'Cache-Control': 'public, max-age=86400' },
  }));
  const redir = await GET(context());
  assert.equal(redir.status, 307);
  assert.equal(redir.headers.get('Cache-Control'), 'public, max-age=86400');
});
