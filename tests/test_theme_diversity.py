"""Offline regression tests for automatic theme diversity (stubbed LLM only)."""
import asyncio
import json
import random
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

APP_DIR = Path(__file__).resolve().parents[1] / "app"
sys.path.insert(0, str(APP_DIR))

import scheduler as scheduler_module  # noqa: E402
from data import DailyEntry  # noqa: E402
from llm_helpers import ThemeDayTracker  # noqa: E402
from main import PortraitGalleryApp  # noqa: E402
from scheduler import DailyScheduler, THEME_DAY_POOL  # noqa: E402
from theme_diversity import (  # noqa: E402
    MAX_ATTEMPTS,
    THEME_EXAMPLE_CATEGORIES,
    ThemeHistoryItem,
    build_generation_prompt,
    build_judge_prompt,
    build_theme_history,
    choose_fallback_theme,
    clean_theme_candidate,
    name_overlap,
    parse_verdict,
    select_diverse_theme,
    summarize_day,
    theme_core,
)

TARGET = date(2026, 10, 8)
DISTINCT = '{"verdict": "distinct", "similar_date": "", "reason": "核心组合不同"}'
REPETITIVE = '{"verdict": "repetitive", "similar_date": "2026-10-07", "reason": "同为宋代点茶雅集"}'


def _day(theme, activities, style="温柔风", **extra):
    return {
        "date": "",
        "status": "ok",
        "source": "theme_day",
        "theme_day": theme,
        "outfit_style": style,
        "schedule_details": [{"time": f"{9 + i:02d}:00", "activity_zh": text} for i, text in enumerate(activities)],
        **extra,
    }


TEA_HISTORY_DATA = {
    "2026-10-07": _day("宋代点茶雅集体验日", ["在宋风水榭用竹筅击拂建盏茶汤", "在研茶案前研磨茶饼", "在湖畔食肆午餐吃桂花米糕", "与茶学学者探讨斗茶文献"]),
    "2026-10-06": _day("昭和复古吃茶体验日", ["在昭和纯喫茶店点布丁与奶油苏打", "在黑胶唱片机前挑选老唱片"], style="复古风"),
    "2026-10-05": _day("莫奈花园油画体验日", ["在睡莲池畔支起画架写生"], style="元气风"),
}


class ScriptedLLM:
    """Routes generation (json_mode=False) and judge (json_mode=True) calls."""

    def __init__(self, generations=(), verdicts=()):
        self.generations = list(generations)
        self.verdicts = list(verdicts)
        self.calls = []

    async def __call__(self, prompt, *, json_mode, temperature):
        self.calls.append({"json_mode": json_mode, "prompt": prompt, "temperature": temperature})
        queue = self.verdicts if json_mode else self.generations
        item = queue.pop(0) if queue else None
        if isinstance(item, BaseException):
            raise item
        if callable(item):
            return await item()
        return item

    @property
    def generation_prompts(self):
        return [c["prompt"] for c in self.calls if not c["json_mode"]]

    @property
    def judge_prompts(self):
        return [c["prompt"] for c in self.calls if c["json_mode"]]


def _history():
    return build_theme_history(TEA_HISTORY_DATA, TARGET)


async def _select(llm, history=None, **kwargs):
    kwargs.setdefault("rng", random.Random(7))
    kwargs.setdefault("target_date", TARGET.isoformat())
    return await select_diverse_theme(llm, _history() if history is None else history, THEME_DAY_POOL, **kwargs)


class HistoryTests(unittest.TestCase):
    def test_history_has_names_and_bounded_activity_summaries_newest_first(self):
        history = _history()

        self.assertEqual(["2026-10-07", "2026-10-06", "2026-10-05"], [h.date for h in history])
        first = history[0]
        self.assertEqual("宋代点茶雅集体验日", first.theme)
        self.assertIn("击拂建盏茶汤", first.summary)
        self.assertIn("风格：温柔风", first.summary)
        self.assertNotIn("午餐", first.summary)  # meals are not the thematic signal
        self.assertLessEqual(len(first.summary), 150)

    def test_meal_slots_are_skipped_but_thematic_tasting_is_kept(self):
        entry = _day("茶山主题日", [
            "在湖畔宋宴食肆木案上品尝东坡羹",
            "在洋食食堂吃炸竹荚鱼",
            "在玻璃花房露台享用香煎鸭腿",
            "在茶山制茶坊品尝新焙的乌龙茶汤",
            "在茶园梯田间采摘一芽两叶",
        ])
        summary = summarize_day(entry)

        self.assertIn("品尝新焙的乌龙茶汤", summary)
        self.assertIn("采摘一芽两叶", summary)
        for meal in ("食肆", "食堂", "享用"):
            self.assertNotIn(meal, summary)

    def test_window_covers_21_days_plus_target_and_planned_tomorrow(self):
        data = {
            (TARGET - timedelta(days=21)).isoformat(): _day("边界日主题日", ["在边界做事"]),
            (TARGET - timedelta(days=22)).isoformat(): _day("太旧的主题日", ["很久以前"]),
            TARGET.isoformat(): _day("当天旧主题日", ["当天"]),
            (TARGET + timedelta(days=1)).isoformat(): _day("明天已排主题日", ["明天"]),
        }
        themes = [h.theme for h in build_theme_history(data, TARGET)]

        self.assertIn("边界日主题日", themes)
        self.assertIn("当天旧主题日", themes)
        self.assertIn("明天已排主题日", themes)
        self.assertNotIn("太旧的主题日", themes)  # eventual reuse after the window

    def test_incomplete_and_malformed_records_are_handled(self):
        data = {
            "2026-10-07": {"status": "ok", "schedule": "08:00 早起去湖边慢跑\n12:00 吃午餐\n15:00 在图书馆看书"},
            "2026-10-06": "not a dict",
            "2026-10-05": {"status": "failed", "theme_day": "失败的主题日"},
            "2026-10-04": {"status": "ok", "source": "fallback", "theme_day": "兜底主题日"},
            "2026-10-03": {"status": "ok", "theme_day": "只有名字主题日", "schedule_details": "oops"},
            "2026-10-02": {"status": "ok"},
            "garbage-key": {"theme_day": "x"},
        }
        history = build_theme_history(data, TARGET)
        by_date = {h.date: h for h in history}

        self.assertEqual("（普通日程）", by_date["2026-10-07"].theme)
        self.assertIn("湖边慢跑", by_date["2026-10-07"].summary)
        self.assertNotIn("2026-10-06", by_date)
        self.assertNotIn("2026-10-05", by_date)
        self.assertNotIn("2026-10-04", by_date)
        self.assertEqual("", by_date["2026-10-03"].summary)
        self.assertNotIn("2026-10-02", by_date)
        self.assertEqual("", summarize_day("junk"))

    def test_in_memory_names_are_merged_without_duplicating_persisted_days(self):
        memory = {
            "宋代点茶雅集": date(2026, 10, 7),       # same core as a persisted day
            "城市夜跑探索": date(2026, 10, 4),       # only known in memory
            "很久以前": date(2026, 8, 1),            # outside the window
        }
        history = build_theme_history(TEA_HISTORY_DATA, TARGET, memory_themes=memory)
        names = [h.theme for h in history]

        self.assertEqual(1, sum(theme_core(n) == "宋代点茶雅集" for n in names))
        self.assertIn("城市夜跑探索", names)
        self.assertNotIn("很久以前", names)
        self.assertEqual("memory", next(h for h in history if h.theme == "城市夜跑探索").source)

    def test_prompts_carry_history_rejected_candidates_and_balanced_examples(self):
        prompt = build_generation_prompt(_history(), ["宋韵点茶雅集体验日"], random.Random(1), "2026-10-08")
        judge = build_judge_prompt("城市攀岩体验日", _history(), "2026-10-08")

        for text in (prompt, judge):
            self.assertIn("2026-10-07｜宋代点茶雅集体验日｜活动：", text)
            self.assertIn("2026-10-08", text)
        self.assertIn("本次已被否决、不要再提的候选：宋韵点茶雅集体验日", prompt)
        self.assertIn('"verdict"', judge)
        examples = [line[2:] for line in prompt.split("示例")[1].splitlines() if line.startswith("- ")]
        self.assertEqual(5, len(examples))
        categories = [next(c for c, items in THEME_EXAMPLE_CATEGORIES.items() if e in items) for e in examples]
        self.assertEqual(len(categories), len(set(categories)))  # one example per category
        self.assertLessEqual(sum("茶" in e for e in examples), 1)


class VerdictParsingTests(unittest.TestCase):
    def test_valid_forms(self):
        self.assertTrue(parse_verdict(REPETITIVE).repetitive)
        self.assertFalse(parse_verdict(DISTINCT).repetitive)
        self.assertTrue(parse_verdict('```json\n{"verdict": "repetitive"}\n```').repetitive)
        self.assertFalse(parse_verdict('好的：{"repetitive": false}').repetitive)
        self.assertEqual("2026-10-07", parse_verdict(REPETITIVE).similar_date)

    def test_malformed_or_ambiguous_answers_are_unknown_not_distinct(self):
        for raw in ("", None, "这个主题不重复", "{verdict: distinct}", '{"verdict": "maybe"}', '["distinct"]', '{"reason": "x"}'):
            verdict = parse_verdict(raw)
            self.assertIsNone(verdict.repetitive, raw)
            self.assertTrue(verdict.error, raw)


class SelectionWorkflowTests(unittest.IsolatedAsyncioTestCase):
    async def test_reworded_near_duplicate_is_rejected_by_the_judge(self):
        llm = ScriptedLLM(
            generations=["宋韵点茶雅集体验日", "海岸皮划艇探索日"],
            verdicts=[REPETITIVE, DISTINCT],
        )

        result = await _select(llm)

        self.assertEqual("海岸皮划艇探索日", result.theme)
        self.assertEqual("llm", result.source)
        self.assertEqual(["宋韵点茶雅集体验日"], result.rejected)
        self.assertEqual(2, len(llm.judge_prompts))
        self.assertIn("候选主题：宋韵点茶雅集体验日", llm.judge_prompts[0])
        # the retry prompt tells the generator what was rejected
        self.assertIn("本次已被否决、不要再提的候选：宋韵点茶雅集体验日", llm.generation_prompts[1])

    async def test_semantic_repeat_with_no_shared_name_is_caught_only_by_the_judge(self):
        # Same Song-dynasty whisked-tea gathering, but no name overlap at all, so
        # neither the exact-name backstop nor the local name rule could see it.
        candidate = "建盏击拂茶会日"
        self.assertLess(name_overlap(candidate, "宋代点茶雅集体验日"), 0.4)
        llm = ScriptedLLM(generations=[candidate, "城市网球体验日"], verdicts=[REPETITIVE, DISTINCT])

        result = await _select(llm)

        self.assertEqual("城市网球体验日", result.theme)
        self.assertEqual([candidate], result.rejected)
        self.assertEqual("judged_repetitive:2026-10-07", result.attempts[0]["outcome"])
        # the judge saw the concrete activities it needed for a semantic comparison
        self.assertIn("在宋风水榭用竹筅击拂建盏茶汤", llm.judge_prompts[0])

    async def test_distinct_combination_sharing_a_broad_element_is_accepted(self):
        # "tea" is not banned: a tea-mountain hike differs in activity, setting and aesthetic.
        llm = ScriptedLLM(generations=["云南茶山徒步日"], verdicts=[DISTINCT])

        result = await _select(llm)

        self.assertEqual("云南茶山徒步日", result.theme)
        self.assertEqual("llm", result.source)

    async def test_exact_name_backstop_skips_the_judge(self):
        llm = ScriptedLLM(generations=["宋代点茶雅集 体验日", "陶艺拉坯工坊日"], verdicts=[DISTINCT])

        result = await _select(llm)

        self.assertEqual("陶艺拉坯工坊日", result.theme)
        self.assertEqual(1, len(llm.judge_prompts))  # only the second candidate was judged
        self.assertEqual("exact_name_repeat", result.attempts[0]["outcome"])

    async def test_failed_candidate_cannot_be_proposed_again_and_retries_are_bounded(self):
        llm = ScriptedLLM(generations=["南法庄园调香体验日"] * 10, verdicts=[REPETITIVE] * 10)

        result = await _select(llm)

        self.assertEqual("fallback_pool", result.source)
        self.assertIn(result.theme, THEME_DAY_POOL)
        self.assertEqual(MAX_ATTEMPTS, len(llm.generation_prompts))
        self.assertEqual(1, len(llm.judge_prompts))  # repeats after the first rejection never reach the judge
        self.assertEqual(["judged_repetitive:2026-10-07", "exact_name_repeat", "exact_name_repeat"],
                         [a["outcome"] for a in result.attempts])

    async def test_candidates_tried_in_earlier_runs_are_excluded(self):
        llm = ScriptedLLM(generations=["南法庄园调香体验日", "高山小火车旅行日"], verdicts=[DISTINCT])

        result = await _select(llm, previously_tried=["南法庄园调香体验日"])

        self.assertEqual("高山小火车旅行日", result.theme)
        self.assertEqual("exact_name_repeat", result.attempts[0]["outcome"])

    async def test_unknown_verdict_is_never_accepted_even_for_a_different_name(self):
        # Name heuristics cannot detect reworded repeats, so an unjudged
        # candidate is not accepted; a later candidate with a real verdict is.
        llm = ScriptedLLM(
            generations=["现代美术馆策展日", "城市网球体验日"],
            verdicts=["我觉得还行，不算重复", DISTINCT],
        )

        result = await _select(llm)

        self.assertEqual(
            ["unknown_verdict_not_accepted:no_json", "judged_distinct"],
            [a["outcome"] for a in result.attempts],
        )
        self.assertEqual("城市网球体验日", result.theme)
        self.assertEqual("llm", result.source)
        self.assertIn("现代美术馆策展日", result.rejected)

    async def test_unavailable_judge_switches_to_the_history_aware_fallback(self):
        async def hang():
            await asyncio.sleep(5)

        llm = ScriptedLLM(
            generations=["宋式茶百戏雅集日", "室内攀岩挑战日", "不应再生成日"],
            verdicts=[hang, RuntimeError("upstream 502")],
        )
        history = _history() + [ThemeHistoryItem("2026-10-01", "花园下午茶日", "", "schedule")]

        result = await _select(llm, history=history, judge_timeout=0.05)

        self.assertEqual(
            ["unknown_verdict_not_accepted:timeout", "unknown_verdict_not_accepted:provider_error", "judge_unavailable"],
            [a["outcome"] for a in result.attempts],
        )
        self.assertEqual("fallback_pool", result.source)
        self.assertEqual(2, len(llm.generation_prompts))  # stopped spending calls
        self.assertNotIn(result.theme, {"宋式茶百戏雅集日", "室内攀岩挑战日", "花园下午茶日"})
        self.assertIn(result.theme, THEME_DAY_POOL)

    async def test_generation_failures_end_in_a_history_aware_fallback(self):
        llm = ScriptedLLM(generations=[None, RuntimeError("down"), "   "])
        history = _history() + [ThemeHistoryItem("2026-10-01", "花园下午茶日", "", "schedule")]

        result = await _select(llm, history=history)

        self.assertEqual("fallback_pool", result.source)
        self.assertNotEqual("花园下午茶日", result.theme)
        self.assertEqual([], llm.judge_prompts)

    async def test_total_time_budget_bounds_the_whole_run(self):
        ticks = iter([0.0, 0.0, 999.0, 999.0, 999.0, 999.0])
        llm = ScriptedLLM(generations=["城市建筑漫游日"], verdicts=[DISTINCT])

        result = await _select(llm, clock=lambda: next(ticks, 999.0), total_budget=100)

        self.assertEqual("fallback_pool", result.source)
        self.assertLessEqual(len(llm.calls), 1)


class FallbackTests(unittest.TestCase):
    def test_fallback_excludes_recent_exact_and_near_names_and_tried_candidates(self):
        history = [ThemeHistoryItem("2026-10-07", "花园下午茶日"), ThemeHistoryItem("2026-10-06", "博物馆灵感日")]
        rng = random.Random(3)
        picks = {choose_fallback_theme(THEME_DAY_POOL, history, ["雨天书店日"], rng) for _ in range(200)}

        self.assertTrue(picks)
        self.assertNotIn("花园下午茶日", picks)
        self.assertNotIn("博物馆灵感日", picks)
        self.assertNotIn("雨天书店日", picks)

    def test_fully_covered_pool_recycles_the_least_recently_used(self):
        pool = ["甲乙丙主题日", "丁戊己主题日"]
        history = [ThemeHistoryItem("2026-10-07", "甲乙丙主题日"), ThemeHistoryItem("2026-09-20", "丁戊己主题日")]

        self.assertEqual("丁戊己主题日", choose_fallback_theme(pool, history, [], random.Random(0)))

    def test_local_similarity_and_cleaning_helpers(self):
        self.assertGreaterEqual(name_overlap("宋韵点茶雅集体验日", "宋代点茶雅集体验日"), 0.4)
        self.assertLess(name_overlap("云南茶山徒步日", "宋代点茶雅集体验日"), 0.4)
        self.assertEqual("城市攀岩体验日", clean_theme_candidate('主题：「城市攀岩体验日」'))
        self.assertEqual("", clean_theme_candidate("好"))


class SchedulerIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def _scheduler(self, tmpdir, data):
        Path(tmpdir, "schedule_data.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        scheduler = DailyScheduler({"config": {"timezone": "Asia/Shanghai"}}, tmpdir)
        return scheduler

    @staticmethod
    def _wire(scheduler, llm):
        async def fake_call_llm(**kwargs):
            return await llm(kwargs["prompt"], json_mode=kwargs["json_mode"], temperature=kwargs["temperature"])
        scheduler._call_llm = fake_call_llm

    async def test_persisted_history_survives_a_restart_with_an_empty_memory_tracker(self):
        with tempfile.TemporaryDirectory() as tmpdir, patch.object(
            scheduler_module, "_theme_tracker", ThemeDayTracker(window_days=14)
        ):
            scheduler = self._scheduler(tmpdir, TEA_HISTORY_DATA)  # fresh process: tracker is empty
            llm = ScriptedLLM(generations=["宋韵点茶雅集体验日", "海岸皮划艇探索日"], verdicts=[REPETITIVE, DISTINCT])
            self._wire(scheduler, llm)

            theme = await scheduler.generate_random_theme_day(target_date=TARGET)

        self.assertEqual("海岸皮划艇探索日", theme)
        self.assertIn("2026-10-07｜宋代点茶雅集体验日｜活动：在宋风水榭用竹筅击拂建盏茶汤", llm.generation_prompts[0])
        self.assertIn("昭和复古吃茶体验日", llm.judge_prompts[0])

    async def test_same_date_retry_after_a_failed_schedule_does_not_repeat_the_theme(self):
        with tempfile.TemporaryDirectory() as tmpdir, patch.object(
            scheduler_module, "_theme_tracker", ThemeDayTracker(window_days=14)
        ):
            scheduler = self._scheduler(tmpdir, TEA_HISTORY_DATA)
            llm = ScriptedLLM(
                generations=["南法庄园调香体验日", "南法庄园调香体验日", "高原草甸露营日"],
                verdicts=[DISTINCT, DISTINCT],
            )
            self._wire(scheduler, llm)

            first = await scheduler.generate_random_theme_day(target_date=TARGET)
            second = await scheduler.generate_random_theme_day(target_date=TARGET)  # schedule failed, retry

        self.assertEqual("南法庄园调香体验日", first)
        self.assertEqual("高原草甸露营日", second)
        self.assertEqual(2, len(llm.judge_prompts))


class MainThemeDayPathTests(unittest.IsolatedAsyncioTestCase):
    def _app(self, generator):
        app = PortraitGalleryApp.__new__(PortraitGalleryApp)
        app._today = lambda: date(2026, 8, 1)
        entry = DailyEntry(date="2026-08-02", schedule="08:00 在茶山采茶", status="ok")
        app.scheduler_gen = SimpleNamespace(
            _normalize_theme_day=lambda value: value,
            generate_random_theme_day=generator,
            record_theme_usage=Mock(),
            generate_today=AsyncMock(return_value=entry),
        )
        app.web_server = SimpleNamespace(xiaohongshu_schedule_enabled=lambda: False)
        app._prepare_xiaohongshu_schedule_reference = AsyncMock(return_value=({}, ""))
        app._schedule_dynamic_photos = AsyncMock()
        app.data_dir = "unused"
        return app

    async def test_explicit_custom_theme_is_kept_even_if_it_repeats_recent_days(self):
        generator = AsyncMock(return_value="不应被调用的主题日")
        app = self._app(generator)

        generated = await app.generate_theme_day(
            "宋代点茶雅集体验日", target="tomorrow", mode="custom", persist=False, schedule_photos=False,
        )

        generator.assert_not_awaited()
        self.assertEqual("宋代点茶雅集体验日", generated.theme_day)
        self.assertEqual("custom", generated.theme_day_mode)
        self.assertEqual("宋代点茶雅集体验日", app.scheduler_gen.generate_today.await_args.kwargs["theme_day"])

    async def test_random_mode_passes_the_schedule_date_to_the_generator(self):
        seen = {}

        async def generator(target_date=None):
            seen["target_date"] = target_date
            return "城市建筑漫游日"

        app = self._app(generator)

        generated = await app.generate_theme_day(target="tomorrow", mode="random", persist=False, schedule_photos=False)

        self.assertEqual(date(2026, 8, 2), seen["target_date"])
        self.assertEqual("城市建筑漫游日", generated.theme_day)


if __name__ == "__main__":
    unittest.main()
