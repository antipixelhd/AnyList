"""Focused tests for the asyncpg JSON/JSONB codec configuration."""

import os
import sys
from datetime import date, datetime, timezone
from decimal import Decimal
from enum import Enum
from pathlib import Path
from uuid import UUID
import unittest

from pydantic import BaseModel

os.environ.setdefault("SECRET_KEY", "test-secret-key")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost:5432/test")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.fast_json import json_deserializer, json_serializer
import db


class _SampleModel(BaseModel):
    title: str


class _SampleEnum(Enum):
    READY = "ready"


class TestAsyncpgJSONCodec(unittest.TestCase):
    def test_serializer_handles_nested_values_and_project_types(self):
        value = {
            "date": date(2026, 12, 28),
            "datetime": datetime(2026, 12, 28, 17, 45, 30, tzinfo=timezone.utc),
            "uuid": UUID("12345678-1234-5678-1234-567812345678"),
            "decimal": Decimal("12.50"),
            "items": [None, {"unicode": "Krak\u00f3w \u65e5\u672c\u8a9e \U0001f600"}, [1, 2, 3]],
        }

        encoded = json_serializer(value)

        self.assertIsInstance(encoded, str)
        self.assertEqual(
            json_deserializer(encoded),
            {
                "date": "2026-12-28",
                "datetime": "2026-12-28T17:45:30+00:00",
                "uuid": "12345678-1234-5678-1234-567812345678",
                "decimal": 12.5,
                "items": [None, {"unicode": "Krak\u00f3w \u65e5\u672c\u8a9e \U0001f600"}, [1, 2, 3]],
            },
        )

    def test_serializer_handles_null_arrays_and_non_finite_numbers(self):
        encoded = json_serializer({
            "null": None,
            "array": [],
            "nan": float("nan"),
            "infinity": float("inf"),
            "enum": _SampleEnum.READY,
            "set": {"a", "b"},
            "bytes": b"utf-8",
            "model": _SampleModel(title="nested"),
        })

        decoded = json_deserializer(encoded)
        self.assertEqual(decoded["null"], None)
        self.assertEqual(decoded["array"], [])
        self.assertIsNone(decoded["nan"])
        self.assertIsNone(decoded["infinity"])
        self.assertEqual(decoded["enum"], "ready")
        self.assertEqual(set(decoded["set"]), {"a", "b"})
        self.assertEqual(decoded["bytes"], "utf-8")
        self.assertEqual(decoded["model"], {"title": "nested"})

    def test_deserializer_accepts_asyncpg_text_and_bytes(self):
        self.assertEqual(json_deserializer('{"nested": [true, null]}'), {"nested": [True, None]})
        self.assertEqual(json_deserializer(b'{"nested": [true, null]}'), {"nested": [True, None]})

    def test_deserializer_rejects_malformed_json(self):
        with self.assertRaises(ValueError):
            json_deserializer("{bad json")

    def test_engine_wires_callables_into_asyncpg_dialect(self):
        dialect = db.engine.sync_engine.dialect

        self.assertEqual(dialect.name, "postgresql")
        self.assertEqual(dialect.driver, "asyncpg")
        self.assertIs(dialect._json_serializer, json_serializer)
        self.assertIs(dialect._json_deserializer, json_deserializer)


if __name__ == "__main__":
    unittest.main()
