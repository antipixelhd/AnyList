import os
import unittest
from types import SimpleNamespace

os.environ.setdefault("SECRET_KEY", "test-http-cache-secret")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://postgres:postgres@127.0.0.1:5432/anylist_test")

from fastapi import FastAPI
from fastapi.responses import JSONResponse, Response
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel

from core.fast_json import FastJSONRoute
from core.http_cache import ConditionalETagMiddleware, etag_matches, weak_etag_for_bytes
from core.statistics_snapshots import _filter_overview_section
from core.tracking_projection import notification_media_data
from models.base import MediaType


class HttpCacheMiddlewareTests(unittest.IsolatedAsyncioTestCase):
    async def test_etag_and_304_on_eligible_json_preserves_cache_control(self):
        app = FastAPI()
        app.router.route_class = FastJSONRoute
        app.add_middleware(ConditionalETagMiddleware)

        state = {"value": 1}

        @app.get("/tracking/sample")
        async def sample(response: Response):
            response.headers["Cache-Control"] = "private, no-store"
            return {"value": state["value"], "items": ["a", "b"]}

        @app.get("/auth/secret")
        async def auth_secret(response: Response):
            response.headers["Cache-Control"] = "private, no-store"
            return {"secret": True}

        @app.get("/tracking/stream-test")
        async def stream_test():
            return JSONResponse({"ok": True})

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            r1 = await client.get("/tracking/sample")
            self.assertEqual(r1.status_code, 200)
            self.assertEqual(r1.headers["cache-control"], "private, no-store")
            etag = r1.headers.get("etag")
            self.assertIsNotNone(etag)
            self.assertTrue(etag.startswith('W/"'))

            # Repeat with matching If-None-Match -> 0-byte 304 Not Modified.
            r2 = await client.get("/tracking/sample", headers={"If-None-Match": etag})
            self.assertEqual(r2.status_code, 304)
            self.assertEqual(r2.content, b"")
            self.assertEqual(r2.headers["etag"], etag)
            self.assertEqual(r2.headers["cache-control"], "private, no-store")

            # Mutated payload changes ETag -> fresh 200.
            state["value"] = 2
            r3 = await client.get("/tracking/sample", headers={"If-None-Match": etag})
            self.assertEqual(r3.status_code, 200)
            self.assertEqual(r3.json()["value"], 2)
            self.assertNotEqual(r3.headers["etag"], etag)

            # Auth routes and stream=true bypass middleware completely.
            r_auth = await client.get("/auth/secret")
            self.assertIsNone(r_auth.headers.get("etag"))
            r_stream = await client.get("/tracking/stream-test?stream=true")
            self.assertIsNone(r_stream.headers.get("etag"))

    async def test_fast_json_route_respects_response_model_exclude_none(self):
        class ItemOut(BaseModel):
            id: int
            label: str | None = None

        app = FastAPI()
        app.router.route_class = FastJSONRoute

        @app.get("/item", response_model=ItemOut, response_model_exclude_none=True)
        async def get_item():
            return ItemOut(id=7, label=None)

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/item")
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.json(), {"id": 7})

    def test_etag_matching_rfc9110_weak_comparison(self):
        tag = weak_etag_for_bytes(b'{"hello":"world"}')
        self.assertTrue(etag_matches(tag, tag))
        self.assertTrue(etag_matches(tag[2:], tag))
        self.assertTrue(etag_matches(f'"other", {tag}', tag))
        self.assertTrue(etag_matches("*", tag))
        self.assertFalse(etag_matches('"different"', tag))
        self.assertFalse(etag_matches(None, tag))

    def test_statistics_section_projection_does_not_mutate_cached_snapshot(self):
        full = {
            "media_type": "all",
            "totals": {"listed_titles": 10},
            "genres": [{"key": "drama"}],
            "actors": [{"key": "a1"}],
            "studios": [{"key": "s1"}],
            "staff": [{"key": "st1"}],
        }
        ov = _filter_overview_section(full, "overview")
        self.assertEqual(ov["genres"], [])
        self.assertEqual(ov["actors"], [])
        self.assertEqual(ov["studios"], [])
        self.assertEqual(ov["staff"], [])
        # Original cached snapshot untouched.
        self.assertEqual(len(full["actors"]), 1)

        actors_only = _filter_overview_section(full, "actors")
        self.assertEqual(actors_only["actors"], [{"key": "a1"}])
        self.assertEqual(actors_only["genres"], [])
        self.assertEqual(actors_only["studios"], [])
        self.assertEqual(actors_only["staff"], [])

        unfiltered = _filter_overview_section(full, None)
        self.assertIs(unfiltered, full)

    def test_notification_media_data_omits_bulky_fields(self):
        media = SimpleNamespace(
            id=42,
            title="Test Movie",
            media_type=MediaType.movie,
            poster_path="/poster.jpg",
            backdrop_path="/backdrop.jpg",
            overview="A very long plot overview " * 100,
            release_date="2024-05-01",
            runtime=128,
            tmdb_id=550,
            tmdb_data={
                "runtime": 128,
                "production_companies": [{"id": 1, "name": "Studio"}],
                "networks": [{"id": 2, "name": "Net"}],
                "tagline": "Tagline",
            },
        )
        compact = notification_media_data(media)
        self.assertEqual(compact["id"], 42)
        self.assertEqual(compact["title"], "Test Movie")
        self.assertEqual(compact["type"], "movie")
        self.assertEqual(compact["poster"], "/poster.jpg")
        self.assertEqual(compact["year"], "2024")
        self.assertEqual(compact["runtime"], 128)
        self.assertEqual(compact["tmdb_id"], 550)
        for bulky in ("overview", "backdrop", "networks", "studios", "creators", "tagline"):
            self.assertNotIn(bulky, compact)


if __name__ == "__main__":
    unittest.main()
