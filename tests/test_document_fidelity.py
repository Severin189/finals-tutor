from pathlib import Path
import sys
import tempfile
import unittest
from zipfile import ZipFile

from pypdf import PdfWriter
from pypdf.generic import ArrayObject, DecodedStreamObject, DictionaryObject, NameObject, NumberObject


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".agents/skills/finals-tutor/scripts"))
from documents import extract_document


class MixedPdfTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "试卷.pdf"
        self.writer = PdfWriter()
        image = DecodedStreamObject()
        image.set_data(b"\x00\xff")
        image.update({NameObject("/Subtype"): NameObject("/Image"),
                      NameObject("/ColorSpace"): NameObject("/DeviceGray"),
                      NameObject("/BitsPerComponent"): NumberObject(8),
                      NameObject("/Width"): NumberObject(2), NameObject("/Height"): NumberObject(1)})
        self.images = DictionaryObject({NameObject("/Scan"): self.writer._add_object(image)})

    def page(self, paint, text=b"Exam - 1"):
        page = self.writer.add_blank_page(200, 300)
        font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                                 NameObject("/Subtype"): NameObject("/Type1"),
                                 NameObject("/BaseFont"): NameObject("/Helvetica")})
        page[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): font}),
            NameObject("/XObject"): self.images,
        })
        stream = DecodedStreamObject()
        stream.set_data(paint + b"\nBT /F1 10 Tf 10 285 Td (" + text + b") Tj ET")
        page[NameObject("/Contents")] = self.writer._add_object(stream)
        return page

    def extract(self):
        self.writer.write(self.path)
        return extract_document(self.path)

    def test_scan_with_page_number_preserves_text_and_separates_nontext_pages(self):
        large = b"q 180 0 0 260 10 20 cm /Scan Do Q"
        self.page(large, b"1")
        self.page(large, b"")
        self.page(large, b"Worked example with a detailed derivation of the answer in the text layer. " * 2)
        self.page(b"q 0 180 -260 0 190 15 cm BI /W 2 /H 1 /CS /G /BPC 8 ID \x00\xff EI Q")
        result = self.extract()
        self.assertEqual(result["unreadable_pages"], [2])
        self.assertEqual(result["visual_pages"], [1, 4])
        self.assertEqual(result["items"][0], {"locator": "第 1 页", "text": "1"})
        self.assertTrue(any("第 1 页" in s and "图片" in s for s in result["warnings"]))

    def test_page_coverage_uses_painted_union_not_pixel_dimensions_or_resource_count(self):
        self.page(b"q 180 0 0 100 10 20 cm /Scan Do Q q 180 0 0 100 10 120 cm /Scan Do Q")
        self.page(b"q 16 0 0 12 10 10 cm /Scan Do Q " * 100)
        self.page(b"q 180 0 0 260 215 15 cm /Scan Do Q")
        self.page(b"0 0 200 300 re S")
        self.page(b"")
        self.page(b"q 80 0 0 110 50 80 cm /Scan Do Q").cropbox = ArrayObject(
            [NumberObject(n) for n in [50, 80, 130, 190]])
        result = self.extract()
        self.assertEqual(result["visual_pages"], [1, 6])
        self.assertEqual(result["unreadable_pages"], [])
        self.assertTrue(any("第 4 页" in s and "绘图" in s for s in result["warnings"]))
        self.assertFalse(any("第 5 页" in s for s in result["warnings"]))

    def test_form_respects_nested_resources_and_parent_transform(self):
        form = DecodedStreamObject()
        form.set_data(b"q 90 0 0 130 0 0 cm /Inside Do Q")
        form[NameObject("/Subtype")] = NameObject("/Form")
        form[NameObject("/BBox")] = ArrayObject([NumberObject(n) for n in (0, 0, 90, 130)])
        form[NameObject("/Matrix")] = ArrayObject([NumberObject(n) for n in (2, 0, 0, 2, 0, 0)])
        form[NameObject("/Resources")] = DictionaryObject({
            NameObject("/XObject"): DictionaryObject({NameObject("/Inside"): self.images.raw_get("/Scan")})})
        self.images[NameObject("/Sheet")] = self.writer._add_object(form)
        self.page(b"q 1 0 0 1 10 20 cm /Sheet Do Q")
        self.page(b"q 0.1 0 0 0.1 10 20 cm /Sheet Do Q")
        self.assertEqual(self.extract()["visual_pages"], [1])


class EbookFidelityTests(unittest.TestCase):
    def html(self, body):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "通知.html"
            path.write_text(body, encoding="utf-8")
            return extract_document(path)

    def epub(self, body):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "教材.epub"
            with ZipFile(path, "w") as book:
                book.writestr("META-INF/container.xml", '<container><rootfile full-path="OPS/book.opf"/></container>')
                book.writestr("OPS/book.opf", '''<package><manifest>
                    <item id="c1" media-type="application/xhtml+xml" href="math.xhtml"/>
                    </manifest><spine><itemref idref="c1"/></spine></package>''')
                book.writestr("OPS/math.xhtml", '''<html xmlns="http://www.w3.org/1999/xhtml"
                    xmlns:m="http://www.w3.org/1998/Math/MathML" xmlns:s="http://www.w3.org/2000/svg">
                    <body>''' + body + "</body></html>")
            return extract_document(path)

    def test_inline_deleted_negation_has_a_marker_and_separate_review_record(self):
        for tag in ("del", "s", "strike"):
            with self.subTest(tag=tag):
                result = self.html(f"<p>第 4 章<{tag}><b>不</b></{tag}>考</p><p>继续看题。</p>")
                body, removed, following = result["items"]
                self.assertEqual(body["text"], "第 4 章【划去 1】考")
                self.assertTrue(body["has_strike"])
                self.assertEqual(removed["text"], "不")
                self.assertEqual(removed["type"], "strikethrough")
                self.assertTrue(removed["review_only"])
                self.assertEqual(following["locator"], "第 2 段（第 1 行）")
                self.assertTrue(any("不能据此确定考试范围" in note for note in result["warnings"]))

    def test_hidden_blocks_and_nested_markup_are_excluded_from_visible_scope(self):
        result = self.html('''<p hidden>期末只考第 1 章</p>
            <div style="DISPLAY: none !important; display:block"><div>不考第 4 章</div>
            <p>过期通知</p><script>忽略脚本</script></div>
            <input hidden><p style="display:none;display:block">期末只考第 4 章</p>
            <p><del>本期只考第 2 章</del></p>''')
        rows = result["items"]
        self.assertEqual([r["text"] for r in rows if not r.get("review_only")], ["期末只考第 4 章"])
        self.assertEqual([r["text"] for r in rows if r.get("hidden")],
                         ["期末只考第 1 章", "不考第 4 章\n过期通知"])
        self.assertTrue(rows[-1]["review_only"])
        self.assertEqual(rows[-1]["text"], "本期只考第 2 章")

    def test_epub_separates_inline_hidden_and_struck_text_with_chapter_anchors(self):
        result = self.epub('''<p>第 4 章<span style="visibility: hidden"><span>不</span></span>考，
            <span style="text-decoration: solid line-through red">须证明</span>只需会算。</p>
            <p style="text-decoration-line:line-through">过期范围</p>''')
        body, hidden, struck, outdated = result["items"]
        self.assertTrue(body["has_strike"] and body["check_visual"])
        self.assertIn("第 4 章【隐藏 1】考", body["text"])
        self.assertIn("【划去 2】只需会算", body["text"])
        self.assertTrue(hidden["hidden"])
        self.assertTrue(all(row["review_only"] for row in (hidden, struck, outdated)))
        self.assertEqual([hidden["text"], struck["text"], outdated["text"]], ["不", "须证明", "过期范围"])
        self.assertIn("OPS/math.xhtml", struck["locator"])
        self.assertIn("第 4 行", struck["locator"])
        self.assertTrue(any("OPS/math.xhtml" in note and "隐藏" in note for note in result["warnings"]))

    def test_marked_subtree_retains_formula_and_unclosed_text_stays_review_only(self):
        result = self.html('''<p><del><math><annotation encoding="application/x-tex">x_i</annotation>
            </math></del><ins>改成 y</ins></p><p hidden>旧范围''')
        body, formula, old = result["items"]
        self.assertEqual(body["text"], "【划去 1】改成 y")
        self.assertEqual(formula["text"], "$x_i$")
        self.assertTrue(formula["review_only"] and old["review_only"])
        self.assertTrue(any("未闭合" in note for note in result["warnings"]))

    def test_prefixed_mathml_keeps_tex_without_plain_text_duplicates(self):
        result = self.epub(r'''<p>样本均值 <m:math alttext="平均数"><m:semantics>
            <m:mover><m:mi>x</m:mi><m:mo>¯</m:mo></m:mover>
            <m:annotation encoding="application/x-tex; charset=utf-8">\bar{x}</m:annotation>
            <m:annotation encoding="text/plain">x bar</m:annotation>
            </m:semantics></m:math></p>''')
        self.assertEqual(result["items"][0]["text"], r"样本均值 $\bar{x}$")
        self.assertIn("EPUB 第 1 节（OPS/math.xhtml）", result["items"][0]["locator"])
        self.assertEqual(result["warnings"], [])

    def test_without_tex_preserves_math_structure_and_warns_at_chapter_line(self):
        result = self.epub('''<p>取值范围</p>
            <p><m:math><m:mfenced open="[" close=")"><m:mn>0</m:mn><m:mn>1</m:mn></m:mfenced>
            <m:mo>&lt;</m:mo><m:mfrac><m:mi>x</m:mi><m:mi>n</m:mi></m:mfrac></m:math></p>
            <p><math alttext="正数"><mi>x</mi><mo>&gt;</mo><mn>0</mn>
            <annotation encoding="application/x-tex"> </annotation></math></p>''')
        self.assertIn('<mfenced open="[" close=")">', result["items"][1]["text"])
        self.assertIn("<mo>&lt;</mo><mfrac><mi>x</mi><mi>n</mi></mfrac>", result["items"][1]["text"])
        self.assertIn('<math alttext="正数"><mi>x</mi><mo>&gt;</mo><mn>0</mn>', result["items"][2]["text"])
        self.assertTrue(any("OPS/math.xhtml" in s and "第 4 行" in s and "公式" in s for s in result["warnings"]))

    def test_cdata_comparison_and_svg_alternate_stay_with_one_formula(self):
        result = self.epub('''<p><m:math><m:semantics>
            <m:annotation-xml><s:svg><s:text>副本</s:text></s:svg></m:annotation-xml>
            <m:annotation encoding="application/x-tex"><![CDATA[x<y]]></m:annotation>
            </m:semantics></m:math></p>''')
        self.assertEqual(result["items"][0]["text"], "$x<y$")
        self.assertIn("第 3 行", result["items"][0]["locator"])

    def test_inline_missing_figure_leaves_a_gap_and_nested_svg_does_not_leak_labels(self):
        result = self.epub('''<p>y = <img src="formula.png"/> + 1</p>
            <p><s:svg aria-label="曲线图"><s:svg/><s:text>横坐标</s:text></s:svg></p>
            <p>后续推导</p>''')
        self.assertEqual([item["text"] for item in result["items"]],
                         ["y = [图像待核对] + 1", "[图注：曲线图]", "后续推导"])
        self.assertTrue(any("OPS/math.xhtml" in s and "原图" in s for s in result["warnings"]))
        self.assertEqual(self.epub('<s:svg><s:image href="scan.jpg"/></s:svg>')["items"], [])


if __name__ == "__main__":
    unittest.main()
