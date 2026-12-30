import os
import unittest
os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost:5432/test")
from fastapi import HTTPException
from routers.media_playback import _validate_server_path

class UpstreamPathValidationTests(unittest.TestCase):
    def test_accepts_single_origin_relative_path(self):
        self.assertEqual(_validate_server_path('/Videos/item/stream.m3u8?x=1', 'https://media.example.test'), '/Videos/item/stream.m3u8?x=1')
    def test_rejects_double_slash_and_special_path_forms(self):
        for path in ('//evil.example/redirect', '/foo\\bar', '/foo@bar'):
            with self.assertRaises(HTTPException):
                _validate_server_path(path, 'https://media.example.test')
    def test_rejects_absolute_cross_origin_urls(self):
        with self.assertRaises(HTTPException):
            _validate_server_path('https://evil.example/steal', 'https://media.example.test')
