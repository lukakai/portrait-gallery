"""Recent full-outfit repeat detection: specific ensembles, not generic categories."""
import json
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app" / "zhuzhu"))

from outfit_approvals import parse_repeat_reason  # noqa: E402
from scheduler import DailyScheduler  # noqa: E402

TODAY = date(2026, 10, 11)


def entry(day: str, outfit: str, **extra) -> dict:
    return {"date": day, "status": "ok", "schedule": "09:00 出门", "outfit": outfit, **extra}


class RecentOutfitRepeatTest(unittest.TestCase):
    def check(self, history: list[dict], candidate_outfit: str, *, reference_path: str = "", tmpdir=None) -> str:
        with tempfile.TemporaryDirectory() as tmp:
            root = tmpdir or tmp
            Path(root, "schedule_data.json").write_text(
                json.dumps({e["date"]: e for e in history}, ensure_ascii=False), encoding="utf-8")
            scheduler = DailyScheduler({"config": {"timezone": "Asia/Shanghai"}}, root)
            return scheduler._recent_outfit_similarity_error(
                {"outfit": candidate_outfit}, TODAY, days=7, reference_path=reference_path)

    def test_todays_observed_case_is_not_a_repeat(self):
        # Anonymised from 2026-10-11: single-line text whose hair line used to
        # leak "black"/"white" into the garments; only "shirt + skirt" is shared.
        previous = entry("2026-10-08", "风格：温柔风 发型：黑色微卷发低盘发，米白色纱花发饰 "
                         "穿搭：上身米白色高领长袖蕾丝镂空罩衫，内衬米白色打底吊带；下身米白色高腰修身及膝铅笔半身裙；脚踏米白色玛丽珍平底单鞋")
        candidate = ("风格：甜美风\n发型：黑色微卷长发低双马尾\n穿搭：上身内穿白色长袖翻领棉质衬衫，外叠穿浅灰色V领无袖针织背心；"
                     "下身红黑拼色苏格兰格纹高腰百褶短裙；黑色高筒过膝袜，黑色亮面玛丽珍单鞋")
        self.assertEqual("", self.check([previous], candidate))

    def test_same_categories_with_different_colours_cuts_materials_pass(self):
        previous = entry("2026-10-09", "穿搭：浅灰蓝色修身针织开衫，深炭灰色厚款百褶短裙，黑色乐福鞋")
        candidate = "穿搭：亮黄色条纹连帽拉链开衫，米棕色细格纹及踝百褶长裙，黑色玛丽珍鞋"
        self.assertEqual("", self.check([previous], candidate))

    def test_colour_only_and_category_only_overlaps_pass(self):
        previous = entry("2026-10-07", "穿搭：黑色皮衣夹克，白色直筒牛仔裤，黑色短靴")
        self.assertEqual("", self.check([previous], "穿搭：白色雪纺衬衫，黑色缎面半身裙，白色平底鞋"))  # colours only
        previous2 = entry("2026-10-06", "穿搭：衬衫，半身裙，平底鞋")
        self.assertEqual("", self.check([previous2], "穿搭：衬衫，半身裙，平底鞋"))  # weak text: never a confident repeat

    def test_genuine_near_identical_ensemble_still_flags_with_readable_reason(self):
        previous = entry("2026-10-08", "风格：清新风 发型：低马尾 穿搭：白色宽松长袖棉质衬衫，黑色高腰A字半身裙，白色帆布鞋")
        candidate = "穿搭：上身白色纯棉宽松长袖衬衫；下身黑色A字高腰半身裙；脚穿米白色平底鞋"
        error = self.check([previous], candidate)
        self.assertIn("2026-10-08", error)
        self.assertIn("衬衫都是", error)
        self.assertIn("半身裙都是", error)
        self.assertNotIn("%", error)
        summary = parse_repeat_reason(error)
        self.assertEqual("2026-10-08", summary["similar_date"])
        self.assertIn("衬衫都是白色", summary["summary"])
        self.assertNotIn("必须", summary["summary"])

    def test_same_shirt_with_a_different_bottom_is_a_new_outfit(self):
        previous = entry("2026-10-08", "穿搭：白色宽松长袖棉质衬衫，黑色高腰A字半身裙，黑色乐福鞋")
        self.assertEqual("", self.check([previous], "穿搭：白色宽松长袖棉质衬衫，蓝色直筒牛仔裤，白色帆布鞋"))

    def test_colour_plus_generic_fit_words_never_make_the_same_piece(self):
        from scheduler import SAME_GARMENT_MIN_SCORE
        score = DailyScheduler._garment_attribute_score({"color:white", "cut:long_sleeve", "cut:high_waist"})
        self.assertLess(score, SAME_GARMENT_MIN_SCORE)
        self.assertGreaterEqual(
            DailyScheduler._garment_attribute_score({"color:white", "material:cotton", "cut:oversized"}),
            SAME_GARMENT_MIN_SCORE)

    def test_same_dress_flags_but_a_different_dress_passes(self):
        previous = entry("2026-10-09", "穿搭：红色碎花雪纺V领长袖连衣裙，白色凉鞋")
        self.assertIn("连衣裙", self.check([previous], "穿搭：红色碎花雪纺长袖V领连衣裙，棕色短靴"))
        self.assertEqual("", self.check([previous], "穿搭：黑色缎面吊带连衣裙，白色凉鞋"))

    def test_same_reference_image_flags_but_another_image_of_the_same_note_does_not(self):
        with tempfile.TemporaryDirectory() as tmp:
            refs = Path(tmp, "refs")
            refs.mkdir()
            (refs / "xhs_schedule_20261008_fav_a.webp").write_bytes(b"same-outfit-image")
            (refs / "xhs_schedule_20261011_fav_b.webp").write_bytes(b"same-outfit-image")       # identical bytes
            (refs / "xhs_schedule_20261011_fav_c.webp").write_bytes(b"other-image-same-note")
            previous = entry("2026-10-08", "穿搭：浅蓝色衬衫，深色半身裙",
                             xiaohongshu_reference_filename="xhs_schedule_20261008_fav_a.webp", feed_id="note-1")
            same = self.check([previous], "穿搭：完全不同的描述文字，白色T恤，牛仔短裤",
                              reference_path=str(refs / "xhs_schedule_20261011_fav_b.webp"), tmpdir=tmp)
            other = self.check([previous], "穿搭：白色T恤，牛仔短裤",
                               reference_path=str(refs / "xhs_schedule_20261011_fav_c.webp"), tmpdir=tmp)
        self.assertIn("同一张小红书穿搭参考图", same)
        self.assertIn("2026-10-08", same)
        self.assertEqual("", other)

    def test_single_line_text_keeps_hair_out_of_clothing(self):
        clothing, hair = DailyScheduler._entry_outfit_similarity_texts(
            {"outfit": "风格：温柔风 发型：黑色微卷发 穿搭：米白色蕾丝罩衫，米白色铅笔裙 动作：站立"})
        self.assertNotIn("黑色", clothing)
        self.assertIn("黑色", hair)
        self.assertNotIn("站立", clothing)


if __name__ == "__main__":
    unittest.main()
