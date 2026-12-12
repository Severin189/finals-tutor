import io
import json
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".agents" / "skills" / "finals-tutor" / "scripts"))
import course_map
from read_evidence import matching_passages


class MapTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.manifest = self.root / "manifest.json"
        self.records = [{"id": sid, "evidence": sid + ".json", "status": "available"}
                        for sid in ("S01", "S02", "S03")]
        self.records[2]["duplicate_of"] = "S02"
        self.rows = [
            {"locator": "段落 1", "text": "图考最短路，排序只考归并"},
            {"locator": "隐藏页", "text": "快排", "review_only": True},
            {"locator": "题图", "image": "S01/p.png"},
            {"locator": "口述", "text": "更正", "asr_review": True}]
        for source in self.records:
            (self.root / source["evidence"]).write_text(json.dumps(self.rows), encoding="utf-8")
        self.bfs = {"name": "BFS", "goal": "按队列手算访问顺序", "basis": "学生",
                    "requires": ["队列"], "refs": ["S02#1"]}
        self.sort = {"name": "归并", "goal": "算出每趟序列", "basis": "本班", "refs": ["S01#1"]}
        self.scope = {"student": "图只考 BFS，不考 Dijkstra，不写代码。排序听本班通知。",
                      "include": ["ＢＦＳ"], "exclude": ["Dijkstra"], "exclude_types": ["写代码"]}
        self.draft = {"course": "数据结构", "scope": self.scope,
                      "sources": {"S01": "本班范围", "S02": "试题"},
                      "topics": [{"name": "队列", "goal": "理解先进先出", "basis": "基础"},
                                 self.bfs, self.sort]}

    def run_map(self, progress=False):
        self.manifest.write_text(json.dumps({"sources": self.records, "in_progress": progress}), encoding="utf-8")
        return course_map.build_map(self.manifest, self.draft)

    def test_mixed_scope_auditable_and_duplicate_inherits_role(self):
        course = self.run_map()
        self.assertEqual(course["sources"]["S03"], "试题")
        self.assertEqual(course["evidence"]["S01#1"]["locator"], "段落 1")
        self.assertEqual(course["pending"], [])
        self.assertEqual(course["scope"]["student"], self.scope["student"])
        self.assertTrue(self.run_map(progress=True)["pending"])

    def test_notices_cannot_override_exclusions_or_add_a_question_type(self):
        self.sort.update(name="Ｄｉｊｋｓｔｒａ")
        with self.assertRaisesRegex(ValueError, "排除"):
            self.run_map()
        self.scope["exclude_types"].append("证明")
        for name in ("写代码", "编程题", "证明题"):
            self.sort.update(name="归并", question_types=[name])
            with self.assertRaisesRegex(ValueError, "题型"):
                self.run_map()

    def test_only_requires_complete_coverage_and_distinct_names(self):
        self.scope["only"] = ["BFS"]
        with self.assertRaisesRegex(ValueError, "超出"):
            self.run_map()
        self.scope["only"].extend(["归并", "希尔"])
        with self.assertRaisesRegex(ValueError, "遗漏"):
            self.run_map()
        self.sort.update(name="bfs")
        with self.assertRaisesRegex(ValueError, "重复"):
            self.run_map()

    def test_missing_original_words_or_prerequisites(self):
        self.bfs["requires"] = ["归并"]
        with self.assertRaisesRegex(ValueError, "尚未讲过"):
            self.run_map()
        self.scope["student"] = ""
        with self.assertRaisesRegex(ValueError, "原话"):
            self.run_map()

    def test_old_exam_hidden_slide_or_unchecked_image_cannot_set_scope(self):
        for ref in ("S02#1", "S01#2", "S01#3", "S01#4"):
            self.sort["refs"] = [ref]
            with self.subTest(ref=ref), self.assertRaisesRegex(ValueError, "本班明确"):
                self.run_map()
        self.draft["checked"] = {"S01#4": "回听确认是归并，限手算"}
        self.assertFalse(self.run_map()["pending"])
        self.sort["refs"] = ["S01#2"]
        self.draft["checked"] = {"S01#2": "确为隐藏页"}
        with self.assertRaisesRegex(ValueError, "本班明确"):
            self.run_map()

    def test_incomplete_source_missing_evidence_retains_uncertainty(self):
        self.records.append({"id": "S04", "status": "error"})
        self.bfs["refs"] = []
        pending = " ".join(self.run_map()["pending"])
        self.assertIn("S04", pending)
        self.assertIn("BFS", pending)
        self.bfs["refs"] = ["S02#3"]
        self.assertIn("S02#3", " ".join(self.run_map()["pending"]))

    def test_nonexistent_retired_partial_and_unclassified_sources_rejected(self):
        for ref in ("S66#1", "S01#0", "S01#8", "S01#1/../2"):
            self.sort["refs"] = [ref]
            with self.subTest(ref=ref), self.assertRaises(ValueError):
                self.run_map()
        self.sort["refs"] = ["S01#1"]
        self.records[0]["candidate_for"] = "S02"
        with self.assertRaisesRegex(ValueError, "未完整"):
            self.run_map()
        self.records[0].pop("candidate_for")
        self.records[0]["superseded_by"] = "S02"
        with self.assertRaisesRegex(ValueError, "已替换"):
            self.run_map()
        self.records[0].pop("superseded_by")
        self.draft["sources"].pop("S02")
        with self.assertRaisesRegex(ValueError, "尚未判断"):
            self.run_map()

    def test_failures_do_not_overwrite_last_valid_plan(self):
        self.run_map()
        draft = self.root / "draft.json"
        target = self.root / "course-map.json"
        draft.write_text(json.dumps(self.draft), encoding="utf-8-sig")
        with redirect_stdout(io.StringIO()):
            course_map.main([str(self.manifest), str(draft)])
        valid = target.read_bytes()
        draft.write_text("{}", encoding="utf-8")
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            course_map.main([str(self.manifest), str(draft)])
        self.assertEqual(valid, target.read_bytes())

    def test_scope_scan_reaches_late_correction_in_same_block(self):
        text = "期 末通知" + "基础" * 500 + "\n更正：不考证明。"
        found = list(matching_passages(text, []))
        self.assertEqual(len(found), 2)
        self.assertIn("不考证明", found[1][1])
        self.assertEqual(text[found[1][0]:], found[1][1])
