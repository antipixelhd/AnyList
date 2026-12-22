import os
import unittest
from unittest.mock import AsyncMock, patch

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault(
    "DATABASE_URL",
    "postgresql+asyncpg://test:test@localhost/test",
)
from core import scheduler

from core import cloud_actions, favorite_sync, stream_actions
from core import watch_intents
from core import streaming_library


class _Scalars:
    def __init__(self, values):
        self.values = values

    def all(self):
        return self.values


class _Result:
    def __init__(self, values):
        self.values = values

    def scalars(self):
        return _Scalars(self.values)

    def all(self):
        return self.values


class _Session:
    def __init__(self, user_ids=()):
        self.execute = AsyncMock(return_value=_Result(list(user_ids)))

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False


class _Factory:
    def __init__(self, user_ids):
        self.sessions = [_Session(), _Session(user_ids)] + [_Session() for _ in user_ids]

    def __call__(self):
        return self.sessions.pop(0)


class StreamActionRetryTests(unittest.IsolatedAsyncioTestCase):
    async def test_retries_every_pending_user_in_a_separate_session(self):
        factory = _Factory([4, 9])
        dispatch = AsyncMock()
        watch_dispatch = AsyncMock()
        cloud_dispatch = AsyncMock()
        favorite_dispatch = AsyncMock()
        library_dispatch = AsyncMock()
        with patch.object(stream_actions, "dispatch_stream_actions", dispatch), \
             patch.object(watch_intents, "dispatch_watch_intents", watch_dispatch), \
             patch.object(favorite_sync, "dispatch", favorite_dispatch), \
             patch.object(cloud_actions, "dispatch_cloud_actions", cloud_dispatch), \
             patch.object(streaming_library, "dispatch_pending_library_deliveries", library_dispatch):
            await scheduler._dispatch_pending_stream_actions_once(factory)

        self.assertEqual([call.args[1] for call in dispatch.await_args_list], [4, 9])
        self.assertEqual([call.args[1] for call in watch_dispatch.await_args_list], [4, 9])
        self.assertEqual([call.args[1] for call in favorite_dispatch.await_args_list], [4, 9])
        self.assertEqual([call.args[1] for call in cloud_dispatch.await_args_list], [4, 9])
        self.assertEqual([call.args[1] for call in library_dispatch.await_args_list], [4, 9])
        self.assertIsNot(dispatch.await_args_list[0].args[0], dispatch.await_args_list[1].args[0])

    async def test_one_user_failure_does_not_block_the_next(self):
        factory = _Factory([4, 9])
        dispatch = AsyncMock(side_effect=[RuntimeError("remote body"), None])
        watch_dispatch = AsyncMock()
        cloud_dispatch = AsyncMock()
        favorite_dispatch = AsyncMock()
        library_dispatch = AsyncMock()
        with patch.object(stream_actions, "dispatch_stream_actions", dispatch), \
             patch.object(watch_intents, "dispatch_watch_intents", watch_dispatch), \
             patch.object(favorite_sync, "dispatch", favorite_dispatch), \
             patch.object(cloud_actions, "dispatch_cloud_actions", cloud_dispatch), \
             patch.object(streaming_library, "dispatch_pending_library_deliveries", library_dispatch):
            await scheduler._dispatch_pending_stream_actions_once(factory)

        self.assertEqual([call.args[1] for call in dispatch.await_args_list], [4, 9])
        self.assertEqual([call.args[1] for call in watch_dispatch.await_args_list], [4, 9])
        self.assertEqual([call.args[1] for call in favorite_dispatch.await_args_list], [4, 9])
        self.assertEqual([call.args[1] for call in cloud_dispatch.await_args_list], [9])
        self.assertEqual([call.args[1] for call in library_dispatch.await_args_list], [4, 9])
