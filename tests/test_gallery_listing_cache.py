"""Gallery list rebuilds on a slow NAS: remembered file existence, non-blocking handler."""
import asyncio
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from web_server import GalleryServer  # noqa: E402


def make_server(root: Path) -> GalleryServer:
    (root / "config").mkdir(parents=True, exist_ok=True)
    (root / "config/config.yaml").write_text("gallery:\n  port: 18899\n", encoding="utf-8")
    (root / "app/references").mkdir(parents=True, exist_ok=True)
    return GalleryServer({"paths": {"project_root": str(root)}, "gallery": {"port": 18899}},
                         str(root / "data"), str(root / "config/config.yaml"))


def write_records(server: GalleryServer, names):
    data = {n: {"image_filename": n, "status": "ok", "date": "2026-11-0%d" % (i % 6 + 1), "source": "cron"}
            for i, n in enumerate(names)}
    path = Path(server.data_dir) / "schedule_data.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    os.utime(path, None)


class GalleryListingCacheTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = patch.dict(os.environ, {"GALLERY_PASSWORD": ""})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.server = make_server(Path(self.tmp.name))
        os.makedirs(self.server.image_dir, exist_ok=True)
        self.checks = []
        real = self.server._image_exists
        self.server._image_exists = lambda name: self.checks.append(name) or real(name)

    def touch(self, *names):
        for n in names:
            Path(self.server.image_dir, n).write_bytes(b"png")

    def listed(self):
        return sorted(e.get("image_filename") for e in self.server._load_all_entries())

    def test_rebuild_after_a_new_photo_rechecks_only_new_or_missing_names(self):
        self.touch("a.png", "b.png", "c.png")
        write_records(self.server, ["a.png", "b.png", "c.png", "gone.png"])
        self.assertEqual(["a.png", "b.png", "c.png"], self.listed())       # missing file still hidden
        self.checks.clear()
        time.sleep(0.01)
        self.touch("d.png")
        write_records(self.server, ["a.png", "b.png", "c.png", "gone.png", "d.png"])  # data changed
        self.assertEqual(["a.png", "b.png", "c.png", "d.png"], self.listed())
        self.assertEqual({"gone.png", "d.png"}, {n for n in self.checks if n.endswith(".png")})  # not a/b/c again

    def test_remembered_entries_expire(self):
        self.touch("a.png")
        write_records(self.server, ["a.png"])
        self.listed()
        self.server._gallery_exists_cache["a.png"] -= self.server.GALLERY_EXISTS_CACHE_SECONDS + 1
        self.checks.clear()
        time.sleep(0.01)
        write_records(self.server, ["a.png"])
        self.listed()
        self.assertIn("a.png", self.checks)                                    # re-verified after expiry


class GalleryHandlerDoesNotBlockTest(unittest.IsolatedAsyncioTestCase):
    async def test_slow_rebuild_does_not_block_other_requests(self):
        from aiohttp.test_utils import TestClient, TestServer

        with tempfile.TemporaryDirectory() as tmpdir, patch.dict(os.environ, {"GALLERY_PASSWORD": ""}):
            server = make_server(Path(tmpdir))
            server._load_all_entries = lambda *a, **k: (time.sleep(0.8), [])[1]   # a slow NAS rebuild
            async with TestClient(TestServer(server.app)) as client:
                t0 = time.monotonic()  # timed from before the slow request: a blocked loop stalls everything
                gallery = asyncio.ensure_future(client.get("/api/gallery?limit=48&include_prompt=false"))
                await asyncio.sleep(0.05)
                health = await client.get("/api/health")
                health_elapsed = time.monotonic() - t0
                response = await gallery
                self.assertEqual(200, response.status)
                self.assertIn(health.status, (200, 503))
                self.assertLess(health_elapsed, 0.5)                              # answered during the rebuild


if __name__ == "__main__":
    unittest.main()
