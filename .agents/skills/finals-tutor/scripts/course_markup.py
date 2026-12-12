"""Read static HTML and EPUB chapters without rendering or following links."""

from html import escape
from html.parser import HTMLParser
import re


BLOCKS = set("p div section article aside blockquote h1 h2 h3 h4 h5 h6 li dt dd pre br hr tr caption figcaption".split())
VOID = set("area base br col embed hr img input link meta param source track wbr".split())
VISUALS = {"img", "image", "mglyph", "svg", "canvas", "object", "embed", "iframe", "video", "audio"}
TEX_ENCODING = re.compile(r"(?:[\w+-]+/)?(?:x-)?(?:la)?tex", re.I)
MATH_ATTRIBUTES = {"open", "close", "separators", "linethickness", "mathvariant", "notation",
                   "accent", "accentunder", "bevelled", "encoding"}


def _review_kind(tag, attrs):
    """Use explicit markup and inline declarations only, without evaluating stylesheets."""
    if "hidden" in attrs:
        return "hidden"
    styles = {}
    priorities = set()
    for declaration in (attrs.get("style") or "").casefold().split(";"):
        name, _, value = declaration.partition(":")
        name = name.strip()
        if name not in {"display", "visibility", "text-decoration", "text-decoration-line"}:
            continue
        value, _, priority = value.partition("!")
        if priority.strip() == "important":
            priorities.add(name)
        elif name in priorities:
            continue
        styles[name] = value.strip()
    if styles.get("display") == "none" or styles.get("visibility") in {"hidden", "collapse"}:
        return "hidden"
    if tag in {"del", "s", "strike"} or any("line-through" in styles.get(key, "").split()
                                            for key in ("text-decoration", "text-decoration-line")):
        return "strikethrough"
    return None


class _Lecture(HTMLParser):
    def __init__(self, prefix, *, separate_edits=True):
        super().__init__()
        self.prefix = prefix
        self.items = []
        self.parts = []
        self.paragraph = 0
        self.edits = []
        self.separate_edits = separate_edits
        self.marked = None
        self.edit_line = None
        self.skip = None
        self.nested = 0
        self.pre = False
        self.math = None
        self.annotation = None
        self.fallback_line = None
        self.visual_line = None

    def _append(self, text, line=None):
        if not self.parts:
            if isinstance(text, str) and not text.strip():
                return
            self.line = line or self.getpos()[0]
        self.parts.append(text)

    def _flush(self):
        # Keep missing inline figures from joining unrelated expressions. A
        # placeholder by itself is not evidence that this chapter was readable.
        visible = any(isinstance(part, str) and part.strip() for part in self.parts)
        if visible or self.edits:
            self.paragraph += 1
            locator = f"{self.prefix}第 {self.paragraph} 段"
            if visible:
                text = "".join(part["marker"] if isinstance(part, dict) else part or "[图像待核对]"
                               for part in self.parts).strip()
                item = {"locator": f"{locator}（第 {self.line} 行）", "text": text}
                if any(edit.get("hidden") for edit in self.edits):
                    item["check_visual"] = True
                if any(edit["type"] == "strikethrough" for edit in self.edits):
                    item["has_strike"] = True
                self.items.append(item)
            for edit in self.edits:
                edit["locator"] = f"{locator} · {edit['locator']}"
                self.items.append(edit)
        self.edits.clear()
        self.parts.clear()

    def _finish_edit(self):
        # Reuse the ordinary text and math parser inside the marked subtree.
        # All descendants share its review status, including nested deleted spans.
        child, self.marked = self.marked, None
        child._flush()
        line = self.marked_line
        if child.visual_line:
            self.visual_line = self.visual_line or line
        text = "\n".join(row["text"] for row in child.items)
        if text or child.visual_line:
            self.edit_line = self.edit_line or line
            hidden = self.marked_kind == "hidden"
            label = f"{'隐藏' if hidden else '划去'} {len(self.edits) + 1}"
            edit = {"locator": f"{label}（第 {line} 行）", "text": text or "[图像待核对]",
                    "type": self.marked_kind, "review_only": True, "marker": f"【{label}】"}
            if hidden:
                edit["hidden"] = True
            self.edits.append(edit)
            if self.math is not None:
                self.math.append(f"<mtext>{edit['marker']}</mtext>")
                if self.annotation is not None:
                    self.annotation.append(edit["marker"])
            else:
                self._append(edit, line)
        if self.marked_tag in BLOCKS:
            self._flush()

    def handle_starttag(self, tag, attrs):
        # EPUB XHTML often uses explicit prefixes, e.g. m:math and svg:svg.
        tag = tag.rsplit(":", 1)[-1]
        if self.skip:
            if tag == self.skip:
                self.nested += 1
            return
        attrs = dict(attrs)
        if self.separate_edits and self.marked is None and (kind := _review_kind(tag, attrs)):
            if tag in BLOCKS:
                self._flush()
            self.marked = _Lecture("", separate_edits=False)
            self.marked_tag = tag
            self.marked_kind = kind
            self.marked_line = self.getpos()[0]
            self.marked_depth = 0
        if self.marked is not None:
            if tag == self.marked_tag:
                self.marked_depth += 1
            self.marked.handle_starttag(tag, attrs)
            if self.marked_tag in VOID:
                self._finish_edit()
            return
        if tag == "script" and (attrs.get("type") or "").partition(";")[0].strip().lower() == "math/tex":
            self._append("$")
        elif tag in {"script", "style", "title", "template", "noscript"}:
            self.skip = tag
        elif tag in VISUALS:
            self.visual_line = self.visual_line or self.getpos()[0]
            label = attrs.get("alt") or attrs.get("aria-label")
            caption = f"[图注：{label}]" if label else None
            if self.math is None:
                self._append(caption)
            else:
                self.math.append(f"<mtext>{escape(caption or '[图像待核对]')}</mtext>")
            if tag in {"svg", "iframe", "canvas", "object"}:
                self.skip = tag
        elif tag == "math":
            alt = (attrs.get("alttext") or "").strip()
            self.math = [f'<math alttext="{escape(alt)}">' if alt else "<math>"]
            self.math_line = self.getpos()[0]
            self.tex = ""
            self.annotation = None
        elif self.math is not None:
            encoding = (attrs.get("encoding") or "").partition(";")[0].strip()
            if tag == "annotation" and TEX_ENCODING.fullmatch(encoding):
                self.annotation = []
            properties = "".join(f' {key}="{escape(value)}"' for key, value in attrs.items()
                                 if key in MATH_ATTRIBUTES and value is not None)
            self.math.append(f"<{tag}{properties}>")
        elif tag in BLOCKS:
            self._flush()
            if tag == "pre":
                self.pre = True
        elif tag in {"th", "td"} and self.parts:
            self._append(" | ")
        elif tag in {"sup", "sub"}:
            self._append("^{" if tag == "sup" else "_{")

    def handle_endtag(self, tag):
        tag = tag.rsplit(":", 1)[-1]
        if self.marked is not None:
            self.marked.handle_endtag(tag)
            if tag == self.marked_tag:
                self.marked_depth -= 1
                if not self.marked_depth:
                    self._finish_edit()
        elif self.skip:
            if self.skip == tag:
                if self.nested:
                    self.nested -= 1
                else:
                    self.skip = None
        elif self.math is not None:
            self.math.append(f"</{tag}>")
            if tag == "annotation" and self.annotation is not None:
                self.tex = self.tex or "".join(self.annotation).strip()
                self.annotation = None
            elif tag == "math":
                if not self.tex:
                    self.fallback_line = self.fallback_line or self.math_line
                self._append("$" + self.tex + "$" if self.tex else "".join(self.math), self.math_line)
                self.math = None
        elif tag in BLOCKS:
            self._flush()
            if tag == "pre":
                self.pre = False
        elif tag == "script":
            self._append("$")
        elif tag in {"sup", "sub"}:
            self._append("}")

    def handle_data(self, data):
        if self.marked is not None:
            self.marked.handle_data(data)
            return
        if self.skip:
            return
        if self.math is not None:
            self.math.append(escape(data, quote=False))
            if self.annotation is not None:
                self.annotation.append(data)
        else:
            self._append(data if self.pre else re.sub(r"\s+", " ", data))

    def unknown_decl(self, data):
        # In XHTML a TeX annotation may put literal comparisons inside CDATA.
        if self.marked is not None:
            self.marked.unknown_decl(data)
        elif self.math is not None and data.startswith("CDATA["):
            self.handle_data(data[6:])


def extract_html(text, items, warnings, prefix=""):
    parser = _Lecture(prefix)
    try:
        parser.feed(text)
        parser.close()
    except AssertionError as exc:
        raise ValueError(f"{prefix}HTML 标记损坏。") from exc
    if parser.math is not None or parser.skip or parser.marked is not None:
        warnings.append(f"{prefix}存在未闭合的标记，部分内容可能缺失。")
    if parser.marked is not None:
        parser._finish_edit()
    parser._flush()
    items.extend(parser.items)
    if parser.edit_line:
        warnings.append(f"{prefix}第 {parser.edit_line} 行起含隐藏或划去的内容，仅供核对，不能据此确定考试范围。")
    if parser.fallback_line:
        warnings.append(f"{prefix}第 {parser.fallback_line} 行起有公式缺少 TeX 注释，"
                        "仅保留替代文字或 MathML 结构，请对照原文核对公式。")
    if parser.visual_line:
        warnings.append(f"{prefix}第 {parser.visual_line} 行起含图片或嵌入内容，仅保留静态文字，请核对原图。")
