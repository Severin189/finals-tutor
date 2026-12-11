from pathlib import Path
import sys
import tempfile
import unittest
from zipfile import ZipFile

from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".agents/skills/finals-tutor/scripts"))
from documents import extract_document


class DocumentExtractionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)

    def text_file(self, name: str, content: str, encoding: str = "utf-8") -> Path:
        path = self.directory / name
        path.write_text(content, encoding=encoding)
        return path

    def office_file(self, name: str, parts: dict[str, str]) -> Path:
        path = self.directory / name
        with ZipFile(path, "w") as archive:
            for member, xml in parts.items():
                archive.writestr(member, xml)
        return path

    def test_markdown_keeps_source_lines_and_entire_long_document(self):
        content = "# 多元统计\n$$a^2+b^2=1$$\n\n" + "这不是期末答案。\n" * 20000 + "末尾独特内容"
        result = extract_document(self.text_file("讲义.MD", content))
        self.assertEqual(result["kind"], "md")
        self.assertEqual(result["items"][0]["locator"], "第 1–2 行")
        self.assertIn("$$a^2+b^2=1$$", result["items"][0]["text"])
        self.assertEqual(result["items"][1]["text"].count("这不是期末答案。"), 20000)
        self.assertTrue(result["items"][1]["text"].endswith("末尾独特内容"))

    def test_text_encoding_fallback_and_empty_file_are_explicit(self):
        result = extract_document(self.text_file("课件.txt", "协方差", "gb18030"))
        self.assertEqual(result["items"][0]["text"], "协方差")
        self.assertIn("GB18030", result["warnings"][0])
        result = extract_document(self.text_file("空.txt", "\n  \n", "utf-16"))
        self.assertEqual(result["items"], [])
        self.assertTrue(result["warnings"])

    def test_caption_cues_and_malformed_content(self):
        srt = "1\n00:01:05,000 --> 00:01:07,800\n这里有两行\n第二行\n\n损坏的字幕\n"
        result = extract_document(self.text_file("字幕.srt", srt, "utf-8-sig"))
        self.assertEqual(result["items"][0]["locator"], "00:01:05,000–00:01:07,800 · 第 1–4 行")
        self.assertEqual(result["items"][0]["text"], "这里有两行\n第二行")
        self.assertEqual((result["items"][0]["start_ms"], result["items"][0]["end_ms"]), (65000, 67800))
        self.assertEqual(result["items"][1]["text"], "损坏的字幕")
        self.assertTrue(result["warnings"])

        vtt = "WEBVTT\n\nNOTE note\n不属于字幕\n\ncue-1\n00:01.000 --> 00:02.000 align:start\n解释公式\n"
        result = extract_document(self.text_file("字幕.vtt", vtt))
        self.assertEqual(result["items"], [{"locator": "00:01.000–00:02.000 · 第 6–8 行", "text": "解释公式",
                                            "start_ms": 1000, "end_ms": 2000}])
        self.assertEqual(result["warnings"], [])

    def test_docx_preserves_body_order_table_and_formula(self):
        xml = '''<w:document xmlns:w="urn:word" xmlns:m="urn:math"><w:body>
            <w:p><w:r><w:t>先讲定义</w:t></w:r></w:p>
            <w:tbl><w:tr><w:tc><w:p><w:r><w:t>A/</w:t></w:r></w:p></w:tc>
            <w:tc><w:p><w:r><w:t>B</w:t></w:r></w:p></w:tc></w:tr></w:tbl>
            <w:p><m:oMath><m:f><m:num><m:r><m:t>x</m:t></m:r></m:num>
            <m:den><m:r><m:t>2</m:t></m:r></m:den></m:f></m:oMath><w:r><w:drawing/></w:r></w:p>
            </w:body></w:document>'''
        result = extract_document(self.office_file("讲义.docx", {"word/document.xml": xml}))
        self.assertEqual([item["locator"] for item in result["items"]], ["正文段落 1", "正文表格 1", "正文段落 2"])
        self.assertEqual([item["text"] for item in result["items"]], ["先讲定义", "A/ | B", r"$\frac{x}{2}$"])
        self.assertTrue(any("图形" in warning for warning in result["warnings"]))
        self.assertTrue(any("公式" in warning for warning in result["warnings"]))

    def test_powerpoint_uses_presentation_order_and_reports_visual_content(self):
        def slide(*elements):
            return '<p:sld xmlns:p="urn:presentation" xmlns:a="urn:drawing"><p:cSld><p:spTree>' + ''.join(elements) + '</p:spTree></p:cSld></p:sld>'

        def shape(text):
            return f'<p:sp><p:txBody><a:p><a:r><a:t>{text}</a:t></a:r></a:p></p:txBody></p:sp>'

        def cell(text):
            return f'<a:tc><a:txBody><a:p><a:r><a:t>{text}</a:t></a:r></a:p></a:txBody></a:tc>'

        table = f'<p:graphicFrame><a:tbl><a:tr>{cell("术语")}{cell("定义")}</a:tr></a:tbl></p:graphicFrame>'
        result = extract_document(self.office_file("讲义.pptx", {
            "ppt/presentation.xml": '''<p:presentation xmlns:p="urn:presentation" xmlns:r="urn:relationship">
                <p:sldIdLst><p:sldId id="256" r:id="r2"/><p:sldId id="257" r:id="r1"/></p:sldIdLst></p:presentation>''',
            "ppt/_rels/presentation.xml.rels": '''<Relationships><Relationship Id="r1" Type="slide" Target="slides/slide1.xml"/>
                <Relationship Id="r2" Type="slide" Target="slides/slide2.xml"/></Relationships>''',
            "ppt/slides/slide1.xml": slide(shape("最后讲的内容")),
            "ppt/slides/slide2.xml": slide(shape("最先讲的内容"), table, "<p:pic/>"),
        }))
        self.assertEqual([item["text"] for item in result["items"]], ["最先讲的内容\n术语 | 定义", "最后讲的内容"])
        self.assertEqual(result["items"][0]["locator"], "第 1 页幻灯片")
        self.assertTrue(any("第 1 页幻灯片" in warning for warning in result["warnings"]))

    def test_pdf_keeps_pages_and_labels_blank_or_visual_pages(self):
        writer = PdfWriter()
        font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                                 NameObject("/Subtype"): NameObject("/Type1"),
                                 NameObject("/BaseFont"): NameObject("/Helvetica")})
        for content in (b"BT /F1 10 Tf 10 10 Td (First page) Tj ET 0 0 20 20 re S", b"", b"BT /F1 10 Tf (Third page) Tj ET"):
            page = writer.add_blank_page(100, 100)
            page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})})
            stream = DecodedStreamObject()
            stream.set_data(content)
            page[NameObject("/Contents")] = stream
        path = self.directory / "synthetic.pdf"
        writer.write(path)
        result = extract_document(path)
        self.assertEqual([item["locator"] for item in result["items"]], ["第 1 页", "第 3 页"])
        self.assertEqual([item["text"] for item in result["items"]], ["First page", "Third page"])
        self.assertTrue(any("第 1 页" in warning and "绘图" in warning for warning in result["warnings"]))
        self.assertTrue(any("第 2 页" in warning and "无可读文本层" in warning for warning in result["warnings"]))

    def test_unreadable_and_unsupported_files_raise_meaningful_error(self):
        for name in ("坏的.docx", "坏的.pdf", "媒体.mp4"):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, r"无法读取|不支持"):
                extract_document(self.text_file(name, "纯文本，不是文档"))


if __name__ == "__main__":
    unittest.main()
