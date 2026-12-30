import type { APIRoute } from "astro";

const BACKEND_PORT = (process.env.BACKEND_PORT as string | undefined) ?? "7331";
const BACKEND = `http://127.0.0.1:${BACKEND_PORT}`;

// This proxy is a generic catch-all for every backend path, so a redirect
// passed straight through to the browser must be pinned to hosts we actually
// expect - otherwise a bug (or a future endpoint) returning an unexpected
// Location would have the browser follow it unchecked. Today the only
// backend route that redirects here is image serving, straight to TMDB or
// TheTVDB when the local image cache is disabled or misses.
const ALLOWED_REDIRECT_HOSTS = new Set(["image.tmdb.org", "artworks.thetvdb.com", "images.igdb.com", "cdn2.steamgriddb.com", "images.metahub.space"]);

async function handle({ params, request, locals, clientAddress }: Parameters<APIRoute>[0]): Promise<Response> {
  const path = params.path ?? "";
  const {search, searchParams} = new URL(request.url);
  const backendUrl = `${BACKEND}/${path}${search}`;
  const creditWait=request.method==='GET'&&/^tracking\/games\/works\/[1-9]\d*\/credits$/.test(path)
    &&searchParams.has('revision');
  const browseWindow = request.method === 'GET' && path === 'tracking/browse' && searchParams.has('window_target');

  const forwardHeaders = new Headers();

  // FastAPI only trusts forwarded client addresses from this loopback proxy.
  // Preserve the edge-provided chain, falling back to Astro's socket address.
  const clientIpHeader = request.headers.get("CF-Connecting-IP");
  const forwardedFor = request.headers.get("X-Forwarded-For");
  const realIp = request.headers.get("X-Real-IP");
  if (clientIpHeader) forwardHeaders.set("CF-Connecting-IP", clientIpHeader);
  else if (forwardedFor) forwardHeaders.set("X-Forwarded-For", forwardedFor);
  else if (realIp) forwardHeaders.set("X-Real-IP", realIp);
  else if (clientAddress) forwardHeaders.set("CF-Connecting-IP", clientAddress);

  try {
    const auth = request.headers.get("Authorization");
    if (auth) {
      forwardHeaders.set("Authorization", auth);
    } else {
      // Video elements use query tokens or the session selected by middleware (verified by the backend).
      const tokenQuery = searchParams.get("token");
      if (tokenQuery) {
        forwardHeaders.set("Authorization", `Bearer ${tokenQuery}`);
      } else {
        if (locals.token) {
          forwardHeaders.set("Authorization", `Bearer ${locals.token}`);
        }
      }
    }
  } catch {
    return new Response(null, { status: 400 });
  }

  // Forward full Content-Type including multipart boundary
  const ct = request.headers.get("Content-Type");
  if (ct) forwardHeaders.set("Content-Type", ct);

  // Forward Range for video seeking and conditional/negotiation headers
  for (const h of ["Range", "If-None-Match", "If-Modified-Since", "Accept"]) {
    const v = request.headers.get(h);
    if (v) forwardHeaders.set(h, v);
  }

  // Forward API key for Radarr/Sonarr import list compat endpoints
  const apiKey = request.headers.get("X-Api-Key");
  if (apiKey) forwardHeaders.set("X-Api-Key", apiKey);

  const hasBody = request.method !== "GET" && request.method !== "HEAD";
  let body:ArrayBuffer|undefined;
  const profileUpload=request.method==='POST'&&/^profile\/me\/(avatar|background)$/.test(path);
  const backloggdUpload=request.method==='POST'&&path==='tracking/games/import/backloggd/preview';
  if(profileUpload||backloggdUpload){
    const megabytes=backloggdUpload?5:path.endsWith('/avatar')?3:6;
    const max=megabytes*1024*1024+(profileUpload?65536:0);
    const tooLarge=()=>new Response(JSON.stringify({detail:`Maximum upload size is ${megabytes} MB.`}),{status:413,headers:{'Content-Type':'application/json'}});
    if(Number(request.headers.get('Content-Length')||0)>max)return tooLarge();
    const reader=request.body?.getReader(),chunks:Uint8Array[]=[];let size=0;
    if(reader)while(true){const part=await reader.read();if(part.done)break;size+=part.value.byteLength;
      if(size>max){await reader.cancel();return tooLarge();}chunks.push(part.value);}
    const bytes=new Uint8Array(size);let offset=0;for(const chunk of chunks){bytes.set(chunk,offset);offset+=chunk.byteLength;}body=bytes.buffer;
  }else body=hasBody?await request.arrayBuffer():undefined;

  const forwardCancellation = creditWait || backloggdUpload || browseWindow;
  let res: Response;
  try {
    res = await fetch(backendUrl, {
      method: request.method,
      headers: forwardHeaders,
      body,
      ...(forwardCancellation ? {signal: request.signal} : {}),
      // Some backend routes (e.g. image serving) 3xx-redirect straight to a
      // third-party host (TMDB) when nothing is locally cached. Following
      // that here would make this dev-server process itself open the
      // outbound connection instead of the browser - if that connection
      // has trouble (flaky network, TLS/SNI issues), it throws an unhandled
      // error that took down the whole page. Passing the redirect straight
      // through lets the browser fetch it directly, the same as any other
      // cross-origin redirect, and fail gracefully (e.g. a broken <img>)
      // instead of crashing the SSR request.
      redirect: "manual",
    });
  } catch (e) {
    if (forwardCancellation && request.signal.aborted) return new Response(null, {status: 499});
    console.error(`Proxy request to /${path} failed (${e instanceof Error ? e.name : 'unknown error'})`);
    return new Response(null, { status: 502 });
  }

  if (res.status >= 300 && res.status < 400) {
    void res.body?.cancel().catch(() => {});
    const location = res.headers.get("Location");
    if (location) {
      let allowed = false;
      try {
        const target = new URL(location);
        allowed = target.protocol === 'https:' && !target.username && !target.password && ALLOWED_REDIRECT_HOSTS.has(target.hostname);
      } catch {
        // Relative or otherwise unparseable Location - not one of ours, reject below.
      }
      if (!allowed) {
        console.error('Proxy refused to forward an unexpected redirect');
        return new Response(null, { status: 502 });
      }
      const redirectHeaders: Record<string, string> = { Location: location };
      const redirectCc = res.headers.get("Cache-Control");
      if (redirectCc) redirectHeaders["Cache-Control"] = redirectCc;
      return new Response(null, { status: res.status, headers: redirectHeaders });
    }
  }

  const responseHeaders = new Headers();
  const resCt = res.headers.get("Content-Type");
  if (resCt) {
    const cleanCt = resCt.toLowerCase().trim();
    if (cleanCt === "video/x-matroska" || cleanCt === "video/mkv") {
      responseHeaders.set("Content-Type", "video/webm");
    } else {
      responseHeaders.set("Content-Type", resCt);
    }
  }

  // Forward streaming, download and caching headers
  for (const h of ["Content-Range", "Accept-Ranges", "Content-Length", "Content-Disposition", "Cache-Control", "ETag", "Last-Modified", "Retry-After", "Vary", "X-Accel-Buffering"]) {
    const v = res.headers.get(h);
    if (v) responseHeaders.set(h, v);
  }

  if (path === 'sharing/image' && request.method === 'GET' && res.status === 200 && resCt === 'image/jpeg'
      && !res.headers.has('Set-Cookie') && !request.headers.has('Cookie') && !request.headers.has('Authorization')
      && !forwardHeaders.has('Authorization') && !forwardHeaders.has('X-Api-Key')
      && searchParams.getAll('path').length === 1 && searchParams.getAll('v').length <= 1
      && [...searchParams.keys()].every(key => key === 'path' || key === 'v')
      && /^\/(?:title|games)\/[1-9]\d{0,9}\/?$/.test(searchParams.get('path') ?? '')) {
    responseHeaders.set('Cloudflare-CDN-Cache-Control', 'public, s-maxage=86400');
  }

  if (request.method === 'HEAD' || res.status === 204 || res.status === 304) {
    void res.body?.cancel().catch(() => {});
    return new Response(null, { status: res.status, headers: responseHeaders });
  }
  return new Response(res.body, { status: res.status, headers: responseHeaders });
}

export const GET: APIRoute = (ctx) => handle(ctx);
export const HEAD: APIRoute = (ctx) => handle(ctx);
export const POST: APIRoute = (ctx) => handle(ctx);
export const PUT: APIRoute = (ctx) => handle(ctx);
export const PATCH: APIRoute = (ctx) => handle(ctx);
export const DELETE: APIRoute = (ctx) => handle(ctx);
