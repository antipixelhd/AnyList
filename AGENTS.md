# Working rules

Commit changes for completed features, tests, verifications etc, leave specific smaller edits requested by the user open until the user confirms them. Always commit bug fixes.
Push any commits

## Branches and runtime modes

- `main` deploys the public production site at anylist.win using the production build.
- Merge all of `beta` into `main` only when the user explicitly requests the entire beta branch. For requests to ship specific changes (including “get this to main”), start from current `origin/main`, apply only the requested changes, and verify the complete diff against `origin/main` before pushing. If other changes are needed, flag them instead of silently expanding the release.
- `beta` is the persistent staging site. It builds the frontend for production and serves compressed responses so interaction and loading tests resemble main. Do work on beta and push to beta unless the user directs otherwise.
- `development-1` and `development-2` are optional isolated development slots. They use Astro development mode for automatic reloads and source debugging, with disposable databases copied from beta.
- Local 
pm run dev` supports active editing. Use 
pm run build` followed by 
ode scripts/serve.mjs` for production-like frontend verification.

Pushing to `beta` automatically deploys and runs Alembic migrations (`alembic upgrade heads` via `.github/workflows/preview-deploy.yml` and `ops/preview/controller.py`, with an automatic pre-migration `pg_dump` snapshot). Only standalone data backfill scripts outside Alembic need to be run manually on `beta` after deploy (unless dry-run/read-only or an unmerged feature-branch-only task was requested). Leave `main` (production) untouched unless explicitly requested.

## Local environment and worktrees

- Worktree creation runs `scripts/setup_worktree.ps1` automatically on Windows, creating NTFS directory junctions to the main workspace's `.venv`, `frontend/node_modules` (when `frontend/package-lock.json` matches main, otherwise `npm ci`), and `read-sidecar/target`. Run `.venv\Scripts\python.exe` and `npm --prefix frontend ...` directly in the worktree without searching or reinstalling.
- Keep `.env`, `.env.providers`, and `.cloud-runtime` only in the main workspace root (the parent of `git rev-parse --git-common-dir`). In git worktrees, read shared `.env` / `.env.providers` from the main workspace rather than creating local copies.
- Use the repository Python virtualenv (`.venv\Scripts\python.exe` on Windows or `.venv/bin/python` on Unix; if `.venv` is absent in a manual worktree, run `scripts/setup_worktree.ps1` or resolve from the main workspace root) instead of global `python`. Run backend `unittest` commands from `backend/` (for PostgreSQL tests, set `DATABASE_URL=$env:STATISTICS_TEST_DATABASE_URL` when `backend/db.py` is imported).

Avoid cluttering UIs with excessive micro-copy, subtitles, helper text, badges, and tiny metadata. Prefer clean layouts with strong hierarchy, spacing, and obvious controls. If text is not necessary for understanding or action, leave it out.
For UI use subtle motion where possible that stays consistent with the rest of the design language
Do not use outlines for active or focused UI states; use color and background changes instead.
Keep list editor controls on the shared field background during focus and selection, including composite controls.
Disable native touch tap highlights globally; preserve intentional control states and keyboard focus feedback.

Dont prefer bandade fixes but prefer concrete systems that fix the problem or implement the features

For icon hover states do not use a "square box", keep it clean and only have the icon colored
Dont use outlines/borders for a selection/focus state
For mobile/touch do not use a square/rectangular click feedback for buttons

- Audit all stylesheets and CSS cascade order when mounting a component on a different route. Route-scoped CSS (such as `game-list.css` or `app-bar.css`) may be absent or load after `tracker-settings.css` in `tracker.css`, causing missing rules (e.g., mobile-only labels leaking on desktop) or specificity overrides.
- Visually verify UI changes on the real route with the real layout and full stylesheet bundleâ€”never on a stripped-down `/dev` stub that omits `TrackerSettings`, `BaseLayout`, `AppBar`, or body classes. For authenticated routes where local login is unavailable, use signed-in beta browser checks instead of a synthetic standalone page.
- Inspect rendered screenshots critically at desktop and mobile widths for text overflow, zero-gap nav items, overlapping cells, unintended indents, or broken placeholders before declaring done.

## Architecture direction

- Prioritize the next interaction: metadata, user state, primary poster and background first; detail portraits and character art next; optional galleries on demand.
- Keep optimistic state shared and stable. Background enrichment should preserve pending writes, selected artwork, and already usable content.
- Reuse canonical image identities, responsive URLs, and decoded images across views; prefer native browser image caching.
- Load extra gallery images only when exposed or selected. Optional disk caching should stay bounded and favor primary images over extras.
- Preserve complete domain data while rendering large collections progressively. Display limits should not become storage limits.
- Keep reads focused, share concurrent requests, and reuse cached enrichment. Bound expensive work and keep it off the event loop on the shared VPS.
- Make page initialization repeat-safe and clean up observers, timers, and requests when views change. Keep private caches scoped to the viewer.
- Share browser-locale date/time formatting; keep calendar dates zone-free, timestamps local, and API/input values ISO.
- Measure real bottlenecks before adding complexity; preserve correctness and distinguish preview lab results from production performance.

## Search and results performance

- Keep profile list DOM rendering windowed. When a complete authorized list fits the measured row and byte budget, reuse its display rows and filter operands in the browser so scrolling and filtering need no extra list reads. Keep bounded server windows for larger or unsupported lists and load images only as needed. Measure first paint, compressed bytes, and total work through scroll and filter interactions.

- Read and apply [search-results-performance](.agents/skills/search-results-performance/SKILL.md) when changing retrieval, ranking, filtering, pagination, caching, enrichment or result loading; adding result features; improving search/results performance; or modifying their benchmarks. This includes browse, timelines, people and studios, and future media types.
- Reject known exclusions before provider fan-out, share valid metadata components, and reuse policy-specific eligibility summaries. Avoid transferring full credit payloads when warm eligibility is already known; evidence-header reads are the current approach. Keep unknown evidence distinct from a verified negative, and private viewer state separate from shared metadata.
- Run the existing `scripts/benchmark_search.py` for affected cases before and after covered implementation changes. Compare result correctness, SQL statements/payload cost and provider requests as well as latency; use the skill's benchmark reference for scope and interpretation.
- Label/style-only edits and toggles that merely reuse existing parameters without changing requests, state lifetime or loading behavior do not require the full performance workflow. New result features still invoke the skill; use focused checks when their risk is small. Expand to the full matrix when cross-category risk warrants it. Current cache designs and budgets are starting points, not constraints on better performance; assess latency, resource use and intended result behavior together.

## Reload and first-paint stability

- Verify startup changes on the actual authenticated details and profile pages. Record the first reload from a nonzero scroll position, repeated reloads, cold/warm font caches, mobile/desktop, and back/forward. A standalone fixture or a reload at the top does not establish that the page is stable.
- Keep native reload restoration enabled on the outgoing idle document; switching it only in the incoming head misses the first reload. Let Astro own scroll restoration during route preparation and history traversal, then return to native mode on page-load completion.
- Initial list-tab alignment applies to new visits only. Neither inline initializers nor after-swap handlers may override reload/back/forward positions.
- Preload primary body/navigation fonts through the shared layout component. Do not gate essential font weights on route names or opt-in page props. Measure rendered text dimensions as well as computed font size: fallback font swaps can look like a size change and alter layout.
- Render changed components in a real page before declaring success; a successful build alone does not catch runtime template errors such as unsupported icon names. Do not hide the whole page to mask initialization or restoration errors.

## Start with the task

Read only the source files and documentation needed for the requested change.
No phase or historical document is mandatory reading.

Optional references:
- docs/agents/BACKEND.md: backend structure and important behavior.
- docs/agents/FRONTEND-STYLES.md: shared styles and layout conventions.

## Frontend verification

For frontend behavior, layout, navigation, loading, accessibility, or performance-sensitive changes, use the repeatable real-route runner described in `.agents/skills/frontend-verification/SKILL.md`.
Run 
ode scripts/verify_frontend.mjs --dry-run --family <family>` while planning. For an authenticated route, use an isolated signed-in `agent-browser` session and pass its CDP file to the runner. Do not create a one-off browser harness or commit the generated `.venv` reports and screenshots.

## Operator health

The admin-only `GET /admin/health` endpoint is the canonical machine-readable
operator snapshot. It returns a versioned report with an overall `healthy`,
`degraded`, or `critical` state plus bounded database, migration, data-health,
runtime, sync-job, disk, and deployment checks. Use it when diagnosing a
change or verifying a deployment. The human view is `/admin/health`.

## VPS mirror code
- Tracked VPS mirror implementations, systemd templates, tests, and deployment notes live in [ops/vps-mirrors/](ops/vps-mirrors/). Keep secrets, provider data, databases, and runtime artifacts on the VPS only.
- **Shared mirror, isolated consumers:** A single VPS mirror, IGDB webhook inbox, and feed publisher (`/opt/anylist-delivery/current`, `/var/lib/anylist-delivery`) serves both `beta` and `main` read-only, while each deployment maintains its own consumer timers, PostgreSQL cursors/holds (`mirror_delivery`, `mirror_holds`), link index, and IGDB impact ledger.
- **Cross-deployment compatibility:** Because `beta` and `main` read the same published feeds, any change to feed contracts, record formats, publisher output, or mirror delivery migrations can break whichever deployment has not been updated yet. Keep feed changes backward-compatible or deploy the updated consumer to **every active subscribing deployment (`beta` and `main`)** before switching the shared publisher to emit new fields/formats—and never copy or share per-deployment cursors, holds, impact ledgers, or numeric entity IDs across deployments. App deploys do not update `/opt/anylist-delivery/current` or systemd units automatically.

## VPS access
- Do not search `.env` or `~/.ssh/config` for VPS SSH details. From the main workspace root (the parent of `git rev-parse --git-common-dir`), use `<main>\.cloud-runtime\mapssh.py` (via `.venv\Scripts\python.exe`) or SSH config `<main>\..\oracle vps access\config` (hosts `oracle-stremio-admin` / `oracle-stremio-codex`). Keep all VPS credentials, keys, and `.cloud-runtime` out of Git and logs.

## Testing
For signed-in beta browser checks, use `ANYLIST_BETA_TEST_EMAIL` and
`ANYLIST_BETA_TEST_PASSWORD` from the local `.env` in an isolated browser.
Keep the credentials out of Git and logs.

Tests and DB benchmarks use a separate disposable PostgreSQL database (`anylist_test...`).
Remove disposable databases and their data directories after testing, including
failed runs once diagnostics are complete. Keep results and replay inputs separately.
You may retain a test database for repeated use across multiple runs. Remove it
after the last planned use.
If `STATISTICS_TEST_DATABASE_URL` is unset, spin up an ephemeral local Docker `postgres:16`
container (and remove it afterward) rather than skipping PostgreSQL tests or benchmarks.
Never point tests or benchmarks at preview, `beta`, or production data.
Keep `.env.providers` and `.cloud-runtime` out of Git and logs;
server metadata keys are private environment defaults, not database seed data.

Use existing neighbouring tests as the primary guide: backend tests use Python
`unittest`, including `IsolatedAsyncioTestCase`; frontend tests use 
ode:test`.

## Images

- When adding or launching detail pages for new media or entities (including games and books), extend the custom share-link metadata and preview images, with anonymous crawler coverage and the appropriate privacy checks.
- Send public images straight to the provider CDN. Use our server only when it is needed.
- Keep browser caching enabled for public images. Keep private data private.
- Reuse the same image URL and decoded image. Do not download a second size just to warm an editor.
- Show one small artwork preview quickly. Load extra gallery images only when needed.
- Reveal the right image when it is ready. Never flash the previous entry's background.
- Check real requests and repeat entry switches before calling image work done.

