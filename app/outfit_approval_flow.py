"""Coordinator for repeated-outfit approvals (mixed into PortraitGalleryApp).

Flow: ``generate_theme_day`` asks the scheduler to *defer* a reference-outfit
repeat.  If the validated draft carries ``outfit_repeat_warning`` a proposal
is persisted, the web job switches to ``awaiting_approval`` and a Telegram
notice is sent through the gallery's existing Hermes delivery.  The coroutine
then waits (bounded) for exactly one decision from the web API, a forwarded
Telegram callback, or the timeout default.

Telegram buttons: the gallery's Telegram delivery is the Hermes CLI (text and
media only) and the bot's updates are owned by the Hermes gateway
long-poller, which ignores unknown callback prefixes.  The gallery therefore
does NOT poll Telegram or touch the webhook.  ``handle_outfit_approval_
telegram_update`` implements the full, validated callback contract and is
reachable over HTTP only when an operator configures
``outfit_approval.telegram_callback_secret`` for a forwarder (e.g. a Hermes
route for the ``oa:`` prefix).  Until then Telegram carries the notification
and the outcome, and the decision is made on the web page or by timeout.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import re
import shutil
import sys
import urllib.parse
import urllib.request
from contextvars import ContextVar
from datetime import timedelta
from datetime import date, datetime
from typing import Optional

from data import DailyEntry
from outfit_approvals import (
    ACTION_LABELS,
    ACTION_ALLOW,
    ACTION_ANOTHER,
    ACTION_CANCEL,
    CHANNEL_TELEGRAM,
    CHANNEL_TIMEOUT,
    DEFAULT_TIMEOUT_MINUTES,
    MAX_ROUNDS,
    STATUS_ALLOWED,
    STATUS_CANCELLED,
    STATUS_DECIDING,
    STATUS_FAILED,
    STATUS_PENDING,
    STATUS_REPLACED,
    STATUS_SUPERSEDED,
    OutfitApprovalStore,
    callback_data,
    parse_callback_data,
    parse_repeat_reason,
    public_view,
    schedule_fingerprint,
    telegram_outcome_text,
    telegram_text,
)

logger = logging.getLogger("portrait_gallery")

STUCK_DECIDING_SECONDS = 180
# Set only by the unattended nightly daily job; copied into its child tasks.
UNATTENDED_GENERATION: ContextVar[bool] = ContextVar("unattended_outfit_generation", default=False)
CHAIN_MIN_REMAINING = timedelta(minutes=5)
CHAIN_GRACE = timedelta(minutes=10)
CUTOFF_MIN_REMAINING = timedelta(minutes=15)


def compute_approval_deadline(now: datetime, *, unattended: bool, settings: dict,
                              chain_deadline: str = "") -> tuple[datetime, str]:
    """Explicit deadline for a new proposal.

    * Replacement rounds reuse the chain's deadline (no reset); if it is
      (almost) over, a short bounded grace applies.
    * Interactive: now + interactive_timeout_minutes (default 60).
    * Unattended nightly: the next unattended_deadline (default 09:00) in
      unattended_timezone (default Asia/Shanghai) on the generation morning;
      if that cutoff is past or under 15 minutes away, now + unattended_grace.
    """
    if chain_deadline:
        try:
            inherited = datetime.fromisoformat(chain_deadline)
            if inherited - now >= CHAIN_MIN_REMAINING:
                return inherited, "chain"
            return now + CHAIN_GRACE, "chain_grace"
        except ValueError:
            pass
    if unattended:
        from zoneinfo import ZoneInfo

        tz = ZoneInfo(settings["unattended_timezone"])
        naive = now.tzinfo is None  # a naive clock is taken to be in the cutoff zone
        aware_now = now.replace(tzinfo=tz) if naive else now
        local_now = aware_now.astimezone(tz)
        hour, minute = settings["unattended_deadline"]
        # Cutoff on the *generation morning* in that zone (never the next day).
        cutoff = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if cutoff - local_now >= CUTOFF_MIN_REMAINING:
            result = cutoff if naive else cutoff.astimezone(now.tzinfo)
            return (result.replace(tzinfo=None) if naive else result), "unattended_cutoff"
        return now + timedelta(minutes=settings["unattended_grace_minutes"]), "unattended_after_cutoff"
    return now + timedelta(minutes=settings["interactive_timeout_minutes"]), "interactive"
TELEGRAM_SETTINGS_FILE = "outfit_approval_telegram.json"  # data/ (git-ignored), mode 600
DEFAULT_HERMES_ENV = os.path.join(os.path.expanduser("~"), ".hermes", ".env")


def read_env_file(path: str) -> dict:
    """Minimal KEY=VALUE reader for the bot owner's .env (values never logged)."""
    values: dict = {}
    try:
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                match = re.match(r"\s*([A-Z0-9_]+)\s*=\s*(.*)\s*$", line)
                if match:
                    values[match.group(1)] = match.group(2).strip().strip("'\"")
    except OSError:
        pass
    return values


def telegram_keyboard(proposal: dict) -> dict:
    """Inline keyboard; callback data carries id + per-proposal token only."""
    return {"inline_keyboard": [[
        {"text": "✅ 本次允许", "callback_data": callback_data(proposal, ACTION_ALLOW)},
        {"text": "🔄 换一套穿搭", "callback_data": callback_data(proposal, ACTION_ANOTHER)},
        {"text": "✖️ 取消", "callback_data": callback_data(proposal, ACTION_CANCEL)},
    ]]}


def telegram_api(token: str, method: str, payload: dict, timeout: int = 20) -> dict:
    """Bot API call (send/edit only - never getUpdates, never webhook changes)."""
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/{method}",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.load(response)
    except Exception as exc:  # never leak the token through the URL in errors
        raise RuntimeError(f"telegram {method} failed: {type(exc).__name__}: {str(exc).replace(token, '***')[:160]}") from None


def telegram_send_photo(token: str, chat_id: str, photo_path: str, caption: str, reply_markup: dict) -> dict:
    boundary = "oa" + os.urandom(8).hex()
    parts = []
    for name, value in (("chat_id", chat_id), ("caption", caption), ("reply_markup", json.dumps(reply_markup, ensure_ascii=False))):
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode("utf-8"))
    with open(photo_path, "rb") as handle:
        data = handle.read()
    parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="photo"; filename="outfit.jpg"\r\nContent-Type: application/octet-stream\r\n\r\n'.encode())
    parts.extend([data, f"\r\n--{boundary}--\r\n".encode()])
    request = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendPhoto", data=b"".join(parts),
                                     headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return json.load(response)
    except Exception as exc:
        raise RuntimeError(f"telegram sendPhoto failed: {type(exc).__name__}: {str(exc).replace(token, '***')[:160]}") from None
SWEEP_INTERVAL_SECONDS = 30


class OutfitApprovalMixin:
    # ------------------------------------------------------------- plumbing
    def _approval_store(self) -> OutfitApprovalStore:
        store = getattr(self, "_outfit_approval_store_obj", None)
        if store is None:
            store = OutfitApprovalStore(self.data_dir, now=lambda: self._now())
            self._outfit_approval_store_obj = store
        return store

    def _approval_waiters(self) -> dict:
        waiters = getattr(self, "_outfit_approval_waiter_map", None)
        if waiters is None:
            waiters = {}
            self._outfit_approval_waiter_map = waiters
        return waiters

    def _approval_settings(self) -> dict:
        raw = (getattr(self, "config", None) or {}).get("outfit_approval") or {}
        raw = raw if isinstance(raw, dict) else {}
        def _minutes(key: str, default: int) -> int:
            try:
                return max(1, min(1440, int(raw.get(key, default))))
            except (TypeError, ValueError):
                return default

        # Legacy "timeout_minutes" still sets the interactive wait if present.
        interactive = _minutes("interactive_timeout_minutes", _minutes("timeout_minutes", 60))
        cutoff_match = re.fullmatch(r"(\d{1,2}):(\d{2})", str(raw.get("unattended_deadline") or "09:00").strip())
        cutoff = (int(cutoff_match.group(1)), int(cutoff_match.group(2))) if cutoff_match else (9, 0)
        if not (0 <= cutoff[0] <= 23 and 0 <= cutoff[1] <= 59):
            cutoff = (9, 0)
        unattended_tz = str(raw.get("unattended_timezone") or "Asia/Shanghai")
        try:
            from zoneinfo import ZoneInfo

            ZoneInfo(unattended_tz)
        except Exception:
            unattended_tz = "Asia/Shanghai"
        local: dict = {}
        data_dir = str(getattr(self, "data_dir", "") or "")
        try:
            if not data_dir:
                raise OSError("no data dir")
            with open(os.path.join(data_dir, TELEGRAM_SETTINGS_FILE), encoding="utf-8") as handle:
                loaded = json.load(handle)
            local = loaded if isinstance(loaded, dict) else {}
        except (OSError, ValueError):
            local = {}
        env = read_env_file(str(raw.get("hermes_env_path") or local.get("hermes_env_path") or DEFAULT_HERMES_ENV))
        user_ids = raw.get("telegram_user_ids") or local.get("telegram_user_ids") or env.get("TELEGRAM_ALLOWED_USERS", "")
        if isinstance(user_ids, str):
            user_ids = re.split(r"[,\s]+", user_ids)
        if not isinstance(user_ids, (list, tuple)):
            user_ids = [user_ids]
        return {
            "enabled": raw.get("enabled", True) is not False,
            "timeout_minutes": interactive,
            "interactive_timeout_minutes": interactive,
            "unattended_deadline": cutoff,
            "unattended_timezone": unattended_tz,
            "unattended_grace_minutes": _minutes("unattended_grace_minutes", 60),
            "telegram_callback_secret": str(raw.get("telegram_callback_secret") or local.get("callback_secret") or ""),
            "telegram_chat_id": str(raw.get("telegram_chat_id") or local.get("telegram_chat_id")
                                    or env.get("TELEGRAM_HOME_CHANNEL") or "").strip(),
            "telegram_user_ids": [str(u).strip() for u in user_ids if str(u).strip()],
            "telegram_buttons": bool(local.get("buttons_enabled")) and bool(env.get("TELEGRAM_BOT_TOKEN")),
            "_bot_token": env.get("TELEGRAM_BOT_TOKEN", "") if local.get("buttons_enabled") else "",
        }

    # ------------------------------------------------------------ proposals
    def _create_outfit_proposal(
        self,
        *,
        entry,
        schedule_date: str,
        theme: str,
        mode: str,
        theme_description: str,
        origin: str,
        prepared_reference: dict,
        round_no: int,
        chain_id: str,
        rejected: list,
        chain_deadline: str = "",
    ) -> dict:
        warning = getattr(entry, "outfit_repeat_warning", None) or {}
        reference = prepared_reference or {}
        manual = reference.get("selection_source") == "manual"
        current = self._today_schedule_entry(schedule_date) or {}
        settings = self._approval_settings()
        unattended = UNATTENDED_GENERATION.get() or str(origin or "").endswith("refresh_today_unattended")
        deadline, policy = compute_approval_deadline(self._now(), unattended=unattended, settings=settings,
                                                     chain_deadline=chain_deadline)
        proposal = self._approval_store().create(
            expires_at=deadline,
            deadline_policy=policy,
            expires_tz=settings["unattended_timezone"],
            unattended=unattended,
            target_date=schedule_date,
            theme=theme,
            theme_mode=mode,
            theme_description=theme_description,
            origin=origin,
            round=round_no,
            chain_id=chain_id,
            rejected_references=list(rejected),
            # An explicit manual outfit is kept on timeout; automatic picks
            # are swapped so unattended generation can continue.
            default_action=ACTION_ALLOW if manual else ACTION_ANOTHER,
            reference={
                "path": str(reference.get("path") or ""),
                "filename": str(reference.get("filename") or ""),
                "title": str(reference.get("title") or reference.get("label") or ""),
                "url": str(reference.get("url") or ""),
                "favorite_id": str(reference.get("favorite_id") or ""),
                "feed_id": str(reference.get("feed_id") or ""),
                "selection_source": str(reference.get("selection_source") or ""),
            },
            repeat=parse_repeat_reason(warning.get("reason")),
            draft=entry.to_dict(),
            base_fingerprint=schedule_fingerprint(current),
        )
        if not chain_id:
            proposal = self._approval_store().update(proposal["id"], chain_id=proposal["id"])
        logger.warning(
            "穿搭与近期重复，已创建待确认提案: id=%s date=%s theme=%s outfit=%s default=%s",
            proposal["id"], schedule_date, theme, proposal["reference"]["title"], proposal["default_action"],
        )
        return proposal

    def outfit_approval_still_valid(self, proposal: dict) -> tuple[bool, str]:
        target = str(proposal.get("target_date") or "")
        try:
            if date.fromisoformat(target) < self._today():
                return False, "目标日期已过，提案失效"
        except ValueError:
            return False, "目标日期无效"
        current = self._today_schedule_entry(target) or {}
        if schedule_fingerprint(current) != proposal.get("base_fingerprint"):
            return False, "该日期的日程已被更新，提案失效，未覆盖新日程"
        return True, ""

    async def _wait_for_outfit_decision(self, proposal: dict) -> dict:
        store = self._approval_store()
        event = self._approval_waiters().setdefault(proposal["id"], asyncio.Event())
        try:
            remaining = (datetime.fromisoformat(proposal["expires_at"]) - self._now()).total_seconds()
            if remaining > 0:
                await asyncio.wait_for(event.wait(), timeout=remaining)
        except asyncio.TimeoutError:
            pass
        current = store.get(proposal["id"])
        if current.get("status") == STATUS_PENDING:
            ok, claimed, _reason = store.claim(proposal["id"], current.get("default_action"), CHANNEL_TIMEOUT, actor="timeout")
            current = claimed if ok else store.get(proposal["id"])
            if ok:
                logger.info("穿搭确认超时，执行默认选择: id=%s action=%s", proposal["id"], current["decision"]["action"])
        return current

    def resolve_outfit_approval(self, proposal_id: str, action: str, channel: str, *, actor: str = "", token: Optional[str] = None) -> dict:
        """Single entry point for web, Telegram and system decisions."""
        store = self._approval_store()
        ok, proposal, reason = store.claim(proposal_id, action, channel, actor=actor, token=token)
        if ok:
            event = self._approval_waiters().get(proposal_id)
            if event is not None:
                event.set()
            else:
                self._spawn_approval_task(self._resume_orphan_outfit_proposal(proposal_id))
            # Remove the buttons right away so no further press can act.
            self._spawn_approval_task(self._telegram_mark_decided(proposal_id))
            logger.info("穿搭确认已提交: id=%s action=%s channel=%s", proposal_id, action, channel)
        return {"ok": ok, "reason": reason, "approval": public_view(store.get(proposal_id))}

    def _spawn_approval_task(self, coroutine) -> None:
        try:
            task = asyncio.get_running_loop().create_task(coroutine)
        except RuntimeError:
            coroutine.close()
            return
        tasks = getattr(self, "_outfit_approval_tasks", None)
        if tasks is None:
            tasks = set()
            self._outfit_approval_tasks = tasks
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    def _release_proposal_outfit(self, proposal: dict, *, choose_another: bool) -> None:
        """Release the proposed outfit; never touches the saved schedule."""
        web_server = getattr(self, "web_server", None)
        reference = proposal.get("reference") or {}
        target = str(proposal.get("target_date") or "")
        source = reference.get("selection_source")
        try:
            if source == "favorite_library" and reference.get("favorite_id"):
                if choose_another:
                    reject = getattr(web_server, "reject_auto_favorite_schedule_reference", None)
                    if callable(reject):
                        reject(target, (proposal.get("repeat") or {}).get("raw", ""))
                else:
                    library = getattr(web_server, "xiaohongshu_favorites", None)
                    if library is not None:
                        library.release(target, favorite_id=reference["favorite_id"])
                    clear = getattr(web_server, "_clear_manual_xiaohongshu_schedule_reference", None)
                    if callable(clear):
                        clear(target, include_favorite=True)
            elif source == "manual":
                # Cancel keeps the user's explicit choice; "another" drops it
                # for this date so a different outfit can be selected.
                if choose_another:
                    clear = getattr(web_server, "_clear_manual_xiaohongshu_schedule_reference", None)
                    if callable(clear):
                        clear(target)
            elif choose_another and reference.get("feed_id"):
                remember = getattr(web_server, "_remember_xiaohongshu_rejected_feeds", None)
                if callable(remember):
                    remember(target, {reference["feed_id"]})
        except Exception as exc:
            logger.warning("释放待确认穿搭失败: id=%s error=%s", proposal.get("id"), exc)

    def _finish_outfit_proposal(self, proposal_id: str, status: str, message: str) -> dict:
        finished = self._approval_store().finish(proposal_id, status, message)
        self._spawn_approval_task(self._notify_outfit_outcome_telegram(proposal_id))
        return finished

    async def _resume_orphan_outfit_proposal(self, proposal_id: str) -> None:
        """Execute a decision when no in-process generation is waiting (restart)."""
        store = self._approval_store()
        proposal = store.get(proposal_id)
        if proposal.get("status") != STATUS_DECIDING:
            return
        action = (proposal.get("decision") or {}).get("action")
        if proposal.get("test"):
            # Labelled non-mutating test proposal: record the choice, do nothing else.
            self._finish_outfit_proposal(proposal_id, STATUS_SUPERSEDED,
                                         f"测试已收到「{ACTION_LABELS.get(action, action)}」，未执行任何操作")
            return
        valid, message = self.outfit_approval_still_valid(proposal)
        target = str(proposal.get("target_date") or "")
        if action == ACTION_ALLOW:
            if not valid:
                self._release_proposal_outfit(proposal, choose_another=False)
                self._finish_outfit_proposal(proposal_id, STATUS_SUPERSEDED, message)
                return
            try:
                entry = DailyEntry.from_dict(proposal.get("draft") or {})
                entry.source = "theme_day"
                self._bind_xiaohongshu_schedule_reference(entry, proposal.get("reference") or {})
                base = proposal.get("base_fingerprint")
                saved = self._approval_save_entry(
                    entry, replace_guard=lambda current: schedule_fingerprint(current) == base
                )
            except Exception as exc:
                logger.error("恢复已允许的穿搭提案失败: id=%s error=%s", proposal_id, exc, exc_info=True)
                self._finish_outfit_proposal(proposal_id, STATUS_FAILED, "保存失败，保留原日程")
                return
            if not saved:
                self._finish_outfit_proposal(proposal_id, STATUS_SUPERSEDED, "该日期的日程已被更新，未覆盖")
                return
            self.scheduler_gen.record_theme_usage(proposal.get("theme", ""), date.fromisoformat(target))
            if target == self._today().isoformat():
                await self._schedule_dynamic_photos(entry.schedule, entry.date)
            self._finish_outfit_proposal(proposal_id, STATUS_ALLOWED, "已允许并保存日程")
            return
        if action == ACTION_CANCEL:
            self._release_proposal_outfit(proposal, choose_another=False)
            self._finish_outfit_proposal(proposal_id, STATUS_CANCELLED, "已取消，保留原日程")
            return
        # ACTION_ANOTHER
        self._release_proposal_outfit(proposal, choose_another=True)
        if not valid and "已过" in message:
            self._finish_outfit_proposal(proposal_id, STATUS_SUPERSEDED, message)
            return
        if int(proposal.get("round") or 1) >= MAX_ROUNDS:
            self._finish_outfit_proposal(proposal_id, STATUS_REPLACED, f"已尝试 {MAX_ROUNDS} 套穿搭，保留原日程")
            return
        self._finish_outfit_proposal(proposal_id, STATUS_REPLACED, "已换下这套穿搭，正在用同一主题重新生成")
        try:
            await self.generate_theme_day(
                proposal.get("theme", ""),
                target_date=target,
                mode=proposal.get("theme_mode") or "random",
                description=proposal.get("theme_description", ""),
                theme_locked=True,
                origin=f"recovery:{proposal.get('origin', '')}",
                approval_chain={
                    "chain_id": proposal.get("chain_id") or proposal_id,
                    "deadline": proposal.get("expires_at", ""),
                    "round": int(proposal.get("round") or 1) + 1,
                    "rejected": [*(proposal.get("rejected_references") or []), proposal.get("reference") or {}],
                },
            )
        except Exception as exc:
            logger.error("恢复“换一套穿搭”失败: id=%s error=%s", proposal_id, exc, exc_info=True)

    async def sweep_outfit_approvals(self) -> None:
        """Apply timeout defaults / resume decisions that have no live waiter."""
        store = self._approval_store()
        waiters = self._approval_waiters()
        for proposal in store.expired_pending():
            if proposal["id"] in waiters:
                continue  # the waiting coroutine applies its own timeout
            ok, _claimed, _reason = store.claim(proposal["id"], proposal.get("default_action"), CHANNEL_TIMEOUT, actor="timeout")
            if ok:
                logger.info("穿搭确认超时（无等待任务），执行默认选择: id=%s", proposal["id"])
                await self._resume_orphan_outfit_proposal(proposal["id"])
        now = self._now()
        for proposal in store.list({STATUS_DECIDING}):
            if proposal["id"] in waiters or proposal["id"] in getattr(self, "_outfit_approval_active", set()):
                continue
            try:
                decided_at = datetime.fromisoformat((proposal.get("decision") or {}).get("at") or "")
            except ValueError:
                continue
            if (now - decided_at).total_seconds() >= STUCK_DECIDING_SECONDS:
                await self._resume_orphan_outfit_proposal(proposal["id"])

    async def run_outfit_approval_sweeper(self) -> None:
        while True:
            try:
                await self.sweep_outfit_approvals()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("穿搭确认巡检失败: %s", exc)
            await asyncio.sleep(SWEEP_INTERVAL_SECONDS)

    # ------------------------------------------------------------- telegram
    def _hermes_command(self) -> str:
        integrations = (self.config or {}).get("integrations") or {}
        command = integrations.get("hermes_cli", "") or os.getenv("HERMES_CLI", "") or shutil.which("hermes") or ""
        if not command:
            sub = "Scripts" if sys.platform.startswith("win") else "bin"
            candidate = os.path.join(os.path.expanduser("~"), ".hermes", "hermes-agent", "venv", sub, "hermes")
            command = candidate if os.path.exists(candidate) else ""
        return command

    async def _approval_telegram_send(self, text: str, media_path: str = "") -> bool:
        """Send via the gallery's existing Hermes Telegram delivery (no buttons)."""
        integrations = (self.config or {}).get("integrations") or {}
        if integrations.get("send_enabled") is False:
            return False
        delivery = self._push_delivery_config()
        if delivery.get("channel") != "telegram":
            return False
        command = self._hermes_command()
        if not command:
            return False
        target = str(delivery.get("telegram_target") or integrations.get("hermes_telegram_target") or "").strip() or "telegram"
        async with self._hermes_send_lock:
            if media_path and os.path.isfile(media_path):
                await self._run_hermes_send(command, target, f"MEDIA:{media_path}", "穿搭确认预览图", required=False,
                                            stop_retry_on_ambiguous_timeout=True)
            return await self._run_hermes_send(command, target, text, "穿搭确认提醒", required=False,
                                               stop_retry_on_ambiguous_timeout=True)

    async def _notify_outfit_approval_telegram(self, proposal_id: str) -> None:
        store = self._approval_store()
        proposal = store.get(proposal_id)
        if not proposal:
            return
        try:
            settings = self._approval_settings()
            if settings["telegram_buttons"] and settings["telegram_chat_id"]:
                result = await asyncio.to_thread(
                    send_approval_buttons, settings["_bot_token"], settings["telegram_chat_id"], proposal, self._today()
                )
                store.update(proposal_id, telegram={"sent": True, "buttons": True, "error": "",
                                                    "chat_id": result["chat_id"], "message_id": result["message_id"],
                                                    "kind": result["kind"],
                                                    "sent_at": self._now().isoformat(timespec="seconds")})
                return
            sent = await self._approval_telegram_send(
                telegram_text(proposal, self._today()),
                (proposal.get("reference") or {}).get("path", ""),
            )
            store.update(proposal_id, telegram={"sent": bool(sent), "error": "" if sent else "telegram_unavailable",
                                                "sent_at": self._now().isoformat(timespec="seconds")})
        except Exception as exc:
            logger.warning("穿搭确认 Telegram 提醒失败（网页确认与超时仍有效）: %s", exc)
            store.update(proposal_id, telegram={"sent": False, "error": str(exc)[:200]})

    async def _telegram_edit(self, proposal: dict, text: str) -> bool:
        tg = proposal.get("telegram") or {}
        settings = self._approval_settings()
        if not (tg.get("buttons") and tg.get("message_id") and settings["_bot_token"]):
            return False
        method = "editMessageCaption" if tg.get("kind") == "photo" else "editMessageText"
        field = "caption" if tg.get("kind") == "photo" else "text"
        payload = {"chat_id": tg["chat_id"], "message_id": tg["message_id"], field: text[:1000],
                   "reply_markup": {"inline_keyboard": []}}
        result = await asyncio.to_thread(telegram_api, settings["_bot_token"], method, payload)
        return bool(result.get("ok"))

    async def _telegram_mark_decided(self, proposal_id: str) -> None:
        proposal = self._approval_store().get(proposal_id)
        decision = (proposal.get("decision") or {})
        try:
            await self._telegram_edit(proposal, telegram_text(proposal, self._today()).split("\n可选", 1)[0]
                                      + f"\n\n🕓 已选择：{ACTION_LABELS.get(decision.get('action'), '')}（"
                                      + {"web": "网页", "telegram": "Telegram", "timeout": "超时自动"}.get(decision.get("channel"), "")
                                      + "），处理中…")
        except Exception as exc:
            logger.warning("穿搭确认 Telegram 消息更新失败: %s", exc)

    async def _notify_outfit_outcome_telegram(self, proposal_id: str) -> None:
        store = self._approval_store()
        proposal = store.get(proposal_id)
        if not (proposal.get("telegram") or {}).get("sent"):
            return
        if (proposal.get("telegram") or {}).get("buttons"):
            try:
                edited = await self._telegram_edit(proposal, telegram_outcome_text(proposal))
                store.update(proposal_id, telegram={"outcome_sent": edited})
            except Exception as exc:
                logger.warning("穿搭确认结果 Telegram 编辑失败: %s", exc)
            return
        try:
            sent = await self._approval_telegram_send(telegram_outcome_text(proposal))
            store.update(proposal_id, telegram={"outcome_sent": bool(sent)})
        except Exception as exc:
            logger.warning("穿搭确认结果 Telegram 通知失败: %s", exc)

    def handle_outfit_approval_telegram_update(self, update: dict) -> dict:
        """Validate and apply a forwarded Telegram callback_query update."""
        settings = self._approval_settings()
        query = (update or {}).get("callback_query") if isinstance(update, dict) else None
        if not isinstance(query, dict):
            return {"ok": False, "reason": "not_a_callback", "answer": ""}
        chat_id = str(((query.get("message") or {}).get("chat") or {}).get("id") or "")
        user_id = str((query.get("from") or {}).get("id") or "")
        allowed_chat = settings["telegram_chat_id"]
        allowed_users = settings["telegram_user_ids"] or ([allowed_chat] if allowed_chat else [])
        if not allowed_chat or not hmac.compare_digest(chat_id, allowed_chat) or user_id not in allowed_users:
            logger.warning("拒绝未授权的穿搭确认回调: chat=%s user=%s", chat_id or "-", user_id or "-")
            return {"ok": False, "reason": "unauthorized", "answer": "⛔ 无权处理此确认。"}
        parsed = parse_callback_data(query.get("data"))
        if not parsed:
            return {"ok": False, "reason": "invalid_data", "answer": "无效的确认数据。"}
        action, proposal_id, token = parsed
        result = self.resolve_outfit_approval(proposal_id, action, CHANNEL_TELEGRAM, actor=user_id, token=token)
        view = result["approval"]
        if result["ok"]:
            answer = f"已选择：{view['decision']['action_label']}"
        elif result["reason"] == "already_resolved":
            answer = f"已处理过：{(view.get('decision') or {}).get('action_label') or view.get('status_label')}"
        else:
            answer = "确认无效或已过期。"
        return {"ok": result["ok"], "reason": result["reason"], "answer": answer, "approval": view}


def send_approval_buttons(token: str, chat_id: str, proposal: dict, today) -> dict:
    """Send the proposal with real inline buttons (photo + caption when possible)."""
    text = telegram_text(proposal, today).replace(
        "请在画廊页面的「穿搭重复确认」对话框中选择。", "请直接点下方按钮（也可在画廊页面确认）。"
    )
    markup = telegram_keyboard(proposal)
    photo = (proposal.get("reference") or {}).get("path", "")
    if photo and os.path.isfile(photo):
        result = telegram_send_photo(token, chat_id, photo, text[:1000], markup)
        kind = "photo"
    else:
        result = telegram_api(token, "sendMessage", {"chat_id": chat_id, "text": text, "reply_markup": markup})
        kind = "text"
    if not result.get("ok"):
        raise RuntimeError(f"telegram send rejected: {str(result.get('description') or '')[:120]}")
    message = result.get("result") or {}
    return {"chat_id": str((message.get("chat") or {}).get("id") or chat_id), "message_id": message.get("message_id"), "kind": kind}
