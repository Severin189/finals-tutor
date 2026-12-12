from importlib.util import find_spec
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".agents" / "skills" / "finals-tutor" / "scripts"))

import intake_tools


def detection(x, y, width, text, score=0.96):
    return [[(x, y), (x + width, y), (x + width, y + 20), (x, y + 20)], text, score]


class MathVisualTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.row = {"locator": "试卷", "text": "原始正文", "image": "S01/图.png"}
        self.path = self.root / self.row["image"]
        self.path.parent.mkdir()
        self.warnings = []

    def read(self, engine, rows=None):
        with patch.object(intake_tools, "_rapid_engine", return_value=engine):
            intake_tools.ocr_images(self.root, rows or [self.row], "rapidocr", self.warnings)

    def test_missing_boxes_or_no_text_never_invents_a_reading(self):
        self.read(Mock(return_value=(None, None)))
        self.assertNotIn("ocr_text", self.row)
        self.assertNotIn("ocr_regions", self.row)
        self.assertIn("未识别", self.row["ocr_review"])
        self.assertTrue(self.warnings)
        self.read(Mock(return_value=([([], "a ≤ 3", 0.9)], [])))
        self.assertEqual(self.row["ocr_text"], "a ≤ 3")
        self.assertNotIn("ocr_regions", self.row)

    def test_missing_image_preserves_the_first_machine_reading(self):
        self.read(Mock(return_value=([detection(0, 0, 120, "β = 3")], [])))
        self.assertEqual(self.row["ocr_text"], "β = 3")
        self.assertIn("原图", self.row["ocr_review"])
        self.assertNotIn("ocr_regions", self.row)

    def test_text_only_reader_still_flags_a_variable_without_retry(self):
        read = Mock(return_value="Δt")
        with patch.object(intake_tools, "_reader", return_value=read):
            intake_tools.ocr_images(self.root, [self.row], "eng", self.warnings)
        read.assert_called_once_with(self.path)
        self.assertEqual(self.row["ocr_engine"], "tesseract:eng")
        self.assertIn("ocr_review", self.row)
        self.assertNotIn("ocr_regions", self.row)

    @unittest.skipUnless(find_spec("PIL"), "Pillow comes with optional RapidOCR")
    def test_split_line_preserves_initial_order_and_original_pixels(self):
        from PIL import Image, ImageDraw

        image = Image.new("RGB", (300, 160), "#103040")
        ImageDraw.Draw(image).rectangle((57, 40, 71, 44), fill="white")
        image.save(self.path)
        original = self.path.read_bytes()
        lines = [detection(40, 31, 70, "= 3.5"), detection(8, 32, 20, "x", 0.6),
                 detection(240, 32, 30, "页眉"), detection(12, 90, 96, "正文")]
        engine = Mock(side_effect=[(lines, []), ([["x = -3.5", 0.91]], [])])
        duplicate = dict(self.row, locator="附页")
        self.read(engine, [self.row, duplicate])
        self.assertEqual(engine.call_count, 2)
        self.assertEqual(engine.call_args.kwargs, {"use_det": False, "use_cls": False})
        self.assertEqual(self.row["text"], "原始正文")
        self.assertEqual(self.row["ocr_text"], "= 3.5\nx\n页眉\n正文")
        self.assertIn("分歧", self.row["ocr_review"])
        self.assertEqual(duplicate["ocr_regions"], self.row["ocr_regions"])
        region, = self.row["ocr_regions"]
        self.assertEqual((region["ocr_text"], region["retry_text"], region["status"]),
                         ("x = 3.5", "x = -3.5", "different"))
        x, y, right, bottom = region["box"]
        self.assertEqual(x, 0)
        self.assertLess(right, 240)
        self.assertLess(bottom, 90)
        self.assertFalse(Path(region["image"]).is_absolute())
        with Image.open(self.root / region["image"]) as zoom:
            self.assertEqual(zoom.size, (3 * (right - x), 3 * (bottom - y)))
            self.assertEqual(zoom.getpixel((3 * (63 - x), 3 * (42 - y))), (255, 255, 255))
        self.assertEqual(self.path.read_bytes(), original)

    @unittest.skipUnless(find_spec("PIL"), "Pillow comes with optional RapidOCR")
    def test_bounded_retries_include_failures_and_keep_review_for_matching_text(self):
        from PIL import Image

        Image.new("RGB", (240, 300), "white").save(self.path)
        lines = [detection(0, y, 100, "a = b") for y in range(0, 300, 50)]
        engine = Mock(side_effect=[(lines, []), ([["a=b", 0.9]], []),
                                   RuntimeError("unavailable"), ([["guess", 0.1]], [])])
        self.read(engine)
        self.assertEqual(engine.call_count, 4)
        regions = self.row["ocr_regions"]
        self.assertEqual([r["status"] for r in regions], ["same", "unreadable", "unreadable"])
        self.assertEqual([r["retry_text"] for r in regions], ["a=b", "", ""])
        self.assertTrue(all((self.root / r["image"]).is_file() for r in regions))
        self.assertIn("未能复读", self.row["ocr_review"])


if __name__ == "__main__":
    unittest.main()
