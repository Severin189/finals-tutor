import io
import json
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".agents" / "skills" / "finals-tutor" / "scripts"))
import course_map
from course_bundle import extend_bundle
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

    def numbered_plan(self):
        self.draft["topics"][0]["id"] = "K02"
        self.bfs.update(id="2.1.3", priority="先补队列，学生指定", question_types=["手算"])
        self.sort.update(id="K01", priority="先做，本班要求", question_types=["手算"])
        self.draft["topics"].insert(0, self.draft["topics"].pop())
        self.draft["outline"] = [
            {"chapter": "第 2 章 图", "section": "2.1 图遍历", "ids": ["2.1.3"]},
            {"chapter": "第 3 章 排序", "ids": ["K01"]},
        ]

    def test_course_order_and_review_order_are_independent(self):
        self.numbered_plan()
        result = self.run_map()
        self.assertEqual(result["outline"], self.draft["outline"])
        self.assertEqual(result["review_order"], ["K01", "K02", "2.1.3"])
        self.assertEqual(result["topics"][0]["priority"], "先做，本班要求")
        self.assertEqual(result["topic_ids"]["BFS"], "2.1.3")
        self.assertEqual(result["topics"][2]["question_types"], ["手算"])
        self.assertEqual(result["topics"][2]["goal"], self.bfs["goal"])

    def test_directory_requires_complete_coverage_without_extra_topics(self):
        self.numbered_plan()
        for ids in ([], ["K01", "K01"], ["2.1.3"], ["K02"], ["K99"]):
            with self.subTest(ids=ids), self.assertRaisesRegex(ValueError, "编号"):
                self.draft["outline"][1]["ids"] = ids
                self.run_map()
        self.draft["outline"].pop()
        with self.assertRaisesRegex(ValueError, "遗漏"):
            self.run_map()
        self.sort.update(id="２.１.３")
        with self.assertRaisesRegex(ValueError, "重复"):
            self.run_map()

    def test_extension_keeps_ids_but_not_an_outdated_plan(self):
        self.numbered_plan()
        for r in self.records:
            r.update(name=r["id"], items=len(self.rows))
            rows = [dict(row) for row in self.rows]
            rows[2] = {"locator": "段落 3", "text": "附注"}
            (self.root / r["evidence"]).write_text(json.dumps(rows), encoding="utf-8")
        result = self.run_map()
        (self.root / "course-map.json").write_text(json.dumps(result), encoding="utf-8")
        self.manifest.write_text(json.dumps({"schema_version": 1, "sources": self.records}), encoding="utf-8")
        dest = self.root / "extended"
        dest.mkdir()
        records = extend_bundle(self.manifest, dest)
        self.assertFalse((dest / "course-map.json").exists())
        self.assertEqual(json.loads((dest / "topic-ids.json").read_text(encoding="utf-8")),
                         {"topic_ids": result["topic_ids"]})
        self.manifest = dest / "manifest.json"
        self.records = records
        self.draft["topics"].append(self.draft["topics"].pop(0))
        self.sort.pop("id")
        self.assertEqual(self.run_map()["review_order"], ["K02", "2.1.3", "K01"])
        self.sort["id"] = "K42"
        with self.assertRaisesRegex(ValueError, "沿用"):
            self.run_map()
        self.sort.update(name="插入排序", id="K01")
        with self.assertRaisesRegex(ValueError, "已被"):
            self.run_map()

    def test_reference_draft_can_be_used_as_written(self):
        ref = Path(course_map.__file__).parents[1] / "references" / "course-map.md"
        self.draft = json.loads(ref.read_text(encoding="utf-8").split("```json")[1].split("```")[0])
        self.rows[1] = {"locator": "段落 2", "text": "归并排序要求手算每趟"}
        (self.root / "S01.json").write_text(json.dumps(self.rows), encoding="utf-8")
        self.assertEqual(self.run_map()["review_order"], ["K01", "K02", "2.1.3"])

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
