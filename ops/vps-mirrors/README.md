# VPS mirrors

This folder is the tracked source for the recurring mirror jobs installed on the production VPS. It contains code, tests, systemd templates, and sanitized operating notes only. Credentials, provider responses, SQLite/PostgreSQL data, logs, caches, and generated state stay on the VPS.

## Independent delivery

See the [beta delivery runbook](delivery/README.md) for active subscriptions,
gateway and receiver verification, drift checks and rollback. The
[installed sources](installed/) record reviewed VPS worker versions and units.
Keep the legacy copier in `installed/legacy/sync.py.disabled` offline. Its
numeric identity assumptions are unsafe across deployments.

## Active services

| Service | Schedule | Installed code and data | Purpose |
| --- | --- | --- | --- |
| `anylist-mirror-tvdb-capture` | every 15 minutes | `/home/ubuntu/.local/share/anylist-mirror/3.1.2-tvdb-capture-v1`, `/var/lib/anylist-mirror` | Capture bounded TheTVDB update and title inventory feeds |
| `anylist-mirror-tvmaze-pilot` | hourly | `/opt/anylist-mirror-tvmaze-v1`, `/var/lib/anylist-mirror-tvmaze-v1` | Run the coordinated six-show TVmaze pilot with database admission |
| `anylist-mirror-imdb-generation` | every 4 hours | `/opt/anylist-imdb-generation-v2`, `/var/lib/anylist-imdb-generation` | Reconcile changed IMDb titles against verified complete generations |
| `anylist-mirror-tmdb-window` | every 15 minutes | `/home/ubuntu/.local/share/anylist-mirror/3.2.1-tmdb-refresh-v3`, `/home/ubuntu/.local/share/anylist-mirror/3.1.2-tmdb-inventory-v1/typed-changes.sqlite3` | Maintain the bounded completed-day TMDB change journal |

Additional enabled mirror services and their exact `ExecStart`, working directories, and timers are recorded in [`inventory.txt`](inventory.txt). The `systemd/` directory contains the four repaired unit and timer templates.

`common/catalogue_identity_preflight.py` is the secret-free namespace/kind
guard shared by catalogue mirror maintenance. It fails closed for unknown
namespaces and is covered by `test_catalogue_identity_preflight.py`.

## Deployment

Deploy from the repository root on the VPS after reviewing the diff. Copy the relevant Python files and `common/production_container.py` into their installed paths, install the matching unit files under `/etc/systemd/system`, then run `systemctl daemon-reload`. Start one service manually and verify `Result=success` and `ExecMainStatus=0` before enabling or restarting its timer. The TVDB and TVmaze wrappers resolve the active production container from `/opt/anylist/slots/active`, and fail closed when the slot or health state is unavailable.

The IMDb guard deliberately refuses `retrieved_game_evidence` Wikidata generations. That scope is cache-only evidence and cannot drive a complete reconciliation. The service records a deferred successful run until a complete Wikidata generation is published.

TMDB change-list validation accepts up to 5,000 pages. This preserves a finite corruption guard while covering current completed-day responses that exceed the former 500-page limit.

## Retired VPS clutter

Do not remove an `/opt/anylist-*` directory solely because its name contains `v1`. Confirm it is absent from every enabled unit and timer first. The live inventory identified active paths separately from backup files such as `.before-incremental` and `.before-media`. Archive those backups on the VPS only after an operator confirms zero references.
