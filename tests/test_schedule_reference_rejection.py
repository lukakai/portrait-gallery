"""Regression: an automatically picked favorite that the scheduler rejects
(recent-outfit repeat / disliked match) must not be re-picked on retry.

Incident 2026-10-08 18:53 (CST): tomorrow's random theme day failed because the
auto-picked favorite repeated a 2026-10-03 outfit; the reservation and the
date binding stayed, so every retry would have reused the same favorite.
All tests are offline (stubbed LLM / Xiaohongshu, temporary data dirs).
"""
import asyncio
import json
import os
import sys
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from PIL import Image

APP_DIR = Path(__file__).resolve().parents[1] / "app"
sys.path.insert(0, str(APP_DIR))

from data import DailyEntry  # noqa: E402
from main import PortraitGalleryApp  # noqa: E402
from scheduler import DailyScheduler  # noqa: E402
from web_server import GalleryServer  # noqa: E402
from xiaohongshu_favorites import (  # noqa: E402
    AUTO_REJECTION_COOLDOWN_DAYS,
    XiaohongshuFavoriteLibrary,
    make_outfit_key,
)

REPEAT = "与最近 7 天已展示的整套穿搭高度相似（2026-10-03，相似度 59%）：单品 开衫、乐福鞋、半身裙"
CANDIDATE = {
    "outfit_style": "清新风",
    "reference_query": "秋季网球风运动穿搭",
    "outfit": "风格：清新风\n发型：低马尾\n穿搭：黑白波点开衫搭配黑色半身裙和乐福鞋。",
    "schedule": "09:10 在红土网球场热身",
    "schedule_prompt": "09:10 warm up on a clay tennis court",
    "schedule_details": [],
    "prompt": "adult woman warming up on a clay tennis court",
    "caption": "今天想把发球练得更稳一点。",
    "photo_style_en": "Natural daylight sports lifestyle photography.",
}


class SchedulerFailureRecordTest(unittest.TestCase):
    def run_generate(self, *, source, recent="", disliked=""):
        with tempfile.TemporaryDirectory() as tmpdir:
            scheduler = DailyScheduler({"config": {"timezone": "Asia/Shanghai"}}, tmpdir)
            reference = Path(tmpdir) / "xhs_schedule_20261009_fav.webp"
            reference.write_bytes(b"reference")
            call_llm = AsyncMock(side_effect=[json.dumps(CANDIDATE, ensure_ascii=False), None, None])
            with (
                patch.object(scheduler, "_configured_today", return_value=date(2026, 10, 9)),
                patch.object(scheduler, "_call_llm", new=call_llm),
                patch.object(scheduler, "_validate_schedule_alignment",
                             return_value=([("09:10", "在红土网球场热身")], [("09:10", "warm up")], "")),
                patch.object(scheduler, "_missing_required_periods", return_value=[]),
                patch.object(scheduler, "_valid_display_outfit", return_value=True),
                patch.object(scheduler, "_normalize_schedule_details", return_value=([], "")),
                patch.object(scheduler, "_schedule_forbidden_output_error", return_value=""),
                patch.object(scheduler, "_recent_outfit_similarity_error", return_value=recent),
                patch.object(scheduler, "_disliked_outfit_similarity_error", return_value=disliked),
                patch.object(scheduler, "_schedule_diversity_error", return_value=""),
                patch.object(scheduler, "_outfit_accessory_repeat_error", return_value=""),
            ):
                entry = asyncio.run(scheduler.generate_today(
                    outfit_reference_path=str(reference),
                    outfit_reference_selection_source=source,
                    xiaohongshu_search_query="秋季网球风运动穿搭",
                ))
            return scheduler, entry, call_llm

    def test_auto_favorite_reference_repeat_stops_and_records_the_reason(self):
        scheduler, entry, call_llm = self.run_generate(source="favorite_library", recent=REPEAT)
        self.assertEqual("fallback", entry.source)
        self.assertEqual(1, call_llm.await_count)  # hard block stops; no wasted LLM retries
        failure = scheduler.last_generation_failure()
        self.assertEqual("reference_recent_repeat", failure["code"])
        self.assertIn("2026-10-03", failure["detail"])
        self.assertEqual("favorite_library", failure["reference_selection_source"])

    def test_disliked_match_is_recorded_separately(self):
        scheduler, entry, _ = self.run_generate(source="favorite_library", disliked="与「不喜欢」记录相似")
        self.assertEqual("fallback", entry.source)
        self.assertEqual("reference_disliked", scheduler.last_generation_failure()["code"])

    def test_manual_reference_repeat_is_still_honoured_and_no_failure_is_recorded(self):
        scheduler, entry, _ = self.run_generate(source="manual", recent=REPEAT)
        self.assertEqual("ok", entry.status)
        self.assertEqual({}, scheduler.last_generation_failure())


class LibraryRejectionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.lib = XiaohongshuFavoriteLibrary(self.tmp.name, os.path.join(self.tmp.name, "img"),
                                              now=lambda: datetime(2026, 10, 8, 18, 52))
        self.a, _ = self.lib.save({"outfit_key": make_outfit_key("p", "a"), "title": "秋有秋的来意"})
        self.b, _ = self.lib.save({"outfit_key": make_outfit_key("p", "b"), "title": "秋日通勤风衣"})

    def test_rejection_releases_and_cools_down_without_consuming(self):
        first = self.lib.reserve_for_date("2026-10-09")
        rejected = self.lib.reject_for_date(first["id"], "2026-10-09", REPEAT)

        self.assertEqual({}, rejected["reservations"])
        self.assertEqual("favorites", rejected["collection"])  # nothing consumed
        self.assertEqual([], rejected["usage"])
        self.assertEqual(f"2026-10-{9 + AUTO_REJECTION_COOLDOWN_DAYS:02d}", rejected["auto_cooldown_until"])
        self.assertIn("2026-10-03", rejected["last_auto_rejection"]["reason"])
        retry = self.lib.reserve_for_date("2026-10-09")
        self.assertNotEqual(first["id"], retry["id"])  # a different outfit on retry

    def test_cooldown_blocks_automatic_picks_only_until_it_expires(self):
        self.lib.reject_for_date(self.a["id"], "2026-10-09", REPEAT)
        self.lib.reject_for_date(self.b["id"], "2026-10-09", REPEAT)
        self.assertEqual({}, self.lib.reserve_for_date("2026-10-15"))  # inside the window: nothing eligible
        self.assertTrue(self.lib.reserve_for_date("2026-10-16"))  # eligible again afterwards

    def test_manual_wear_is_never_blocked_by_the_cooldown(self):
        self.lib.reject_for_date(self.a["id"], "2026-10-09", REPEAT)
        worn = self.lib.reserve_manual(self.a["id"], "2026-10-10")
        self.assertIn("2026-10-10", worn["reservations"])

    def test_unknown_inputs_are_harmless(self):
        self.assertEqual({}, self.lib.reject_for_date("missing", "2026-10-09"))
        self.assertEqual({}, self.lib.reject_for_date(self.a["id"], "not-a-date"))


class ServerRejectionTest(unittest.IsolatedAsyncioTestCase):
    def make_server(self, root: Path, titles):
        (root / "config").mkdir(parents=True, exist_ok=True)
        (root / "config/config.yaml").write_text("gallery:\n  port: 18899\n", encoding="utf-8")
        (root / "app/references").mkdir(parents=True, exist_ok=True)
        server = GalleryServer({"paths": {"project_root": str(root)}, "gallery": {"port": 18899}},
                               str(root / "data"), str(root / "config/config.yaml"))
        server._now = lambda: datetime(2026, 10, 8, 18, 52)
        server.xiaohongshu_schedule_store.update(lambda s: {**s, "enabled": True})
        server.xiaohongshu_client.status = AsyncMock(return_value={"is_logged_in": False})
        server.xiaohongshu_client.search = AsyncMock(return_value=[])
        os.makedirs(server.xiaohongshu_favorite_dir, exist_ok=True)
        for index, title in enumerate(titles):
            name = f"f{index}.png"
            Image.new("RGB", (90, 120), "white").save(os.path.join(server.xiaohongshu_favorite_dir, name))
            server.xiaohongshu_favorites.save({"outfit_key": make_outfit_key("p", str(index)), "title": title,
                                               "images": [{"index": 0, "filename": name}]})
        return server

    async def test_retry_after_rejection_selects_a_different_favorite(self):
        with tempfile.TemporaryDirectory() as tmpdir, patch.dict(os.environ, {"GALLERY_PASSWORD": ""}):
            server = self.make_server(Path(tmpdir), ["秋有秋的来意", "秋日通勤风衣"])
            daily = {"xiaohongshu_search_query": "秋季网球风运动穿搭"}
            first = await server.ensure_xiaohongshu_schedule_reference("2026-10-09", daily, force=True)
            copy_path = Path(first["path"])

            result = server.reject_auto_favorite_schedule_reference("2026-10-09", REPEAT)
            retry = await server.ensure_xiaohongshu_schedule_reference("2026-10-09", daily, force=True)

            self.assertEqual(first["favorite_id"], result["favorite_id"])
            self.assertFalse(copy_path.exists())  # date-scoped copy cleared
            self.assertNotEqual(first["favorite_id"], retry["favorite_id"])
            rejected = server.xiaohongshu_favorites.get(first["favorite_id"])
            self.assertEqual({}, rejected["reservations"])
            self.assertEqual("favorites", rejected["collection"])

    async def test_with_no_other_favorite_the_retry_falls_back_to_the_normal_path(self):
        with tempfile.TemporaryDirectory() as tmpdir, patch.dict(os.environ, {"GALLERY_PASSWORD": ""}):
            server = self.make_server(Path(tmpdir), ["秋有秋的来意"])
            daily = {"xiaohongshu_search_query": "秋季网球风运动穿搭"}
            await server.ensure_xiaohongshu_schedule_reference("2026-10-09", daily, force=True)
            server.reject_auto_favorite_schedule_reference("2026-10-09", REPEAT)
            server.xiaohongshu_client.status.reset_mock()

            # the rejected outfit is no longer bound to the date (UI and retries see no stale pick)
            self.assertNotIn("2026-10-09", server.xiaohongshu_schedule_store.load().get("references") or {})
            retry = await server.ensure_xiaohongshu_schedule_reference("2026-10-09", daily, force=True)

            self.assertNotEqual("favorite_library", retry.get("selection_source"))
            server.xiaohongshu_client.status.assert_awaited()  # existing live-search / LLM fallback path

    async def test_manual_wear_and_live_search_records_are_left_alone(self):
        with tempfile.TemporaryDirectory() as tmpdir, patch.dict(os.environ, {"GALLERY_PASSWORD": ""}):
            server = self.make_server(Path(tmpdir), ["秋有秋的来意"])
            os.makedirs(server.xiaohongshu_reference_dir, exist_ok=True)
            Image.new("RGB", (90, 120), "white").save(os.path.join(server.xiaohongshu_reference_dir, "x.png"))
            server.xiaohongshu_reference_store.update(lambda r: {**r, "x.png": {
                "filename": "x.png", "scope": "daily_schedule", "source": "xiaohongshu"}})
            server.xiaohongshu_schedule_store.update(lambda s: {**s, "references": {
                "2026-10-09": {"filename": "x.png", "selection_source": "manual", "favorite_id": "xhsfav_x",
                               "scope": "daily_schedule", "schedule_date": "2026-10-09"},
            }})
            # precondition: the getter really sees this manual record
            self.assertEqual("xhsfav_x", server._xiaohongshu_schedule_reference("2026-10-09").get("favorite_id"))
            self.assertEqual({}, server.reject_auto_favorite_schedule_reference("2026-10-09", REPEAT))
            stored = server.xiaohongshu_schedule_store.load()["references"]["2026-10-09"]  # still there, untouched
            self.assertEqual(("x.png", "manual"), (stored["filename"], stored["selection_source"]))

    async def test_job_status_carries_the_actionable_message(self):
        with tempfile.TemporaryDirectory() as tmpdir, patch.dict(os.environ, {"GALLERY_PASSWORD": ""}):
            server = self.make_server(Path(tmpdir), [])
            failed = DailyEntry(date="2026-10-09", status="failed", source="fallback")
            failed.failure_code = "reference_recent_repeat"
            failed.failure_message = "自动选中的收藏穿搭「秋有秋的来意」与近 7 天的穿搭重复，已换下"
            server.on_theme_day = AsyncMock(return_value=failed)
            job = {}
            await server._run_theme_day_job(job, "", "tomorrow", "2026-10-09", "random")
            self.assertEqual("error", job["status"])
            self.assertEqual("reference_recent_repeat", job["reason"])
            self.assertIn("秋有秋的来意", job["message"])

            server.on_theme_day = AsyncMock(return_value=DailyEntry(date="2026-10-09", status="failed"))
            job = {}
            await server._run_theme_day_job(job, "", "tomorrow", "2026-10-09", "random")
            self.assertEqual("主题日日程生成失败，请稍后重试。", job["message"])  # unchanged default


class MainFailureHandlingTest(unittest.IsolatedAsyncioTestCase):
    def make_app(self, failure, reject_result):
        app = PortraitGalleryApp.__new__(PortraitGalleryApp)
        app._today = lambda: date(2026, 10, 8)
        app.scheduler_gen = SimpleNamespace(
            _normalize_theme_day=lambda value: value,
            generate_random_theme_day=AsyncMock(return_value="红土网球竞技挑战日"),
            record_theme_usage=Mock(),
            generate_today=AsyncMock(return_value=DailyEntry(date="2026-10-09", status="failed", source="fallback")),
            last_generation_failure=lambda: dict(failure),
        )
        app.web_server = SimpleNamespace(
            xiaohongshu_schedule_enabled=lambda: True,
            reject_auto_favorite_schedule_reference=Mock(return_value=reject_result),
        )
        app._prepare_xiaohongshu_schedule_reference = AsyncMock(return_value=(
            {"path": "/tmp/fav.webp", "selection_source": "favorite_library", "favorite_id": "xhsfav_1"},
            "秋季网球风运动穿搭",
        ))
        app._schedule_dynamic_photos = AsyncMock()
        app.data_dir = "unused"
        return app

    async def test_theme_day_failure_releases_the_favorite_and_explains_it(self):
        app = self.make_app({"code": "reference_recent_repeat", "detail": REPEAT},
                            {"favorite_id": "xhsfav_1", "title": "秋有秋的来意🖤"})
        entry = await app.generate_theme_day(target="tomorrow", mode="random", persist=False, schedule_photos=False)

        app.web_server.reject_auto_favorite_schedule_reference.assert_called_once_with("2026-10-09", REPEAT)
        self.assertEqual("reference_recent_repeat", entry.failure_code)
        self.assertIn("秋有秋的来意🖤", entry.failure_message)
        self.assertIn("再点一次", entry.failure_message)
        app.scheduler_gen.record_theme_usage.assert_not_called()  # failed theme is not recorded

    async def test_generic_failure_does_not_touch_favorites(self):
        app = self.make_app({"code": "schedule_generation_failed", "detail": "1 attempt(s)"}, {})
        entry = await app.generate_theme_day(target="tomorrow", mode="random", persist=False, schedule_photos=False)

        app.web_server.reject_auto_favorite_schedule_reference.assert_not_called()
        self.assertEqual("schedule_generation_failed", entry.failure_code)
        self.assertIn("未通过校验", entry.failure_message)


if __name__ == "__main__":
    unittest.main()
