from base64 import b64decode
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
PIXEL = b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=")


def write_pdf(path, commands, resources=b"<< >>"):
    writer = PdfWriter()
    page = writer.add_blank_page(160, 60)
    page[NameObject("/Resources")] = DictionaryObject.read_from_stream(BytesIO(resources), None)
    content = DecodedStreamObject()
    content.set_data(commands)
    # A PDF content stream must be an indirect object for Poppler to render it.
    page[NameObject("/Contents")] = writer._add_object(content)
    writer.write(path)


class IntakeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="期末资料-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def run_intake(self, *args, code=0):
        proc = subprocess.run([sys.executable, "-B", str(CLI), "-o", str(self.root), *map(str, args)],
                              capture_output=True, encoding="utf-8", timeout=45,
                              env={**os.environ, "PYTHONIOENCODING": "utf-8",
                                   "FINALS_TUTOR_CACHE_DIR": str(self.root / "分析缓存")})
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

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "需要 FFmpeg")
    def test_cached_part_and_direct_video_share_evidence_and_can_refill_just_one_frame(self):
        cache = self.root / "分 P"
        cache.mkdir()
        (cache / "videoInfo.json").write_text(json.dumps({"bvid": "BV123456789A", "p": 2}), encoding="utf-8")
        video = cache / "板书.mp4"
        subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-f", "lavfi", "-i",
                        "color=blue:s=80x80:d=3", "-c:v", "mpeg4", str(video)], timeout=15, check=True)
        video.with_suffix(".srt").write_text("1\n00:00:01,000 --> 00:00:02,000\n注意负号。\n", encoding="utf-8")
        notes = self.root / "考纲.txt"
        notes.write_text("只考计算。", encoding="utf-8")
        bundle, sources = self.run_intake(SOURCE, notes, "BV123456789A", "--bv-cache", cache,
                                          "--media-mode", "quick", code=1)
        self.assertEqual([s["status"] for s in sources], ["available", "available", "error"])
        direct, _ = self.run_intake(video, "--media-mode", "quick")
        cached = json.loads((bundle / "S01.json").read_text(encoding="utf-8"))
        self.assertEqual(cached, json.loads((direct / "S01.json").read_text(encoding="utf-8")))
        self.assertIn("注意负号。", [item["text"] for item in cached])
        cue, = [row for row in cached if row["type"] == "transcript"]
        self.assertTrue(1000 <= cue["frame_ms"] < 2000)
        linked, = [r for r in cached if r.get("image") and r.get("check_visual")]
        self.assertEqual(cue["frame_ms"], linked["start_ms"])
        review = self.evidence(bundle, "--source", "S01", "--review")
        candidate = review[0]["nearby_images"][0]
        self.assertTrue(candidate["in_interval"])
        self.assertEqual(candidate["image"], linked["image"])
        extra, _ = self.run_intake(SOURCE, "--bv-cache", cache, "--media-mode", "frames", "--frame-at", "1")
        frame, = json.loads((extra / "S01.json").read_text(encoding="utf-8"))
        self.assertEqual(frame["start_ms"], 1000)
        self.assertTrue((extra / frame["image"]).is_file())

    def evidence(self, bundle, *args):
        result = subprocess.run([sys.executable, "-B", str(CLI.with_name("read_evidence.py")),
                                 str(bundle / "manifest.json"), *args], check=True, capture_output=True)
        return json.loads(result.stdout)["items"]

    def test_zip_duplicate_names_unknown_extension_and_image_only(self):
        source = self.root / "整门课.zip"
        with ZipFile(source, "w") as archive:
            archive.writestr("第10周/通知.txt", "期末不考证明。")
            archive.writestr("第2周/通知.txt", "小测验。")
            archive.writestr("板书.PNG", PIXEL)
            archive.writestr("忽略.unknown", b"no")
        broken = self.root / "假图片.jpg"
        broken.write_bytes(b"not a photograph")
        bundle, sources = self.run_intake(source, broken, code=1)
        summary = self.evidence(bundle, "--overview")
        self.assertEqual([s["status"] for s in summary], ["partial", "available", "available", "available", "error"])
        texts = self.evidence(bundle, "--find", "通知")  # filenames are not course evidence
        self.assertFalse(texts)
        selected, = self.evidence(bundle, "--review")
        self.assertEqual((selected["archive"], selected["member"]), (source.name, "第10周/通知.txt"))
        documents = [s["member"] for s in summary if s.get("kind") == "txt"]
        self.assertEqual(documents, ["第2周/通知.txt", "第10周/通知.txt"])
        image, = [s for s in sources if s.get("kind") == "image"]
        row, = self.evidence(bundle, "--source", image["id"])
        self.assertEqual((bundle / row["image"]).read_bytes(), PIXEL)
        self.assertEqual(row["text"], "")
        self.assertEqual(image["images_to_review"], 1)

    def test_docx_and_pptx_embedded_picture_use_correct_locations_and_skip_external_rels(self):
        word = self.root / "题.docx"
        ppt = self.root / "课.pptx"
        rels = """<Relationships><Relationship Id="src" Type="image" Target="../media/a.png"/>
                  <Relationship Id="out" Type="image" Target="https://example.invalid/a.png"
                   TargetMode="External"/></Relationships>"""
        with ZipFile(word, "w") as arc:
            arc.writestr("word/document.xml", """<document xmlns:r="urn:r"><body>
                <p><r><t>看图</t></r></p><p><drawing><blip r:embed="src"/><blip r:embed="out"/></drawing></p>
                </body></document>""")
            arc.writestr("word/_rels/document.xml.rels", rels.replace("../media", "media"))
            arc.writestr("word/media/a.png", PIXEL)
        with ZipFile(ppt, "w") as arc:
            arc.writestr("ppt/presentation.xml", """<presentation xmlns:r="urn:r">
                <sldIdLst><sldId r:id="s1"/></sldIdLst></presentation>""")
            arc.writestr("ppt/_rels/presentation.xml.rels", """<Relationships>
                <Relationship Id="s1" Type="slide" Target="slides/slide5.xml"/></Relationships>""")
            arc.writestr("ppt/slides/slide5.xml", """<sld xmlns:r="urn:r"><cSld><spTree>
                <pic><blip r:embed="src"/></pic></spTree></cSld></sld>""")
            arc.writestr("ppt/slides/_rels/slide5.xml.rels", rels)
            arc.writestr("ppt/media/a.png", PIXEL)
        bundle, sources = self.run_intake(word, ppt)
        self.assertEqual([s["images_to_review"] for s in sources], [1, 1])
        rows = [r for r in self.evidence(bundle) if "image" in r]
        self.assertEqual([r["locator"] for r in rows], ["正文段落 2 · 配图 1", "第 1 页幻灯片 · 配图 1"])
        self.assertEqual([(bundle / r["image"]).read_bytes() for r in rows], [PIXEL, PIXEL])

    def test_minimal_python_can_check_tools_and_read_images_without_ocr(self):
        image = self.root / "截图.png"
        image.write_bytes(PIXEL)
        env = dict(os.environ, PATH="", PYTHONPATH="")
        def launch(*args):
            return subprocess.run([sys.executable, "-B", "-S", str(CLI), *args], env=env,
                                  capture_output=True, check=True, timeout=20).stdout
        result = json.loads(launch("--check"))
        self.assertFalse(any(result["executables"].values()))
        self.assertFalse(any(result["modules"].values()))
        bundle = Path(launch("-o", str(self.root), "--no-cache", "--ocr", "rapidocr", str(image)).decode().strip())
        record, = json.loads(bundle.read_text(encoding="utf-8"))["sources"]
        self.assertEqual(record["status"], "available")
        self.assertIn("OCR", record["warnings"][0])
        self.assertTrue((bundle.parent / "S01" / "original.png").exists())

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
    def test_scanned_exam_covers_all_short_pages_and_lists_missing_long_ranges(self):
        pdf = self.root / "试卷.pdf"
        writer = PdfWriter()
        for _ in range(12):
            writer.add_blank_page(160, 60)
        writer.write(pdf)
        bundle, sources = self.run_intake(pdf)
        self.assertEqual(sources[0]["rendered_pages"], ["1-12"])
        self.assertNotIn("pending_pages", sources[0])
        self.assertEqual([r["page"] for r in self.evidence(bundle, "--limit", "20")], list(range(1, 13)))
        for _ in range(18):
            writer.add_blank_page(160, 60)
        writer.write(pdf)
        partial, sources = self.run_intake(pdf, "--pdf-page", "4-6", "--pdf-page", "6")
        self.assertEqual(sources[0]["status"], "partial")
        self.assertEqual(sources[0]["pending_pages"], ["1-3", "7-30"])
        self.assertEqual(len(self.evidence(partial)), 3)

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
        self.assertGreater((bundle / screenshot).stat().st_size, 1024)
        auto, report = self.run_intake(scan)
        self.assertEqual(report[0]["pages_without_text"], 1)
        auto_row, = self.evidence(auto)
        self.assertEqual((auto / auto_row["image"]).read_bytes(), (bundle / screenshot).read_bytes())


if __name__ == "__main__":
    unittest.main()
