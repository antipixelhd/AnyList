# Incremental provider worker handoff

The [independent delivery runbook](../../vps-mirrors/delivery/README.md)
supersedes the patch-based installation below. Use the reviewed worker
sources under [installed](../../vps-mirrors/installed/) for replay. Do not
apply these historical patches to the active receiver or re-enable competing
beta writers. The replay instructions still apply to disposable databases.

## Historical IGDB galleries and Steam references

After applying the original worker changes below, apply `media.patch` with
`patch --fuzz=0 -p1 -d /` and restart the socket-backed IGDB inbox. This
preserves image dimensions, types and animation flags for the local projection.
Install `anylist-igdb-media.service` and `anylist-igdb-media.timer` in
`/etc/systemd/system`, reload systemd and enable the timer on beta.

The publisher reads the immutable capture and the live SQLite inbox. It keeps
its own resumable identity and impact cursors in `gallery-state.db` beside the
inbox. Run the service command with `--tracked` for tracked games first.
Omit `--apply` to preview catalogue changes. A new capture rebuilds the local
Steam reference index and restarts the catalogue pass. No page visit or
provider request is needed. Ambiguous or owned app IDs remain untouched.
Missing or unresolved image evidence stays partial. A complete capture with
no eligible gallery images is recorded as empty.

The beta workers are installed outside the application checkout. `workers.patch`
records the deployed changes, and the systemd drop-ins keep their boundaries
explicit.

- IGDB subscription health runs with remote access only for the audit process.
  Application requests still use local authority.
- IGDB impact publication reserves a fresh-change slice in each batch, checks
  prepared game and related documents, and runs every minute after inactivity.
- IMDb generation reads the inbox through the receiver-owned SQLite sidecars.
  Its indexed candidate check uses positional SQLite parameters.

`replay.py` delivers duplicate IGDB updates into a disposable PostgreSQL
database. It verifies one catalogue update, old-name lookup, prepared original,
public and related documents, and a drained receipt.

## Reproduce the verification

Use the project Python environment with the backend test dependencies. Set
`GAMES_TEST_DATABASE_URL` to a disposable PostgreSQL database named
`anylist_test`. Add `backend` and `backend/tests` to `PYTHONPATH` and run
`python ../ops/preview/incremental/replay.py` from `backend/`. The replay loads
the tracked receiver and impact modules from `ops/vps-mirrors/installed`.
The two releases have different staging and projection modules.

The replay creates its own SQLite files and schema. On Windows it skips the
Linux-only file sync on a read-only test index descriptor. The runtime lock
and filesystem permissions are verified separately on beta.

## Restore on a replacement beta host

Use the original private workers. Check the SHA-256 digests below before
applying the zero-context patch. For a different revision, port the changes
against that revision. Run `patch --dry-run --fuzz=0 -p1 -d /` with
`workers.patch` on standard input, then repeat without `--dry-run`.
Install the four drop-in files under the matching directories in
`/etc/systemd/system`. Keep the audit override out of the application env.

| Original source | SHA-256 |
|---|---|
| staging.py | 03c01dfa3192a1ceba94ad67c113932f563efde38a32e3786e3207b0f6a17fed |
| impact_publish.py | cb9c0a521e73c675373f05cc2b7759fd6801e1f56fa48c8547c75376c83d6334 |
| generation.py | 73aeef2c59861e852113f9dec4c6345d6f85c2f7f998f8a7236fe708b022bb7b |

Reload systemd, restart the socket-backed inbox service and impact timer,
then run the health and generation services. Verify active subscription
counts, successful checkpoint reuse and declining impact backlog. Keep
review holds separate from queued work. The generation worker needs only
its own state directory writable. Never read a live WAL database as immutable.

The current [delivery installer](../../vps-mirrors/delivery/README.md) upgrades
the patched impact worker by verified hash. Do not reapply the historical
patch over it. Use `impact_subscriber.py --review --database anylist_preview_beta
--ledger /var/lib/anylist-impact-beta/subscriber.db` under the beta worker
account with the deployed service environment to inspect held receipts. Review counts before adding
`--apply`. The review retains decisions in `impact_review_history` and leaves
unrelated pending receipts to the ordinary timer.
