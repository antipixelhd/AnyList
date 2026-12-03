# AnyList read-model migration

The owner approved the Phase 1 handoff. Implementation can begin on beta with the [pre-migration baseline](1.3-acceptance.md), followed by [2.1 Foundation](2.2-movies.md). Resolve measurement-dependent choices in their owning milestone. All implementation and publication run on the current VPS. Existing sessions, access settings, appearance, interactions and canonical identities remain part of every milestone's acceptance criteria.

Resume from the latest checkpoint in the [progress log](PROGRESS.md).

## Goal

Maximize the number of concurrent active users the current VPS can support at the agreed responsiveness, reliability, correctness and privacy thresholds. Use the [capacity criteria](1.3-acceptance.md) to compare successful journeys per second and the highest usable concurrency. Treat the 3× throughput target as a minimum. Consider changes to both delivery and API design when they reduce total work for the same user journey.

Minimize the total work for a settled warm journey across the initial page, normal tab changes, repeat visits and direct links. Prepare or reuse local data by default. Keep a live operation only when the journey needs current authority, an explicit action, missing or due data, or a separately measured payload trade-off. Account for every remaining request and SQL statement before opening a gate, including refresh admission, and assign each accepted follow-up to a milestone.

Keep the initial payload focused on the first view and availability of other sections. Aim for one data request on first open of an optional section and reuse its results on return. Measure before bundling its rows with the initial page.

Target one SQL statement for the complete settled, authorized Games Overview read, including the regional quote and any required viewer overlay. [2.7.8](2.7-home.md#278-one-statement-games-overview) owns that delivery target. Measure the full browser journey separately, including session validation and due work.

| Phase | Required reference | Exit |
| --- | --- | --- |
| 1. Define boundaries and hand off | [1.1 Route decisions](1.1-routes.md), [1.2 Refresh rules](1.2-refresh.md), [1.3 Acceptance](1.3-acceptance.md) | Owner approves coverage, route-and-method dispositions, field policies, budgets and milestones. |
| 2. Migrate on beta using the local catalogue | [2.1 Foundation and 2.2 movie detail](2.2-movies.md), [2.3 Series](2.3-series.md), [2.4 Games](2.4-games.md), [2.5 Browse and search](2.5-discovery.md), [2.6 Profile](2.6-profile.md), [2.7 Home and delivery](2.7-home.md), [2.8 People and studios](2.8-contributors.md), [2.9 Integrated verification and capacity](2.9-verification.md), [2.10 Site-wide visual verification and fixes](2.10-visual-verification.md) | Close each technical step with its own evidence. Each visually inspectable page needs the owner's deployed-beta sign-off. Movies, series, games first. Qualify the integrated system in 2.9, then fix visual gaps across AnyList and obtain final Phase 2 sign-off in 2.10. |
| 3. Populate eligible titles and hand over to continuous updates | [3.1 Ingestion and cutover](3.1-ingestion.md), [3.2 Provider changes](3.2-changes.md), [3.3 Catalogue comparison](3.3-comparison.md), [3.4 Search after ingestion](3.4-search.md) | Eligible cold pages build from local source records on demand and the updater catches changes during and after import. A title-level coverage report informs the choice of primary index and the search delivery review. |
| 4. People and studio statistics | After ingestion, count appearances in relevant works and consider scores weighted by the works involved. | Define metrics at that milestone. |
| 5. Optional image delivery study | Deferred until earlier phases demonstrate the benefits on beta | Decide then whether to investigate image-byte caching, mobile/desktop resolutions and WebP. This plan covers metadata and URLs only. |

Use each milestone file independently. The route inventory identifies the owning milestone. Expand a package into numbered child steps before implementation.

Apply the [shared delivery rules](1.1-routes.md#delivery-for-page-milestones) across page milestones. Every milestone requiring manual verification uses the [Sol loop and owner sign-off](1.3-acceptance.md#manual-verification) before it can close.
