"""Contract checks for the isolated Jellyfin service."""
import unittest
from unittest.mock import patch

import httpx

import server


class JellyfinFixtureTests(unittest.IsolatedAsyncioTestCase):
    async def test_private_playlist_belongs_to_authenticated_account(self):
        transport = httpx.ASGITransport(app=server.jellyfin)
        with patch.object(server, "media_server_delay", 0):
            async with httpx.AsyncClient(transport=transport, base_url="http://fixture") as client:
                self.assertEqual((await client.get("/Users/Me")).status_code, 401)
                for user in ("stress-0000", "stress-0004"):
                    client.headers["Authorization"] = f'MediaBrowser Token="synthetic-token-{user}"'
                    self.assertEqual((await client.get("/Users/Me")).json()["Id"], user)
                    result = await client.get("/Items", params={"IncludeItemTypes": "Playlist", "UserId": user})
                    playlist = result.json()["Items"][0]
                    self.assertEqual(playlist["Name"], "Library")
                    path = "/Playlists/" + playlist["Id"]
                    self.assertFalse((await client.get(path)).json()["OpenAccess"])
                    self.assertEqual((await client.get(path + "/Users")).json(), [])
                    self.assertEqual((await client.get(path + "/Items")).json()["TotalRecordCount"], 0)
                    self.assertEqual((await client.get(f"/Users/{user}/Items")).json()["TotalRecordCount"], 48)
                self.assertEqual((await client.get("/Playlists/library-stress-0000/Items")).status_code, 403)
                self.assertEqual((await client.get("/Users/stress-0000/Items")).status_code, 403)
