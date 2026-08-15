import sys
import tempfile
import unittest
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


APP_DIR = Path(__file__).resolve().parents[1] / "app"
sys.path.insert(0, str(APP_DIR))

from image_gen import ImageGenerator  # noqa: E402
from image_spool import ImageSpool, atomic_write_bytes  # noqa: E402
from store import ScheduleStore  # noqa: E402
from web_server import GalleryServer  # noqa: E402
from settings import ensure_image_storage_dir, image_storage_status  # noqa: E402


class NasImageStorageTest(unittest.TestCase):
    def test_required_mount_must_be_online(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            mount = Path(tmpdir) / "nas"
            image_dir = mount / "gallery"
            config = {"gallery": {"required_image_mount": str(mount)}}

            ready, error = ensure_image_storage_dir(config, str(image_dir))

            self.assertFalse(ready)
            self.assertIn("offline", error)
            self.assertFalse(image_dir.exists())

    def test_mounted_writable_directory_is_ready(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            mount = Path(tmpdir) / "nas"
            image_dir = mount / "gallery"
            mount.mkdir()
            config = {"gallery": {"required_image_mount": str(mount)}}

            with patch("settings.os.path.ismount", return_value=True):
                ready, error = ensure_image_storage_dir(config, str(image_dir))
                status_ready, status_error = image_storage_status(config, str(image_dir))

            self.assertTrue(ready, error)
            self.assertTrue(status_ready, status_error)
            self.assertTrue(image_dir.is_dir())


class NasImageGenerationGuardTest(unittest.IsolatedAsyncioTestCase):
    async def test_generation_runs_against_local_spool_when_mount_is_offline(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            mount = Path(tmpdir) / "nas"
            spool_dir = Path(tmpdir) / "spool"
            generator = ImageGenerator.__new__(ImageGenerator)
            generator.config = {"gallery": {"required_image_mount": str(mount)}}
            generator.config_path = ""
            generator.data_dir = tmpdir
            generator.output_dir = str(spool_dir)
            generator.gallery_dir = str(mount / "gallery")
            generator.spool = ImageSpool(tmpdir, generator.gallery_dir, generator.config)
            generator.default_engine = "gptimage"
            generator.script_dir = tmpdir
            generator.python_executable = sys.executable
            (Path(tmpdir) / "generate.py").write_text("# test fixture\n", encoding="utf-8")

            output = spool_dir / "custom_1.png"
            output.parent.mkdir()
            output.write_bytes(b"image")
            completed = SimpleNamespace(
                returncode=0,
                stdout=f"SUCCESS:{output}\n",
                stderr="",
            )
            with patch("image_gen.subprocess.run", return_value=completed) as run:
                result = await generator.generate("test prompt")

            self.assertEqual("custom_1.png", result)
            run.assert_called_once()
            self.assertEqual(str(spool_dir), run.call_args.kwargs["env"]["ZHUZHU_MEDIA_DIR"])
            self.assertEqual(str(mount / "gallery"), run.call_args.kwargs["env"]["ZHUZHU_GALLERY_DIR"])


class ImageSpoolTest(unittest.TestCase):
    def test_atomic_write_leaves_only_complete_file(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = atomic_write_bytes(tmpdir, "photo.png", b"complete-image")

            self.assertEqual(b"complete-image", Path(path).read_bytes())
            self.assertEqual(["photo.png"], sorted(os.listdir(tmpdir)))

    def test_offline_nas_retains_local_file_and_pending_record(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            mount = Path(tmpdir) / "nas"
            gallery = mount / "gallery"
            config = {"gallery": {"required_image_mount": str(mount)}}
            spool = ImageSpool(tmpdir, str(gallery), config)
            local = Path(spool.spool_dir) / "schedule_0812_a.png"
            atomic_write_bytes(spool.spool_dir, local.name, b"source")
            spool.enqueue(str(local), local.name, {
                "date": "2026-08-14",
                "time": "08:12",
                "source": "cron",
                "status": "ok",
            })

            self.assertIsNone(spool.sync_one(local.name))
            self.assertTrue(local.is_file())
            self.assertTrue(spool.has_pending(local.name))
            entry = ScheduleStore(tmpdir).load()[local.name]
            self.assertEqual("pending_local_sync", entry["storage_status"])

    def test_restart_recovery_syncs_once_and_removes_local_source(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            mount = Path(tmpdir) / "nas"
            gallery = mount / "gallery"
            config = {"gallery": {"required_image_mount": str(mount)}}
            spool = ImageSpool(tmpdir, str(gallery), config)
            local = Path(spool.spool_dir) / "schedule_1027_b.png"
            atomic_write_bytes(spool.spool_dir, local.name, b"durable-source")
            spool.enqueue(str(local), local.name, {
                "date": "2026-08-14",
                "time": "10:27",
                "source": "cron",
                "status": "ok",
            })

            gallery.mkdir(parents=True)
            restarted = ImageSpool(tmpdir, str(gallery), config)
            with patch("image_spool.os.path.ismount", return_value=True):
                completed = restarted.sync_pending()
                completed_again = restarted.sync_pending()

            self.assertEqual(1, len(completed))
            self.assertEqual([], completed_again)
            self.assertEqual(b"durable-source", (gallery / local.name).read_bytes())
            self.assertFalse(local.exists())
            self.assertFalse(restarted.has_pending(local.name))
            entry = ScheduleStore(tmpdir).load()[local.name]
            self.assertEqual("synced", entry["storage_status"])

    def test_orphan_scan_recovers_file_saved_before_queue_write(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            gallery = Path(tmpdir) / "gallery"
            spool = ImageSpool(tmpdir, str(gallery), {})
            local = Path(spool.spool_dir) / "schedule_1243_c.png"
            atomic_write_bytes(spool.spool_dir, local.name, b"orphan")

            recovered = spool.recover_orphans()

            self.assertEqual(1, recovered)
            self.assertTrue(spool.has_pending(local.name))
            entry = ScheduleStore(tmpdir).load()[local.name]
            self.assertEqual("pending", entry["delivery_status"])
            self.assertEqual(0, spool.recover_orphans())

    def test_discard_removes_queue_record(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            gallery = Path(tmpdir) / "gallery"
            spool = ImageSpool(tmpdir, str(gallery), {})
            local = Path(spool.spool_dir) / "temporary.png"
            atomic_write_bytes(spool.spool_dir, local.name, b"temporary")
            spool.enqueue(str(local), local.name, {"status": "ok"})

            self.assertTrue(spool.discard(local.name, remove_local=True))
            self.assertFalse(spool.has_pending(local.name))
            self.assertFalse(local.exists())

    def test_precise_edit_orphan_is_not_registered_as_gallery_photo(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            gallery = Path(tmpdir) / "gallery"
            spool = ImageSpool(tmpdir, str(gallery), {})
            local = Path(spool.spool_dir) / "custom_edit.png"
            atomic_write_bytes(spool.spool_dir, local.name, b"edit")
            from store import ImageMetadataStore
            ImageMetadataStore(tmpdir).save({local.name: {"precise_edit": True}})

            self.assertEqual(0, spool.recover_orphans())
            self.assertFalse(spool.has_pending(local.name))

    def test_background_sync_waits_until_delivery_is_not_active(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            gallery = Path(tmpdir) / "gallery"
            gallery.mkdir()
            spool = ImageSpool(tmpdir, str(gallery), {})
            local = Path(spool.spool_dir) / "schedule_1542_d.png"
            atomic_write_bytes(spool.spool_dir, local.name, b"delivery-source")
            spool.enqueue(str(local), local.name, {
                "source": "cron",
                "status": "ok",
                "delivery_status": "sending",
            })

            self.assertEqual([], spool.sync_pending())
            self.assertTrue(local.exists())
            spool.update_entry(local.name, {"delivery_status": "sent"})
            self.assertEqual(1, len(spool.sync_pending()))
            self.assertFalse(local.exists())


class ImageSpoolApiTest(unittest.IsolatedAsyncioTestCase):
    async def test_photo_jobs_exposes_local_pending_summary(self):
        server = GalleryServer.__new__(GalleryServer)
        server.image_spool = SimpleNamespace(summary=lambda: {
            "status": "ok",
            "pending_count": 2,
            "pending_bytes": 123,
            "path": "/local/spool",
            "message": "",
        })
        server.on_list_photo_jobs = lambda: []
        server.get_photo_job_limit = lambda: 8
        server._today_completed_photo_count = lambda: 0
        server._today = lambda: __import__("datetime").date(2026, 8, 14)

        response = await server.handle_photo_jobs(SimpleNamespace())
        payload = __import__("json").loads(response.text)

        self.assertEqual(2, payload["local_sync"]["pending_count"])
        self.assertEqual(123, payload["local_sync"]["pending_bytes"])


if __name__ == "__main__":
    unittest.main()
