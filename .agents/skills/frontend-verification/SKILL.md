---
name: frontend-verification
description: Repeatable real-route frontend verification for AnyList. Use for frontend behavior, layout, loading, navigation, accessibility, and performance-sensitive changes.
---

# Frontend verification

Use the repository runner instead of inventing a one-off browser harness.

Keep an agent-quality receipt for every run. Record the origin, route, auth
state, viewport, bundle, result JSON, screenshot paths, and cleanup status. A
dry-run is a plan and cannot be reported as visual verification.

## Planning and dry-run

From the repository root, inspect the available route plan without opening a
browser:

```powershell
node scripts/verify_frontend.mjs --dry-run --family browse
```

The runner writes a JSON plan to `.venv/frontend-verification.json`.

## Real-route verification

Use an isolated `agent-browser` session that is already signed in when the
route requires authentication. The runner never receives credentials and never
starts the app or changes application data.

```powershell
agent-browser --session anylist-verify open about:blank
agent-browser --session anylist-verify get cdp-url > .venv/frontend-verify-cdp.txt
$env:ANYLIST_VERIFY_ORIGIN = 'https://beta.anylist.win'
$env:ANYLIST_VERIFY_PROFILE_PATH = '/user/<known-test-profile>'
node scripts/verify_frontend.mjs --family profile --cdp-file .venv/frontend-verify-cdp.txt
```

Use `--url /path` for a one-off route. Use `--widths 1440x900,390x844` to
override the default desktop/mobile pair. Use `--family all` only for broad
changes. Results and screenshots are written under `.venv/` and must not be
committed.

If the browser, CDP file, route, or built server fails, preserve the original error,
repair the documented setup, and retry the same route. If it remains blocked,
report the route as unverified. Do not switch to a `/dev` fixture or a stripped
down component page to turn a failed real-route check into a pass. Close the
isolated session and stop any server started by the run after collecting the
artifacts.

Keep the first failure and the retry result together in the receipt. The retry
must use the same route, authentication state, and viewport set so a setup fix
does not silently change the test.

## What it checks

Each route and viewport produces a screenshot and machine-readable result. The
runner checks document readiness, horizontal overflow, broken images, duplicate
element IDs, font readiness, JavaScript errors, and failed network requests.
It does not assert route-specific copy or brittle pixel values. Add focused
unit or route-family checks when a change needs stronger semantic coverage.

For profile restoration and nonzero-scroll behavior, retain the specialized
`scripts/verify_profile_snapshot_styles.mjs` regression. This universal runner
complements it by covering arbitrary real routes with one stable protocol.
