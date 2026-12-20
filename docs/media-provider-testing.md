# Media-provider integration testing

Run from the repository root with uv, Python 3.13 or newer and a local Docker
engine running Linux containers. Install FFmpeg on PATH for `--local`.
Docker may download images on first use.

```powershell
uv run --directory backend --frozen --group dev python ../scripts/run_media_provider_matrix.py --local --json ../ci-results/media-provider-matrix.json
```

Each offline run creates its own PostgreSQL container on a random loopback port,
migrates a new database and removes it on exit. The runner replaces database
settings, disables dotenv loading and blocks external provider HTTP requests
from the backend. No personal server, hosted account or AnyList login is needed.

- Omit `--local` for the default CI suite. It runs the simulated scenarios and
  existing provider, delivery, reconciliation and webhook tests.
- Use `--readbacks-only` for just the cross-provider scenarios. Combine it with
  `--local` for the disposable Jellyfin cases too. Manual CI runs also run these.
- Repeat `--provider trakt --provider simkl` to select provider unit suites.
  Shared integration scenarios always run, including peers outside the selection.
- `--extended` adds the full tracking API and Steam database suites.
- `--json` writes a report relative to the invocation directory. Check
  `completed_scenarios`, `failures`, `errors`, `skipped` and `unverified`.
  Test errors, failures and skips return a nonzero exit code.
  Use `--strict` to fail on unverified states as well.

## What the tests observe

| Environment | Checks |
| --- | --- |
| Disposable Jellyfin 10.11.6 | Generate a movie with NFO IDs, authenticate a new viewer, read resume ticks and the Resume list, pull progress into AnyList, verify AnyList Continue Watching visibility and user isolation, toggle favorites, library membership and played state, then check completion removes the movie from both Continue Watching and Resume. |
| Jellyfin | Add and remove private Library playlist entries. Verify the numeric user rating on the server and after import. |
| Jellyfin → AnyList | Import a dated watch and a favorite, read the disposable server, pull again and check for a single watch, its original UTC time and no extra plays. |
| Simulated Trakt, Simkl and MDBList | Pull history and ratings twice per source, check AnyList and peer ratings, detect source echoes, and check outbound history, rating, collection, watchlist and favorite changes where applicable. |
| Simulated Arvio, Plex, Stremio and Nuvio | Exercise progress pull with playback enabled and disabled, resume writes, completion clearing, mixed destination behavior, read Plex item and Discover watchlist state, verify Stremio and Nuvio library and resume imports, playback visibility, favorites where supported and preservation of unrelated titles. Reject a successful Stremio write whose readback stayed stale. |
| Jellyfin webhook and scheduled pull | Verify progress and completion webhooks under both playback toggles, provisional-watch reconciliation during scheduled pull, echo suppression, unwatch propagation, and Continue Watching removal. |
| Mixed playback toggles | Pull a resume with simultaneous enabled and disabled destinations, verify only the enabled peer receives progress, propagate completion to watched-enabled peers, and reject stale resume resurrection or duplicate watch events. |
| Bingebase, Kodi and Steam | Check Bingebase webhook payloads, Kodi webhook handling and Steam game import logic. A webhook receipt alone cannot establish the remote account state. |

The simulated providers keep independent state in memory. These scenarios
exercise selected combinations using a movie fixture. They cannot establish
hosted service behavior or client UI rendering. The neighboring unit suites
also cover episodes, seasons, conflicts and failure paths.

The automated matrix intentionally excludes Emby. Existing Emby runtime code
and stored connections remain untouched until a separate product-removal
migration is requested.

## Opt-in live provider checks

Live checks are explicit and use only the repository-root `.env.test`, which is
gitignored. The default matrix never reads this file and continues to block all
external HTTP. Run the live module with

```powershell
uv run --directory backend --frozen --group dev python ../scripts/run_media_provider_matrix.py --live --json ../ci-results/media-provider-live.json
```

Use `--env-file path/to/another.env` for a disposable credential file. Values
are never included in the report. Docker is used for a disposable PostgreSQL
container when available. Without Docker, live authentication and provider
readback checks still run and the JSON report identifies the database check as
unverified. Trakt and Simkl are recorded as unverified when their access token
is absent.

Supported `.env.test` variable names are listed below. Keep values out of chat
and Git.
Use only disposable accounts. Live mode writes to the configured HTTPS Jellyfin
server, Stremio datastore, Nuvio backed profile and MDBList account. It checks
removal after each test. AIOStreams-Jellyfin can retain play counts and
last-played timestamps after unwatch. Stremio may retain a removed record.
Use `--strict` to fail on unverified capabilities or missing credentials.

Nuvio indexes are zero-based positions in the sorted provider profile list.
Both profiles must start empty. The isolation check reads Profile 1 without
enabling outbound changes. The overlap test sends Profile 2 progress through
AnyList to the same Jellyfin movie, reads it back, completes the movie on the
server and submits delayed progress to Nuvio. It uses Jellyfin's movie IDs for
metadata matching and imports only that item. This exercises the two live
connections without waiting for a background sync in the Nuvio client.

```dotenv
ANYLIST_TEST_STREMIO_EMAIL=
ANYLIST_TEST_STREMIO_PASSWORD=
ANYLIST_TEST_NUVIO_EMAIL=
ANYLIST_TEST_NUVIO_PASSWORD=
ANYLIST_TEST_NUVIO_EMPTY_PROFILE_INDEX=
ANYLIST_TEST_NUVIO_JELLYFIN_PROFILE_INDEX=
ANYLIST_TEST_ARVIO_EMAIL=
ANYLIST_TEST_ARVIO_PASSWORD=
ANYLIST_TEST_JELLYFIN_URL=
ANYLIST_TEST_JELLYFIN_USER_ID=
ANYLIST_TEST_JELLYFIN_PASSWORD=
ANYLIST_TEST_MDBLIST_API_KEY=
ANYLIST_TEST_TRAKT_CLIENT_ID=
ANYLIST_TEST_TRAKT_ACCESS_TOKEN=
ANYLIST_TEST_SIMKL_CLIENT_ID=
ANYLIST_TEST_SIMKL_ACCESS_TOKEN=
```

The deterministic overlap scenarios cover a direct Jellyfin connection plus
two Nuvio profiles. Profile 2 is backed by the same Jellyfin account and may
arrive later with stale resume data. A completed Jellyfin watch must remain
completed, with one `WatchEvent` and no echo write. A newer Profile 2 change is
propagated to Jellyfin and remains stable on the pull-back. Profile 1 is connected for pulls only and stays
empty throughout.
