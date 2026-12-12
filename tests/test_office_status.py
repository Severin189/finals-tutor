from base64 import b64decode
from pathlib import Path
import sys
import tempfile
import unittest
from zipfile import ZipFile


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".agents/skills/finals-tutor/scripts"))
from documents import extract_document
from intake import import_file
from read_evidence import needs_review, overview


class OfficeStatusTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def package(self, name, parts):
        path = self.root / name
        with ZipFile(path, "w") as archive:
            for part, content in parts.items():
                archive.writestr(part, content)
        return path

    def word(self, body, parts=None):
        document = f'<w:document xmlns:w="urn:word"><w:body>{body}</w:body></w:document>'
        return extract_document(self.package("通知.docx", {"word/document.xml": document, **(parts or {})}))

    def test_single_and_double_strikes_are_separate_and_cannot_join_neighbors(self):
        result = self.word("""
            <w:p><w:r><w:t>第 4 章</w:t></w:r>
                <w:r><w:rPr><w:strike/></w:rPr><w:t>不</w:t></w:r>
                <w:r><w:t>考</w:t></w:r></w:p>
            <w:p><w:r><w:rPr><w:dstrike w:val="true"/></w:rPr><w:t>证明</w:t></w:r>
                <w:r><w:rPr><w:dstrike/><w:b/></w:rPr><w:t>必考</w:t></w:r></w:p>
            <w:tbl><w:tr><w:tc><w:p><w:hyperlink>
                <w:r><w:rPr><w:strike w:val="1"/></w:rPr><w:t>旧要求</w:t></w:r>
                </w:hyperlink></w:p></w:tc><w:tc><w:p><w:r><w:t>新要求</w:t></w:r></w:p></w:tc>
            </w:tr></w:tbl>""")
        rows = result["items"]
        visible = [row for row in rows if not row.get("review_only")]
        self.assertEqual([row["text"] for row in visible], ["第 4 章【划去 1】考", "【划去 1】 | 新要求"])
        self.assertTrue(all(row["has_strike"] for row in visible))
        struck = [row for row in rows if row.get("type") == "strikethrough"]
        self.assertEqual([(row["text"], row["strike"]) for row in struck],
                         [("不", "single"), ("证明必考", "double"), ("旧要求", "single")])
        self.assertIn("正文表格 1", struck[2]["locator"])
        self.assertTrue(all(needs_review(row) for row in rows))
        self.assertTrue(any("删除线" in warning for warning in result["warnings"]))

    def test_disabled_or_superseded_formatting_and_deleted_revisions(self):
        result = self.word("""
            <w:p><w:r><w:rPr><w:strike w:val="0"/><w:dstrike w:val="off"/></w:rPr><w:t>仍</w:t></w:r>
              <w:r><w:rPr><w:strike w:val="false"/></w:rPr><w:t>有效</w:t></w:r>
              <w:r><w:rPr><w:rPrChange><w:rPr><w:dstrike/></w:rPr></w:rPrChange></w:rPr><w:t>。</w:t></w:r>
              <w:del><w:r><w:rPr><w:strike/></w:rPr><w:t>修订删除</w:t></w:r></w:del></w:p>""")
        self.assertEqual(result["items"], [{"locator": "正文段落 1", "text": "仍有效。"}])
        self.assertFalse(result["warnings"])

    def test_character_and_paragraph_styles_respect_direct_overrides(self):
        result = self.word("""
            <w:p><w:pPr><w:pStyle w:val="old"/></w:pPr>
                <w:r><w:t>旧版</w:t></w:r>
                <w:r><w:rPr><w:dstrike w:val="false"/></w:rPr><w:t>恢复</w:t></w:r></w:p>
            <w:p><w:r><w:rPr><w:rStyle w:val="derived"/></w:rPr><w:t>旧题</w:t></w:r>
                <w:r><w:rPr><w:rStyle w:val="derived"/><w:strike w:val="0"/></w:rPr><w:t>新版</w:t></w:r></w:p>""", {
                "word/styles.xml": """<w:styles xmlns:w="urn:word">
                    <w:style w:type="paragraph" w:styleId="old"><w:rPr><w:dstrike/></w:rPr></w:style>
                    <w:style w:type="character" w:styleId="derived"><w:basedOn w:val="cross"/></w:style>
                    <w:style w:type="character" w:styleId="cross"><w:rPr><w:strike/></w:rPr></w:style>
                    </w:styles>"""})
        self.assertEqual([(r["text"], r.get("strike")) for r in result["items"]],
                         [("【划去 1】恢复", None), ("旧版", "double"), ("【划去 1】新版", None), ("旧题", "single")])

    def test_comments_use_relationship_and_id_not_file_order(self):
        result = self.word("""
            <w:p><w:r><w:t>引言</w:t></w:r><w:commentRangeStart w:id="8"/>
                <w:r><w:t>定理</w:t></w:r></w:p>
            <w:p><w:r><w:t>的推导</w:t></w:r><w:commentRangeEnd w:id="8"/>
                <w:r><w:commentReference w:id="8"/></w:r><w:r><w:t>结束</w:t></w:r></w:p>
            <w:p><w:r><w:t>例题</w:t></w:r><w:r><w:commentReference w:id="3"/></w:r></w:p>""", {
                "word/_rels/document.xml.rels": """<Relationships>
                    <Relationship Id="c" Type="urn:office/comments" Target="custom/notes.xml"/></Relationships>""",
                "word/custom/notes.xml": """<w:comments xmlns:w="urn:word">
                    <w:comment w:id="3"><w:p><w:r><w:t>选做</w:t></w:r></w:p></w:comment>
                    <w:comment w:id="8"><w:p><w:r><w:t>只看结论</w:t></w:r></w:p></w:comment>
                    <w:comment w:id="1"><w:p><w:r><w:t>无对应文字</w:t></w:r></w:p></w:comment>
                    </w:comments>"""})
        comments = {row["comment_id"]: row for row in result["items"] if row.get("type") == "comment"}
        self.assertEqual(comments["3"]["anchor_locator"], "正文段落 3")
        self.assertNotIn("anchor_text", comments["3"])
        self.assertEqual(comments["8"]["text"], "只看结论")
        self.assertEqual(comments["8"]["anchor_locator"], "正文段落 1 至 正文段落 2")
        self.assertEqual(comments["8"]["anchor_text"], "定理\n的推导")
        self.assertNotIn("anchor_locator", comments["1"])
        self.assertTrue(all(row["review_only"] and needs_review(row) for row in comments.values()))
        self.assertEqual([row["text"] for row in overview({}, result["items"])["samples"]],
                         ["引言定理", "的推导结束", "例题"])

    def test_missing_or_damaged_comments_do_not_discard_the_body(self):
        for parts in ({}, {"word/comments.xml": "<broken>"}):
            with self.subTest(parts=parts):
                result = self.word('<w:p><w:r><w:t>保留</w:t><w:commentReference w:id="1"/></w:r></w:p>', parts)
                self.assertEqual(result["items"], [{"locator": "正文段落 1", "text": "保留"}])
                self.assertTrue(any("批注" in warning for warning in result["warnings"]))

    def test_overlapping_comments_distinguish_struck_anchor_and_cap_long_excerpts(self):
        body = """
            <w:commentRangeStart w:id="1"/>
            <w:p><w:commentRangeStart w:id="2"/>
                <w:r><w:rPr><w:strike/></w:rPr><w:t>旧考点</w:t></w:r>
                <w:commentRangeEnd w:id="2"/></w:p>"""
        body += "<w:p><w:r><w:t>例题</w:t></w:r></w:p>" * 150
        body += '<w:commentRangeEnd w:id="1"/>'
        result = self.word(body, {"word/comments.xml": """
            <w:comments xmlns:w="urn:word">
                <w:comment w:id="1"><w:p><w:r><w:t>本章需修订</w:t></w:r></w:p></w:comment>
                <w:comment w:id="2"><w:p><w:r><w:t>去掉</w:t></w:r></w:p></w:comment>
            </w:comments>"""})
        chapter, topic = [row for row in result["items"] if row.get("type") == "comment"]
        self.assertEqual(chapter["anchor_locator"], "正文段落 1 至 正文段落 151")
        self.assertEqual(len(chapter["anchor_text"]), 321)
        self.assertTrue(chapter["anchor_text"].endswith("…"))
        self.assertEqual(topic["anchor_locator"], "正文段落 1")
        self.assertIn("划去", topic["anchor_text"])
        self.assertIn("旧考点", topic["anchor_text"])
        self.assertNotIn("例题", topic["anchor_text"])

    def test_hidden_pages_keep_order_and_status_for_notes_and_shared_images(self):
        parts = {
            "ppt/presentation.xml": """<presentation xmlns:r="urn:rel"><sldIdLst>
                <sldId r:id="b"/><sldId r:id="a"/><sldId r:id="c"/></sldIdLst></presentation>""",
            "ppt/_rels/presentation.xml.rels": """<Relationships>
                <Relationship Id="a" Type="slide" Target="slides/slide1.xml"/>
                <Relationship Id="b" Type="slide" Target="slides/slide2.xml"/>
                <Relationship Id="c" Type="slide" Target="slides/slide3.xml"/></Relationships>""",
            "ppt/media/shared.png": b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42m"
                                              "Nk+A8AAQUBAScY42YAAAAASUVORK5CYII=")}
        for n, show in enumerate(("1", "0", "false"), 1):
            parts[f"ppt/slides/slide{n}.xml"] = f"""<sld xmlns:r="urn:rel" show="{show}"><cSld><spTree>
                <sp><txBody><p><r><t>内容{n}</t></r></p></txBody></sp>
                <pic><blip r:embed="fig"/></pic></spTree></cSld></sld>"""
            parts[f"ppt/slides/_rels/slide{n}.xml.rels"] = f"""<Relationships>
                <Relationship Id="note" Type="notesSlide" Target="../notesSlides/n{n}.xml"/>
                <Relationship Id="fig" Type="image" Target="../media/shared.png"/></Relationships>"""
            parts[f"ppt/notesSlides/n{n}.xml"] = f"""<notes><cSld><spTree>
                <sp><ph type="sldNum"/><txBody><p><r><t>页码</t></r></p></txBody></sp>
                <sp><ph type="body"/><txBody><p><r><t>备注{n}</t></r></p></txBody></sp>
                </spTree></cSld></notes>"""
        rows = import_file(self.package("课件.pptx", parts), self.root / "assets")["items"]
        self.assertEqual([row["text"] for row in rows if row["text"]],
                         ["内容2", "备注2", "内容1", "备注1", "内容3", "备注3"])
        self.assertEqual([row["text"] for row in rows if row.get("type") == "notes"], ["备注2", "备注1", "备注3"])
        self.assertEqual(sum(row.get("type") == "image" for row in rows), 3)
        self.assertEqual(sum(needs_review(row) for row in rows), 6)
        for row in rows:
            hidden = not row["locator"].startswith("第 2 页幻灯片")
            self.assertEqual(hidden, "隐藏" in row["locator"])
            self.assertEqual(hidden, row.get("hidden", False))
            self.assertEqual(hidden, row.get("review_only", False))
        self.assertEqual([row["text"] for row in overview({}, rows)["samples"]], ["内容1", "备注1"])


if __name__ == "__main__":
    unittest.main()
