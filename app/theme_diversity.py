"""Diversity guard for automatically invented theme days.

Only automatic (random) themes go through this module.  Explicit custom
themes typed by the user never do, so the user can still ask for any theme,
including ones that are similar to recent days.

Workflow (``select_diverse_theme``):

1. **History** – ``build_theme_history`` reads the *persisted* date-keyed
   schedules of the last N days (default 21) and summarises each day as
   theme name + a few concrete activities + style.  Theme names that only
   exist in the process-local tracker are merged in without a summary.  The
   persisted part survives service restarts.
2. **Generate** – the LLM proposes one theme.  It sees the history, the
   candidates already rejected in this run and a rotating, category-balanced
   set of example themes.
3. **Exact-name backstop** – a deterministic normalised-name match against
   the history and every candidate already tried rejects the candidate
   without spending a judge call.  This is what makes a retry unable to
   propose the same failed candidate again.
4. **Judge** – a separate LLM call compares the candidate with the history
   and must return a JSON verdict (``repetitive`` / ``distinct``).  It judges
   the combination of main activity, setting/world and aesthetic, not one
   shared word: a single shared element (for example a tea break) is allowed.
5. **Unknown verdict** – a timeout, provider failure or malformed answer is
   never treated as "distinct": that candidate is not accepted.  Name-based
   heuristics cannot detect reworded repeats, so they are not used to accept
   an unjudged candidate.  After ``MAX_UNKNOWN_VERDICTS`` consecutive unknown
   verdicts the judge is treated as unavailable and step 6 runs immediately.
6. **Fallback** – after ``MAX_ATTEMPTS`` candidates, an unavailable judge or
   when the time budget runs out, a theme is taken from the curated pool, excluding exact and
   near matches of the history and of everything tried in this run, and
   preferring themes that were not used recently.  Nothing is banned
   forever: themes become eligible again once they leave the history window.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import time
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Awaitable, Callable, Iterable, Optional

logger = logging.getLogger(__name__)

HISTORY_DAYS = 21
MAX_HISTORY_ITEMS = 21
MAX_ACTIVITIES_PER_DAY = 4
MAX_ACTIVITY_CHARS = 26
MAX_SUMMARY_CHARS = 150

MAX_ATTEMPTS = 3
GENERATION_TIMEOUT_SECONDS = 60.0
JUDGE_TIMEOUT_SECONDS = 60.0
TOTAL_BUDGET_SECONDS = 240.0
# Per-request timeout handed to the provider call; the asyncio timeouts above
# are the hard upper bound for one call including the model fallback chain.
PROVIDER_REQUEST_TIMEOUT_SECONDS = 45

# Consecutive unusable verdicts after which the judge counts as unavailable.
MAX_UNKNOWN_VERDICTS = 2
# Pool fallback: skip pool themes that are near matches of recent names.
FALLBACK_MAX_OVERLAP = 0.5

VERDICT_REPETITIVE = "repetitive"
VERDICT_DISTINCT = "distinct"

# Category-balanced examples.  Each prompt shows one example from several
# randomly chosen categories, so no single scene type dominates the prompt
# (the previous fixed list was mostly tea and nostalgic scenes).
THEME_EXAMPLE_CATEGORIES: dict[str, tuple[str, ...]] = {
    "户外自然": ("山间溪谷徒步日", "海岸皮划艇探索日", "高原草甸露营日"),
    "运动挑战": ("室内攀岩挑战日", "城市网球体验日", "冲浪入门体验日"),
    "手作工艺": ("陶艺拉坯工坊日", "皮具手作工坊日", "玻璃吹制体验日"),
    "科学探索": ("天文台观星体验日", "自然博物馆标本日", "海洋科考体验日"),
    "现代城市": ("现代美术馆策展日", "城市建筑漫游日", "创意市集摆摊日"),
    "旅行出行": ("高山小火车旅行日", "海岛跳岛旅行日", "古城徒步寻味日"),
    "音乐表演": ("街头乐队排练日", "音乐剧后台体验日", "露天音乐节日"),
    "人文历史": ("维多利亚下午茶体验日", "敦煌壁画临摹日", "爵士黑胶唱片日"),
}

_THEME_SUFFIXES = ("体验日", "主题日", "探索日", "挑战日", "日")
_NAME_PUNCTUATION = re.compile(r"[\s「」『』\"'“”‘’《》()（）\[\]【】,，.。、;；:：!！?？·•\-—_~～]+")
_TIME_PREFIX = re.compile(r"^\s*\d{1,2}[:：]\d{2}\s*")
# Meal slots carry little theme signal.  "品尝" is deliberately absent: tasting
# can be the theme itself (e.g. tasting tea), so only meal words/venues count.
_MEAL_MARKERS = (
    "早餐", "午餐", "晚餐", "早饭", "午饭", "晚饭", "早午餐", "用餐", "进食", "吃饭", "夜宵",
    "享用", "餐厅", "食堂", "食肆", "饭馆", "brunch",
)
_JSON_OBJECT = re.compile(r"\{.*\}", re.S)

LlmCaller = Callable[..., Awaitable[Optional[str]]]


# --------------------------------------------------------------------------
# Names
# --------------------------------------------------------------------------
def theme_core(name: Any) -> str:
    """Normalised theme name used for exact-name comparison."""
    text = _NAME_PUNCTUATION.sub("", str(name or "")).casefold()
    for suffix in _THEME_SUFFIXES:
        if text.endswith(suffix) and len(text) > len(suffix) + 1:
            text = text[: -len(suffix)]
            break
    return text


def _bigrams(text: str) -> set[str]:
    if len(text) < 2:
        return {text} if text else set()
    return {text[i:i + 2] for i in range(len(text) - 1)}


def name_overlap(first: Any, second: Any) -> float:
    """Share of the shorter name's character bigrams found in the other name."""
    a, b = _bigrams(theme_core(first)), _bigrams(theme_core(second))
    if not a or not b:
        return 0.0
    return len(a & b) / min(len(a), len(b))


def clean_theme_candidate(response: Any) -> str:
    """Extract one theme name from a free-form LLM answer; '' when unusable."""
    text = str(response or "").strip()
    if not text:
        return ""
    if text.startswith(("{", "[")):
        try:
            data = json.loads(text)
            if isinstance(data, dict):
                text = str(data.get("theme") or data.get("name") or "")
            elif isinstance(data, list) and data:
                text = str(data[0])
        except json.JSONDecodeError:
            pass
    for pattern in (
        r'[「『"“](.*?)[」』"”]',
        r"主题[：:]\s*(.+)",
        r"输出[：:]\s*(.+)",
        r"^[-•\*]\s*(.+)",
    ):
        match = re.search(pattern, text)
        if match and match.group(1).strip():
            text = match.group(1).strip()
            break
    text = text.splitlines()[0] if text else ""
    text = text.strip("。，、；：！？.,;:!? \t*#`")
    if not 4 <= len(text) <= 20:
        return ""
    if not text.endswith("日"):
        text = text + ("日" if ("体验" in text or "主题" in text) else "主题日")
    return text


# --------------------------------------------------------------------------
# History
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class ThemeHistoryItem:
    date: str
    theme: str
    summary: str = ""
    source: str = "schedule"  # schedule | memory


def _coerce_date(value: Any) -> Optional[date]:
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value or "").strip()[:10])
    except ValueError:
        return None


def _short(text: Any, limit: int) -> str:
    value = re.sub(r"\s+", " ", str(text or "")).strip()
    return value if len(value) <= limit else value[: limit - 1] + "…"


def summarize_day(entry: dict) -> str:
    """Concise activity/setting/style summary of one persisted day."""
    if not isinstance(entry, dict):
        return ""
    activities: list[str] = []
    details = entry.get("schedule_details")
    if isinstance(details, list):
        for item in details:
            if isinstance(item, dict):
                text = item.get("activity_zh") or item.get("activity") or item.get("activity_en")
                if text:
                    activities.append(str(text))
    if not activities:
        for line in str(entry.get("schedule") or "").splitlines():
            if line.strip():
                activities.append(_TIME_PREFIX.sub("", line))
    cleaned: list[str] = []
    for text in activities:
        text = _TIME_PREFIX.sub("", str(text)).strip()
        if text and text not in cleaned:
            cleaned.append(text)
    non_meal = [t for t in cleaned if not any(m in t for m in _MEAL_MARKERS)]
    chosen = (non_meal or cleaned)[:MAX_ACTIVITIES_PER_DAY]
    parts = []
    if chosen:
        parts.append("活动：" + "；".join(_short(t, MAX_ACTIVITY_CHARS) for t in chosen))
    style = _short(entry.get("outfit_style"), 12)
    if style:
        parts.append(f"风格：{style}")
    return _short("｜".join(parts), MAX_SUMMARY_CHARS)


def build_theme_history(
    schedule_data: Any,
    target_date: Any,
    *,
    days: int = HISTORY_DAYS,
    memory_themes: Optional[dict[str, Any]] = None,
    max_items: int = MAX_HISTORY_ITEMS,
) -> list[ThemeHistoryItem]:
    """Recent days (newest first) from persisted schedules plus in-memory names.

    The window covers ``days`` days before ``target_date``, the target date
    itself (a theme being replaced should not come straight back) and the day
    after (an already planned tomorrow).  Malformed or incomplete records are
    skipped or summarised with whatever fields exist.
    """
    target = _coerce_date(target_date) or date.today()
    data = schedule_data if isinstance(schedule_data, dict) else {}
    items: list[ThemeHistoryItem] = []
    seen_cores: set[str] = set()
    for offset in range(-1, max(1, int(days)) + 1):
        day = target - timedelta(days=offset)
        entry = data.get(day.isoformat())
        if not isinstance(entry, dict):
            continue
        if entry.get("source") == "fallback" or str(entry.get("status") or "ok") != "ok":
            continue
        theme = _short(entry.get("theme_day"), 30)
        summary = summarize_day(entry)
        if not theme and not summary:
            continue
        items.append(ThemeHistoryItem(day.isoformat(), theme or "（普通日程）", summary, "schedule"))
        if theme:
            seen_cores.add(theme_core(theme))
    for name, used in (memory_themes or {}).items():
        core = theme_core(name)
        used_date = _coerce_date(used)
        if not core or core in seen_cores or used_date is None:
            continue
        if not target - timedelta(days=days) <= used_date <= target + timedelta(days=1):
            continue
        items.append(ThemeHistoryItem(used_date.isoformat(), str(name), "", "memory"))
        seen_cores.add(core)
    items.sort(key=lambda item: item.date, reverse=True)
    return items[: max(1, int(max_items))]


def format_history(items: Iterable[ThemeHistoryItem]) -> str:
    lines = []
    for item in items:
        detail = item.summary or "（无活动记录，只比较主题名称）"
        lines.append(f"- {item.date}｜{item.theme}｜{detail}")
    return "\n".join(lines) or "（暂无近期记录）"


# --------------------------------------------------------------------------
# Prompts and verdicts
# --------------------------------------------------------------------------
def _example_block(rng: random.Random) -> tuple[str, str]:
    categories = list(THEME_EXAMPLE_CATEGORIES)
    picked = rng.sample(categories, k=min(5, len(categories)))
    examples = [rng.choice(THEME_EXAMPLE_CATEGORIES[name]) for name in picked]
    return "\n".join(f"- {example}" for example in examples), picked[0]


def build_generation_prompt(
    history: list[ThemeHistoryItem],
    rejected: list[str],
    rng: random.Random,
    target_date: str = "",
) -> str:
    examples, direction = _example_block(rng)
    rejected_text = "、".join(rejected) if rejected else "无"
    day_line = f"新主题用于 {target_date}。\n" if target_date else ""
    return f"""你是一个创意策划师，请为成年女性设计一个全新的「主题日」名称。
{day_line}
近期已经安排过的日子（主题｜主要活动｜风格），请认真阅读：
{format_history(history)}

本次已被否决、不要再提的候选：{rejected_text}

要求：
1. 新主题的「核心组合」——主要活动类型 + 场景/世界 + 审美年代——必须与上面每一天都有实质区别；只改朝代、地名或近义词（例如把“宋韵点茶雅集”改成“宋代点茶雅集”）仍算重复。
2. 可以与近期共享单个宽泛元素（比如中途喝杯茶、带一点复古元素），只要整体活动、场景和审美明显不同。
3. 主题要具体、有画面感，适合拍真实感照片；不要抽象概念，也不要危险或过度幻想的主题。
4. 不必刻意怀旧或复古，户外、运动、手作、科学、现代城市、旅行等方向都可以；本次可参考的灵感方向是「{direction}」，也可以忽略。

示例（只示意格式与具体程度，不要照抄）：
{examples}

直接输出主题名称一项，12字以内，以“日”结尾，不要解释。"""


def build_judge_prompt(candidate: str, history: list[ThemeHistoryItem], target_date: str = "") -> str:
    day_line = f"候选主题将用于：{target_date}（据此计算各记录距今的天数）\n" if target_date else ""
    return f"""你是日程多样性审核员。判断候选主题日是否与近期安排“语义重复”。

候选主题：{candidate}
{day_line}
近期记录（日期｜主题｜主要活动｜风格）：
{format_history(history)}

判断标准：
- 先在心里推断候选主题一天大概会做什么：主要活动类型、场景/世界、审美/年代。
- 判为 repetitive：候选与某一天的核心组合实质相同，即使名称措辞不同（例如“宋韵点茶雅集”与“宋代点茶雅集”、“昭和复古吃茶”与“昭和复古喫茶”）。
- 最近 7 天内：活动、场景、审美三者中有两项高度一致也判为 repetitive。8–21 天前：只有几乎相同的组合才判为 repetitive。
- 判为 distinct：只共享一个宽泛元素（例如都有喝茶、都带复古风、都在花园），而主要活动、场景和审美明显不同。
- 标注“只比较主题名称”的记录没有活动信息，只按名称判断。

只输出一个 JSON 对象，不要其他文字：
{{"verdict": "repetitive 或 distinct", "similar_date": "最相似那天的日期，没有则为空字符串", "reason": "不超过40字的中文理由"}}"""


_REPETITIVE_WORDS = {"repetitive", "repeat", "repeated", "duplicate", "similar", "重复", "相似"}
_DISTINCT_WORDS = {"distinct", "different", "new", "novel", "unique", "不重复", "不同", "新颖"}


@dataclass(frozen=True)
class Verdict:
    repetitive: Optional[bool]  # None = unknown
    similar_date: str = ""
    reason: str = ""
    error: str = ""


def parse_verdict(response: Any) -> Verdict:
    """Strictly parse the judge's JSON; anything else is an unknown verdict."""
    text = str(response or "").strip()
    if not text:
        return Verdict(None, error="empty_response")
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.I).strip()
    match = _JSON_OBJECT.search(text)
    if not match:
        return Verdict(None, error="no_json")
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError:
        return Verdict(None, error="invalid_json")
    if not isinstance(data, dict):
        return Verdict(None, error="not_object")
    raw = data.get("verdict", data.get("repetitive"))
    if isinstance(raw, bool):
        decision: Optional[bool] = raw
    else:
        word = str(raw or "").strip().casefold()
        decision = True if word in _REPETITIVE_WORDS else False if word in _DISTINCT_WORDS else None
    if decision is None:
        return Verdict(None, error="unknown_verdict_value")
    return Verdict(
        decision,
        similar_date=str(data.get("similar_date") or "")[:10],
        reason=_short(data.get("reason"), 80),
    )


# --------------------------------------------------------------------------
# Selection workflow
# --------------------------------------------------------------------------
@dataclass
class ThemeSelection:
    theme: str
    source: str  # llm | fallback_pool
    attempts: list[dict] = field(default_factory=list)
    rejected: list[str] = field(default_factory=list)
    history_size: int = 0

    def log_summary(self) -> str:
        parts = [
            f"{a.get('candidate') or '∅'}:{a.get('outcome')}" for a in self.attempts
        ]
        return "；".join(parts) or "-"


def _local_conflict(candidate: str, history: list[ThemeHistoryItem], threshold: float) -> str:
    for item in history:
        if item.theme and name_overlap(candidate, item.theme) >= threshold:
            return item.theme
    return ""


def choose_fallback_theme(
    pool: list[str],
    history: list[ThemeHistoryItem],
    excluded: Iterable[str],
    rng: random.Random,
) -> str:
    """Pool theme that avoids recent exact/near matches; least recently used last."""
    if not pool:
        return ""
    excluded_cores = {theme_core(name) for name in excluded if name}
    history_cores = {theme_core(item.theme) for item in history}
    fresh = [
        theme for theme in pool
        if theme_core(theme) not in excluded_cores
        and theme_core(theme) not in history_cores
        and not _local_conflict(theme, history, FALLBACK_MAX_OVERLAP)
    ]
    if fresh:
        return rng.choice(fresh)
    last_used = {theme_core(item.theme): item.date for item in reversed(history)}
    not_excluded = [t for t in pool if theme_core(t) not in excluded_cores] or list(pool)
    return min(not_excluded, key=lambda t: (last_used.get(theme_core(t), ""), t))


async def _bounded_call(
    llm_caller: LlmCaller,
    prompt: str,
    *,
    json_mode: bool,
    temperature: float,
    timeout: float,
) -> tuple[Optional[str], str]:
    if timeout <= 0:
        return None, "budget_exhausted"
    try:
        response = await asyncio.wait_for(
            llm_caller(prompt, json_mode=json_mode, temperature=temperature),
            timeout=timeout,
        )
    except asyncio.TimeoutError:
        return None, "timeout"
    except Exception as exc:  # provider failure must not break schedule generation
        logger.warning("主题多样性 LLM 调用失败: %s", exc)
        return None, "provider_error"
    if response is None or not str(response).strip():
        return None, "empty_response"
    return str(response), ""


async def select_diverse_theme(
    llm_caller: LlmCaller,
    history: list[ThemeHistoryItem],
    fallback_pool: list[str],
    *,
    previously_tried: Iterable[str] = (),
    max_attempts: int = MAX_ATTEMPTS,
    rng: Optional[random.Random] = None,
    clock: Callable[[], float] = time.monotonic,
    generation_timeout: float = GENERATION_TIMEOUT_SECONDS,
    judge_timeout: float = JUDGE_TIMEOUT_SECONDS,
    total_budget: float = TOTAL_BUDGET_SECONDS,
    target_date: str = "",
) -> ThemeSelection:
    """Generate → backstop → judge, bounded; then a history-aware pool fallback."""
    rng = rng or random.Random()
    deadline = clock() + max(0.0, total_budget)
    tried: list[str] = [str(name) for name in previously_tried if str(name or "").strip()]
    rejected: list[str] = []
    result = ThemeSelection(theme="", source="", history_size=len(history))
    history_cores = {theme_core(item.theme) for item in history}
    unknown_streak = 0

    def remaining(cap: float) -> float:
        return min(cap, deadline - clock())

    for _ in range(max(0, int(max_attempts))):
        if remaining(1.0) <= 0:
            result.attempts.append({"candidate": "", "outcome": "budget_exhausted"})
            break
        prompt = build_generation_prompt(history, tried, rng, target_date)
        response, error = await _bounded_call(
            llm_caller, prompt, json_mode=False, temperature=0.9,
            timeout=remaining(generation_timeout),
        )
        candidate = clean_theme_candidate(response) if response else ""
        if not candidate:
            result.attempts.append({"candidate": "", "outcome": f"generation_failed:{error or 'unusable'}"})
            continue
        core = theme_core(candidate)
        if core in history_cores or core in {theme_core(name) for name in tried}:
            tried.append(candidate)
            rejected.append(candidate)
            result.attempts.append({"candidate": candidate, "outcome": "exact_name_repeat"})
            continue
        response, error = await _bounded_call(
            llm_caller, build_judge_prompt(candidate, history, target_date), json_mode=True, temperature=0.0,
            timeout=remaining(judge_timeout),
        )
        verdict = parse_verdict(response) if response else Verdict(None, error=error)
        if verdict.repetitive is not None:
            unknown_streak = 0
        if verdict.repetitive is True:
            tried.append(candidate)
            rejected.append(candidate)
            result.attempts.append({
                "candidate": candidate,
                "outcome": f"judged_repetitive:{verdict.similar_date}",
                "reason": verdict.reason,
            })
            continue
        if verdict.repetitive is False:
            result.attempts.append({"candidate": candidate, "outcome": "judged_distinct", "reason": verdict.reason})
            result.theme, result.source, result.rejected = candidate, "llm", rejected
            return result
        # Unknown verdict: never assume "distinct".  The candidate is not
        # accepted; repeated unknowns mean the judge is unavailable, so stop
        # spending calls and use the history-aware pool fallback.
        unknown_streak += 1
        tried.append(candidate)
        rejected.append(candidate)
        result.attempts.append({"candidate": candidate, "outcome": f"unknown_verdict_not_accepted:{verdict.error}"})
        if unknown_streak >= MAX_UNKNOWN_VERDICTS:
            result.attempts.append({"candidate": "", "outcome": "judge_unavailable"})
            break

    result.theme = choose_fallback_theme(fallback_pool, history, tried, rng)
    result.source = "fallback_pool"
    result.rejected = rejected
    return result
