import json
import unittest
from datetime import datetime
from unittest.mock import AsyncMock, patch

import httpx

from core import emby, jellyfin


_REAL_ASYNC_CLIENT = httpx.AsyncClient


class PlayedDateTests(unittest.IsolatedAsyncioTestCase):
    async def test_each_server_receives_its_own_utc_format(self):
        requests = []

        def capture(request):
            requests.append(request.url.params.get("DatePlayed"))
            return httpx.Response(200)

        async with _REAL_ASYNC_CLIENT(transport=httpx.MockTransport(capture)) as client:
            for adapter in (emby, jellyfin):
                for date in (datetime(2025, 1, 2, 3, 4, 5), None):
                    self.assertTrue(await adapter.mark_watched(
                        "https://server.test", "fixture", "viewer", "movie", client, date))
        self.assertEqual(requests, ["20250102030405", None, "2025-01-02T03:04:05Z", None])


class JellyfinEpisodeQueryTests(unittest.IsolatedAsyncioTestCase):
    async def test_get_episodes_excludes_virtual_missing_episodes(self) -> None:
        requested_params: dict[str, str] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.url.path, "/Users/user-id/Items")
            requested_params.update(request.url.params)
            return httpx.Response(200, json={"Items": [], "TotalRecordCount": 0})

        transport = httpx.MockTransport(handler)
        with patch.object(
            jellyfin.httpx,
            "AsyncClient",
            side_effect=lambda **kwargs: _REAL_ASYNC_CLIENT(transport=transport, **kwargs),
        ):
            episodes = await jellyfin.get_episodes(
                "library-id", "http://jellyfin.local", "token", "user-id"
            )

        self.assertEqual(episodes, [])
        self.assertEqual(requested_params["IncludeItemTypes"], "Episode")
        self.assertEqual(requested_params["ExcludeLocationTypes"], "Virtual")
        self.assertEqual(requested_params["IsMissing"], "false")
        # Jellyfin omits DateCreated unless it is asked for, and without it
        # every collected episode falls back to its Scrob insert time.
        self.assertIn("DateCreated", requested_params["Fields"])


class JellyfinMovieQueryTests(unittest.IsolatedAsyncioTestCase):
    async def test_get_movies_requests_the_library_add_date(self) -> None:
        requested_params: dict[str, str] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            requested_params.update(request.url.params)
            return httpx.Response(200, json={"Items": [], "TotalRecordCount": 0})

        transport = httpx.MockTransport(handler)
        with patch.object(
            jellyfin.httpx,
            "AsyncClient",
            side_effect=lambda **kwargs: _REAL_ASYNC_CLIENT(transport=transport, **kwargs),
        ):
            movies = await jellyfin.get_movies(
                "library-id", "http://jellyfin.local", "token", "user-id"
            )

        self.assertEqual(movies, [])
        self.assertEqual(requested_params["IncludeItemTypes"], "Movie")
        self.assertIn("DateCreated", requested_params["Fields"])


class JellyfinShowQueryTests(unittest.IsolatedAsyncioTestCase):
    """Regression test for #315: get_shows fetched a single page capped at
    Limit=2000 with no pagination, unlike get_movies/get_episodes - a
    library with more than 2000 series silently dropped the rest, and every
    episode belonging to those shows was skipped too."""

    async def test_get_shows_paginates_past_the_first_page(self) -> None:
        requests: list[dict[str, str]] = []

        total = 1200

        def handler(request: httpx.Request) -> httpx.Response:
            params = dict(request.url.params)
            requests.append(params)
            start = int(params["StartIndex"])
            page = [{"Id": f"show-{start + i}"} for i in range(min(500, total - start))]
            return httpx.Response(200, json={"Items": page, "TotalRecordCount": total})

        transport = httpx.MockTransport(handler)
        with patch.object(
            jellyfin.httpx,
            "AsyncClient",
            side_effect=lambda **kwargs: _REAL_ASYNC_CLIENT(transport=transport, **kwargs),
        ):
            shows = await jellyfin.get_shows(
                "library-id", "http://jellyfin.local", "token", "user-id"
            )

        self.assertEqual(len(shows), 1200)
        self.assertEqual(len(requests), 3)
        self.assertEqual([r["StartIndex"] for r in requests], ["0", "500", "1000"])
        self.assertEqual(requests[0]["IncludeItemTypes"], "Series")


class JellyfinPaginationTests(unittest.IsolatedAsyncioTestCase):
    async def test_each_library_reader_keeps_page_order_and_offsets(self):
        for reader in (jellyfin.get_movies, jellyfin.get_shows, jellyfin.get_episodes):
            with self.subTest(reader=reader.__name__):
                pages = [{"Items": [{"Id": str(i)}], "TotalRecordCount": 1200} for i in range(3)]
                with patch.object(jellyfin, "_get", AsyncMock(side_effect=pages)) as fetch:
                    items = await reader("library", "url", "token", "user")
                self.assertEqual(items, [{"Id": "0"}, {"Id": "1"}, {"Id": "2"}])
                self.assertEqual([call.kwargs["params"]["StartIndex"] for call in fetch.call_args_list], [0, 500, 1000])
                self.assertTrue(all(call.kwargs["params"]["Limit"] == 500 for call in fetch.call_args_list))
                self.assertTrue(all(call.args == ("url", "token", "Users/user/Items") for call in fetch.call_args_list))

    async def test_empty_page_stops_library_readers_despite_stale_total(self):
        for reader in (jellyfin.get_movies, jellyfin.get_shows, jellyfin.get_episodes):
            with self.subTest(reader=reader.__name__):
                pages = [{"Items": [{"Id": "one"}], "TotalRecordCount": 5000},
                         {"Items": [], "TotalRecordCount": 5000}]
                with patch.object(jellyfin, "_get", AsyncMock(side_effect=pages)) as fetch:
                    self.assertEqual(await reader("library", "url", "token", "user"), [{"Id": "one"}])
                self.assertEqual(fetch.await_count, 2)

    async def test_missing_total_keeps_first_page_without_requesting_more(self):
        with patch.object(jellyfin, "_get", AsyncMock(return_value={"Items": [{"Id": "one"}]})) as fetch:
            self.assertEqual(await jellyfin.get_shows("library", "url", "token", "user"), [{"Id": "one"}])
        fetch.assert_awaited_once()

    async def test_lookup_stops_at_match_and_index_keeps_first_duplicate(self):
        first = {"Id": "first", "ProviderIds": {"Tmdb": "42"}}
        second = {"Id": "second", "ProviderIds": {"Tmdb": "43"}}
        pages = [{"Items": [first], "TotalRecordCount": 1500},
                 {"Items": [{"Id": "duplicate", "ProviderIds": {"Tmdb": "42"}}, second], "TotalRecordCount": 1500},
                 {"Items": [], "TotalRecordCount": 1500}]
        with patch.object(jellyfin, "_get", AsyncMock(side_effect=pages)) as fetch:
            self.assertEqual(await jellyfin._scan_for_tmdb_match("url", "token", "Movie", 43), second)
        self.assertEqual(fetch.await_count, 2)
        with patch.object(jellyfin, "_get", AsyncMock(side_effect=pages)) as fetch:
            self.assertEqual(await jellyfin.build_tmdb_index("url", "token", "Movie"), {42: "first", 43: "second"})
        self.assertEqual(fetch.await_count, 3)

    async def test_later_page_errors_propagate_instead_of_returning_partial_library(self):
        pages = [{"Items": [{"Id": "one"}], "TotalRecordCount": 1000}, RuntimeError("offline")]
        with patch.object(jellyfin, "_get", AsyncMock(side_effect=pages)):
            with self.assertRaisesRegex(RuntimeError, "offline"):
                await jellyfin.get_movies("library", "url", "token", "user")


class JellyfinSetRatingTests(unittest.IsolatedAsyncioTestCase):
    async def test_set_rating_preserves_existing_user_data(self) -> None:
        # Regression test for #168: POST .../UserData replaces the whole
        # UserData object, so a rating push that didn't first fetch and merge
        # the existing state would silently reset watched status, playback
        # position, and favorite state back to their defaults.
        requests: list[tuple[str, dict]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "GET":
                self.assertEqual(request.url.path, "/Users/user-id/Items/item-id")
                self.assertEqual(request.url.params["Fields"], "UserData")
                return httpx.Response(200, json={
                    "Id": "item-id",
                    "UserData": {
                        "Played": True,
                        "PlayCount": 3,
                        "PlaybackPositionTicks": 12345,
                        "IsFavorite": True,
                        "LastPlayedDate": "2026-08-01T00:00:00.000Z",
                        "Rating": 5.0,
                    },
                })
            requests.append((request.url.path, json.loads(request.content)))
            return httpx.Response(204)

        transport = httpx.MockTransport(handler)
        with patch.object(
            jellyfin.httpx,
            "AsyncClient",
            side_effect=lambda **kwargs: _REAL_ASYNC_CLIENT(transport=transport, **kwargs),
        ):
            ok = await jellyfin.set_rating(
                "http://jellyfin.local", "token", "user-id", "item-id", 8.0
            )

        self.assertTrue(ok)
        self.assertEqual(requests[0][0], "/Users/user-id/Items/item-id/UserData")
        body = requests[0][1]
        # The rating is updated...
        self.assertEqual(body["Rating"], 8.0)
        # ...but everything else from the fetched UserData is carried through
        # unchanged, not reset to defaults.
        self.assertEqual(body["Played"], True)
        self.assertEqual(body["PlayCount"], 3)
        self.assertEqual(body["PlaybackPositionTicks"], 12345)
        self.assertEqual(body["IsFavorite"], True)
        self.assertEqual(body["LastPlayedDate"], "2026-08-01T00:00:00.000Z")

    async def test_set_rating_returns_false_when_fetch_fails(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(404)

        transport = httpx.MockTransport(handler)
        with patch.object(
            jellyfin.httpx,
            "AsyncClient",
            side_effect=lambda **kwargs: _REAL_ASYNC_CLIENT(transport=transport, **kwargs),
        ):
            ok = await jellyfin.set_rating(
                "http://jellyfin.local", "token", "user-id", "item-id", 8.0
            )

        self.assertFalse(ok)


class JellyfinFindByIdsUserScopedTests(unittest.IsolatedAsyncioTestCase):
    """Regression tests for #153: the item-detail lookup inside
    find_movie_by_tmdb_id/find_episode_by_ids must hit the user-scoped
    /Users/{id}/Items/{id} endpoint, not the admin-only /Items/{id} one -
    a non-admin token gets a server-side "Guid can't be empty" from Jellyfin
    on the latter."""

    async def test_find_movie_by_tmdb_id_requests_user_scoped_item_detail(self) -> None:
        requested_paths: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requested_paths.append(request.url.path)
            if request.url.path == "/Items":
                return httpx.Response(200, json={"Items": [{"Id": "movie-item-id", "ProviderIds": {"Tmdb": "550"}}]})
            return httpx.Response(200, json={"Id": "movie-item-id", "Type": "Movie"})

        transport = httpx.MockTransport(handler)
        with patch.object(
            jellyfin.httpx,
            "AsyncClient",
            side_effect=lambda **kwargs: _REAL_ASYNC_CLIENT(transport=transport, **kwargs),
        ):
            item = await jellyfin.find_movie_by_tmdb_id(
                "http://jellyfin.local", "token", 550, user_id="user-id"
            )

        self.assertIsNotNone(item)
        self.assertIn("/Users/user-id/Items/movie-item-id", requested_paths)
        self.assertNotIn("/Items/movie-item-id", requested_paths)

    async def test_find_episode_by_ids_requests_user_scoped_item_detail(self) -> None:
        requested_paths: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requested_paths.append(request.url.path)
            if request.url.path == "/Items" and request.url.params.get("IncludeItemTypes") == "Series":
                return httpx.Response(200, json={"Items": [{"Id": "series-item-id", "ProviderIds": {"Tmdb": "1399"}}]})
            if request.url.path == "/Shows/series-item-id/Episodes":
                self.assertEqual(request.url.params.get("season"), "1")
                self.assertEqual(request.url.params.get("userId"), "user-id")
                return httpx.Response(200, json={"Items": [{"Id": "episode-item-id", "IndexNumber": 1, "SeriesId": "series-item-id"}]})
            return httpx.Response(200, json={"Id": "episode-item-id", "Type": "Episode"})

        transport = httpx.MockTransport(handler)
        with patch.object(
            jellyfin.httpx,
            "AsyncClient",
            side_effect=lambda **kwargs: _REAL_ASYNC_CLIENT(transport=transport, **kwargs),
        ):
            item = await jellyfin.find_episode_by_ids(
                "http://jellyfin.local", "token", 1399, 1, 1, user_id="user-id"
            )

        self.assertIsNotNone(item)
        self.assertIn("/Users/user-id/Items/episode-item-id", requested_paths)
        self.assertNotIn("/Items/episode-item-id", requested_paths)

    async def test_find_movie_by_tmdb_id_without_user_id_uses_admin_path(self) -> None:
        # Documents the pre-#153 default: callers that don't pass user_id
        # still get the old (broken-for-non-admin-tokens) behavior - the fix
        # is in threading server_user_id through at every call site, not in
        # this function refusing to run without one.
        requested_paths: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requested_paths.append(request.url.path)
            if request.url.path == "/Items":
                return httpx.Response(200, json={"Items": [{"Id": "movie-item-id", "ProviderIds": {"Tmdb": "550"}}]})
            return httpx.Response(200, json={"Id": "movie-item-id"})

        transport = httpx.MockTransport(handler)
        with patch.object(
            jellyfin.httpx,
            "AsyncClient",
            side_effect=lambda **kwargs: _REAL_ASYNC_CLIENT(transport=transport, **kwargs),
        ):
            await jellyfin.find_movie_by_tmdb_id("http://jellyfin.local", "token", 550)

        self.assertIn("/Items/movie-item-id", requested_paths)


class JellyfinFindByIdsProviderFilterMismatchTests(unittest.IsolatedAsyncioTestCase):
    """Regression tests for #247: AnyProviderIdEquals doesn't reliably bind on
    every Jellyfin version, so Items[0] can be an unrelated title. These
    functions must confirm the match against ProviderIds themselves instead
    of trusting the filter, so a push doesn't mark the wrong show/movie
    watched on Jellyfin."""

    async def test_find_movie_by_tmdb_id_skips_a_wrong_first_result(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/Items":
                return httpx.Response(200, json={"Items": [
                    {"Id": "wrong-movie-id", "ProviderIds": {"Tmdb": "9999"}},
                    {"Id": "right-movie-id", "ProviderIds": {"Tmdb": "550"}},
                ]})
            return httpx.Response(200, json={"Id": request.url.path.rsplit("/", 1)[-1]})

        transport = httpx.MockTransport(handler)
        with patch.object(
            jellyfin.httpx,
            "AsyncClient",
            side_effect=lambda **kwargs: _REAL_ASYNC_CLIENT(transport=transport, **kwargs),
        ):
            item = await jellyfin.find_movie_by_tmdb_id("http://jellyfin.local", "token", 550)

        self.assertEqual(item["Id"], "right-movie-id")

    async def test_find_movie_by_tmdb_id_returns_none_when_no_result_matches(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"Items": [{"Id": "wrong-movie-id", "ProviderIds": {"Tmdb": "9999"}}]})

        transport = httpx.MockTransport(handler)
        with patch.object(
            jellyfin.httpx,
            "AsyncClient",
            side_effect=lambda **kwargs: _REAL_ASYNC_CLIENT(transport=transport, **kwargs),
        ):
            item = await jellyfin.find_movie_by_tmdb_id("http://jellyfin.local", "token", 550)

        self.assertIsNone(item)


class JellyfinItemsBatchTests(unittest.IsolatedAsyncioTestCase):
    async def test_verified_history_replay_only_writes_mismatches(self):
        for missing, expected_calls in ((0, 1), (1, 2), (100, 101)):
            with self.subTest(missing=missing):
                calls = []

                def handler(request):
                    calls.append(request)
                    if request.method == 'GET':
                        return httpx.Response(200, json={'Items': [
                            {'Id': str(index), 'UserData': {'Played': index >= missing}}
                            for index in range(100)
                        ]})
                    return httpx.Response(200, json={})

                transport = httpx.MockTransport(handler)
                with patch.object(jellyfin.httpx, 'AsyncClient', side_effect=lambda **kwargs:
                        _REAL_ASYNC_CLIENT(transport=transport, **kwargs)):
                    result = await jellyfin.apply_watched_delta('http://jellyfin.local', 'token', 'user',
                        {str(index): None for index in range(100)}, watched=True)
                self.assertTrue(all(result.values()))
                self.assertEqual(len(calls), expected_calls)

    async def test_unknown_played_state_remains_pending(self):
        with (
            patch.object(jellyfin, 'get_items_watched_state', AsyncMock(return_value={})),
            patch.object(jellyfin, 'mark_watched', AsyncMock()) as write,
        ):
            result = await jellyfin.apply_watched_delta('http://jellyfin.local', 'token', 'user',
                {'missing': None}, watched=True)
        self.assertEqual(result, {'missing': False})
        write.assert_not_awaited()

    """#362: the already-watched check in a full push used to be one
    get_item call per item. get_items_batch/get_items_watched_state replace
    that with Items?Ids= chunks - these confirm the request shape and that a
    missing id is dropped rather than defaulted to unplayed."""

    async def test_requests_user_scoped_path_with_ids_and_userdata_field(self) -> None:
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(200, json={"Items": [
                {"Id": "a", "UserData": {"Played": True}},
                {"Id": "b", "UserData": {"Played": False}},
            ]})

        transport = httpx.MockTransport(handler)
        with patch.object(
            jellyfin.httpx,
            "AsyncClient",
            side_effect=lambda **kwargs: _REAL_ASYNC_CLIENT(transport=transport, **kwargs),
        ):
            items = await jellyfin.get_items_batch(
                "http://jellyfin.local", "token", ["a", "b"], user_id="user-id",
            )

        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0].url.path, "/Users/user-id/Items")
        self.assertEqual(requests[0].url.params["Ids"], "a,b")
        self.assertEqual(requests[0].url.params["Fields"], "UserData")
        self.assertEqual(set(items.keys()), {"a", "b"})

    async def test_admin_path_used_without_a_user_id(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.url.path, "/Items")
            return httpx.Response(200, json={"Items": []})

        transport = httpx.MockTransport(handler)
        with patch.object(
            jellyfin.httpx,
            "AsyncClient",
            side_effect=lambda **kwargs: _REAL_ASYNC_CLIENT(transport=transport, **kwargs),
        ):
            await jellyfin.get_items_batch("http://jellyfin.local", "token", ["a"])

    async def test_reuses_a_passed_in_client_instead_of_opening_a_new_one(self) -> None:
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(200, json={"Items": [{"Id": "a", "UserData": {"Played": True}}]})

        transport = httpx.MockTransport(handler)
        with patch.object(
            jellyfin.httpx,
            "AsyncClient",
            side_effect=lambda **kwargs: (_ for _ in ()).throw(AssertionError("should not open a new client")),
        ):
            async with _REAL_ASYNC_CLIENT(transport=transport) as shared_client:
                items = await jellyfin.get_items_batch(
                    "http://jellyfin.local", "token", ["a"], client=shared_client,
                )

        self.assertEqual(len(requests), 1)
        self.assertEqual(items["a"]["UserData"]["Played"], True)

    async def test_empty_id_list_short_circuits_without_a_request(self) -> None:
        with patch.object(
            jellyfin.httpx,
            "AsyncClient",
            side_effect=lambda **kwargs: (_ for _ in ()).throw(AssertionError("should not make a request")),
        ):
            self.assertEqual(await jellyfin.get_items_batch("http://jellyfin.local", "token", []), {})

    async def test_network_error_returns_empty_dict_not_an_exception(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(500)

        transport = httpx.MockTransport(handler)
        with patch.object(
            jellyfin.httpx,
            "AsyncClient",
            side_effect=lambda **kwargs: _REAL_ASYNC_CLIENT(transport=transport, **kwargs),
        ):
            items = await jellyfin.get_items_batch("http://jellyfin.local", "token", ["a"])

        self.assertEqual(items, {})

    async def test_watched_state_chunks_past_100_ids_into_multiple_requests(self) -> None:
        seen_id_counts: list[int] = []

        def handler(request: httpx.Request) -> httpx.Response:
            ids = request.url.params["Ids"].split(",")
            seen_id_counts.append(len(ids))
            return httpx.Response(200, json={
                "Items": [{"Id": i, "UserData": {"Played": True}} for i in ids],
            })

        transport = httpx.MockTransport(handler)
        item_ids = [f"item-{i}" for i in range(150)]
        with patch.object(
            jellyfin.httpx,
            "AsyncClient",
            side_effect=lambda **kwargs: _REAL_ASYNC_CLIENT(transport=transport, **kwargs),
        ):
            state = await jellyfin.get_items_watched_state("http://jellyfin.local", "token", item_ids)

        self.assertEqual(sorted(seen_id_counts), [50, 100])
        self.assertEqual(len(state), 150)
        self.assertTrue(all(state.values()))

    async def test_watched_state_omits_ids_missing_from_the_server(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            # Only "a" still exists on the server - "b" was deleted.
            return httpx.Response(200, json={"Items": [{"Id": "a", "UserData": {"Played": False}}]})

        transport = httpx.MockTransport(handler)
        with patch.object(
            jellyfin.httpx,
            "AsyncClient",
            side_effect=lambda **kwargs: _REAL_ASYNC_CLIENT(transport=transport, **kwargs),
        ):
            state = await jellyfin.get_items_watched_state("http://jellyfin.local", "token", ["a", "b"])

        self.assertEqual(state, {"a": False})
        self.assertNotIn("b", state)

    async def test_find_episode_by_ids_skips_a_wrong_first_series_result(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/Items" and request.url.params.get("IncludeItemTypes") == "Series":
                return httpx.Response(200, json={"Items": [
                    {"Id": "wrong-series-id", "ProviderIds": {"Tmdb": "9999"}},
                    {"Id": "right-series-id", "ProviderIds": {"Tmdb": "1399"}},
                ]})
            if request.url.path == "/Shows/right-series-id/Episodes":
                self.assertEqual(request.url.params.get("season"), "1")
                return httpx.Response(200, json={"Items": [{"Id": "episode-id", "IndexNumber": 1, "SeriesId": "right-series-id"}]})
            return httpx.Response(200, json={"Id": "episode-id"})

        transport = httpx.MockTransport(handler)
        with patch.object(
            jellyfin.httpx,
            "AsyncClient",
            side_effect=lambda **kwargs: _REAL_ASYNC_CLIENT(transport=transport, **kwargs),
        ):
            item = await jellyfin.find_episode_by_ids("http://jellyfin.local", "token", 1399, 1, 1)

        self.assertEqual(item["Id"], "episode-id")

    async def test_find_episode_by_ids_rejects_an_episode_from_the_wrong_series(self) -> None:
        # Belt-and-braces: even if the series step is confirmed correct, the
        # episode search result must actually belong to that series.
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/Items" and request.url.params.get("IncludeItemTypes") == "Series":
                return httpx.Response(200, json={"Items": [{"Id": "right-series-id", "ProviderIds": {"Tmdb": "1399"}}]})
            if request.url.path == "/Shows/right-series-id/Episodes":
                return httpx.Response(200, json={"Items": [{"Id": "episode-id", "IndexNumber": 1, "SeriesId": "some-other-series-id"}]})
            return httpx.Response(200, json={"Id": "episode-id"})

        transport = httpx.MockTransport(handler)
        with patch.object(
            jellyfin.httpx,
            "AsyncClient",
            side_effect=lambda **kwargs: _REAL_ASYNC_CLIENT(transport=transport, **kwargs),
        ):
            item = await jellyfin.find_episode_by_ids("http://jellyfin.local", "token", 1399, 1, 1)

        self.assertIsNone(item)


if __name__ == "__main__":
    unittest.main()
