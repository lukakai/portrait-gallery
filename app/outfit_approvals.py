"""Persistent approval proposals for repeated schedule outfits.

When the interactive theme-day flow finds that a *reference* outfit repeats
one shown in the last 7 days, the fully validated schedule draft is parked
here as a proposal instead of failing.  The user answers once - on the web
page, or via a Telegram callback forwarded by the bot owner - with:

* ``allow``   - use this draft for this one attempt (only the outfit-repeat
  check is bypassed; the draft already passed every other validation);
* ``another`` - keep the theme and date, release this outfit, pick another;
* ``cancel``  - stop; the saved schedule is left untouched.

Safety rules implemented here:

* Proposal ids are opaque (``secrets.token_urlsafe``); each proposal also has
  a separate secret token used only in Telegram callback data.
* Every transition happens inside the store's file lock.  ``claim`` moves a
  proposal from ``pending`` to ``deciding`` exactly once, so a web click, a
  Telegram callback, the timeout and a replayed callback can never execute
  two decisions.
* The draft and all candidate state are persisted, so a restart can resume
  the decision (for ``allow``) without calling the model again.
* ``base_fingerprint`` records the saved schedule for the target date when
  the proposal was made; a decision may only write if it is unchanged.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
from datetime import date, datetime, timedelta
from typing import Any, Callable, Optional

from store import LockedJsonDictStore

STORE_FILENAME = "outfit_repeat_approvals.json"
LOCK_FILENAME = ".outfit_repeat_approvals.lock"

ACTION_ALLOW = "allow"
ACTION_ANOTHER = "another"
ACTION_CANCEL = "cancel"
ACTIONS = (ACTION_ALLOW, ACTION_ANOTHER, ACTION_CANCEL)

STATUS_PENDING = "pending"
STATUS_DECIDING = "deciding"
STATUS_ALLOWED = "allowed"
STATUS_REPLACED = "replaced"
STATUS_CANCELLED = "cancelled"
STATUS_SUPERSEDED = "superseded"   # target date passed or schedule changed meanwhile
STATUS_FAILED = "failed"
TERMINAL_STATUSES = {STATUS_ALLOWED, STATUS_REPLACED, STATUS_CANCELLED, STATUS_SUPERSEDED, STATUS_FAILED}

CHANNEL_WEB = "web"
CHANNEL_TELEGRAM = "telegram"
CHANNEL_TIMEOUT = "timeout"
CHANNEL_SYSTEM = "system"

DEFAULT_TIMEOUT_MINUTES = 15
# At most this many proposals (outfits) per generation attempt; after that
# the attempt stops and the existing schedule is kept.
MAX_ROUNDS = 3
RETENTION_DAYS = 14

ACTION_LABELS = {ACTION_ALLOW: "本次允许", ACTION_ANOTHER: "换一套穿搭", ACTION_CANCEL: "取消"}
CHANNEL_LABELS = {
    CHANNEL_WEB: "网页",
    CHANNEL_TELEGRAM: "Telegram",
    CHANNEL_TIMEOUT: "超时自动",
    CHANNEL_SYSTEM: "系统",
}
STATUS_LABELS = {
    STATUS_PENDING: "等待确认",
    STATUS_DECIDING: "处理中",
    STATUS_ALLOWED: "已允许并保存",
    STATUS_REPLACED: "已换一套穿搭",
    STATUS_CANCELLED: "已取消，保留原日程",
    STATUS_SUPERSEDED: "已失效，保留原日程",
    STATUS_FAILED: "处理失败，保留原日程",
}

CALLBACK_PREFIX = "oa"
_CALLBACK_CODES = {"a": ACTION_ALLOW, "n": ACTION_ANOTHER, "c": ACTION_CANCEL}
_CALLBACK_CODE_FOR = {value: key for key, value in _CALLBACK_CODES.items()}
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


# --------------------------------------------------------------------------
# Pure helpers
# --------------------------------------------------------------------------
def parse_repeat_reason(text: Any) -> dict:
    """Turn the matcher's message into display fields.

    The matcher is a heuristic overlap of garment/colour/fit words; its
    percentage is not shown, only the compared date and the shared features.
    """
    raw = str(text or "").strip()
    match = _DATE_RE.search(raw)
    similar_date = match.group(0) if match else ""
    features = ""
    if "：" in raw:
        features = raw.split("：", 1)[1]
        features = re.split(r"。|必须|请更换", features, maxsplit=1)[0].strip("；; ")
    summary = (
        f"与 {similar_date} 已展示的整套穿搭相似" if similar_date else "与最近 7 天已展示的整套穿搭相似"
    )
    if features:
        summary += f"（相同之处：{features}）"
    return {"similar_date": similar_date, "features": features[:200], "summary": summary[:300], "raw": raw[:600]}


def schedule_fingerprint(entry: Optional[dict]) -> str:
    """Stable fingerprint of a saved schedule entry ("absent" when none)."""
    if not isinstance(entry, dict) or not entry:
        return "absent"
    material = {
        key: entry.get(key)
        for key in ("date", "status", "theme_day", "theme_day_mode", "schedule", "outfit", "prompt", "updated_at")
    }
    return hashlib.sha256(json.dumps(material, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")).hexdigest()[:32]


def callback_data(proposal: dict, action: str) -> str:
    """Telegram callback_data (<= 64 bytes): oa:<code>:<proposal id>:<token>."""
    return f"{CALLBACK_PREFIX}:{_CALLBACK_CODE_FOR[action]}:{proposal['id']}:{proposal['token']}"


def parse_callback_data(data: Any) -> Optional[tuple[str, str, str]]:
    parts = str(data or "").split(":")
    if len(parts) != 4 or parts[0] != CALLBACK_PREFIX or parts[1] not in _CALLBACK_CODES:
        return None
    proposal_id, token = parts[2], parts[3]
    if not re.fullmatch(r"oa_[A-Za-z0-9_-]{8,40}", proposal_id) or not re.fullmatch(r"[A-Za-z0-9_-]{8,40}", token):
        return None
    return _CALLBACK_CODES[parts[1]], proposal_id, token


def public_view(proposal: dict, now: Optional[datetime] = None) -> dict:
    """Web/API representation: never includes the callback token or raw draft."""
    if not proposal:
        return {}
    reference = proposal.get("reference") or {}
    repeat = proposal.get("repeat") or {}
    draft = proposal.get("draft") or {}
    decision = proposal.get("decision") or {}
    view = {
        "id": proposal.get("id", ""),
        "status": proposal.get("status", ""),
        "status_label": STATUS_LABELS.get(proposal.get("status", ""), proposal.get("status", "")),
        "target_date": proposal.get("target_date", ""),
        "theme": proposal.get("theme", ""),
        "theme_mode": proposal.get("theme_mode", ""),
        "origin": proposal.get("origin", ""),
        "round": proposal.get("round", 1),
        "max_rounds": MAX_ROUNDS,
        "reference": {
            "title": reference.get("title", ""),
            "url": reference.get("url", ""),
            "selection_source": reference.get("selection_source", ""),
            "manual": reference.get("selection_source") == "manual",
        },
        "outfit": str(draft.get("outfit") or "")[:400],
        "outfit_style": draft.get("outfit_style", ""),
        "similar_date": repeat.get("similar_date", ""),
        "reason": repeat.get("summary", ""),
        "created_at": proposal.get("created_at", ""),
        "expires_at": proposal.get("expires_at", ""),
        # Absolute instant for browser countdowns in any local timezone.
        "expires_at_epoch_ms": _epoch_ms(proposal.get("expires_at", ""), proposal.get("expires_tz") or DISPLAY_TZ),
        "timeout_minutes": proposal.get("timeout_minutes", DEFAULT_TIMEOUT_MINUTES),
        "expires_label": expires_label(proposal.get("expires_at", ""), proposal.get("expires_tz") or DISPLAY_TZ),
        "expires_tz": proposal.get("expires_tz") or DISPLAY_TZ,
        "deadline_policy": proposal.get("deadline_policy", "legacy"),
        "default_action": proposal.get("default_action", ACTION_ANOTHER),
        "default_action_label": ACTION_LABELS.get(proposal.get("default_action", ACTION_ANOTHER), ""),
        "decision": {
            "action": decision.get("action", ""),
            "action_label": ACTION_LABELS.get(decision.get("action", ""), ""),
            "channel": decision.get("channel", ""),
            "channel_label": CHANNEL_LABELS.get(decision.get("channel", ""), ""),
            "at": decision.get("at", ""),
        } if decision else {},
        "result_message": (proposal.get("result") or {}).get("message", ""),
        "telegram": {k: (proposal.get("telegram") or {}).get(k) for k in ("sent", "error", "outcome_sent")},
    }
    return view


DISPLAY_TZ = "Asia/Shanghai"
_TZ_NAMES = {"Asia/Shanghai": "北京时间"}


def _epoch_ms(expires_at: str, tz_name: str = DISPLAY_TZ) -> Optional[int]:
    try:
        from zoneinfo import ZoneInfo

        moment = datetime.fromisoformat(str(expires_at))
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=ZoneInfo(tz_name))
        return int(moment.timestamp() * 1000)
    except Exception:
        return None


def _is_expired(expires_at: str, now: datetime) -> bool:
    """Datetime comparison (string order breaks across UTC offsets)."""
    try:
        moment = datetime.fromisoformat(str(expires_at))
    except ValueError:
        return False
    if (moment.tzinfo is None) != (now.tzinfo is None):
        moment = moment.replace(tzinfo=None) if now.tzinfo is None else moment.replace(tzinfo=now.tzinfo)
    return moment <= now


def expires_label(expires_at: str, tz_name: str = DISPLAY_TZ) -> str:
    """e.g. '10月9日 09:00（北京时间 UTC+08:00）' - exact time, explicit zone."""
    try:
        from zoneinfo import ZoneInfo

        moment = datetime.fromisoformat(str(expires_at))
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=ZoneInfo(tz_name))
        local = moment.astimezone(ZoneInfo(tz_name))
    except Exception:
        return str(expires_at or "")
    offset = local.strftime("%z")
    zone = _TZ_NAMES.get(tz_name, tz_name)
    return f"{local.month}月{local.day}日 {local:%H:%M}（{zone} UTC{offset[:3]}:{offset[3:]}）"


def _date_label(target: str, today: date) -> str:
    try:
        delta = (date.fromisoformat(target) - today).days
    except ValueError:
        return target
    return {0: f"{target}（今天）", 1: f"{target}（明天）"}.get(delta, target)


def telegram_text(proposal: dict, today: date) -> str:
    view = public_view(proposal)
    deadline = view["expires_label"]
    manual = view["reference"]["manual"]
    lines = [
        "🧥 穿搭重复提醒（需要你确认）",
        f"日期：{_date_label(view['target_date'], today)}",
        f"主题：{view['theme'] or '—'}",
        f"穿搭：{view['reference']['title'] or '—'}" + ("（手动指定）" if manual else ""),
        f"原因：{view['reason']}",
        "可选：① 本次允许  ② 换一套穿搭  ③ 取消（保留原日程）",
        "请在画廊页面的「穿搭重复确认」对话框中选择。",
        f"⏱ {deadline} 前未选择将自动「{view['default_action_label']}」。",
        f"编号：{view['id']}",
    ]
    return "\n".join(lines)


def telegram_outcome_text(proposal: dict) -> str:
    view = public_view(proposal)
    decision = view.get("decision") or {}
    head = f"✅ 穿搭确认 {view['id']} 已处理：{decision.get('action_label') or view['status_label']}"
    if decision.get("channel_label"):
        head += f"（{decision['channel_label']}）"
    message = view.get("result_message") or view["status_label"]
    return f"{head}\n结果：{message}\n此提醒已失效，无需再操作。"


# --------------------------------------------------------------------------
# Store
# --------------------------------------------------------------------------
class OutfitApprovalStore:
    def __init__(self, data_dir: str, now: Optional[Callable[[], datetime]] = None):
        import os

        self.store = LockedJsonDictStore(os.path.join(data_dir, STORE_FILENAME), os.path.join(data_dir, LOCK_FILENAME))
        self._now = now or datetime.now

    def _stamp(self) -> str:
        return self._now().isoformat(timespec="seconds")

    @staticmethod
    def _items(state: dict) -> dict:
        items = state.get("items")
        if not isinstance(items, dict):
            items = {}
            state["items"] = items
        return items

    def create(self, *, timeout_minutes: int = DEFAULT_TIMEOUT_MINUTES, expires_at: Optional[datetime] = None,
               **fields: Any) -> dict:
        """Persist a proposal with an explicit, already-communicated deadline."""
        created = self._now()
        deadline = expires_at if expires_at is not None else created + timedelta(minutes=int(timeout_minutes))
        if deadline <= created:
            deadline = created + timedelta(minutes=10)  # never create an already-expired proposal
        proposal_id = "oa_" + secrets.token_urlsafe(12)
        proposal = {
            **fields,
            "id": proposal_id,
            "token": secrets.token_urlsafe(12),
            "status": STATUS_PENDING,
            "created_at": created.isoformat(timespec="seconds"),
            "timeout_minutes": max(1, round((deadline - created).total_seconds() / 60)),
            "expires_at": deadline.isoformat(timespec="seconds"),
            "decision": {},
            "result": {},
            "telegram": {},
        }
        cutoff = (created - timedelta(days=RETENTION_DAYS)).isoformat(timespec="seconds")

        def _update(state: dict) -> dict:
            items = self._items(state)
            for key in [k for k, v in items.items() if isinstance(v, dict)
                        and v.get("status") in TERMINAL_STATUSES and str(v.get("created_at") or "") < cutoff]:
                items.pop(key, None)
            items[proposal_id] = proposal
            return state

        self.store.update(_update)
        return dict(proposal)

    def get(self, proposal_id: str) -> dict:
        item = self._items(self.store.load()).get(str(proposal_id or ""))
        return dict(item) if isinstance(item, dict) else {}

    def list(self, statuses: Optional[set] = None) -> list[dict]:
        items = [dict(v) for v in self._items(self.store.load()).values() if isinstance(v, dict)]
        if statuses:
            items = [v for v in items if v.get("status") in statuses]
        return sorted(items, key=lambda v: str(v.get("created_at") or ""), reverse=True)

    def claim(self, proposal_id: str, action: str, channel: str, *, actor: str = "", token: Optional[str] = None) -> tuple[bool, dict, str]:
        """Atomically record the single decision for a pending proposal."""
        outcome: dict[str, Any] = {"ok": False, "reason": "not_found", "proposal": {}}

        def _update(state: dict) -> dict:
            item = self._items(state).get(str(proposal_id or ""))
            if not isinstance(item, dict):
                return state
            outcome["proposal"] = dict(item)
            if token is not None and not hmac.compare_digest(str(token), str(item.get("token") or "")):
                outcome["reason"] = "bad_token"
                return state
            if action not in ACTIONS:
                outcome["reason"] = "invalid_action"
                return state
            if item.get("status") != STATUS_PENDING:
                outcome["reason"] = "already_resolved"
                return state
            item["status"] = STATUS_DECIDING
            item["decision"] = {"action": action, "channel": channel, "actor": str(actor or "")[:80], "at": self._stamp()}
            outcome.update(ok=True, reason="", proposal=dict(item))
            return state

        self.store.update(_update)
        return bool(outcome["ok"]), dict(outcome["proposal"]), str(outcome["reason"])

    def update(self, proposal_id: str, **fields: Any) -> dict:
        result: dict[str, Any] = {}

        def _update(state: dict) -> dict:
            item = self._items(state).get(str(proposal_id or ""))
            if isinstance(item, dict):
                for key, value in fields.items():
                    if isinstance(value, dict) and isinstance(item.get(key), dict):
                        item[key] = {**item[key], **value}
                    else:
                        item[key] = value
                item["updated_at"] = self._stamp()
                result.update(item)
            return state

        self.store.update(_update)
        return dict(result)

    def finish(self, proposal_id: str, status: str, message: str = "", **fields: Any) -> dict:
        """Move a deciding/pending proposal to a terminal status (idempotent)."""
        result: dict[str, Any] = {}

        def _update(state: dict) -> dict:
            item = self._items(state).get(str(proposal_id or ""))
            if not isinstance(item, dict):
                return state
            if item.get("status") not in TERMINAL_STATUSES:
                item["status"] = status
                item["result"] = {**(item.get("result") or {}), "message": message, "finished_at": self._stamp()}
                for key, value in fields.items():
                    item[key] = value
            result.update(item)
            return state

        self.store.update(_update)
        return dict(result)

    def expired_pending(self) -> list[dict]:
        now = self._stamp()
        current = self._now()
        return [p for p in self.list({STATUS_PENDING}) if _is_expired(p.get("expires_at") or "", current)]
