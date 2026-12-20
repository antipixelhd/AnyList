# Media-provider integration testing

Run from the repository root with uv, Python 3.13 or newer and a local Docker
engine running Linux containers. Install FFmpeg on PATH for `--local`.
Docker may download images on first use.

```powershell
uv run --directory backend --frozen --group dev python ../scripts/run_media_provider_matrix.py --local --json ../ci-results/media-provider-matrix.json
```

Every run creates its own PostgreSQL container on a random loopback port,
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

## Dedicated accounts for a later live run

These are proposed test-only names for the repository root's ignored `.env`.
The current runner never uses them. Supply only dedicated disposable accounts
and a Plex server with a test library. Keep values out of chat and Git.
Jellyfin and the AnyList database are provisioned automatically.

```dotenv
ANYLIST_TEST_TRAKT_CLIENT_ID=
ANYLIST_TEST_TRAKT_ACCESS_TOKEN=
# Only needed to exercise Trakt refresh
ANYLIST_TEST_TRAKT_CLIENT_SECRET=
ANYLIST_TEST_TRAKT_REFRESH_TOKEN=

ANYLIST_TEST_SIMKL_CLIENT_ID=
ANYLIST_TEST_SIMKL_ACCESS_TOKEN=
ANYLIST_TEST_MDBLIST_API_KEY=
ANYLIST_TEST_STREMIO_AUTH_KEY=

ANYLIST_TEST_NUVIO_EMAIL=
ANYLIST_TEST_NUVIO_PASSWORD=
ANYLIST_TEST_NUVIO_PROFILE_INDEX=
ANYLIST_TEST_ARVIO_EMAIL=
ANYLIST_TEST_ARVIO_PASSWORD=
ANYLIST_TEST_ARVIO_PROFILE_ID=

ANYLIST_TEST_PLEX_URL=
ANYLIST_TEST_PLEX_TOKEN=
# For Discover when the server token lacks account access
ANYLIST_TEST_PLEX_ACCOUNT_TOKEN=

# Optional metadata lookup for real titles
ANYLIST_TEST_TMDB_API_KEY=
# Optional Bingebase scrobbling and Steam game imports
ANYLIST_TEST_BINGEBASE_WEBHOOK_URL=
ANYLIST_TEST_BINGEBASE_API_KEY=
ANYLIST_TEST_STEAM_WEB_API_KEY=
ANYLIST_TEST_STEAM_ID64=
```
