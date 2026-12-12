from hashlib import sha256
from io import BytesIO
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".agents" / "skills" / "finals-tutor" / "scripts"))

import intake_tools
import media_cache
import prepare_sensevoice
import read_evidence
import intake


class MaterialChecks(unittest.TestCase):
    def test_page_gaps_can_be_passed_back_to_the_reader_in_small_batches(self):
        pages = [1, 2, 5, *range(8, 66)]
        ranges = intake.page_ranges(pages)
        self.assertEqual(ranges, ["1-2", "5", "8-31", "32-55", "56-65"])
        self.assertEqual(intake.pdf_selection(ranges + ["5", "2"]), pages)
        for bad in ("4-2", "0", "2:7", "2-2000000", "--1"):
            with self.assertRaises(ValueError):
                intake.pdf_selection([bad])

    def test_partial_subtitle_cache_does_not_block_later_audio_recovery(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            result = {"has_subtitles": True, "items": [{"text": "第一秒"}]}
            media_cache.store(root, "lesson", None, result)
            self.assertIsNone(media_cache.restore(root, "lesson", None, root))
            result["transcript_coverage"] = {"status": "partial", "gaps_ms": [[1000, 10000]]}
            media_cache.store(root, "lesson", None, result)
            self.assertIsNotNone(media_cache.restore(root, "lesson", None, root))
            self.assertIsNone(media_cache.restore(root, "lesson", "new-model", root))
            media_cache.store(root, "lesson", "new-model", result)
            self.assertIsNotNone(media_cache.restore(root, "lesson", "new-model", root))
            result["transcript_coverage"]["status"] = "no_obvious_gaps"
            media_cache.store(root, "lesson", None, result)
            self.assertIsNotNone(media_cache.restore(root, "lesson", "new-model", root))

    def test_ocr_cannot_replace_evidence_even_if_it_drops_a_minus_sign(self):
        row = {"text": "", "locator": "原图", "image": "sheet.png"}
        with patch.object(intake_tools, "_rapid_engine", return_value=lambda path: ([([], "= = 0.6", 0.84)], [])):
            intake_tools.ocr_images(Path("."), [row], "rapidocr", [])
        self.assertEqual(row["text"], "")
        self.assertEqual(row["ocr_text"], "= = 0.6")
        self.assertTrue(read_evidence.needs_review(row))
        self.assertIn("负号", row["ocr_review"])

    def test_review_includes_scope_and_distinguishes_nearby_but_different_slides(self):
        self.assertTrue(read_evidence.needs_review({"text": "范围外：三重积分"}))
        cue = {"type": "transcript", "start_ms": 40000, "end_ms": 45000, "frame_ms": 42000}
        images = [{"start_ms": t, "image": str(t)} for t in (1000, 42000, 46000)]
        results = read_evidence.nearby_images(cue, images)
        self.assertEqual([(r["start_ms"], r["in_interval"]) for r in results], [(42000, True), (46000, False)])

    def test_ocr_cost_is_bounded_and_priority_frames_are_kept(self):
        images = [{"image": f"{i}.png", "locator": str(i), "check_visual": i == 75} for i in range(100)]
        warnings = []
        with patch.object(intake_tools, "_reader", return_value=lambda path: "课堂图片"):
            intake_tools.ocr_images(Path("."), images, "eng", warnings)
        self.assertEqual(sum("ocr_text" in row for row in images), 32)
        self.assertEqual(images[75]["ocr_text"], "课堂图片")
        self.assertIn("32/100", warnings[0])

    def test_model_is_offline_by_default_and_invalid_download_is_never_installed(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(prepare_sensevoice, "urlopen") as request:
            directory = Path(folder)
            with self.assertRaises(ValueError):
                prepare_sensevoice.prepare(directory)
            request.assert_not_called()
            request.return_value = BytesIO(b"broken")
            with self.assertRaises(ValueError):
                prepare_sensevoice.prepare(directory, True)
            self.assertEqual(list(directory.iterdir()), [])
            with patch.object(prepare_sensevoice, "FILES", {"tokens.txt": (2, sha256(b"ok").hexdigest())}):
                request.return_value = BytesIO(b"ok")
                prepare_sensevoice.prepare(directory, True)
                prepare_sensevoice.prepare(directory)
                (directory / "model.int8.onnx").write_bytes(b"model")
                key = media_cache.model_key(folder)
                (directory / "tokens.txt").write_bytes(b"replaced")
                self.assertNotEqual(media_cache.model_key(folder), key)
                with self.assertRaises(ValueError):
                    prepare_sensevoice.prepare(directory, True)
                self.assertEqual((directory / "tokens.txt").read_bytes(), b"replaced")
