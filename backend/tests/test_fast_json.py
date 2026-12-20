import asyncio
import unittest
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from uuid import UUID

import httpx
from fastapi import APIRouter, BackgroundTasks, FastAPI, Response
from pydantic import BaseModel

from core.fast_json import FastJSONRoute


class Color(str, Enum):
    BLUE = "blue"


class Item(BaseModel):
    value: int


class FastJSONTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.called = asyncio.Event()
        app = FastAPI()
        router = APIRouter(route_class=FastJSONRoute)

        @router.get("/plain")
        async def plain(response: Response, background: BackgroundTasks):
            response.status_code = 201
            response.headers["X-Test"] = "yes"
            response.set_cookie("session", "ok")
            background.add_task(self.called.set)
            return {
                "datetime": datetime(2026, 12, 20, 10, 11, 12),
                "date": date(2026, 12, 20),
                "enum": Color.BLUE,
                "decimal": Decimal("1.25"),
                "uuid": UUID("00000000-0000-0000-0000-000000000001"),
                "model": Item(value=3),
                "set": {"a"},
                "bytes": b"utf8",
            }

        @router.get("/model", response_model=Item)
        async def model():
            return Item(value=4)

        app.include_router(router)
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        )

    async def asyncTearDown(self):
        await self.client.aclose()

    async def test_plain_values_and_response_state(self):
        response = await self.client.get("/plain")
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.headers["x-test"], "yes")
        self.assertIn("session=ok", response.headers["set-cookie"])
        payload = response.json()
        self.assertEqual(payload["datetime"], "2026-12-20T10:11:12")
        self.assertEqual(payload["date"], "2026-12-20")
        self.assertEqual(payload["enum"], "blue")
        self.assertEqual(payload["decimal"], 1.25)
        self.assertEqual(payload["uuid"], "00000000-0000-0000-0000-000000000001")
        self.assertEqual(payload["model"], {"value": 3})
        self.assertEqual(payload["set"], ["a"])
        self.assertEqual(payload["bytes"], "utf8")
        self.assertTrue(self.called.is_set())

    async def test_response_model_keeps_validation_path(self):
        response = await self.client.get("/model")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"value": 4})
