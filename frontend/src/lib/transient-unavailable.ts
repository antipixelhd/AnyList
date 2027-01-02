const TRANSIENT_HTML = `<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="robots" content="noindex, nofollow">
  <meta name="color-scheme" content="dark">
  <meta http-equiv="refresh" content="3">
  <title>AnyList — Reconnecting</title>
  <style>
    * { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
    html, body {
      margin: 0;
      min-height: 100%;
      background: #0b0d12;
      color: #f3f5f9;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Inter, Roboto, sans-serif;
    }
    body { display: grid; place-items: center; padding: 24px; }
    main {
      width: 100%;
      max-width: 420px;
      background: #121620;
      border: 1px solid rgba(255, 255, 255, 0.08);
      border-radius: 14px;
      padding: 28px;
      text-align: center;
    }
    h1 { margin: 0 0 8px; font-size: 20px; font-weight: 600; }
    p { margin: 0; font-size: 14px; line-height: 1.5; color: #9aa4b8; }
  </style>
</head>
<body>
  <main>
    <h1>AnyList is starting up</h1>
    <p>Reconnecting automatically in a moment…</p>
  </main>
</body>
</html>`;

export function isAuthRejectedError(err: unknown): boolean {
  return err instanceof Error && /^API 401\b/.test(err.message);
}

export function transientUnavailableResponse(
  request: Request,
  pathname: string,
  securityHeaders: Record<string, string> = {},
): Response {
  const baseHeaders: Record<string, string> = {
    ...securityHeaders,
    "Retry-After": "5",
    "Cache-Control": "no-store",
    "Cloudflare-CDN-Cache-Control": "no-store",
  };
  const accept = request.headers.get("Accept") || "";
  if (pathname.startsWith("/api/") || accept.includes("application/json")) {
    return new Response(
      JSON.stringify({ detail: "Service temporarily unavailable. Please retry shortly." }),
      { status: 503, headers: { ...baseHeaders, "Content-Type": "application/json; charset=utf-8" } },
    );
  }
  if (
    request.headers.get("X-Anylist-Profile-Panel") === "1" ||
    request.headers.get("X-Contributor-Panel") === "1" ||
    pathname.startsWith("/partials/")
  ) {
    return new Response("Service temporarily unavailable", {
      status: 503,
      headers: { ...baseHeaders, "Content-Type": "text/plain; charset=utf-8" },
    });
  }
  return new Response(TRANSIENT_HTML, {
    status: 503,
    headers: { ...baseHeaders, "Content-Type": "text/html; charset=utf-8" },
  });
}
