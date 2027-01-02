import test from "node:test";
import assert from "node:assert/strict";
import { isAuthRejectedError, transientUnavailableResponse } from "../src/lib/transient-unavailable.ts";

test("isAuthRejectedError matches only genuine API 401 rejections", () => {
  assert.equal(isAuthRejectedError(new Error("API 401: Unauthorized")), true);
  assert.equal(isAuthRejectedError(new Error("API 401")), true);
  assert.equal(isAuthRejectedError(new Error("API 503: Service Unavailable")), false);
  assert.equal(isAuthRejectedError(new Error("fetch failed: ECONNREFUSED")), false);
  assert.equal(isAuthRejectedError("API 401"), false);
});

test("transientUnavailableResponse returns auto-refresh HTML 503 for page navigations", async () => {
  const req = new Request("https://anylist.win/user/antipixel/stats", {
    headers: { Accept: "text/html" },
  });
  const res = transientUnavailableResponse(req, "/user/antipixel/stats", { "X-Frame-Options": "DENY" });
  assert.equal(res.status, 503);
  assert.equal(res.headers.get("Retry-After"), "5");
  assert.equal(res.headers.get("Cache-Control"), "no-store");
  assert.equal(res.headers.get("Cloudflare-CDN-Cache-Control"), "no-store");
  assert.equal(res.headers.get("X-Frame-Options"), "DENY");
  assert.match(res.headers.get("Content-Type") || "", /text\/html/);
  const body = await res.text();
  assert.match(body, /http-equiv="refresh"/);
});

test("transientUnavailableResponse returns JSON 503 for API calls and plain 503 for panel requests", async () => {
  const apiReq = new Request("https://anylist.win/api/proxy/auth/me", {
    headers: { Accept: "application/json" },
  });
  const apiRes = transientUnavailableResponse(apiReq, "/api/proxy/auth/me");
  assert.equal(apiRes.status, 503);
  assert.match(apiRes.headers.get("Content-Type") || "", /application\/json/);
  assert.deepEqual(await apiRes.json(), {
    detail: "Service temporarily unavailable. Please retry shortly.",
  });

  const panelReq = new Request("https://anylist.win/user/antipixel/stats", {
    headers: { Accept: "text/html", "X-Anylist-Profile-Panel": "1" },
  });
  const panelRes = transientUnavailableResponse(panelReq, "/user/antipixel/stats");
  assert.equal(panelRes.status, 503);
  assert.match(panelRes.headers.get("Content-Type") || "", /text\/plain/);
});
