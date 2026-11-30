# AnyList read-model migration

Beta design record. Phase 1 is in progress. Entries marked proposed need a scope decision. All implementation and publication run on the current VPS. Existing sessions, access settings, appearance, interactions and canonical identities remain part of every milestone's acceptance criteria.

| Phase | Required reference | Exit |
| --- | --- | --- |
| 1. Define boundaries and hand off | [1.1 Route decisions](1.1-routes.md), [1.2 Refresh rules](1.2-refresh.md), [1.3 Acceptance](1.3-acceptance.md) | Owner approves coverage, route-and-method dispositions, field policies, budgets and milestones. |
| 2. Migrate on beta using the local catalogue | [2.1 Foundation and 2.2 movie detail](2.2-movies.md), [2.3 Series](2.3-series.md), [2.4 Games](2.4-games.md), [2.5 Browse and search](2.5-discovery.md), [2.6 Profile](2.6-profile.md), [2.7 Home and delivery](2.7-home.md) | Close each technical step with its own evidence. Each visually inspectable page needs the owner's deployed-beta sign-off. Movies, series, games first. Remaining milestone numbers identify work packages; their execution order is open. |
| 3. Populate eligible titles and hand over to continuous updates | [3.1 Ingestion and cutover](3.1-ingestion.md) | Eligible never-visited titles render locally and the updater catches changes during and after import. |

Use each milestone file independently. The route inventory identifies the owning milestone. Expand a package into numbered child steps before implementation.
