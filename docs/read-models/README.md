# AnyList read-model migration

The owner approved the Phase 1 handoff. Implementation can begin on beta with the [pre-migration baseline](1.3-acceptance.md), followed by [2.1 Foundation](2.2-movies.md). Resolve measurement-dependent choices in their owning milestone. All implementation and publication run on the current VPS. Existing sessions, access settings, appearance, interactions and canonical identities remain part of every milestone's acceptance criteria.

Resume from the latest checkpoint in the [progress log](PROGRESS.md).

[3.1.4a provider-specific local authority](3.1-ingestion.md#ingestion-and-cutover) defines the opt-in local read path and preserves remote operation for installations without mirrors.

[Environment policy and updater handover](3.1-ingestion.md#environment-policy-and-updater-handover) covers full catalogues on main and beta and remote-capable development slots.

Provider mirroring runs on beta ahead of the remaining Phase 2 checks. TMDB and TheTVDB records are admitted to AnyList's local catalogue and mapped through their verified typed identities. Resume [2.9.5 capacity qualification](2.9.5-concurrent-capacity.md) after the provider mirrors are populated and cut over. Run [2.10 visual verification](2.10-visual-verification.md) after 2.9 closes.

Performance analysis returns measured request cost, database work, storage, queue lag and user-facing latency to the owner. Those results guide pacing and capacity work without deferring provider ingestion or identity mapping.

Keep the mirror jobs and provider data off GitHub. Run and maintain the mirror implementation on the VPS outside the AnyList checkout. Local testing is allowed. Keep local test copies of mirror code and authorized provider data outside Git. Store only plans, sanitized checks and handoffs for the mirror in the beta repository. [Storage and handoff rules](3.1-ingestion.md#mirror-storage-and-handoff)

## Goal

Maximize the number of concurrent active users the current VPS can support at the agreed responsiveness, reliability, correctness and privacy thresholds. Use the [capacity criteria](1.3-acceptance.md) to compare successful journeys per second and the highest usable concurrency. Treat the 3× throughput target as a minimum. Consider changes to both delivery and API design when they reduce total work for the same user journey.

Minimize the total work for a settled warm journey across the initial page, normal tab changes, repeat visits and direct links. Prepare or reuse local data by default. Keep a live operation only when the journey needs current authority, an explicit action, missing or due data, or a separately measured payload trade-off. Account for every remaining request and SQL statement before opening a gate, including refresh admission, and assign each accepted follow-up to a milestone.

For each viewer-owned field, first check whether the active browser session already holds a value or a verified absence with the right viewer, identity, freshness and coverage. Reuse it across surfaces and seed the existing browser store when an authorized response supplies a missing value. Carry validation in a request the journey already needs where possible. After authorization and cache validation, aim for zero additional reads for covered state. Compare the cost of retaining, validating and updating browser data with selective delivery of misses. Keep shared documents public and keep private browser state scoped to the viewer.

Keep the initial payload focused on the first view and availability of other sections. Aim for one data request on first open of an optional section and reuse its results on return. Measure before bundling its rows with the initial page.

Target one SQL statement for the complete settled, authorized Games Overview read, including the regional quote and any required viewer overlay. [2.7.8](2.7-home.md#278-one-statement-games-overview) owns that delivery target. Measure the full browser journey separately, including session validation and due work.

| Phase | Required reference | Exit |
| --- | --- | --- |
| 1. Define boundaries and hand off | [1.1 Route decisions](1.1-routes.md), [1.2 Refresh rules](1.2-refresh.md), [1.3 Acceptance](1.3-acceptance.md) | Owner approves coverage, route-and-method dispositions, field policies, budgets and milestones. |
| 2. Migrate on beta using the local catalogue | [2.1 Foundation and 2.2 movie detail](2.2-movies.md), [2.3 Series](2.3-series.md), [2.4 Games](2.4-games.md), [2.5 Browse and search](2.5-discovery.md), [2.6 Profile](2.6-profile.md), [2.7 Home and delivery](2.7-home.md), [2.8 People and studios](2.8-contributors.md), [2.9 Integrated verification and capacity](2.9-verification.md), [2.10 Site-wide visual verification and fixes](2.10-visual-verification.md) | Close each technical step with its own evidence. Each visually inspectable page needs the owner's deployed-beta sign-off. Movies, series, games first. Qualify the integrated system in 2.9, then fix visual gaps across AnyList and obtain final Phase 2 sign-off in 2.10. |
| 3. Populate eligible titles and hand over to continuous updates | [3.1 Ingestion and cutover](3.1-ingestion.md), [3.2 Provider changes](3.2-changes.md), [3.3 Catalogue comparison](3.3-comparison.md), [3.4 Search after ingestion](3.4-search.md) | Eligible cold pages build from local TMDB and TheTVDB source records, verified identities map into AnyList, and the updater catches changes during and after import. A title-level coverage report informs discovery index selection. |
| 4. People and studio statistics | After ingestion, count appearances in relevant works and consider scores weighted by the works involved. | Define metrics at that milestone. |
| 5. Image delivery study | [5.1 Background artwork acquisition and caching](#51-background-artwork-acquisition-and-caching), then evaluate image-byte delivery, mobile/desktop renditions and WebP if warranted | Use the Phase 3 mirror results and beta measurements to decide where background artwork acquisition or image-byte caching improves the user experience within the VPS budget. |

Use each milestone file independently. The route inventory identifies the owning milestone. Expand a package into numbered child steps before implementation.

Apply the [shared delivery rules](1.1-routes.md#delivery-for-page-milestones) across page milestones. Every milestone requiring manual verification uses the [Sol loop and owner sign-off](1.3-acceptance.md#manual-verification) before it can close.

## 3.5 Post-cutover provider budgets

> **Deferred:** Moved to [docs/FUTURE-ROADMAP.md](../FUTURE-ROADMAP.md#1-beta--main-environment-bridge-planning-only--deferred-from-read-model-35) as a separate planning-only initiative for a `beta` ↔ `main` environment bridge covering cross-environment provider rate limits and shared diagnostic telemetry. Keep [independent TMDB and TheTVDB pacing](3.1-ingestion.md#provider-request-budgets) until that bridge is designed and approved.

## 5.1 Background artwork acquisition and caching

5.1.1 Start Phase 5 by comparing the [provider mirror inventory](3.1.1-provider-mirror-inventory.md#311-provider-mirror-scope-and-operating-evidence) and its measured coverage with the [existing Games background mapper](../../backend/core/game_background.py). Identify mapper jobs made redundant by complete local data and healthy change feeds. Measure remaining work for mapping, missing fields and reconciliation separately. Keep each job until mirror coverage, outage recovery and foreground parity are verified.

5.1.2 Compare the current demand-driven artwork path with a bounded background worker for approved providers that lack a reliable local source. Evaluate fetching main heroes and posters first, with optional art remaining on demand. Use the existing mapper's durable queue, leases, provider budgets and backoff as the reference. Reuse shared admission where it fits. Measure which jobs can run after ingestion or source change and which should be admitted by explicit demand. Keep a due or missing-art foreground fallback.

5.1.3 Compare a **SteamGridDB mirror limited to one selected main hero per canonical game** with targeted worker acquisition and the [existing demand-driven URL](2.7.8.5-banner-evidence.md#cold-animation-follow-up). Evaluate data availability, access terms, coverage, provider calls, refresh and removal signals. Apply the Phase 3 provider scope approval if a new mirror is proposed. Full galleries and alternate variants remain outside this mirror candidate.

5.1.4 Compare caching only image references with caching the bytes for a bounded set of primary assets. Start from direct CDN delivery and the browser cache, including compact editor artwork. Measure time to usable artwork on cold and repeat visits, provider and VPS transfer, disk usage and eviction, CPU, SQL, write volume, queue delay and recovery under foreground traffic. Include unavailable images, upstream outages and mobile/desktop renditions. Give the owner the comparison and get approval for the chosen scope before introducing scheduled acquisition or changing image-byte delivery. Record the decision even if direct delivery wins.

5.1.5 See the [Phase 5.1 local image storage study](../audits/image-local-storage-study-2026-12-27.md) for measured beta inventory counts, WebP/AVIF benchmark results, and VPS tier budgets.