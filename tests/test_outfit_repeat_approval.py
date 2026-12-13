"""Offline tests for the repeated-outfit approval flow (fake LLM / Telegram)."""
import asyncio
import json
import os
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

APP_DIR = Path(__file__).resolve().parents[1] / "app"
sys.path.insert(0, str(APP_DIR))

from data import DailyEntry  # noqa: E402
from main import PortraitGalleryApp, save_schedule_entry  # noqa: E402
from outfit_approvals import (  # noqa: E402
    OutfitApprovalStore,
    callback_data,
    parse_repeat_reason,
)
from scheduler import DailyScheduler  # noqa: E402
from web_server import GalleryServer, OUTFIT_APPROVAL_SECRET_HEADER, OUTFIT_APPROVAL_TELEGRAM_CALLBACK_PATH  # noqa: E402

REPEAT = "与最近 7 天已展示的整套穿搭高度相似（2026-10-03，相似度 59%）：单品 开衫、乐福鞋、半身裙；配色 黑色、白色。必须更换核心上装"
TARGET = "2026-10-09"
CHAT = "424242"
FAV_REF = {"path": "/tmp/fav.webp", "filename": "fav.webp", "title": "秋有秋的来意", "url": "/local-refs/xiaohongshu/fav.webp",
           "favorite_id": "xhsfav_1", "selection_source": "favorite_library"}
FAV_REF_2 = {**FAV_REF, "filename": "fav2.webp", "title": "秋日通勤风衣", "favorite_id": "xhsfav_2"}
MANUAL_REF = {"path": "/tmp/manual.webp", "filename": "manual.webp", "title": "我手动选的", "selection_source": "manual"}


def draft(label: str, *, warn: bool) -> DailyEntry:
    entry = DailyEntry(date=TARGET, schedule=f"09:00 {label}", outfit=f"穿搭 {label}", prompt=f"prompt {label}", status="ok")
    if warn:
        entry.outfit_repeat_warning = {"reason": REPEAT, "reference_selection_source": "favorite_library"}
    return entry


class Harness:
    """A PortraitGalleryApp with a fake scheduler, fake XHS hooks and fake Telegram."""

    def __init__(self, tmpdir: str, entries, references, *, timeout_minutes=15, chat=CHAT):
        self.clock = {"now": datetime(2026, 10, 8, 18, 0)}
        app = PortraitGalleryApp.__new__(PortraitGalleryApp)
        app.data_dir = tmpdir
        app.config = {"outfit_approval": {"timeout_minutes": timeout_minutes, "telegram_chat_id": chat,
                                          "hermes_env_path": os.path.join(tmpdir, "no-such-hermes.env")}}  # never the live env
        app._now = lambda: self.clock["now"]
        app._today = lambda: self.clock["now"].date()
        self.entries = list(entries)
        app.scheduler_gen = SimpleNamespace(
            _normalize_theme_day=lambda value: value,
            generate_random_theme_day=AsyncMock(return_value="红土网球竞技挑战日"),
            record_theme_usage=Mock(),
            generate_today=AsyncMock(side_effect=lambda **kw: self.entries.pop(0)),
            last_generation_failure=lambda: {},
        )
        self.library = Mock()
        app.web_server = SimpleNamespace(
            xiaohongshu_schedule_enabled=lambda: True,
            reject_auto_favorite_schedule_reference=Mock(return_value={"favorite_id": "xhsfav_1"}),
            xiaohongshu_favorites=self.library,
            _clear_manual_xiaohongshu_schedule_reference=Mock(),
            _remember_xiaohongshu_rejected_feeds=Mock(),
        )
        self.references = list(references)
        app._prepare_xiaohongshu_schedule_reference = AsyncMock(
            side_effect=lambda *a, **kw: (dict(self.references.pop(0)), "秋季穿搭")
        )
        app._schedule_dynamic_photos = AsyncMock()
        self.telegram = []
        app._approval_telegram_send = AsyncMock(side_effect=lambda text, media_path="": self.telegram.append(text) or True)
        self.progress = []
        self.app = app

    def store(self) -> OutfitApprovalStore:
        return self.app._approval_store()

    async def start(self, **kwargs):
        kwargs.setdefault("target", "tomorrow")
        kwargs.setdefault("mode", "random")
        kwargs.setdefault("progress_callback", self.progress.append)
        return asyncio.create_task(self.app.generate_theme_day(**kwargs))

    async def pending(self, count=1, timeout=3.0):
        loop_deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < loop_deadline:
            items = self.store().list({"pending"})
            if len(items) >= 1 and len(self.store().list()) >= count:
                await asyncio.sleep(0.01)  # let the TG notification task run
                return items[0]
            await asyncio.sleep(0.01)
        raise AssertionError("no pending proposal appeared")


def saved_entry(tmpdir: str, day: str = TARGET):
    from store import ScheduleStore
    return ScheduleStore(tmpdir).load().get(day)


class ApprovalFlowTest(unittest.IsolatedAsyncioTestCase):
    async def test_allow_once_saves_the_validated_draft_without_another_model_call(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            h = Harness(tmpdir, [draft("A", warn=True)], [FAV_REF])
            task = await h.start()
            proposal = await h.pending()

            self.assertEqual("pending", proposal["status"])
            self.assertEqual("2026-10-03", proposal["repeat"]["similar_date"])
            self.assertEqual("another", proposal["default_action"])
            self.assertTrue(any(isinstance(p, dict) and p.get("type") == "approval" for p in h.progress))
            self.assertEqual(1, len(h.telegram))
            self.assertIn("穿搭重复提醒", h.telegram[0])
            self.assertIn("2026-10-03", h.telegram[0])
            self.assertNotIn(proposal["token"], h.telegram[0])  # the secret never leaves the gallery

            result = h.app.resolve_outfit_approval(proposal["id"], "allow", "web")
            entry = await asyncio.wait_for(task, 3)

            self.assertTrue(result["ok"])
            self.assertEqual("ok", entry.status)
            self.assertEqual("09:00 A", saved_entry(tmpdir)["schedule"])
            self.assertEqual(1, h.app.scheduler_gen.generate_today.await_count)  # draft reused
            self.assertEqual("allowed", h.store().get(proposal["id"])["status"])
            h.app.web_server.reject_auto_favorite_schedule_reference.assert_not_called()
            h.library.mark_used.assert_not_called()  # archival only after a recorded image
            await asyncio.sleep(0.05)
            self.assertIn("已处理", h.telegram[-1])  # outcome follow-up in Telegram

    async def test_choose_another_keeps_the_theme_and_releases_the_outfit(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            h = Harness(tmpdir, [draft("A", warn=True), draft("B", warn=False)], [FAV_REF, FAV_REF_2])
            task = await h.start()
            proposal = await h.pending()
            h.app.resolve_outfit_approval(proposal["id"], "another", "web")
            entry = await asyncio.wait_for(task, 3)

            self.assertEqual("09:00 B", saved_entry(tmpdir)["schedule"])
            self.assertEqual("红土网球竞技挑战日", entry.theme_day)
            h.app.scheduler_gen.generate_random_theme_day.assert_awaited_once()  # no second random theme
            second_call = h.app.scheduler_gen.generate_today.await_args_list[1].kwargs
            self.assertEqual("红土网球竞技挑战日", second_call["theme_day"])
            h.app.web_server.reject_auto_favorite_schedule_reference.assert_called_once()
            self.assertEqual(TARGET, h.app.web_server.reject_auto_favorite_schedule_reference.call_args.args[0])
            self.assertEqual("replaced", h.store().get(proposal["id"])["status"])
            h.library.mark_used.assert_not_called()

    async def test_cancel_preserves_the_existing_schedule_and_releases_without_cooldown(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            save_schedule_entry(tmpdir, DailyEntry(date=TARGET, schedule="08:00 旧日程", theme_day="旧主题", status="ok"))
            h = Harness(tmpdir, [draft("A", warn=True)], [FAV_REF])
            task = await h.start()
            proposal = await h.pending()
            h.app.resolve_outfit_approval(proposal["id"], "cancel", "web")
            entry = await asyncio.wait_for(task, 3)

            self.assertEqual("outfit_repeat_cancelled", entry.failure_code)
            self.assertEqual("08:00 旧日程", saved_entry(tmpdir)["schedule"])
            h.library.release.assert_called_once_with(TARGET, favorite_id="xhsfav_1")
            h.app.web_server.reject_auto_favorite_schedule_reference.assert_not_called()
            self.assertEqual("cancelled", h.store().get(proposal["id"])["status"])

    async def test_cancel_keeps_an_explicit_manual_outfit_binding(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            h = Harness(tmpdir, [draft("A", warn=True)], [MANUAL_REF])
            task = await h.start()
            proposal = await h.pending()
            self.assertEqual("allow", proposal["default_action"])  # manual choice kept on timeout
            h.app.resolve_outfit_approval(proposal["id"], "cancel", "web")
            await asyncio.wait_for(task, 3)
            h.app.web_server._clear_manual_xiaohongshu_schedule_reference.assert_not_called()

    async def test_web_and_telegram_race_executes_exactly_once(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            h = Harness(tmpdir, [draft("A", warn=True), draft("B", warn=False)], [FAV_REF, FAV_REF_2])
            task = await h.start()
            proposal = await h.pending()
            update = {"callback_query": {"data": callback_data(proposal, "allow"),
                                         "from": {"id": int(CHAT)}, "message": {"chat": {"id": int(CHAT)}}}}
            web = h.app.resolve_outfit_approval(proposal["id"], "another", "web")
            tg = h.app.handle_outfit_approval_telegram_update(update)
            await asyncio.wait_for(task, 3)

            self.assertTrue(web["ok"])
            self.assertFalse(tg["ok"])
            self.assertEqual("already_resolved", tg["reason"])
            self.assertIn("换一套穿搭", tg["answer"])  # Telegram shows the chosen outcome
            self.assertEqual("09:00 B", saved_entry(tmpdir)["schedule"])  # only "another" ran
            self.assertEqual(2, h.app.scheduler_gen.generate_today.await_count)

    async def test_authorized_telegram_callback_resolves_and_web_then_conflicts(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            h = Harness(tmpdir, [draft("A", warn=True)], [FAV_REF])
            task = await h.start()
            proposal = await h.pending()
            update = {"callback_query": {"data": callback_data(proposal, "allow"),
                                         "from": {"id": CHAT}, "message": {"chat": {"id": CHAT}}}}
            tg = h.app.handle_outfit_approval_telegram_update(update)
            web = h.app.resolve_outfit_approval(proposal["id"], "cancel", "web")
            await asyncio.wait_for(task, 3)
            self.assertTrue(tg["ok"])
            self.assertEqual("already_resolved", web["reason"])
            self.assertEqual("telegram", h.store().get(proposal["id"])["decision"]["channel"])
            self.assertEqual("09:00 A", saved_entry(tmpdir)["schedule"])

    async def test_unauthorized_tampered_and_replayed_callbacks_never_execute(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            h = Harness(tmpdir, [draft("A", warn=True)], [FAV_REF])
            task = await h.start()
            proposal = await h.pending()

            def cb(data, chat=CHAT, user=CHAT):
                return {"callback_query": {"data": data, "from": {"id": user}, "message": {"chat": {"id": chat}}}}

            good = callback_data(proposal, "cancel")
            self.assertEqual("unauthorized", h.app.handle_outfit_approval_telegram_update(cb(good, chat="999"))["reason"])
            self.assertEqual("unauthorized", h.app.handle_outfit_approval_telegram_update(cb(good, user="777"))["reason"])
            tampered = good.rsplit(":", 1)[0] + ":" + "x" * 16
            self.assertEqual("bad_token", h.app.handle_outfit_approval_telegram_update(cb(tampered))["reason"])
            self.assertEqual("invalid_data", h.app.handle_outfit_approval_telegram_update(cb("oa:z:nope"))["reason"])
            self.assertEqual("pending", h.store().get(proposal["id"])["status"])  # still undecided

            self.assertTrue(h.app.handle_outfit_approval_telegram_update(cb(good))["ok"])
            replay = h.app.handle_outfit_approval_telegram_update(cb(good))
            self.assertEqual("already_resolved", replay["reason"])
            await asyncio.wait_for(task, 3)
            self.assertEqual("cancelled", h.store().get(proposal["id"])["status"])

    async def test_timeout_default_chooses_another_for_automatic_and_allows_manual(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            h = Harness(tmpdir, [draft("A", warn=True), draft("B", warn=False)], [FAV_REF, FAV_REF_2])
            task = await h.start()
            proposal = await h.pending()
            h.clock["now"] += timedelta(minutes=16)
            h.app._approval_waiters()[proposal["id"]].set()  # wake the waiter as the timeout would
            await asyncio.wait_for(task, 3)
            decided = h.store().get(proposal["id"])
            self.assertEqual(("another", "timeout"), (decided["decision"]["action"], decided["decision"]["channel"]))
            self.assertEqual("09:00 B", saved_entry(tmpdir)["schedule"])

        with tempfile.TemporaryDirectory() as tmpdir:
            h = Harness(tmpdir, [draft("M", warn=True)], [MANUAL_REF])
            task = await h.start()
            proposal = await h.pending()
            h.app._approval_waiters()[proposal["id"]].set()
            await asyncio.wait_for(task, 3)
            self.assertEqual("allow", h.store().get(proposal["id"])["decision"]["action"])
            self.assertEqual("09:00 M", saved_entry(tmpdir)["schedule"])

    async def test_rounds_are_bounded_and_the_old_schedule_is_kept(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            save_schedule_entry(tmpdir, DailyEntry(date=TARGET, schedule="08:00 旧日程", status="ok"))
            refs = [FAV_REF, FAV_REF_2, {**FAV_REF, "favorite_id": "xhsfav_3", "filename": "f3.webp"}]
            h = Harness(tmpdir, [draft(x, warn=True) for x in "ABC"], refs)
            task = await h.start()
            for n in range(3):
                proposal = await h.pending(count=n + 1)
                h.app.resolve_outfit_approval(proposal["id"], "another", "web")
                await asyncio.sleep(0.05)
            entry = await asyncio.wait_for(task, 3)
            self.assertEqual("outfit_repeat_rounds_exhausted", entry.failure_code)
            self.assertEqual(3, h.app.scheduler_gen.generate_today.await_count)
            self.assertEqual("08:00 旧日程", saved_entry(tmpdir)["schedule"])

    async def test_allow_never_overwrites_a_schedule_saved_meanwhile_or_a_past_date(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            h = Harness(tmpdir, [draft("A", warn=True)], [FAV_REF])
            task = await h.start()
            proposal = await h.pending()
            save_schedule_entry(tmpdir, DailyEntry(date=TARGET, schedule="10:00 用户新存的日程", status="ok"))
            h.app.resolve_outfit_approval(proposal["id"], "allow", "web")
            entry = await asyncio.wait_for(task, 3)
            self.assertEqual("outfit_repeat_superseded", entry.failure_code)
            self.assertEqual("10:00 用户新存的日程", saved_entry(tmpdir)["schedule"])
            self.assertEqual("superseded", h.store().get(proposal["id"])["status"])

        with tempfile.TemporaryDirectory() as tmpdir:
            h = Harness(tmpdir, [draft("A", warn=True)], [FAV_REF])
            task = await h.start()
            proposal = await h.pending()
            h.clock["now"] += timedelta(days=2)  # target date is now in the past
            h.app.resolve_outfit_approval(proposal["id"], "allow", "web")
            entry = await asyncio.wait_for(task, 3)
            self.assertEqual("outfit_repeat_superseded", entry.failure_code)
            self.assertIsNone(saved_entry(tmpdir))

    async def test_refresh_callers_get_no_draft_when_the_schedule_changed_meanwhile(self):
        # persist=False (nightly/tomorrow refresh): the caller saves, so the
        # freshness check before returning the draft is the only protection.
        with tempfile.TemporaryDirectory() as tmpdir:
            h = Harness(tmpdir, [draft("A", warn=True)], [FAV_REF])
            task = await h.start(persist=False, schedule_photos=False, origin="refresh_tomorrow")
            proposal = await h.pending()
            save_schedule_entry(tmpdir, DailyEntry(date=TARGET, schedule="10:00 用户新存的日程", status="ok"))
            h.app.resolve_outfit_approval(proposal["id"], "allow", "web")
            entry = await asyncio.wait_for(task, 3)
            self.assertEqual("outfit_repeat_superseded", entry.failure_code)
            self.assertEqual("fallback", entry.source)  # refresh callers keep the existing schedule

    async def test_guarded_save_alone_refuses_to_overwrite_a_newer_schedule(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            h = Harness(tmpdir, [draft("A", warn=True)], [FAV_REF])
            task = await h.start()
            proposal = await h.pending()
            h.app.outfit_approval_still_valid = lambda _p: (True, "")  # simulate the race window
            save_schedule_entry(tmpdir, DailyEntry(date=TARGET, schedule="10:00 用户新存的日程", status="ok"))
            h.app.resolve_outfit_approval(proposal["id"], "allow", "web")
            entry = await asyncio.wait_for(task, 3)
            self.assertEqual("outfit_repeat_superseded", entry.failure_code)
            self.assertEqual("10:00 用户新存的日程", saved_entry(tmpdir)["schedule"])

    async def test_cancel_after_restart_releases_without_cooldown(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            first = Harness(tmpdir, [draft("A", warn=True)], [FAV_REF])
            task = await first.start()
            proposal = await first.pending()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            second = Harness(tmpdir, [], [])
            second.app.resolve_outfit_approval(proposal["id"], "cancel", "web")
            for _ in range(50):
                if second.store().get(proposal["id"])["status"] != "deciding":
                    break
                await asyncio.sleep(0.01)
            self.assertEqual("cancelled", second.store().get(proposal["id"])["status"])
            second.library.release.assert_called_once_with(TARGET, favorite_id="xhsfav_1")
            second.app.web_server.reject_auto_favorite_schedule_reference.assert_not_called()

    async def test_restart_recovery_resumes_from_persisted_state_without_model_calls(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            first = Harness(tmpdir, [draft("A", warn=True)], [FAV_REF])
            task = await first.start()
            proposal = await first.pending()
            task.cancel()  # the process "dies" while waiting; the proposal stays persisted
            with self.assertRaises(asyncio.CancelledError):
                await task

            second = Harness(tmpdir, [], [])  # fresh process: no waiter, no queued LLM output
            second.app._bind_xiaohongshu_schedule_reference = Mock()
            second.app.resolve_outfit_approval(proposal["id"], "allow", "web")
            for _ in range(50):
                if second.store().get(proposal["id"])["status"] != "deciding":
                    break
                await asyncio.sleep(0.01)
            self.assertEqual("allowed", second.store().get(proposal["id"])["status"])
            self.assertEqual("09:00 A", saved_entry(tmpdir)["schedule"])
            second.app.scheduler_gen.generate_today.assert_not_awaited()

    async def test_sweeper_applies_timeout_default_for_orphaned_proposals(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            first = Harness(tmpdir, [draft("A", warn=True)], [FAV_REF])
            task = await first.start()
            proposal = await first.pending()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

            second = Harness(tmpdir, [draft("B", warn=False)], [FAV_REF_2])
            second.clock["now"] += timedelta(minutes=20)
            await second.app.sweep_outfit_approvals()
            decided = second.store().get(proposal["id"])
            self.assertEqual(("another", "timeout"), (decided["decision"]["action"], decided["decision"]["channel"]))
            self.assertEqual("replaced", decided["status"])
            self.assertEqual("09:00 B", saved_entry(tmpdir)["schedule"])
            second.app.scheduler_gen.generate_random_theme_day.assert_not_awaited()  # theme kept
            self.assertEqual("红土网球竞技挑战日",
                             second.app.scheduler_gen.generate_today.await_args.kwargs["theme_day"])

    async def test_disabled_approval_keeps_the_previous_behaviour(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            h = Harness(tmpdir, [draft("A", warn=False)], [FAV_REF])
            h.app.config["outfit_approval"]["enabled"] = False
            entry = await (await h.start())
            self.assertEqual("ok", entry.status)
            self.assertNotIn("outfit_repeat_policy", h.app.scheduler_gen.generate_today.await_args.kwargs)


class SchedulerDeferTest(unittest.TestCase):
    CANDIDATE = {
        "outfit_style": "清新风", "reference_query": "秋季", "outfit": "风格：清新风\n穿搭：开衫配半身裙。",
        "schedule": "09:10 在网球场热身", "schedule_prompt": "09:10 warm up", "schedule_details": [],
        "prompt": "adult woman warming up", "caption": "今天想练发球。", "photo_style_en": "Natural daylight.",
    }

    def run_generate(self, *, policy, disliked=""):
        with tempfile.TemporaryDirectory() as tmpdir:
            scheduler = DailyScheduler({"config": {"timezone": "Asia/Shanghai"}}, tmpdir)
            reference = Path(tmpdir) / "ref.webp"
            reference.write_bytes(b"ref")
            call_llm = AsyncMock(side_effect=[json.dumps(self.CANDIDATE, ensure_ascii=False), None, None])
            with (
                patch.object(scheduler, "_configured_today", return_value=date(2026, 10, 9)),
                patch.object(scheduler, "_call_llm", new=call_llm),
                patch.object(scheduler, "_validate_schedule_alignment", return_value=([("09:10", "热身")], [("09:10", "warm")], "")),
                patch.object(scheduler, "_missing_required_periods", return_value=[]),
                patch.object(scheduler, "_valid_display_outfit", return_value=True),
                patch.object(scheduler, "_normalize_schedule_details", return_value=([], "")),
                patch.object(scheduler, "_schedule_forbidden_output_error", return_value=""),
                patch.object(scheduler, "_recent_outfit_similarity_error", return_value=REPEAT),
                patch.object(scheduler, "_disliked_outfit_similarity_error", return_value=disliked),
                patch.object(scheduler, "_schedule_diversity_error", return_value=""),
                patch.object(scheduler, "_outfit_accessory_repeat_error", return_value=""),
            ):
                entry = asyncio.run(scheduler.generate_today(
                    outfit_reference_path=str(reference), outfit_reference_selection_source="favorite_library",
                    outfit_repeat_policy=policy,
                ))
            return entry, call_llm

    def test_defer_returns_a_validated_draft_with_the_warning(self):
        entry, call_llm = self.run_generate(policy="defer")
        self.assertEqual("ok", entry.status)
        self.assertIn("2026-10-03", entry.outfit_repeat_warning["reason"])
        self.assertNotIn("outfit_repeat_warning", entry.to_dict())  # never persisted unapproved

    def test_defer_ignores_disliked_check_for_xiaohongshu_reference(self):
        entry, _ = self.run_generate(policy="defer", disliked="与「不喜欢」记录相似")
        self.assertEqual("ok", entry.status)  # curated Xiaohongshu reference bypasses disliked check

    def test_default_policy_still_rejects(self):
        entry, _ = self.run_generate(policy="reject")
        self.assertEqual("fallback", entry.source)


class WebApprovalApiTest(unittest.IsolatedAsyncioTestCase):
    def make_server(self, root: Path) -> GalleryServer:
        (root / "config").mkdir(parents=True, exist_ok=True)
        (root / "config/config.yaml").write_text("gallery:\n  port: 18899\n", encoding="utf-8")
        (root / "app/references").mkdir(parents=True, exist_ok=True)
        return GalleryServer({"paths": {"project_root": str(root)}, "gallery": {"port": 18899}},
                             str(root / "data"), str(root / "config/config.yaml"))

    def test_job_progress_switches_between_awaiting_approval_and_running(self):
        job = {"status": "running"}
        GalleryServer._theme_day_progress(job, {"type": "approval", "phase": "等待确认", "approval": {"id": "oa_x"}})
        self.assertEqual("awaiting_approval", job["status"])
        GalleryServer._theme_day_progress(job, "已收到选择")
        self.assertEqual("running", job["status"])

    async def test_telegram_callback_route_is_closed_without_a_secret_and_checks_it(self):
        from aiohttp.test_utils import TestClient, TestServer

        with tempfile.TemporaryDirectory() as tmpdir, patch.dict(os.environ, {"GALLERY_PASSWORD": ""}):
            server = self.make_server(Path(tmpdir))
            handler = Mock(return_value={"ok": True})
            server.on_outfit_approval_telegram_update = handler
            async with TestClient(TestServer(server.app)) as client:
                closed = await client.post(OUTFIT_APPROVAL_TELEGRAM_CALLBACK_PATH, json={})
                self.assertEqual(404, closed.status)
                server.outfit_approval_callback_secret = lambda: "s3cret"
                wrong = await client.post(OUTFIT_APPROVAL_TELEGRAM_CALLBACK_PATH, json={},
                                          headers={OUTFIT_APPROVAL_SECRET_HEADER: "nope"})
                self.assertEqual(403, wrong.status)
                handler.assert_not_called()
                ok = await client.post(OUTFIT_APPROVAL_TELEGRAM_CALLBACK_PATH, json={"callback_query": {}},
                                       headers={OUTFIT_APPROVAL_SECRET_HEADER: "s3cret"})
                self.assertEqual(200, ok.status)
                handler.assert_called_once()

    async def test_decision_api_uses_the_shared_resolver_and_reports_conflicts(self):
        from aiohttp.test_utils import TestClient, TestServer

        with tempfile.TemporaryDirectory() as tmpdir, patch.dict(os.environ, {"GALLERY_PASSWORD": ""}):
            server = self.make_server(Path(tmpdir))
            server.on_resolve_outfit_approval = Mock(side_effect=[
                {"ok": True, "reason": "", "approval": {"id": "oa_1"}},
                {"ok": False, "reason": "already_resolved", "approval": {"id": "oa_1"}},
            ])
            async with TestClient(TestServer(server.app)) as client:
                first = await client.post("/api/outfit-approvals/oa_1/decision", json={"action": "allow"})
                second = await client.post("/api/outfit-approvals/oa_1/decision", json={"action": "cancel"})
                self.assertEqual(200, first.status)
                self.assertEqual(409, second.status)
            self.assertEqual(("oa_1", "allow", "web"), server.on_resolve_outfit_approval.call_args_list[0].args)


class ReasonParsingTest(unittest.TestCase):
    def test_reason_shows_date_and_features_without_the_heuristic_percentage(self):
        parsed = parse_repeat_reason(REPEAT)
        self.assertEqual("2026-10-03", parsed["similar_date"])
        self.assertIn("开衫、乐福鞋、半身裙", parsed["summary"])
        self.assertNotIn("59%", parsed["summary"])
        self.assertNotIn("必须", parsed["summary"])


if __name__ == "__main__":
    unittest.main()


class TelegramButtonsTest(unittest.IsolatedAsyncioTestCase):
    """Real inline buttons sent/edited via the Bot API (stubbed transport)."""

    def make(self, tmpdir):
        env = Path(tmpdir) / "hermes.env"
        env.write_text("TELEGRAM_BOT_TOKEN=123:fake-token\nTELEGRAM_HOME_CHANNEL=424242\nTELEGRAM_ALLOWED_USERS=424242\n")
        Path(tmpdir, "outfit_approval_telegram.json").write_text(json.dumps(
            {"callback_secret": "s3cret", "buttons_enabled": True, "hermes_env_path": str(env)}))
        h = Harness(tmpdir, [draft("A", warn=True)], [FAV_REF], chat="")
        h.app.config = {"outfit_approval": {}}
        return h

    async def test_settings_buttons_and_edit_on_decision(self):
        import outfit_approval_flow as flow

        with tempfile.TemporaryDirectory() as tmpdir:
            h = self.make(tmpdir)
            settings = h.app._approval_settings()
            self.assertEqual(("424242", ["424242"], "s3cret", True),
                             (settings["telegram_chat_id"], settings["telegram_user_ids"],
                              settings["telegram_callback_secret"], settings["telegram_buttons"]))
            calls = []
            with patch.object(flow, "send_approval_buttons", return_value={"chat_id": "424242", "message_id": 7, "kind": "text"}) as send, \
                 patch.object(flow, "telegram_api", side_effect=lambda tok, method, payload, timeout=20: calls.append((method, payload)) or {"ok": True}):
                task = await h.start()
                proposal = await h.pending()
                await asyncio.sleep(0.05)
                send.assert_called_once()
                self.assertEqual(7, h.store().get(proposal["id"])["telegram"]["message_id"])
                h.app.resolve_outfit_approval(proposal["id"], "allow", "web")
                await asyncio.wait_for(task, 3)
                await asyncio.sleep(0.1)
            self.assertTrue(calls)
            self.assertTrue(all(c[0] == "editMessageText" and c[1]["reply_markup"] == {"inline_keyboard": []} for c in calls))
            self.assertIn("已处理", calls[-1][1]["text"])  # final outcome replaces the buttons

    def test_keyboard_has_three_real_callback_buttons(self):
        from outfit_approval_flow import telegram_keyboard

        with tempfile.TemporaryDirectory() as tmpdir:
            proposal = OutfitApprovalStore(tmpdir).create(target_date=TARGET)
        row = telegram_keyboard(proposal)["inline_keyboard"][0]
        self.assertEqual(["✅ 本次允许", "🔄 换一套穿搭", "✖️ 取消"], [b["text"] for b in row])
        self.assertTrue(all(b["callback_data"].startswith("oa:") and len(b["callback_data"].encode()) <= 64 for b in row))

    async def test_test_proposal_never_executes_anything(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            h = Harness(tmpdir, [], [])
            proposal = h.store().create(target_date="2000-01-01", theme="（测试）", test=True, default_action="cancel",
                                        reference={}, repeat={}, draft={}, base_fingerprint="absent")
            update = {"callback_query": {"data": callback_data(proposal, "allow"), "from": {"id": CHAT},
                                         "message": {"chat": {"id": CHAT}}}}
            self.assertTrue(h.app.handle_outfit_approval_telegram_update(update)["ok"])
            for _ in range(50):
                if h.store().get(proposal["id"])["status"] != "deciding":
                    break
                await asyncio.sleep(0.01)
            final = h.store().get(proposal["id"])
            self.assertEqual("superseded", final["status"])
            self.assertIn("未执行任何操作", final["result"]["message"])
            h.app.scheduler_gen.generate_today.assert_not_awaited()
            self.assertIsNone(saved_entry(tmpdir, "2000-01-01"))

    def test_bot_token_never_appears_in_errors(self):
        from outfit_approval_flow import telegram_api

        with patch("urllib.request.urlopen", side_effect=OSError("boom https://api.telegram.org/botSECRET123/x")):
            with self.assertRaises(RuntimeError) as ctx:
                telegram_api("SECRET123", "sendMessage", {})
        self.assertNotIn("SECRET123", str(ctx.exception))
