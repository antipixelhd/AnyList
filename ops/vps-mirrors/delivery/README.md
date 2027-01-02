# Mirror delivery on beta

This release keeps the captures, webhook inbox and evidence on the VPS. It
runs a local publisher separately from the preview checkout. Each deployment
can subscribe with its own PostgreSQL database and index directory. No page
request reads a feed. The production database and its legacy copier have
**not** been cut over. See the [design and incident evidence](../../../docs/read-models/mirror-delivery-proposal.md).

## Scope

| Feed | Subscription | Local write policy |
| --- | --- | --- |
| igdb.media | gallery | Merge verified art on an admitted game, retain usable images and protected fields |
| igdb.media | steam | Bind a unique verified direct app only when both sides are free |
| igdb.media | index | Atomically replace the private Backloggd lookup with the links table |
| igdb.editions | editions | Resolve explicit remake, remaster and expanded edition parents locally |
| igdb.admissions | admissions | Admit new native roots, playable DLC and expansions from eligible observations, including verified platform additions to previously platformless roots. Require a verified root cover or eligible local parent |
| igdb.bundles | bundles | Merge unambiguous store evidence on a member. Never assign the bundle's Steam identity to a member |
| tmdb.films | films | Admit missing verified movies with local contributor, credit and character projection. Hold identity disputes and older local receipts for review |
| tmdb.titles | tmdb | Fill blank, unsourced names or descriptions from verified unexpired details |
| tvdb.titles | tvdb | Fill blank, unsourced names or descriptions from captured title facts |

The admission exporter revisits retained observations independently of the
legacy beta queue. It never removes a shared hold. Availability of a title in
the original capture alone does not grant admission. A captured root with no platforms,
ports or release dates requires a newer complete observation with matching native ID,
name and slug, current field clocks, explicit themes, eligible platforms and a verified
cover. Membership disputes, versions and conflicting historical restrictions stay held.
Omitted optional fields are dropped when reopening a captured original.

### Platform evidence

Deploy the consumer before the publisher. On a host opting in to storefront
checks, run `sudo bash ops/vps-mirrors/delivery/install-store-platforms.sh`
after installing the publisher. Publish editions and admissions, start
`anylist-store-platforms.service`, then republish admissions. The separate
account reads only compact requests for missing edition roots and new
announcements. It has no provider secrets or database access. It checks up to
64 direct references per run, twice daily. Do not follow redirects, infer
ownership from search results, or bind store IDs through this channel.
The importer still requires the current original and cover. Desktop evidence
expires after seven days. The local content-review.json file is optional and
private. Only write a review after a targeted provider check of the game,
restriction, reference and cover against the capture. Missing themes never
become an empty list. A new capture invalidates an old review.

New IGDB roots with unknown platforms need a current identity, summary,
website reference, explicit themes, verified cover and a developer record
pointing back to the same game. No popularity or exact date is required.
Disputed memberships, ports, versions, mobile store evidence and incomplete
references block this route. Subsequent platform evidence can fill the gap
or hide a confirmed mobile-only provisional game without deleting user data.

An otherwise valid edition waiting for platform evidence remains recorded
as waiting_platform. Health exposes this count separately. New local original
identities wake the corresponding children, with a timed retry as a fallback.
Conflicting references and missing eligible originals still degrade health. A locally absent work
is outside the enrichment subscription. The identity cursor revisits new
bindings. A suspended record cancels stale retries and preserves the local
catalogue. A suspension is **not** evidence of removal by the provider.

The existing impact worker still handles changed scalar fields, child moves,
recommendations, collections, restrictions and document rebuilds on beta.
Its impact receipts live in /var/lib/anylist-impact-beta/subscriber.db.
The service mounts the shared inbox read-only. Only the first beta migration
copies legacy acknowledgements, review history and holds. Other destinations
must use a fresh local ledger (`--initialize empty`), their own database name
and lock directory. Never copy a ledger across deployments. A restored source
epoch or missing ledger requires investigation before resuming the service. The separate beta media timer maintains
the binding cache used by the legacy production index job. With all four
media writes delegated it leaves its publication cursors alone. Keep the
receiver, collectors, old binding cache and original mirror in place.

## Install or upgrade on this host

Use a reviewed Linux archive with LF line endings. On Windows export with
`git -c core.autocrlf=false archive --format=tar.gz -o release.tar.gz HEAD backend/core backend/scripts ops/vps-mirrors ops/preview/public_beta.py`.
Use the commit's first 16 hexadecimal characters for RELEASE. Extract in a
private staging directory and run the following from the extracted root.
Never put provider files, keys, payloads, database dumps or inbox rows in Git.

Prerequisites include the existing collector paths in `authorize-beta.sh`,
the live IGDB socket and gateway, `anylist-beta`, Linux Python 3.12 with
SQLite, `uv`, `acl`, the beta deployment with migration
`mt172_mirror_delivery`, and the reviewed TVmaze and public beta gateway
files. The application deployment does **not** update systemd or the
independent code releases. Install the runtime code before subscribing.

```bash
set -euo pipefail
ops=ops/vps-mirrors/delivery
sudo bash "$ops/install-publisher.sh" "$RELEASE"
sources=(igdb.media igdb.editions igdb.admissions igdb.bundles tmdb.titles tmdb.films tvdb.titles)
for source in "${sources[@]}"; do
    sudo bash "$ops/authorize-beta.sh" "$source"
done
# Only on first installation or when receiver code or pins change.
sudo bash "$ops/install-receiver.sh" "$RELEASE"
for source in "${sources[@]}"; do
    sudo systemctl start "anylist-feed@$source.service"
done
```

The receiver installer keeps the socket open, checks unsigned requests
return 401, and tests publisher read access to the inbox. It restores the
previous program on failed activation. Verify that the beta gateway actually
routes `/hooks/igdb/*` to that socket after every gateway change. A successful
health request to the app alone does not prove delivery. The acquisition
health job should report every owned callback active. Do not register a
second independent set of subscriptions.

The publisher uses a dedicated user with no API secrets or preview environment
and no network. ACLs allow traversal and read access to specified SQLite
files and live WAL sidecars. Repeat authorization after a capture replacement
if ACLs changed. The receiver reestablishes sidecar permissions on startup.
The release symlink and systemd configuration are root-owned. The beta importer
has read-only feed access, localhost-only networking and a database name guard.
`MIRROR_STREAMS` defaults off. Keep subscription and acquisition settings out
of cloned databases and independent of `LOCAL_IGDB_AVAILABLE`.

Run a complete read-only comparison for each subscription. The importer
defaults to comparison and prints only counts. Do not supply `--apply`.

```bash
base=/srv/anylist-preview/beta
for stream in admissions gallery steam index editions bundles tmdb tvdb films; do
    sudo systemd-run --pipe --collect --wait --quiet \
        -p User=anylist-beta -p WorkingDirectory="$base/checkout/backend" \
        -p EnvironmentFile=/etc/anylist-preview/beta.env \
        -p ProtectSystem=strict -p IPAddressDeny=any -p IPAddressAllow=localhost \
        -p Nice=15 -p CPUQuota=55% -p MemoryMax=512M -p RuntimeMaxSec=25min \
        --setenv=MIRROR_DATABASE=anylist_preview_beta \
        --setenv=MIRROR_ROOT=/var/lib/anylist-delivery \
        "$base/.venv/bin/python" -B -m scripts.import_mirror "$stream"
done
```

Keep publishers ticking during long comparisons. If a manifest is older than
one hour, refresh its publisher and compare again. Investigate unexpected
changes, losses, holds and every unaccounted row. Compare both directions of
the original index's links and apps on the VPS for a new index format.

```bash
sudo bash "$ops/install-tvdb-lock.sh"
sudo bash "$ops/install-impact.sh"
sudo bash "$ops/install-subscriber.sh"
sudo bash "$ops/install-beta.sh"
sudo bash "$ops/install-audit.sh"
sudo cat /var/lib/anylist-delivery-audit/status.json
sudo systemctl list-timers 'anylist-feed@*' 'anylist-import-beta@*'
sudo systemctl --failed
```

Installation fences the old timers, drains in-flight writes, disables the
beta admission timer and enables the consumer timers. On failure check the
timers immediately, fix the failure and rerun or use the rollback procedure.
The backend reads the environment drop-in on its next ordinary beta deploy.
Check the deployed SHA, actual app subscription, admin health and initial
import completion before declaring a handover successful.

## Verify and recover

* Inspect the admin `/admin/health` check `mirror_delivery`. Expect recent
  publisher and consumer timestamps, zero sequence lag after catch-up,
  matching generations and no audit failures. A heartbeat refresh without
  a generation change is normal on an idle source. Confirm webhook revisions
  actually advance over time. The five-minute audit reports only queue counts
  and ages. A restored clock or a queue stalled for 30 minutes is critical.
  Six hours without a real webhook arrival is a warning. A recovery revision
  does not count as a webhook. Three statement timeouts on one unresolved
  impact epoch trigger the audit even if other records keep advancing. A hold is distinct from
  queued work, and both sets of holds can refer to the same underlying game.
* The audit compares the tracked delivery units, beta config and drop-ins,
  gateway helper, TVmaze guard, aggregate slice, installed code checksums,
  active timers and service results. It does not attest every historical
  collector. A failed audit or a report older than 15 minutes is critical.
  Fix drift from the reviewed archive. Never generate a new approved hash
  from an unexplained installed change.
* The TVDB capture uses rollback journaling. Its collector and title publisher
  take the same exclusive directory lock before opening the database. Keep
  both delivery drop-ins together. Updating only one leaves the writer exposed
  to a long reader. The audit checks both files, the acquisition timers and
  recent service results.
* The publisher runs ten minutes after completion and the importer five
  minutes after completion. Two content-addressed snapshots per feed are
  retained after publication, with a 1 GiB limit per snapshot. Allow room
  for a build, indexes and SQLite journals too. Original evidence has its
  own retention rules. The delivery directory used about 1.1 GiB on Jan 1 including the first movie generation.
* Check `mirror_delivery` for stream, generation, cursor, high, checked and
  progressed. Group `mirror_holds` by stream and reason. Keep evidence private.
  Correct verified local bindings through catalogue review. A bounded retry
  reads the current projection after 30 minutes. Never merge by name or by
  a different deployment's numeric ID. Never edit a cursor past an error.
* Use `systemctl start anylist-import-beta@STREAM.service` to retry. Each
  batch commits its writes, holds and cursor together. A late subscriber
  can consume the latest complete inventory after missing many generations.
  A checksum, schema, watermark or coverage failure requires investigation.
  Restore the matching manifest and artifact together from verified evidence.
  A publisher ownership change requires stopping the old publisher and
  raising OWNER in its root-owned source config. This fences publication
  on this host only. It is not a cross-host provider acquisition lease.
* For a compatible code rollback reinstall the previous reviewed release
  using its own revision and installer. Keep the current database, feed
  and receiver state. For a full subscription rollback run
  `sudo bash "$ops/rollback-beta.sh"` while the compatible beta code is
  still deployed. It stops imports, saves the old identity bookmark, restarts
  the legacy identity scan from zero and reenables beta admissions. Deploy
  beta to reload the API environment. Expect the subscription audit to
  report the intentional shutdown. Check replay progress and leave the
  last usable index in place. Stopping writers cannot undo committed data.
  Repair affected fields only from verified evidence or a recovery backup.

## Gap recovery and comparison

The three `gap_*.py` programs are single-incident tools for the UTC interval
between receipts 324194 and 324195. Do not schedule them. Only run with
authorization for this interval and a verified inbox and baseline. Keep the
private recovery directory, database, review records and logs on the host.

1. Run `gap_capture.py` as a transient beta maintenance job using the
   provider budget and the health worker's maintenance environment. Use a
   0700 state directory named `anylist-gap-324195`, a 0077 umask and the
   receiver and backend Python paths. Each completed page commits separately.
2. After acquisition stops, run `gap_dependencies.py` once without network
   access and with the installed overlay on the Python path. This selects
   missing references from changed games against the immutable reverse index
   and live observations. Resume capture to retrieve those exact references.
   Compare checked and returned IDs. Absent IDs are not removal instructions.
3. After capture stops, use `gap_replay.py` without network, provider keys or
   app DB credentials. Use the independent receiver, overlay and its core
   package. Inspect the dry run first. The printed counters are cumulative.
   Only `--apply` needs inbox write access. It rechecks each key in the write
   transaction, records provenance in `gap_recovery`, and uses the ordinary
   overlay lock and durable source queue. A crash leaves pending work for
   the regular worker. Check blocked observations, pending work, impact lag,
   timeouts, admission holds and subscription lag separately. Retain the
   recovery evidence with the mirror. Never infer missed deletions from a
   current-state response or a missing callback.
4. For film comparison, pipe `film_inventory.py` directly to
   `film_coverage.py` with pipefail, a private temporary directory and a
   bounded transient unit. Only the exporter needs local database access.
   Run the consumer as the unprivileged beta user with the backend Python
   path and offline dummy database settings. Never persist or print the
   intermediate key stream. An incomplete export fails the comparison.

## Production gate

Do not deploy the archived numeric-ID copier, skip its bad identities or
advance its checkpoint. The production timer remains outside this beta
installation. Before switching it over, obtain production authorization,
quiesce that writer, retain a recovery point and reconcile historical data
by provider keys and provenance, including same-kind conflicts and earlier
partially committed batches. Independently validate the December 29 to
January 1 webhook gap. A callback restart cannot recover missed deletions.

Require independent coverage or an explicit replacement policy for baseline
admissions, full metadata changes and withdrawals, people, studios, credits,
characters and appearances, provider-specific editions, prices, achievements,
and source generations. Rebuild derived rows locally. Do not transport raw
snapshots, leases or private state. Rehearse main read-only with its own
identities and filesystem permissions, then verify the approved writer scopes,
rollback, and production link lookup with beta offline. Retain the mirror and
review evidence after cutover.
