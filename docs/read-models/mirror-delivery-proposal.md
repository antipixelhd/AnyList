# Independent delivery of mirror updates

Status on 2027-01-01. Beta runs nine subscriptions from seven private
snapshots. The [operator runbook](../../ops/vps-mirrors/delivery/README.md)
defines the implemented scope, installation, verification and rollback.
The full production cutover remains gated. The design below describes the
target, including requirements beyond the installed scopes.

## Beta evidence

- The socket-backed receiver and local processor now run separately from
  beta's checkout and virtual environment. The missing public callback route
  was restored. Forty inactive owned subscriptions were reactivated, reaching
  69 of 69 active. Three real callbacks arrived during a beta backend deploy
  outage and the queue subsequently drained. The interval between the last
  December 29 receipt at 21:13 UTC and January 1 resumption at 14:39 UTC
  remains unverified for deletions and intermediate edits. A one-time scan
  recovered 51,526 current observations, including 29,903 games, plus five
  reference checksum inventories. Replay queued 51,435 observations, matched
  73, preserved 13 newer or blocked records and deferred five live keys.
  All 51,435 queued observations reached the overlay. Of 29,818 recovered
  games, 245 did not cause an impact because the effective projection was
  unchanged. A targeted recheck of those same unblocked revisions brought
  the beta acknowledgement count to 29,818. The impact queue drained to zero.
  The source scan, replay and temporary catch-up job have stopped. Two referenced screenshots were absent from the source
  response. The inbox previously trimmed its short arrival log by revision
  distance, which aged out older callback timestamps during this replay.
  The original gap boundaries were saved separately. Retention now counts
  actual callbacks. Keep the original mirror and inbox for investigation.
- The initial IGDB link index matched both directions of the existing links
  and apps tables. The initial gallery import changed 13 games. Direct Steam
  conflicts stayed on hold. The edition importer retained uncertain parents.
  The initial 198,117 TMDB facts produced no changes. Of 535,848 TVDB records,
  150 filled missing descriptions. No existing descriptions were replaced.
- Independent admission selected the same 1,328 candidate keys as the old
  worker. The first run preserved 1,325 games and held three conflicting
  parents. Seven subsequent new games had matching local identities and
  active title search rows. The 1,246 bundle records produced 1,220 matches,
  two protected records and 24 outside the local catalogue.
- Snapshot compaction keeps the last sequence per provider key. Gaps between
  surviving sequences are expected. Every generation contains a complete
  inventory including suspension markers. The consumer checks the manifest,
  checksum, header, inventory count, high-water mark and rollback fence.
  New grants still need source-specific acquisition and retention review.
- The January 1 comparison left 215 importer holds (179 missing edition
  parents, four disputed edition parents, three disputed admission parents,
  26 aliases and three Steam bindings). The earlier impact worker separately
  reported 12 identity and 79 parent holds. These are counts of decisions,
  not distinct games. Keep both review queues and their underlying evidence.
- The next review verified all three disputed admission parents and all
  26 gallery aliases. Another 150 missing edition parents were outside the
  supported scope. The remaining 35 decisions were 28 missing parents, four
  edition disagreements and three Steam bindings. Recheck these counts after
  gap replay. The impact worker separately archived 91 decisions. Beta reads
  shared evidence through a read-only mount and owns a private receipt ledger.
- The 89,230-film subscription preserved every existing beta movie. Generation
  one matched 27,585 projection receipts and deferred to 61,645 newer local
  observations. An isolated read-only main inventory found 82,543 existing
  movies, 6,668 candidate new movies with 224,541 normalized credits, and 19
  occupied IMDb identities. This is a preflight, not a production write test.
- The independent comparison found 89,933 beta-only keys and 4,480 main-only
  keys. Of the shared keys, 4,235 used different local IDs. Some owners map
  to multiple owners on the other side (612 on beta and 3,004 on main).
  Never merge them automatically. The candidate movie graphs account for
  70,390 of 71,624 missing TMDB people and 3,090 of 3,151 missing companies.
  After gap replay the January 1 game comparison found 763 root candidates
  and 72 children with existing main parents. Three game keys lacked
  admission evidence. Of 290 missing Steam bindings, 68 had matching
  evidence after potential admission and two had existing main owners.
  The other 220 need source verification. These counts describe the
  sampled generation, not an instruction to copy bindings.
- At catch-up beta had 29 missing edition parents (28 without platform
  evidence), three disputed game classes and three contested Steam bindings.
  Leave these decisions quarantined. No automatic remapping is authorized.
- With operator authorization the production copier timer was stopped and
  disabled on January 1. Its December 22 checkpoint was preserved. No new
  production subscription was enabled. The feed generation fences the
  single-host publisher. Provider acquisition still needs independent review.

## What broke

The [handoff plan](3.1-ingestion.md#environment-policy-and-updater-handover)
already calls for independent consumers. Its earlier storage section kept even
implementation code outside Git. [VPS mirrors](../../ops/vps-mirrors/README.md)
now tracks selected collectors, tests and units, while [production operations](../../ops/production/README.md#catalogue-sync-on-the-vps)
ships patches to an independently installed sync script. The application deploy
does not install those patches. Track executable code in Git going forward.
Keep provider material, credentials and runtime state private on the VPS.

On January 1 both app processes had LOCAL_IGDB_AVAILABLE enabled. The installed
15-minute production sync still joined identities on beta entity IDs. It lacked
the tracked identity preflight and failed with an identity namespace/kind
mismatch. The saved checkpoint was last written December 22. These observations
show deployment drift, without establishing how the divergence happened.

A read-only comparison of the next 25,000 beta identity rows found 19,697
without a matching numeric entity ID on main, 66 with a different kind, and
41 with the same kind but the provider key already bound to another main ID.
Counts are per input row at inspection time. Missing IDs may be normal lag.
The comparison does not establish that any particular row was corrupted.
Filtering kinds and advancing the cursor still risks wrong same-kind updates
and losing unresolved rows. Earlier entity batches can commit before the
identity stage fails. Audit already applied fields, links and references too.

## Decision

Use one collector per authorized source scope and one optional importer per
deployment. Keep each app serving its own database. A shared writable catalogue
couples releases, private state and schema changes. Independent upstream crawls
duplicate quotas and create divergent evidence. A live mirror API on the page
read path would add an availability dependency. Start with a private immutable
file feed on this host. A later authenticated transport can serve the same
contract to authorized remote deployments.

Keep three settings independent, outside cloned databases.

- Acquisition ownership controls which worker may poll or accept webhooks.
  Fence dispatch (including queued work) and journal commits with a lease and
  increasing ownership generation. Transfer pending work and source cursors.
  Persist incoming changes before acknowledging them. Overlap webhook receivers
  with deduplication during handover and rollback. Test stale workers, restored
  deployments and missed deliveries, with only one active poller.
- Feed subscription controls which sources a deployment imports. Default off.
  Restrict the importer to read-only access to its approved feed and write
  access to its own database. Enforce source licenses and scope at publication
  and delivery. Never include account data, provider secrets or local overrides.
- Read policy controls local-only or remote-capable requests. [Local authority](../../backend/core/local_authority.py)
  currently guards IGDB with a scoped import exception. Preserve that behavior.
  An outage must not silently enable remote calls. Exclude subscribed sources
  from duplicate scheduled acquisition without suppressing authorized on-demand reads.

## Delivery contract

1. Publish a consistent bootstrap snapshot with a high-water mark, then bounded
   immutable batches. Include source, scope, contract version, generation,
   contiguous sequence, checksum and counts. Write and sync data before atomically
   exposing the manifest. Retain the previous manifest on failure. Only the
   fenced publisher may update the feed. Keep provider cursors separate from
   delivery sequences. Advance capture only after durable publication, with
   deterministic deduplication on retry.
2. Carry typed provider keys, operation, provenance, source revision, observation
   time, field coverage and typed dependency references. Never export local
   primary keys as identities. Include only verified cross-references. Handle
   partial updates field by field. Absence from a partial response never deletes
   data. A verified withdrawal retires only that source's contribution.
3. Each consumer verifies schema, checksum, ordering and scope before applying.
   Stop that stream on gaps, unsupported schema or corrupt batches. In one local
   transaction lock the stream checkpoint, recheck its predecessor, resolve
   dependencies locally, write accepted records or durable holds, and advance
   the checkpoint. Bound batch sizes and retry transient failures without
   acknowledging them. Commit invalidation work durably with writes.
4. Reuse [catalogue validation and merge rules](../../backend/core/catalogue.py)
   under the catalogue write lock. Preflight all keys without mutations before
   calling any reconciliation helper. In particular, person and organization
   upserts can merge aliases before detecting disagreement. Roll back the
   record's savepoint before writing a hold if any later check fails.
   Resolve by namespace and external ID
   with kind validation. Allocate new local IDs only for unambiguous records.
   Preserve protected fields, reviewed mappings and private state. Translate
   every edge including credits and character links. Rebuild derived search
   rows locally. A conflicting identity must not modify either candidate.
5. Hold conflicts or missing dependencies with reason, typed keys, source
   version and enough permitted evidence to retry independently of feed expiry.
   Retry on new evidence or operator resolution. Recheck current mappings and
   per-field versions so stale retries cannot undo newer writes or withdrawals.
   Retain deduplication and withdrawal markers across replay. Report holds
   separately from delivered progress. Expire restricted evidence on schedule
   and require reacquisition where permitted.
6. Cap history by age and disk budget. Keep a recoverable baseline, recent
   changes, compact inventories for deletion detection and outstanding holds.
   Rebootstrap a lagging deployment from a verified snapshot and its cursor
   when history expires. Stage and reconcile it without replacing the private
   database. An offline beta never blocks main.

## Rollout and acceptance

- First, with production authorization, pause the unsafe copier while preserving
  acquisition and evidence. Save its checkpoint and a recoverable backup.
  Reconcile each table by provider identities and provenance, including
  same-kind conflicts, skipped updates and dependencies. A journal beginning
  today cannot reconstruct earlier gaps. Inventory beta-only public data and
  backfill missing eligible facts through the same importer. Keep ambiguous
  cases for review. Do not fast-forward or resume ID-based copying.
- Track the full installed workers, schema, config examples, service and timer
  definitions, tests, installation, health checks and rollback under
  [ops/vps-mirrors](../../ops/vps-mirrors/README.md). Keep reusable importer
  logic and migrations in the app. Replace patch chains with reviewed source.
  Publish versioned artifacts, compare installed hashes with the release
  manifest and alert on drift. Monitor successful checkpoint progress, gaps,
  backlog age, conflicts, holds, disk use and failed runs in operator health.
  Distinguish an idle healthy feed from repeated skipped runs.
- Inventory the separate [IGDB links service](../../ops/production/anylist-igdb-links.service).
  It builds an edition index using beta's runtime and publishes Steam bindings
  to production. Move the build to the independent publisher and version the
  index alongside its source generation. Preserve the local SQLite contract
  for Backloggd and resolve Steam bindings locally. Verify both with beta
  unavailable before retiring that service.
- Pilot one narrow IGDB field group using the existing inbox. Prove the same
  feed against two disposable databases with deliberately different ID layouts.
  Include equal-number wrong-kind and same-kind collisions, conflicting keys,
  out-of-order dependencies, duplicate delivery, interrupted commits, stale
  retries after withdrawal, schema skew, offline catch-up and expired history.
  Require unchanged private state and protected fields, zero wrong links,
  repeatable replay and accounting for every input as applied, stale or held.
- Compare without writes on beta, then enable only the pilot's local writer
  after disabling competing writers for that scope. Shadow main separately
  with authorization. Verify coverage, lag, provider calls, resource budgets,
  and rollback before enabling each source. Roll back by stopping that consumer,
  keeping the last usable catalogue and replaying from a known good boundary
  with a compatible release. Repair committed errors from verified evidence
  or backup. Retire old workers and redundant data only after reconciliation.

## Beta hold investigation, 2027-01-01

These are separate populations. A subscription hold means a deployment could
not apply a record. A difference between catalogues can also be expected when
an entry is outside policy or a deployment has never received a feed.
Recheck identities at cutover. Counts below describe the observed generations.

| Beta review queue | Count | Evidence needed before release |
| --- | ---: | --- |
| Missing edition parent | 28 | Capture has no platforms, ports or release dates. Thirteen have covers. Keep as unknown until eligibility is documented. |
| Missing edition parent | 1 | New platform and cover evidence exists, but themes are absent. An omitted restriction field cannot be interpreted as an empty list. |
| Conflicting parent | 3 | Local game class differs from the captured expanded edition. No version edge exists. Verify current class and field provenance before adding an edge. |
| Conflicting Steam binding | 3 | Two apps already have another owner. A third game has another app. Require a verified move or withdrawal before reassignment. |

The media publisher now treats verified direct Steam evidence independently
of artwork. An unchanged reference to another store with a missing checksum
cannot certify a Steam identity and no longer vetoes a separately verified one.
At media generation 32 the feed covered 416 beta-only Steam apps. The remaining
two were bundle versions. Keep them out of standalone Steam ownership.

Admission generation 40 covered all 865 beta-only IGDB identities. Exact
checksum-only cover replays accounted for three earlier gaps. Of 40 absent
captured roots with current required fields and a verified cover, 15 also
passed the stricter history checks. Keep the others under review for
membership, omitted fields or versions. Do not clear the shared inbox.

At film generation 1, 6,668 of 6,689 beta-only TMDB movies had candidate graphs.
Nineteen IMDb keys belonged to series on both deployments. Never merge across
kinds. The two remaining titles had no verified details or pending detail
requests. The December 31 inventory marked one as a video, outside film
policy. The other needs a verified detail refresh. The graph comparison also
left 1,234 people, 61 companies and 115 IMDb keys uncovered. These counts do
not establish which should be admitted independently.

All eight beta cursors caught up. Delivery remained degraded on the 35 holds.
The production copier stayed paused with its checkpoint intact. Feed coverage
alone does not establish a safe production replay or recover missed deletions.

### Follow-up on the seven disputed holds

On January 1 a bounded maintenance lookup checked both sides of each IGDB
edition and store reference against the current provider. Steam store titles
independently confirmed the app mappings. A beta transaction replayed the
matching edition and Steam feed records under the catalogue lock. The four
version edges and three binding disputes resolved. No private records moved.

For a new deployment, recheck current ownership and dependent prices and
achievements before changing a binding. Never apply beta entity IDs or use
the historical result as permission to replace a different local owner.
Use the IGDB native pairs below to repeat the checks. The two missing roots
were admitted from direct detail reviews on beta, outside the admissions feed.
Check their presence separately before cutover.

| Reviewed fact | Beta action |
| --- | --- |
| IGDB 363215 → 344753 | Verified the parent from a full detail lookup and a separate restriction query. Added root 344753 and its Steam app 667030. Kept absent themes unknown. |
| IGDB 145082 → 25664, 282260 → 185345, 50443 → 7086 | Repaired provider-owned game classes after confirming expanded editions on both sides. |
| Steam 3188090 → IGDB 378890 | Removed the stale association with 319051, which retained 3943450. |
| Steam 926860 → IGDB 139211 | Corrected the former association with 107842. Preserved the former entity. |
| Steam 336250 → IGDB 53379, 7990 → 5015 | Admitted the missing separate root 53379 before correcting both bindings. |

Of the remaining 28 missing parents, 27 had neither platforms nor release
records in the direct lookup. IGDB 235117 currently lists iOS alone. Keep it
out of the catalogue while awaiting the corresponding mirror evidence.
Search supports unknown platforms and undated titles once present. Automated
root admission still requires a verified platform, content evidence and cover.
A bare first-release timestamp supplies year precision only.

### Upstream platform evidence, announcements and pending links, 2027-01-02

Release `4327f8730f9be087` was installed on beta alongside the opt-in
`anylist-store-platforms.{service,timer}` worker:

- **Storefront platform verification:** `igdb.editions` (gen 46) and
  `igdb.admissions` (gen 47) emitted 25 compact storefront requests (7 missing
  edition parents and 18 announcements). `anylist-store-platforms` verified 20
  without following redirects (2 itch.io links—including *Beer & Plunder*
  `320868`—returned HTTP 302 and remained unverified by design).
- **Admissions and automatic edition wake-up:** Beta admitted 39 games in
  generation 47 (`18` corroborated platformless announcements, `16` Steam,
  `3` Microsoft Store, `1` itch.io, `1` standard IGDB). Five missing edition
  parents (*StickType* `118685`, *Dark Romance: Sleepy Hollow* `181647`,
  *Sable Maze: Sinister Knowledge* `187921`, *Vermillion Watch: Fleshbound*
  `187949`, and *The Death Night Show* `320324`) were admitted and
  automatically woke and linked their 5 waiting edition children on the next
  `editions` pass. *Pigeon: A Love Story* (`235117`) moved to
  `outside_parent_scope` via its confirmed iOS-only review.
- **Health separation:** `mirror_delivery` is now `healthy` across all
  subscriptions (`sequence_lag=0`, `holds=0`, audit `failures=[]`), while the
  remaining `22` platformless edition parents are tracked separately under
  `editions.waiting_platform`. Main remains untouched and its legacy copier
  timer remains inactive.
