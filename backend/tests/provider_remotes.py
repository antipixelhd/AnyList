"""Stateful wire fixtures. No AnyList imports or routing decisions."""

import json
from collections import defaultdict
from copy import deepcopy

import httpx

IMDB, TMDB = "tt0912345", 912345
HOSTS = {"api.trakt.tv": "trakt", "api.simkl.com": "simkl", "api.mdblist.com": "mdblist"}


class Remotes:
    def __init__(self):
        self.items = {}
        self.love = {}
        self.plex = {"ratingKey": "31", "duration": 1200000, "viewCount": 0}
        self.plex.update(type="movie", title="Fixture Film", Guid=[{"id": f"tmdb://{TMDB}"}])
        self.jellyfin = {
            "Id": "41", "Name": "Fixture Film", "Type": "Movie", "ProviderIds": {"Tmdb": str(TMDB)},
            "RunTimeTicks": 12000000000,
            "UserData": {"Played": False, "PlayCount": 0, "PlaybackPositionTicks": 0},
        }
        self.playback_writes = []
        self.watchlist = set()
        self.cloud = defaultdict(dict)
        self.writes = []
        self.unexpected = []
        self.nuvio = defaultdict(list)
        # Keep each Nuvio profile's state independent.  Profile 1 remains the
        # default fixture used by the existing matrix, while overlap tests can
        # exercise a second profile backed by the same Jellyfin account.
        self.nuvio_profiles = {1: self.nuvio, 2: defaultdict(list)}
        self.profile_writes = []
        self.blobs = {}
        self.ignore_put = False

    def likes(self, method, token, cid, kind, status=None):
        if method == "POST":
            self.love[cid, kind] = status
        return self.love.get((cid, kind))

    async def rpc(self, client, url, access, method, payload=None):
        payload = payload or {}
        if method == "sync_pull_profiles":
            return [
                {"profile_index": 1, "profile_name": "Fixture"},
                {"profile_index": 2, "profile_name": "Jellyfin-backed Fixture"},
            ]
        profile_id = int(payload["p_profile_id"])
        if profile_id not in (1, 2):
            raise ValueError("Wrong Nuvio profile")
        state = self.nuvio_profiles[profile_id]
        if method.startswith(("sync_push_", "sync_delete_")):
            self.profile_writes.append(profile_id)
        if method == "sync_delete_watch_progress":
            state["watch_progress"] = [r for r in state["watch_progress"] if r["progress_key"] not in payload["p_keys"]]
            return []
        if method == "sync_pull_profile_settings_blob":
            blob = self.blobs.get((profile_id, payload["p_platform"]))
            return [{"settings_json": deepcopy(blob)}] if blob else []
        if method == "sync_push_profile_settings_blob":
            self.blobs[profile_id, payload["p_platform"]] = deepcopy(payload["p_settings_json"])
            return []
        for feature in ("watch_progress", "library", "watched_items"):
            if method == "sync_pull_" + feature:
                return deepcopy(state[feature])
            if method == "sync_push_" + feature:
                self.playback_writes.append(("nuvio", feature))
                field = "p_entries" if feature == "watch_progress" else "p_items"
                state[feature] = deepcopy(payload[field])
                return []
        self.unexpected.append(method)
        raise ValueError(method)

    def request(self, request):
        host, path, method = request.url.host, request.url.path, request.method
        payload = json.loads(request.content) if request.content else {}
        if host == "api.strem.io" and method == "POST":
            if path == "/api/getUser":
                return httpx.Response(200, json={"result": {"_id": "fixture"}})
            if path == "/api/datastoreGet" and payload["collection"] == "libraryItem":
                rows = [v for k, v in self.items.items() if payload["all"] or k in payload["ids"]]
                return httpx.Response(200, json={"result": rows})
            if path == "/api/datastoreMeta":
                return httpx.Response(200, json={"result": [[key, value.get("_mtime", "2025-01-02T03:04:05Z")] for key, value in self.items.items()]})
            if path == "/api/datastorePut" and payload["collection"] == "libraryItem":
                self.playback_writes.append(("stremio", "put"))
                if not self.ignore_put:
                    for item in payload["changes"]:
                        self.items[item["_id"]] = item
                return httpx.Response(200, json={"result": {"success": True}})
        if host == "arvio.test" and path.endswith("/account-sync-pull") and method == "GET":
            return httpx.Response(
                200,
                json={
                    "payload": {
                        "localContinueWatchingByProfile": {
                            "1": [
                                {
                                    "tmdbId": TMDB,
                                    "mediaType": "MOVIE",
                                    "progress": 25,
                                    "resumePositionSeconds": 300,
                                    "durationSeconds": 1200,
                                }
                            ],
                            "2": [{"tmdbId": TMDB, "mediaType": "MOVIE", "resumePositionSeconds": 600}],
                        }
                    }
                },
            )
        if host == "discover.provider.plex.tv":
            if method == "GET" and path == "/library/sections/watchlist/all":
                return httpx.Response(
                    200, json={"MediaContainer": {"Metadata": [{"ratingKey": key} for key in self.watchlist]}}
                )
            if (method, path) == ("PUT", "/actions/addToWatchlist"):
                self.watchlist.add(request.url.params["ratingKey"])
                return httpx.Response(204)
            if (method, path) == ("DELETE", "/actions/removeFromWatchlist"):
                self.watchlist.discard(request.url.params["ratingKey"])
                return httpx.Response(204)
        if host == "jellyfin.test":
            if method == "GET":
                if path == "/Users/1/Views":
                    return httpx.Response(200, json={"Items": [{"Id": "movies", "CollectionType": "movies", "Name": "Movies"}]})
                if path in ("/Items", "/Users/1/Items"):
                    return httpx.Response(200, json={"Items": [self.jellyfin], "TotalRecordCount": 1})
                if path == "/Users/1/Items/41":
                    return httpx.Response(200, json=self.jellyfin)
            data = self.jellyfin["UserData"]
            if method == "POST" and path == "/UserItems/41/UserData":
                data.update(payload)
            elif path == "/Users/1/PlayedItems/41" and method in ("POST", "DELETE"):
                played = method == "POST"
                data.update(Played=played, PlaybackPositionTicks=0, PlayCount=int(played))
            else:
                return self.reject()
            self.playback_writes.append(("jellyfin", path))
            return httpx.Response(200, json=data)
        if host == "plex.test":
            if method == "GET" and path == "/library/sections":
                return httpx.Response(200, json={"MediaContainer": {"Directory": [{"key": "1", "title": "Movies", "type": "movie"}]}})
            if method == "GET" and path == "/status/sessions/history/all":
                return httpx.Response(200, json={"MediaContainer": {"Metadata": []}})
            params = request.url.params
            if (method, path) == ("GET", "/"):
                return httpx.Response(200, json={})
            if method == "GET" and (
                path in ("/library/metadata/31", "/library/sections/1/all")
                or path == "/library/all"
                and params["guid"] == f"tmdb://{TMDB}"
            ):
                return httpx.Response(200, json={"MediaContainer": {"Metadata": [self.plex]}})
            if params.get("key") == "31":
                self.playback_writes.append(("plex", path))
                if (method, path) == ("GET", "/:/unscrobble"):
                    self.plex.update(viewCount=0)
                elif (method, path) == ("GET", "/:/progress"):
                    self.plex["viewOffset"] = int(params["time"])
                elif (method, path) == ("GET", "/:/scrobble"):
                    self.plex.update(viewCount=self.plex["viewCount"] + 1, viewOffset=0)
                elif (method, path) == ("PUT", "/:/rate"):
                    self.plex["userRating"] = float(params["rating"])
                else:
                    return self.reject()
                return httpx.Response(200, json={})
        if host == "bingebase.test" and method == "POST" and path == "/webhook":
            self.writes.append(("bingebase", payload["Event"], int(payload["Item"]["ProviderIds"]["Tmdb"])))
            return httpx.Response(204)
        if host in HOSTS:
            provider = HOSTS[host]
            history = "watched" if provider == "mdblist" else "history"
            features = [history, "ratings"]
            if provider != "simkl":
                features.append("collection")
            if provider == "trakt":
                features.extend(("favorites", "watchlist"))
            if provider == "mdblist":
                features.append("watchlist")
                path = {
                    "/watchlist/items/add": "/sync/watchlist",
                    "/watchlist/items/remove": "/sync/watchlist/remove",
                    "/watchlist/items": "/sync/watchlist",
                }.get(path, path)
            if method == "POST" and path.removesuffix("/remove") in {"/sync/" + f for f in features}:
                feature = path.split("/")[2]
                for item in payload["movies"]:
                    tid = item["ids"]["tmdb"]
                    self.writes.append((provider, path, tid))
                    if path.endswith("/remove"):
                        self.cloud[provider, feature].pop(tid, None)
                    else:
                        self.cloud[provider, feature][tid] = item
                action = "deleted" if path.endswith("/remove") else "added"
                return httpx.Response(201, json={action: {"movies": 1}, "not_found": {}})
            if method == "GET":
                if (
                    path
                    == {"trakt": "/users/me", "mdblist": "/sync/last_activities", "simkl": "/users/settings"}[
                        provider
                    ]
                ):
                    return httpx.Response(200, json={})
                if provider == "trakt" and path in (
                    "/sync/ratings/shows",
                    "/sync/ratings/episodes",
                    "/sync/ratings/seasons",
                    "/sync/watchlist/shows",
                    "/sync/collection/shows",
                    "/sync/history/episodes",
                ):
                    return httpx.Response(200, json=[])
                for feature in features:
                    endpoint = "/sync/" + feature
                    if provider == "trakt" and feature != "favorites":
                        endpoint += "/movies"
                    if provider == "simkl" and feature == "history":
                        endpoint = "/sync/all-items"
                    if path.rstrip("/") == endpoint:
                        rows = []
                        for tid, item in self.cloud[provider, feature].items():
                            row = {"type": "movie", "movie": {"ids": {"tmdb": tid}, "title": "Fixture Film"}}
                            if feature == "ratings":
                                row["user_rating" if provider == "simkl" else "rating"] = item["rating"]
                            elif feature == history:
                                date_key = "last_watched_at" if provider == "simkl" else "watched_at"
                                row.update({date_key: item.get("watched_at"), "status": "completed"})
                            rows.append(row)
                        return httpx.Response(200, json=rows if provider == "trakt" else {"movies": rows})
        return self.reject()

    def reject(self):
        self.unexpected.append("unrecognized provider request")
        return httpx.Response(400, json={})
