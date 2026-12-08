"""Regression tests for LLM SSE fallback, spool grace period, forbidden-word compounds, and Gitee retirement."""
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

from PIL import Image

APP_DIR = Path(__file__).resolve().parents[1] / "app"
sys.path.insert(0, str(APP_DIR))

from image_spool import ImageSpool  # noqa: E402
from llm_helpers import extract_llm_response_text, model_unavailable  # noqa: E402
from main import PortraitGalleryApp  # noqa: E402
from scheduler import DailyScheduler  # noqa: E402
from settings import llm_choice_text  # noqa: E402
from web_server import GalleryServer  # noqa: E402


class ScheduleWindowAndPostCutoffRetryTest(unittest.TestCase):
    def test_initial_window_draw_reserves_45_minute_tail_margin(self):
        from datetime import datetime as dt

        app = PortraitGalleryApp.__new__(PortraitGalleryApp)
        app.config = {"config": {"schedule_time": "03:00-06:00"}}
        app._naive_now = lambda: dt(2026, 12, 8, 1, 0, 0)
        for _ in range(40):
            run_at = app._next_schedule_run_time()
            total_min = run_at.hour * 60 + run_at.minute
            self.assertGreaterEqual(total_min, 3 * 60)
            self.assertLessEqual(total_min, 5 * 60 + 15)

    def test_post_window_retries_every_20_min_only_when_today_has_no_schedule(self):
        from datetime import datetime as dt

        app = PortraitGalleryApp.__new__(PortraitGalleryApp)
        app.config = {"config": {"schedule_time": "03:00-06:00"}}
        app._naive_now = lambda: dt(2026, 12, 8, 6, 15, 30)
        app._open_outfit_approval_for = lambda _d: False
        app._today_schedule_entry = lambda _d="": None
        app._is_usable_schedule_entry = lambda entry: bool(entry)

        retry_at = app._next_schedule_retry_time()
        self.assertEqual(dt(2026, 12, 8, 6, 35, 0), retry_at)

        # Once today has a usable schedule, post-window retry stops
        app._today_schedule_entry = lambda _d="": {"status": "ok", "schedule": "09:00 早晨"}
        self.assertIsNone(app._next_schedule_retry_time())


class LlmHelpersOptimizationTest(unittest.TestCase):
    def test_model_unavailable_detects_upstream_not_found_payloads(self):
        detail = '[antigravity/gemini-3.8-flash] [404]: {"error": {"code": 404, "message": "Requested entity was not found.", "status": "NOT_FOUND"}}'
        self.assertTrue(model_unavailable(detail))
        self.assertFalse(model_unavailable("Read timed out"))

    def test_extract_llm_response_text_parses_sse_chunks_and_json(self):
        sse = (
            'data: {"id":"1","object":"chat.completion.chunk","choices":[{"index":0,"delta":{"role":"assistant"}}]}\n\n'
            'data: {"id":"1","object":"chat.completion.chunk","choices":[{"index":0,"delta":{"content":"刚烤好的鸡皮"}}]}\n\n'
            'data: {"id":"1","object":"chat.completion.chunk","choices":[{"index":0,"delta":{"content":"金亮，暖意融融。"}}]}\n\n'
            'data: [DONE]\n'
        )
        self.assertEqual("刚烤好的鸡皮金亮，暖意融融。", extract_llm_response_text(sse, llm_choice_text))
        standard = {"choices": [{"message": {"content": "普通JSON响应"}}]}
        self.assertEqual("普通JSON响应", extract_llm_response_text(standard, llm_choice_text))


class SpoolOrphanMinAgeTest(unittest.TestCase):
    def test_recover_orphans_respects_min_age_grace_period(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = os.path.join(tmpdir, "data")
            gallery_dir = os.path.join(tmpdir, "gallery")
            os.makedirs(gallery_dir, exist_ok=True)
            spool = ImageSpool(data_dir, gallery_dir, {})
            os.makedirs(spool.spool_dir, exist_ok=True)
            img_path = os.path.join(spool.spool_dir, "schedule_2056_abc123_1796561814.png")
            Image.new("RGB", (32, 32), "white").save(img_path)

            # Fresh in-flight file should not be hijacked when min_age_seconds=300
            self.assertEqual(0, spool.recover_orphans(min_age_seconds=300))

            # Once older than min_age_seconds (or on startup with 0s), it is recovered
            old_ts = time.time() - 600
            os.utime(img_path, (old_ts, old_ts))
            self.assertEqual(1, spool.recover_orphans(min_age_seconds=300))


class ForbiddenBagCompoundTest(unittest.TestCase):
    def test_single_char_bag_allows_food_and_common_verbs_but_blocks_bags(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            scheduler = DailyScheduler({"schedule": {"forbidden_keywords": ["包"]}}, tmpdir)
            safe_plan = {
                "outfit": "米白色针织开衫搭配深蓝直筒裤",
                "schedule": "09:10 品尝现烤牛角包与小笼包，行程包含手作体验，走进雅致包间休息",
                "caption": "感觉整个冬天都被这点暖意包住了",
                "prompt": "eating croissant in a cozy wooden cafe",
            }
            self.assertEqual("", scheduler._schedule_forbidden_output_error(safe_plan))

            bag_plan_zh = dict(safe_plan, outfit="米白色针织开衫，肩背黑色斜挎包")
            self.assertIn("包", scheduler._schedule_forbidden_output_error(bag_plan_zh))

            bag_plan_en = dict(safe_plan, prompt="walking down the street carrying a leather handbag")
            self.assertIn("handbag", scheduler._schedule_forbidden_output_error(bag_plan_en))


class GiteeRetirementModelFilterTest(unittest.TestCase):
    def test_z_image_turbo_and_gitee_are_excluded_from_image_models(self):
        self.assertFalse(GalleryServer._is_image_model_id("z-image-turbo"))
        self.assertFalse(GalleryServer._is_image_model_id("gitee/z-image-turbo"))
        self.assertEqual("", GalleryServer._normalize_image_model_id("z-image-turbo"))
        self.assertTrue(GalleryServer._is_image_model_id("gpt-image-2.5-sunburst"))


if __name__ == "__main__":
    unittest.main()
