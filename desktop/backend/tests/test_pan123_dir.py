from __future__ import annotations

import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock

from app.pan123_dir import browse_pan123_dir


def _mock_pan_client(files_by_parent=None):
    files_by_parent = files_by_parent or {
        "100": [
            {"fileId": 1, "name": "a.mkv", "type": 0, "size": 10},
            {"fileId": 2, "name": "剧集", "type": 1, "size": 0},
        ],
        "2": [{"fileId": 3, "name": "b.mkv", "type": 0, "size": 20}],
    }
    client = MagicMock()
    client.list_files = AsyncMock(side_effect=lambda parent: files_by_parent.get(str(parent), []))
    return client


class Pan123DirBrowseTests(unittest.TestCase):
    def test_browse_root_and_descend(self):
        async def run() -> None:
            client = _mock_pan_client()
            root = await browse_pan123_dir(client, 0)
            self.assertTrue(root["ok"])
            self.assertEqual(root["parentId"], 0)
            self.assertEqual([item["name"] for item in root["directories"]], [])
            self.assertEqual([item["name"] for item in root["files"]], [])
            inside = await browse_pan123_dir(client, 2)
            self.assertEqual([item["name"] for item in inside["files"]], ["b.mkv"])
            self.assertEqual(inside["directories"], [])

        asyncio.run(run())

    def test_browse_separates_directories(self):
        async def run() -> None:
            client = _mock_pan_client(
                {"0": [{"fileId": 1, "name": "a.mkv", "type": 0, "size": 10}, {"fileId": 2, "name": "剧集", "type": 1, "size": 0}]}
            )
            data = await browse_pan123_dir(client, 0)
            self.assertEqual([item["name"] for item in data["directories"]], ["剧集"])
            self.assertEqual([item["name"] for item in data["files"]], ["a.mkv"])

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
