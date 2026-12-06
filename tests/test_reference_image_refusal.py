"""Schedule planning when the provider refuses the attached outfit image (offline)."""
import asyncio
import json
import sys
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

from test_outfit_repeat_approval import FAV_REF, FAV_REF_2, MANUAL_REF, TARGET, Harness, draft, saved_entry  # noqa: E402
from data import DailyEntry  # noqa: E402
from scheduler import DailyScheduler  # noqa: E402
from xiaohongshu_favorites import XiaohongshuFavoriteLibrary, make_outfit_key  # noqa: E402

# The provider's actual reply on 2026-10-23 (no JSON, refuses the input image).
REFUSAL = ("The model could not generate output because the input image violates Google's "
           "[Generative AI Prohibited Use policy](https://policies.google.com/terms/generative-ai/use-policy).")


class RefusalDetectionTest(unittest.TestCase):
    def test_detects_only_input_image_refusals(self):
        self.assertTrue(DailyScheduler._is_input_image_refusal(REFUSAL))
        self.assertTrue(DailyScheduler._is_input_image_refusal("finish_reason: IMAGE_SAFETY"))
        self.assertFalse(DailyScheduler._is_input_image_refusal('{"schedule": "09:00 出门", "note": "input image violates"}'))
        self.assertFalse(DailyScheduler._is_input_image_refusal("Sorry, I could not produce JSON this time."))
        self.assertFalse(DailyScheduler._is_input_image_refusal("Please follow the content policy."))


class SchedulerStopsOnRefusalTest(unittest.TestCase):
    def run_generate(self, *, with_reference: bool):
        with tempfile.TemporaryDirectory() as tmpdir:
            scheduler = DailyScheduler({"config": {"timezone": "Asia/Shanghai"}}, tmpdir)
            reference = Path(tmpdir) / "xhs_schedule_20261023_fav.webp"
            reference.write_bytes(b"ref")
            call_llm = AsyncMock(return_value=REFUSAL)
            kwargs = {"outfit_reference_path": str(reference), "outfit_reference_selection_source": "favorite_library"} if with_reference else {}
            with patch.object(scheduler, "_configured_today", return_value=date(2026, 10, 23)), \
                 patch.object(scheduler, "_call_llm", new=call_llm):
                entry = asyncio.run(scheduler.generate_today(**kwargs))
            return scheduler, entry, call_llm

    def test_refused_reference_image_stops_after_the_first_call(self):
        scheduler, entry, call_llm = self.run_generate(with_reference=True)
        self.assertEqual("fallback", entry.source)
        self.assertEqual(1, call_llm.await_count)  # previously the whole prompt ladder (5 attempts)
        failure = scheduler.last_generation_failure()
        self.assertEqual("reference_rejected_by_provider", failure["code"])
        self.assertIn("input image", failure["detail"])

    def test_without_a_reference_image_the_normal_retry_ladder_is_unchanged(self):
        scheduler, entry, call_llm = self.run_generate(with_reference=False)
        self.assertEqual("fallback", entry.source)
        self.assertGreater(call_llm.await_count, 1)
        self.assertEqual("schedule_generation_failed", scheduler.last_generation_failure()["code"])


def refused() -> DailyEntry:
    return DailyEntry(date=TARGET, status="failed", source="fallback")


class ThemeDaySwapTest(unittest.IsolatedAsyncioTestCase):
    def harness(self, tmpdir, entries, refs, failures):
        h = Harness(tmpdir, entries, refs)
        codes = list(failures)
        h.app.scheduler_gen.last_generation_failure = lambda: codes.pop(0) if codes else {}
        return h

    async def test_refused_favorite_is_released_and_another_outfit_is_used_with_the_same_theme(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            h = self.harness(tmpdir, [refused(), draft("B", warn=False)], [FAV_REF, FAV_REF_2],
                             [{"code": "reference_rejected_by_provider", "detail": REFUSAL}])
            entry = await (await h.start())
            self.assertEqual("ok", entry.status)
            self.assertEqual("09:00 B", saved_entry(tmpdir)["schedule"])
            h.app.scheduler_gen.generate_random_theme_day.assert_awaited_once()  # theme kept
            calls = h.app.scheduler_gen.generate_today.await_args_list
            self.assertEqual(calls[0].kwargs["theme_day"], calls[1].kwargs["theme_day"])
            reject = h.app.web_server.reject_auto_favorite_schedule_reference
            reject.assert_called_once()
            self.assertEqual(365, reject.call_args.kwargs["cooldown_days"])

    async def test_consecutive_refusals_end_in_one_text_only_plan(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            failure = {"code": "reference_rejected_by_provider", "detail": REFUSAL}
            h = self.harness(tmpdir, [refused(), refused(), refused(), draft("T", warn=False)],
                             [FAV_REF, FAV_REF_2, FAV_REF], [dict(failure), dict(failure), dict(failure)])
            entry = await (await h.start())
            calls = h.app.scheduler_gen.generate_today.await_args_list
            self.assertEqual(4, len(calls))                                   # 1 + 2 swaps + 1 text-only
            self.assertTrue(all("outfit_reference_path" in c.kwargs for c in calls[:3]))
            self.assertNotIn("outfit_reference_path", calls[3].kwargs)        # no image sent at all
            self.assertEqual(len({c.kwargs["theme_day"] for c in calls}), 1)  # same theme throughout
            self.assertEqual(3, h.app._prepare_xiaohongshu_schedule_reference.await_count)  # no 4th pick
            self.assertEqual("ok", entry.status)
            saved = saved_entry(tmpdir)
            self.assertEqual("09:00 T", saved["schedule"])
            self.assertTrue(saved["outfit_reference_disabled"])               # photo jobs won't reuse refused refs
            self.assertEqual("provider_refused_reference_images", saved["outfit_reference_disabled_reason"])

    async def test_the_same_refused_image_is_never_sent_again(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            same_a, same_b, other = (Path(tmpdir) / n for n in ("a.webp", "b.webp", "c.webp"))
            same_a.write_bytes(b"identical-picture"); same_b.write_bytes(b"identical-picture"); other.write_bytes(b"other")
            refs = [{**FAV_REF, "path": str(same_a)},
                    {"path": str(same_b), "selection_source": "keyword_search", "title": "搜索结果"},
                    {**FAV_REF_2, "path": str(other)}]
            h = self.harness(tmpdir, [refused(), draft("C", warn=False)], refs,
                             [{"code": "reference_rejected_by_provider", "detail": REFUSAL}])
            entry = await (await h.start())
            sent = [c.kwargs.get("outfit_reference_path") for c in h.app.scheduler_gen.generate_today.await_args_list]
            self.assertEqual([str(same_a), str(other)], sent)                 # b (same bytes) skipped unsent
            self.assertEqual("ok", entry.status)

    async def test_exhausted_pool_plans_without_an_image(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            h = self.harness(tmpdir, [refused(), draft("N", warn=False)], [FAV_REF, {}],
                             [{"code": "reference_rejected_by_provider", "detail": REFUSAL}])
            entry = await (await h.start())
            second = h.app.scheduler_gen.generate_today.await_args_list[1].kwargs
            self.assertNotIn("outfit_reference_path", second)                # nothing eligible left -> text-only
            self.assertEqual("ok", entry.status)

    async def test_non_favorite_refusal_is_remembered_by_its_note(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            live = {"path": "/tmp/live.webp", "selection_source": "keyword_search", "title": "搜索结果", "feed_id": "feed-123"}
            h = self.harness(tmpdir, [refused(), draft("L", warn=False)], [live, FAV_REF_2],
                             [{"code": "reference_rejected_by_provider", "detail": REFUSAL,
                               "reference_selection_source": "keyword_search"}])
            h.app.web_server.reject_auto_favorite_schedule_reference.return_value = {}   # not a favorite
            h.app.web_server._xiaohongshu_schedule_reference = lambda d: {"feed_id": "feed-123", "selection_source": "keyword_search"}
            entry = await (await h.start())
            h.app.web_server._remember_xiaohongshu_rejected_feeds.assert_called_once_with(TARGET, {"feed-123"})
            self.assertEqual("ok", entry.status)

    async def test_generic_failure_never_excludes_a_photo(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            h = self.harness(tmpdir, [refused()], [FAV_REF], [{"code": "schedule_generation_failed", "detail": "network"}])
            entry = await (await h.start())
            h.app.web_server.reject_auto_favorite_schedule_reference.assert_not_called()
            h.app.web_server._remember_xiaohongshu_rejected_feeds.assert_not_called()
            self.assertEqual(1, h.app.scheduler_gen.generate_today.await_count)  # no swap for generic failures
            self.assertEqual("schedule_generation_failed", entry.failure_code)

    async def test_manual_outfit_is_never_swapped(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            h = self.harness(tmpdir, [refused()], [MANUAL_REF], [{"code": "reference_rejected_by_provider", "detail": REFUSAL,
                                                                  "reference_selection_source": "manual"}])
            h.app.web_server.reject_auto_favorite_schedule_reference.return_value = {}
            entry = await (await h.start())
            self.assertEqual("reference_rejected_by_provider", entry.failure_code)
            self.assertEqual(1, h.app.scheduler_gen.generate_today.await_count)
            self.assertIn("手动指定", entry.failure_message)          # actionable, not silently replaced
            h.app.web_server.reject_auto_favorite_schedule_reference.assert_not_called()


class EntryPointCoverageTest(unittest.TestCase):
    def test_every_automatic_entry_point_routes_through_the_protected_generator(self):
        import inspect
        from main import PortraitGalleryApp as App
        for name in ("_refresh_schedule_impl", "_refresh_tomorrow_schedule_impl"):
            self.assertIn("self.generate_theme_day(", inspect.getsource(getattr(App, name)), name)
        self.assertIn("self.refresh_schedule(", inspect.getsource(App.daily_job))
        self.assertIn("_refresh_schedule_impl", inspect.getsource(App.refresh_schedule))


class LegacyGenerateAndSaveTest(unittest.IsolatedAsyncioTestCase):
    async def test_refused_reference_falls_back_to_text_only(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as tmpdir:
            h = Harness(tmpdir, [refused(), draft("G", warn=False)], [FAV_REF])
            codes = [{"code": "reference_rejected_by_provider", "detail": REFUSAL}]
            h.app.scheduler_gen.last_generation_failure = lambda: codes.pop(0) if codes else {}
            h.app.config = {"image_gen": {}, "outfit_approval": {"hermes_env_path": "/nonexistent"}}
            h.app.image_gen = SimpleNamespace(generate_for_outfit=AsyncMock(return_value=None))
            h.app._schedule_dynamic_photos = AsyncMock()
            try:
                await h.app.generate_and_save()
            except Exception:
                pass  # later image steps are out of scope; the plan must already be saved
            calls = h.app.scheduler_gen.generate_today.await_args_list
            self.assertIn("outfit_reference_path", calls[0].kwargs)
            self.assertEqual({}, calls[1].kwargs)                          # retried without any image
            h.app.web_server.reject_auto_favorite_schedule_reference.assert_called_once()


class DisabledFlagRoundTripTest(unittest.TestCase):
    def test_flag_survives_load_and_save(self):
        entry = DailyEntry(date=TARGET, schedule="09:00 T", status="ok",
                           outfit_reference_disabled=True,
                           outfit_reference_disabled_reason="provider_refused_reference_images")
        again = DailyEntry.from_dict(entry.to_dict())
        self.assertTrue(again.outfit_reference_disabled)
        self.assertEqual("provider_refused_reference_images", again.outfit_reference_disabled_reason)
        self.assertFalse(DailyEntry.from_dict({"date": TARGET}).outfit_reference_disabled)  # old data default


class LongExclusionTest(unittest.TestCase):
    def test_refused_favorite_stays_out_of_automatic_picks_for_a_year(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            lib = XiaohongshuFavoriteLibrary(tmpdir, tmpdir, now=lambda: datetime(2026, 10, 23, 6, 0))
            item, _ = lib.save({"outfit_key": make_outfit_key("p", "x"), "title": "被拒绝的图"})
            lib.reserve_for_date("2026-10-23")
            rejected = lib.reject_for_date(item["id"], "2026-10-23", REFUSAL, cooldown_days=365)
            self.assertEqual("2027-10-23", rejected["auto_cooldown_until"])
            self.assertEqual({}, rejected["reservations"])
            self.assertEqual("favorites", rejected["collection"])  # not consumed or deleted
            self.assertEqual({}, lib.reserve_for_date("2026-12-01"))


if __name__ == "__main__":
    unittest.main()
