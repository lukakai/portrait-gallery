"""Deadline policy for outfit-repeat approvals (offline, fake clock/LLM/Telegram)."""
import asyncio
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

from test_outfit_repeat_approval import FAV_REF, FAV_REF_2, TARGET, Harness, draft  # noqa: E402
import outfit_approval_flow as flow  # noqa: E402
from outfit_approvals import OutfitApprovalStore, public_view  # noqa: E402
from main import PortraitGalleryApp  # noqa: E402

SH = ZoneInfo("Asia/Shanghai")
SETTINGS = {"interactive_timeout_minutes": 60, "unattended_deadline": (9, 0),
            "unattended_timezone": "Asia/Shanghai", "unattended_grace_minutes": 60}


def at(hh, mm, day=9, tz=SH):
    return datetime(2026, 10, day, hh, mm, tzinfo=tz)


class DeadlineFunctionTest(unittest.TestCase):
    def deadline(self, now, **kw):
        return flow.compute_approval_deadline(now, settings=SETTINGS, **kw)

    def test_interactive_waits_sixty_minutes(self):
        self.assertEqual((at(21, 0, day=8), "interactive"), self.deadline(at(20, 0, day=8), unattended=False))

    def test_overnight_runs_wait_until_nine_shanghai_the_same_morning(self):
        for hh, mm in ((3, 0), (3, 18), (5, 50), (6, 0)):
            self.assertEqual((at(9, 0), "unattended_cutoff"), self.deadline(at(hh, mm), unattended=True), (hh, mm))

    def test_after_or_close_to_cutoff_gets_bounded_grace_never_expired(self):
        self.assertEqual((at(9, 50), "unattended_after_cutoff"), self.deadline(at(8, 50), unattended=True))
        self.assertEqual((at(11, 0), "unattended_after_cutoff"), self.deadline(at(10, 0), unattended=True))
        late = self.deadline(at(23, 40), unattended=True)[0]
        self.assertEqual(at(0, 40, day=10), late)  # crosses midnight without jumping a day ahead

    def test_other_server_timezone_and_date_boundary(self):
        berlin = ZoneInfo("Europe/Berlin")
        now = datetime(2026, 10, 9, 21, 30, tzinfo=berlin)  # = 2026-10-10 03:30 Shanghai
        deadline, policy = self.deadline(now, unattended=True)
        self.assertEqual("unattended_cutoff", policy)
        self.assertEqual(datetime(2026, 10, 10, 9, 0, tzinfo=SH), deadline)  # same instant
        self.assertEqual(berlin, deadline.tzinfo)  # stays in the caller's clock domain

    def test_naive_clock_is_taken_as_shanghai_and_stays_naive(self):
        deadline, _ = self.deadline(datetime(2026, 10, 9, 3, 18), unattended=True)
        self.assertEqual(datetime(2026, 10, 9, 9, 0), deadline)

    def test_chain_reuses_deadline_and_only_gets_short_grace_when_over(self):
        nine = at(9, 0).isoformat()
        self.assertEqual((at(9, 0), "chain"), self.deadline(at(7, 0), unattended=True, chain_deadline=nine))
        deadline, policy = self.deadline(at(8, 58), unattended=False, chain_deadline=nine)
        self.assertEqual(("chain_grace", at(9, 8)), (policy, deadline))
        self.assertGreater(deadline, at(8, 58))

    def test_settings_have_no_240_minute_cap_and_are_configurable(self):
        app = PortraitGalleryApp.__new__(PortraitGalleryApp)
        app.config = {"outfit_approval": {"interactive_timeout_minutes": 90, "unattended_deadline": "08:30",
                                          "unattended_timezone": "Asia/Shanghai", "unattended_grace_minutes": 30,
                                          "hermes_env_path": "/nonexistent"}}
        s = app._approval_settings()
        self.assertEqual((90, (8, 30), 30), (s["interactive_timeout_minutes"], s["unattended_deadline"], s["unattended_grace_minutes"]))
        deadline, _ = flow.compute_approval_deadline(at(3, 0), unattended=True, settings=s)
        self.assertEqual(330, (deadline - at(3, 0)).total_seconds() / 60)  # 5.5 h, beyond the old 240 cap


class DeadlineFlowTest(unittest.IsolatedAsyncioTestCase):
    async def test_website_generation_waits_sixty_minutes(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            h = Harness(tmpdir, [draft("A", warn=True)], [FAV_REF])
            h.app.config["outfit_approval"].pop("timeout_minutes")  # production default, no legacy override
            task = await h.start()
            proposal = await h.pending()
            self.assertEqual(("2026-10-08T19:00:00", "interactive"), (proposal["expires_at"], proposal["deadline_policy"]))
            h.app.resolve_outfit_approval(proposal["id"], "cancel", "web")
            await asyncio.wait_for(task, 3)

    async def unattended_run(self, h, **kw):
        async def run():
            token = flow.UNATTENDED_GENERATION.set(True)
            try:
                return await h.app.generate_theme_day(target_date=TARGET, mode="random", **kw)
            finally:
                flow.UNATTENDED_GENERATION.reset(token)
        return asyncio.create_task(run())

    async def test_nightly_waits_until_nine_and_replacements_keep_the_deadline(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            h = Harness(tmpdir, [draft("A", warn=True), draft("B", warn=True), draft("C", warn=False)],
                        [FAV_REF, FAV_REF_2, FAV_REF])
            h.clock["now"] = datetime(2026, 10, 9, 3, 18)
            h.app._today = lambda: datetime(2026, 10, 8).date()  # target 10-09 stays valid
            task = await self.unattended_run(h)
            first = await h.pending()
            self.assertEqual(("2026-10-09T09:00:00", "unattended_cutoff"), (first["expires_at"], first["deadline_policy"]))
            self.assertIn("北京时间", public_view(first)["expires_label"])
            h.clock["now"] = datetime(2026, 10, 9, 7, 0)
            h.app.resolve_outfit_approval(first["id"], "another", "telegram")
            second = await h.pending(count=2)
            self.assertNotEqual(first["id"], second["id"])
            self.assertEqual(("2026-10-09T09:00:00", "chain"), (second["expires_at"], second["deadline_policy"]))
            h.app.resolve_outfit_approval(second["id"], "another", "web")
            await asyncio.wait_for(task, 3)

    async def test_restart_recovery_keeps_the_absolute_deadline(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            first = Harness(tmpdir, [draft("A", warn=True)], [FAV_REF])
            first.clock["now"] = datetime(2026, 10, 9, 3, 30)
            first.app._today = lambda: datetime(2026, 10, 8).date()
            task = await self.unattended_run(first)
            proposal = await first.pending()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            second = Harness(tmpdir, [draft("B", warn=True)], [FAV_REF_2])  # restarted process, no contextvar
            second.clock["now"] = datetime(2026, 10, 9, 6, 0)
            second.app._today = lambda: datetime(2026, 10, 8).date()
            second.app.resolve_outfit_approval(proposal["id"], "another", "web")
            follow_up = None
            for _ in range(100):
                follow_up = next((p for p in second.store().list({"pending"}) if p["id"] != proposal["id"]), None)
                if follow_up:
                    break
                await asyncio.sleep(0.01)
            self.assertIsNotNone(follow_up)
            self.assertEqual("2026-10-09T09:00:00", follow_up["expires_at"])  # not reset to 06:00 + 60 min

    async def test_pending_proposal_blocks_a_second_generation_for_that_date(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            h = Harness(tmpdir, [draft("A", warn=True)], [FAV_REF])
            task = await h.start()
            await h.pending()
            again = await h.app.generate_theme_day(target="tomorrow", mode="random")
            self.assertEqual("outfit_approval_pending", again.failure_code)
            self.assertEqual(1, h.app.scheduler_gen.generate_today.await_count)  # no extra model call
            task.cancel()

    async def test_old_photo_jobs_never_receive_the_pending_outfit(self):
        app = PortraitGalleryApp.__new__(PortraitGalleryApp)
        app.web_server = SimpleNamespace(
            xiaohongshu_schedule_enabled=lambda: True,
            ensure_xiaohongshu_schedule_reference=AsyncMock(return_value={"filename": "pending_new.webp", "path": "/tmp/new.webp"}),
        )
        app._locked_xiaohongshu_schedule_reference = Mock(return_value={"filename": "saved_old.webp", "path": "/tmp/old.webp"})
        app._preferred_identity = Mock(return_value="")
        reference, _refs = await app._xiaohongshu_schedule_generation_reference(
            TARGET, {"date": TARGET, "xiaohongshu_reference_filename": "saved_old.webp"})
        self.assertNotEqual("pending_new.webp", reference.get("filename"))


class StoredProposalTest(unittest.TestCase):
    def test_existing_proposals_keep_their_stored_expiry_and_epoch_is_absolute(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            store = OutfitApprovalStore(tmpdir, now=lambda: at(20, 0, day=8))
            legacy = store.create(timeout_minutes=15, target_date=TARGET)  # pre-change style
            self.assertEqual(at(20, 15, day=8).isoformat(), legacy["expires_at"])
            view = public_view(store.get(legacy["id"]))
            self.assertEqual(int(at(20, 15, day=8).timestamp() * 1000), view["expires_at_epoch_ms"])
            self.assertEqual("legacy", view["deadline_policy"])
            later = OutfitApprovalStore(tmpdir, now=lambda: datetime(2026, 10, 8, 14, 20, tzinfo=ZoneInfo("Europe/Berlin")))
            self.assertEqual([legacy["id"]], [p["id"] for p in later.expired_pending()])  # 20:20 +08 > 20:15 +08


if __name__ == "__main__":
    unittest.main()
