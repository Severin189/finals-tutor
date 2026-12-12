import io
import json
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".agents" / "skills" / "finals-tutor" / "scripts"))
import course_bundle
import intake
import read_evidence


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


class BundleTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.folder = self.root / "教学材料"
        self.folder.mkdir()

    def write(self, name, text):
        path = self.folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def ingest(self, *args, status=0):
        output = io.StringIO()
        progress = io.StringIO()
        with redirect_stdout(output), redirect_stderr(progress):
            code = intake.main(["-o", str(self.root), "--no-cache", "--progress", *map(str, args)])
        self.assertEqual(code, status, progress.getvalue())
        report = Path(output.getvalue().strip())
        self.assertEqual(progress.getvalue().splitlines()[0], str(report))
        self.assertFalse(load(report)["in_progress"])
        return report

    def window(self, report, *args):
        out = io.StringIO()
        with redirect_stdout(out), patch.object(sys, "argv", ["read", str(report), *args]):
            read_evidence.main()
        return json.loads(out.getvalue())

    def test_folder_zip_natural_order_filters_and_missing_items(self):
        self.write("第10周/大纲.txt", "第十周期末内容")
        self.write("第2周/大纲.txt", "第二周期末内容")
        for name in (".env.txt", "node_modules/a.txt", ".config/旧.txt", "finals-intake-old/旧.txt",
                     "旧环境/pyvenv.cfg", "旧环境/隐私.txt", "~$临时.txt", "差错.xyz"):
            self.write(name, "skip")
        with ZipFile(self.folder / "第3周.zip", "w") as archive:
            archive.writestr("讲义/大纲.txt", "第三周期末内容")
        report = self.ingest(self.folder)
        folder, two, three, ten = load(report)["sources"]
        self.assertEqual(folder["status"], "partial")
        self.assertIn("差错.xyz", str(folder["warnings"]))
        self.assertEqual(two["relative_path"], "第2周/大纲.txt")
        self.assertEqual(three["relative_path"], "第3周.zip")
        self.assertEqual(three["member"], "讲义/大纲.txt")
        self.assertEqual(ten["relative_path"], "第10周/大纲.txt")
        self.assertEqual(len(self.window(report, "--scope")["items"]), 3)
        self.assertEqual(self.window(report, "--find", "skip")["items"], [])
        with self.assertRaises(ValueError):
            course_bundle.folder_files(report.parent, {".json"})

    def test_new_revision_retires_exact_backups_but_keeps_explicit_history(self):
        old = self.write("a.txt", "期末只考插入排序")
        backup = self.write("备份.txt", "期末只考插入排序")
        report = self.ingest(old, backup)
        snapshot = report.read_bytes()
        self.assertEqual(load(report)["sources"][1]["duplicate_of"], "S01")
        self.assertEqual(len(self.window(report, "--scope")["items"]), 1)
        old.write_text("期末只考归并排序", encoding="utf-8")
        newer = self.ingest("--extend", report, "--replace-source", "S01", old)
        a, b, c = load(newer)["sources"]
        self.assertEqual(report.read_bytes(), snapshot)
        self.assertEqual(a["superseded_by"], b["superseded_by"])
        self.assertEqual(c["replaces"], "S01")
        self.assertEqual(self.window(newer, "--scope")["items"][0]["ref"], "S03#1")
        self.assertEqual(self.window(newer, "--focus", "插入")["items"], [])
        hist, = self.window(newer, "--ref", "S02#1")["items"]
        self.assertIn("插入", hist["text"])
        self.assertEqual(hist["superseded_by"], "S03")
        self.assertNotIn("sha256", self.window(newer, "--overview")["items"][0])
        later = self.ingest("--extend", newer, backup)
        self.assertEqual(load(later)["sources"][3]["superseded_by"], "S03")
        self.assertEqual([r["ref"] for r in self.window(later, "--scope")["items"]], ["S03#1"])
        restored = self.ingest("--extend", later, "--replace-source", "S03", backup)
        self.assertEqual([r["ref"] for r in self.window(restored, "--scope")["items"]], ["S05#1"])

    def test_only_hidden_revision_cannot_replace_original(self):
        old = self.ingest(self.write("旧.txt", "期末手算"))
        with patch.object(intake, "import_file", return_value={
                "items": [{"locator": "隐藏页", "text": "考试编程", "review_only": True}],
                "kind": "pptx", "warnings": []}):
            new = self.ingest("--extend", old, "--replace-source", "S01", self.write("新.pptx", "隐藏"))
        self.assertEqual(load(new)["sources"][1]["candidate_for"], "S01")
        self.assertEqual([r["ref"] for r in self.window(new, "--scope")["items"]], ["S01#1"])

    def test_missing_replacement_does_not_retire_old_work(self):
        original = self.ingest(self.write("原件.txt", "期末考广搜"))
        newer = self.ingest("--extend", original, "--replace-source", "S01",
                            self.folder / "missing.txt", status=1)
        current, failed = load(newer)["sources"]
        self.assertNotIn("superseded_by", current)
        self.assertEqual(failed["candidate_for"], "S01")
        self.assertEqual(self.window(newer, "--scope")["items"][0]["ref"], "S01#1")

    def test_damaged_captions_preserve_correction_without_promoting_revision(self):
        old = self.ingest(self.write("旧.txt", "期末手算"))
        bcc = json.dumps({"body": [{"from": 0, "to": 1, "content": "考证明"},
                                   {"from": 3, "to": 2, "content": "更正，不考证明"},
                                   {"from": 1, "to": 1e307, "content": "尾句"}, None]})
        srt = "1\n00:00:00,000 --> 00:00:01,000\n考证明\n\n2\n错误 --> 一秒\n更正，不考证明"
        for name, text in (("本班.bcc", bcc), ("本班.srt", srt)):
            new = self.ingest("--extend", old, "--replace-source", "S01", self.write(name, text))
            self.assertEqual(load(new)["sources"][1]["status"], "partial")
            item, = self.window(new, "--ref", "S02#2")["items"]
            self.assertIn("更正，不考证明", item["text"])
            self.assertNotIn("start_ms", item)
            self.assertEqual(self.window(new, "--scope")["items"][0]["ref"], "S01#1")

    def test_partial_replacement_is_not_a_new_scope_or_duplicate(self):
        old = self.ingest(self.write("原件.txt", "考试范围 A"))
        with patch.object(intake, "import_file", return_value={
                "items": [{"locator": "第1页", "text": "考试范围 B"}], "kind": "pdf",
                "warnings": [], "visual_pages": [2]}), \
                patch.object(intake, "render_pages", return_value=([], [])):
            new = self.ingest("--extend", old, "--replace-source", "S01", self.write("通知.pdf", "公告"))
        current, partial = load(new)["sources"]
        self.assertNotIn("superseded_by", current)
        self.assertEqual(partial["status"], "partial")
        self.assertEqual([r["ref"] for r in self.window(new, "--scope")["items"]], ["S01#1"])
        self.assertEqual(self.window(new, "--scope", "--source", "S02")["items"][0]["candidate_for"], "S01")
        extra = dict(partial, id="S03")
        course_bundle.mark_copies([partial, extra])
        self.assertNotIn("duplicate_of", extra)

    def test_balanced_focus_and_exact_retrieval_keep_original_symbols(self):
        report = self.ingest(self.write("书.txt", "占" * 240 + "ＡＲ（ １ ） 有效\nAR(1) 第2题\n" * 100),
                             self.write("卷.txt", "另一写法 自回归"))
        args = ["--focus", "ar(1)", "--focus", "自回归", "--limit", "2"]
        items = self.window(report, *args)
        self.assertEqual([r["ref"] for r in items["items"]], ["S01#1", "S02#1"])
        self.assertEqual(items["next_offset"], 2)
        self.assertIn("ＡＲ（ １ ）", items["items"][0]["excerpt"])
        self.assertTrue(self.window(report, *args, "--offset", "2")["items"])
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.window(report, "--ref", "S01#0")

    def test_extend_preserves_math_images_and_notes_not_raw_video_or_stale_plan(self):
        old = self.ingest(self.write("板书.txt", "符号见图"))
        folder = old.parent
        assets = folder / "S01"
        assets.mkdir()
        for name in ("full.jpg", "detail.png", "notes.md", "local.mp4"):
            (assets / name).write_bytes(name.encode())
        info = load(old)
        info["sources"][0].update(local_video="S01/local.mp4", analysis="S01/notes.md")
        old.write_text(json.dumps(info), encoding="utf-8")
        (folder / "course-map.json").write_text("{}", encoding="utf-8")
        row, = load(folder / "S01.json")
        row.update(image="S01/full.jpg", ocr_regions=[{"image": "S01/detail.png", "retry_text": "p = -0.6"}])
        (folder / "S01.json").write_text(json.dumps([row]), encoding="utf-8")
        new = self.ingest("--extend", old, self.write("补充.txt", "补交"))
        self.assertFalse((new.parent / "course-map.json").exists())
        self.assertNotIn("local_video", load(new)["sources"][0])
        self.assertEqual(sorted(p.name for p in (new.parent / "S01").iterdir()), ["detail.png", "full.jpg", "notes.md"])
        self.assertEqual(self.window(new, "--find=-0.6")["items"][0]["ref"], "S01#1")
        self.assertEqual(self.window(new, "--focus=-0.6")["items"][0]["channel"], "ocr_retry")
        row.update(image="../outside.jpg")
        (folder / "S01.json").write_text(json.dumps([row]), encoding="utf-8")
        with self.assertRaises(ValueError):
            course_bundle.extend_bundle(old, self.root / "fresh")

    def test_progress_manifest_cannot_be_extended(self):
        old = self.ingest(self.write("卷.txt", "复习题"))
        info = load(old)
        info["in_progress"] = True
        old.write_text(json.dumps(info), encoding="utf-8")
        self.assertTrue(self.window(old, "--overview")["in_progress"])
        with self.assertRaisesRegex(ValueError, "已完成"):
            course_bundle.extend_bundle(old, self.root / "fresh")
