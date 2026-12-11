from io import BytesIO
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from zipfile import ZipFile

from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject


ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / ".agents" / "skills" / "finals-tutor" / "scripts" / "intake.py"
SOURCE = "https://www.bilibili.com/video/BV123456789A/?p=2"


def write_pdf(path, commands, resources=b"<< >>"):
    writer = PdfWriter()
    page = writer.add_blank_page(160, 60)
    page[NameObject("/Resources")] = DictionaryObject.read_from_stream(BytesIO(resources), None)
    content = DecodedStreamObject()
    content.set_data(commands)
    page[NameObject("/Contents")] = content
    writer.write(path)


class IntakeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="期末资料-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def run_intake(self, *args, code=0):
        proc = subprocess.run([sys.executable, "-B", str(CLI), "-o", str(self.root), *map(str, args)],
                              capture_output=True, encoding="utf-8", timeout=45,
                              env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        self.assertEqual(proc.returncode, code, proc.stderr)
        manifest = Path(proc.stdout.strip())
        self.assertTrue(manifest.is_file(), proc.stdout)
        sources = json.loads(manifest.read_text(encoding="utf-8"))["sources"]
        return manifest.parent, sources

    def test_course_bundle_keeps_original_negative_coefficient_and_teacher_remark(self):
        slide = self.root / "课件.pptx"
        with ZipFile(slide, "w") as pptx:
            pptx.writestr("ppt/presentation.xml", """<presentation xmlns:r="urn:relationship">
                <sldIdLst><sldId r:id="r1"/></sldIdLst></presentation>""")
            pptx.writestr("ppt/_rels/presentation.xml.rels", """<Relationships>
                <Relationship Id="r1" Type="slide" Target="slides/slide1.xml"/></Relationships>""")
            pptx.writestr("ppt/slides/slide1.xml", """<sld><cSld><spTree>
                <sp><txBody><p><r><t>a = +0.3</t></r></p></txBody></sp></spTree></cSld></sld>""")
        exercise = self.root / "试题.pdf"
        question = "自拟练习 a = −0.3"
        text = question.encode("utf-16-be").hex().encode("ascii")
        resources = b"""<< /Font << /F1 << /Type /Font /Subtype /Type0 /BaseFont /STSong-Light
            /Encoding /UniGB-UCS2-H /DescendantFonts [ << /Type /Font /Subtype /CIDFontType0
            /BaseFont /STSong-Light /CIDSystemInfo << /Registry (Adobe) /Ordering (GB1) /Supplement 4 >>
            >> ] >> >> >>"""
        write_pdf(exercise, b"BT /F1 10 Tf 8 25 Td <" + text + b"> Tj ET", resources)
        transcript = self.root / "课堂.srt"
        remark = "注意这个系数已经变号。"
        transcript.write_text(f"1\n00:00:05,000 --> 00:00:07,000\n{remark}\n", encoding="utf-8")
        bundle, sources = self.run_intake(slide, exercise, transcript)
        self.assertEqual([s["kind"] for s in sources], ["pptx", "pdf", "srt"])
        evidence = [json.loads((bundle / s["evidence"]).read_text(encoding="utf-8")) for s in sources]
        self.assertTrue(any("+0.3" in row["text"] for row in evidence[0]))
        self.assertTrue(any(question in row["text"] for row in evidence[1]))
        self.assertTrue(any(remark in row["text"] and row["start_ms"] == 5000 for row in evidence[2]))

    def test_bv_only_has_no_evidence_then_can_pair_part_with_bcc(self):
        _, sources = self.run_intake(SOURCE)
        self.assertEqual(sources[0]["status"], "reference_only")
        self.assertNotIn("evidence", sources[0])
        self.assertTrue(sources[0]["origin"].endswith("?p=2"))
        subtitle = self.root / "分P 2.bcc"
        subtitle.write_text(json.dumps({"body": [{"from": 2.5, "to": 4, "content": "负号只出现一次"}]}),
                            encoding="utf-8")
        bundle, sources = self.run_intake(SOURCE, "--bv-material", subtitle)
        item, = json.loads((bundle / sources[0]["evidence"]).read_text(encoding="utf-8"))
        self.assertEqual((item["start_ms"], item["end_ms"], item["text"]), (2500, 4000, "负号只出现一次"))
        self.assertEqual(sources[0]["supplied_material"], subtitle.name)

    def test_retry_preserves_old_bundle_and_a_bad_source_does_not_hide_readable_ones(self):
        source = self.root / "同学笔记.txt"
        source.write_text("第一次导入", encoding="utf-8")
        old, old_sources = self.run_intake(source, self.root / "缺失.pdf", code=1)
        self.assertEqual([s["status"] for s in old_sources], ["available", "error"])
        source.write_text("订正后的资料", encoding="utf-8")
        new, _ = self.run_intake(source)
        self.assertNotEqual(old, new)
        self.assertIn("第一次导入", (old / "S01.json").read_text(encoding="utf-8"))
        self.assertIn("订正后的资料", (new / "S01.json").read_text(encoding="utf-8"))

    def test_evidence_paging_reassembles_long_passage_and_keeps_its_locator(self):
        source = self.root / "教材.txt"
        passage = "初始条件" + "已知量未知量" * 700 + "结束。"
        source.write_text(passage + "\n\n独立的第二段", encoding="utf-8")
        bundle, _ = self.run_intake(source)
        offset, pieces = 0, []
        while offset is not None:
            process = subprocess.run([sys.executable, str(CLI.with_name("read_evidence.py")),
                                      str(bundle / "manifest.json"), "--source", "S01", "--find", "初始条件",
                                      "--limit", "1", "--offset", str(offset)], check=True, capture_output=True)
            window = json.loads(process.stdout)
            row, = window["items"]
            self.assertEqual(row["locator"], "第 1 行")
            self.assertEqual(row["char_offset"], sum(map(len, pieces)))
            pieces.append(row["text"])
            offset = window["next_offset"]
        self.assertEqual("".join(pieces), passage)

    def test_course_code_round_trips_through_evidence_with_original_whitespace(self):
        body = ("def choose(value):\r\n" + "    # parameter\r\n" * 105
                + "\r\n    if value:\r\n\t\treturn value  ")
        files = [self.root / ("课堂示例" + ext) for ext in (".PY", ".c", ".h", ".cpp", ".hpp", ".java")]
        for path in files:
            path.write_bytes(body.encode("utf-8"))
        bundle, sources = self.run_intake(*files)
        self.assertEqual([s["status"] for s in sources], ["available"] * len(files))
        self.assertEqual([s["kind"] for s in sources], ["code"] * len(files))

        proc = subprocess.run([sys.executable, str(CLI.with_name("read_evidence.py")),
                               str(bundle / "manifest.json"), "--source", "S01"], check=True, capture_output=True)
        rows = json.loads(proc.stdout)["items"]
        self.assertGreater(len(rows), 1)
        self.assertEqual("".join(row["text"] for row in rows), body)
        first = 1
        for row in rows:
            last = first + len(row["text"].splitlines()) - 1
            self.assertEqual(row["locator"], f"第 {first}–{last} 行")
            first = last + 1

    @unittest.skipUnless(shutil.which("pdftoppm"), "缺少 Poppler")
    def test_scanned_page_workflow_emits_an_openable_relative_png(self):
        scan = self.root / "扫描页.pdf"
        # A two-pixel grayscale image on a page with no text layer.
        write_pdf(scan, b"q 80 0 0 40 8 8 cm BI /W 2 /H 1 /CS /G /BPC 8 ID \x00\xff EI Q")
        bundle, sources = self.run_intake(scan, "--pdf-page", "1")
        rows = json.loads((bundle / sources[0]["evidence"]).read_text(encoding="utf-8"))
        screenshot, = [Path(row["image"]) for row in rows if "image" in row]
        self.assertFalse(screenshot.is_absolute())
        self.assertEqual((bundle / screenshot).read_bytes()[:8], b"\x89PNG\r\n\x1a\n")


if __name__ == "__main__":
    unittest.main()
