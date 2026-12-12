"""Extract course material with stable source locations and visual-review hints."""

from __future__ import annotations

import codecs
import csv
import json
import math
import posixpath
import re
import zlib
from io import StringIO
from pathlib import Path
from urllib.parse import unquote
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile

from course_markup import extract_html


FORMATS = {".pdf": "pdf", ".docx": "docx", ".pptx": "pptx", ".txt": "txt",
           ".md": "md", ".markdown": "md", ".srt": "srt", ".vtt": "vtt",
           ".html": "html", ".htm": "html", ".tex": "tex", ".epub": "epub", ".csv": "csv", ".xlsx": "xlsx",
           ".py": "code", ".c": "code", ".h": "code", ".cpp": "code", ".hpp": "code", ".java": "code"}
WORD_WRAPPERS = {"customXml", "ins", "moveTo", "sdt", "sdtContent"}
COMMENT_MARKS = {"commentRangeStart", "commentRangeEnd", "commentReference"}
VISUAL_WORD = {"drawing", "pict", "object", "sym", "AlternateContent"}
VISUAL_SLIDE = {"pic", "cxnSp", "graphicFrame", "oleObj", "AlternateContent"}
MATH_FUNCTIONS = {"sin", "cos", "tan", "cot", "sec", "csc", "log", "ln", "exp", "lim", "max", "min"}
SRT_TIME = r"\d{2,}:[0-5]\d:[0-5]\d,\d{3}"
VTT_TIME = r"(?:\d{2,}:)?[0-5]\d:[0-5]\d\.\d{3}"
CAPTION_TIMING = {
    "srt": re.compile(rf"^\s*({SRT_TIME})\s+-->\s+({SRT_TIME})(?:\s+.*)?$"),
    "vtt": re.compile(rf"^\s*({VTT_TIME})\s+-->\s+({VTT_TIME})(?:\s+.*)?$"),
}
DocumentItem = dict[str, str | int]


def read_bcc(path):
    """Read creator-exported Bilibili subtitle JSON without contacting the site."""
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict) or not isinstance(data.get("body"), list):
        raise ValueError("字幕 JSON 应含 BCC 格式的 body 数组。")
    items = []
    warnings = []
    for index, row in enumerate(data["body"], 1):
        content = row.get("content") if isinstance(row, dict) else None
        if not isinstance(content, str) or not content.strip():
            warnings.append(f"第 {index} 条字幕缺少有效文字。")
            continue
        try:
            start, end = float(row["from"]), float(row["to"])
            if not math.isfinite(start) or not math.isfinite(end) or not 0 <= start < end:
                raise ValueError
            start_ms, end_ms = round(start * 1000), round(end * 1000)
            if start_ms >= end_ms:
                raise ValueError
        except (KeyError, TypeError, ValueError, OverflowError):
            warnings.append(f"第 {index} 条字幕时间无效，已保留原文供核对。")
            items.append({"locator": f"第 {index} 条字幕", "text": content.strip(), "review_only": True})
            continue
        items.append({"locator": f"{start:g}–{end:g} 秒", "text": content.strip(),
                      "start_ms": start_ms, "end_ms": end_ms})
    return {"kind": "bcc", "items": items, "warnings": warnings}


def extract_document(path: Path) -> dict:
    """Return kind, locator-tagged text items, and warnings for a local source."""
    path = Path(path)
    if path.suffix.lower() in {".bcc", ".json"}:
        return read_bcc(path)
    kind = FORMATS.get(path.suffix.lower())
    if kind is None:
        raise ValueError(f"不支持的资料格式 {path.suffix or '（无扩展名）'}：{path.name}")

    items: list[DocumentItem] = []
    warnings: list[str] = []
    result = {"kind": kind, "items": items, "warnings": warnings}
    try:
        if kind == "pdf":
            result["unreadable_pages"], result["visual_pages"] = _extract_pdf(path, items, warnings)
        elif kind in {"docx", "pptx", "epub", "xlsx"}:
            reader = _TextArchive if kind in {"xlsx", "epub"} else ZipFile
            with reader(path) as archive:
                parser = {"docx": _extract_docx, "pptx": _extract_pptx,
                          "epub": _extract_epub, "xlsx": _extract_xlsx}[kind]
                parser(archive, items, warnings)
        else:
            text = _read_text(path, warnings)
            if kind in CAPTION_TIMING:
                _extract_captions(text, kind, items, warnings)
            elif kind == "html":
                extract_html(text, items, warnings)
            elif kind == "csv":
                _extract_csv(text, items)
            elif kind in {"code", "tex"}:
                _extract_code(text, items)
                if kind == "tex" and re.search(r"\\(?:(?:includegraphics|include|input)\b|begin\{tikzpicture\})", text):
                    warnings.append("TeX 仅保留源文，未编译、读取外部文件或渲染插图，请核对相关内容。")
            else:
                for first, lines in _blocks(text):
                    _add_item(items, _line_range(first, len(lines)), "\n".join(lines))
    except (OSError, BadZipFile, ET.ParseError, LookupError, UnicodeError, csv.Error, zlib.error, EOFError) as exc:
        raise ValueError(f"无法读取 {kind.upper()} 文件 {path.name}：{exc}") from exc

    if not items:
        warnings.append(f"{path.name} 没有可提取的非空文本。")
    return result


def _name(name: str) -> str:
    return name.rsplit("}", 1)[-1]


def _children(element: ET.Element, name: str) -> list[ET.Element]:
    return [child for child in element if _name(child.tag) == name]


def _attr(element: ET.Element, name: str, default: str = "") -> str:
    return next((value for key, value in element.attrib.items() if _name(key) == name), default)


def _add_item(items: list[DocumentItem], locator: str, text: str, **metadata: str | int) -> None:
    if text.strip():
        items.append({"locator": locator, "text": text.strip(), **metadata})


def _extract_pdf(path: Path, items: list[DocumentItem], warnings: list[str]) -> tuple[list[int], list[int]]:
    try:
        from pypdf import PdfReader
        from pypdf.errors import PyPdfError
    except ImportError as exc:
        raise ValueError("读取 PDF 需要安装 pypdf（python -m pip install pypdf）。") from exc

    unreadable = []
    visual = []
    try:
        with path.open("rb") as stream:
            if b"%PDF-" not in stream.read(1024):
                raise ValueError(f"无法读取 PDF 文件 {path.name}：未找到 PDF 文件头。")
            stream.seek(0)
            reader = PdfReader(stream)
            if reader.is_encrypted and not reader.decrypt(""):
                raise ValueError(f"PDF 已加密，需要先提供可读取的副本：{path.name}")
            if len(reader.pages):
                warnings.append("PDF 提取的是文本层。公式、图表、表格排版和分栏顺序应对照原页核对。")
            for index in range(len(reader.pages)):
                locator = f"第 {index + 1} 页"
                try:
                    page = reader.pages[index]
                    drawings = _PageDrawings(page)
                    text = page.extract_text(visitor_operand_before=drawings.before, visitor_operand_after=drawings.after)
                except Exception as exc:
                    warnings.append(f"{locator} 文本提取失败（{type(exc).__name__}：{exc}），请视觉核对。")
                    unreadable.append(index + 1)
                    continue
                _add_item(items, locator, text)
                if not text.strip():
                    warnings.append(f"{locator} 无可读文本层，可能为空白或扫描页，请视觉核对。")
                    unreadable.append(index + 1)
                    continue
                try:
                    if len("".join(text.split())) <= 64 and drawings.large_image():
                        visual.append(index + 1)
                        warnings.append(f"{locator} 文字很少且大部分内容可能在图片中，已保留文本层，请核对原页。")
                    elif drawings.failed:
                        warnings.append(f"{locator} 的视觉内容无法完整检测，请核对原页。")
                    elif drawings.graphics:
                        warnings.append(f"{locator} 含图像或绘图，视觉内容未进入文本，请核对原页。")
                except Exception:
                    warnings.append(f"{locator} 的视觉内容无法检测，请核对原页。")
    except PyPdfError as exc:
        raise ValueError(f"无法读取 PDF 文件 {path.name}：{exc}") from exc
    return unreadable, visual


class _PageDrawings:
    """Track painted images during text extraction, without decoding image data."""

    def __init__(self, page):
        self.page = page
        self.graphics = self.failed = False
        self.forms = []
        self.images = set()

    def before(self, operator, operands, cm, tm):
        if operator in {b"sh", b"S", b"s", b"f", b"F", b"f*", b"B", b"B*", b"b", b"b*"}:
            self.graphics = True
        if self.failed or operator not in {b"Do", b"INLINE IMAGE"}:
            return
        self.graphics = True
        try:
            from pypdf import Transformation

            # pypdf visits a Form's stream in its own coordinate system.
            resources, parent = self.forms[-1] if self.forms else (self.page["/Resources"], None)
            matrix = Transformation(tuple(cm))
            if parent is not None:
                matrix = matrix.transform(parent)
            if operator == b"Do":
                obj = resources["/XObject"][operands[0]]
                if obj["/Subtype"] == "/Form":
                    if "/Matrix" in obj:
                        matrix = Transformation(tuple(obj["/Matrix"])).transform(matrix)
                    if "/Resources" in obj:
                        resources = obj["/Resources"]
                self.forms.append((resources, matrix))
                if obj["/Subtype"] != "/Image":
                    return
            self.images.add(matrix.ctm)
        except Exception:
            # Broken drawing metadata must not invalidate readable text on this page.
            self.failed = True

    def after(self, operator, operands, cm, tm):
        if operator == b"Do" and self.forms:
            self.forms.pop()

    def large_image(self) -> bool:
        if not self.images:
            return False
        box = self.page.cropbox
        if box.width <= 0 or box.height <= 0:
            return False
        # Sample the union, so tiled scans count and repeated logos don't add up.
        # Inverse-transform each sample into the image's unit square. This estimates
        # placement, not opacity or arbitrary clipping paths.
        uncovered = {(float(box.left) + (i + 0.5) * float(box.width) / 10,
                      float(box.bottom) + (j + 0.5) * float(box.height) / 10)
                     for i in range(10) for j in range(10)}
        for a, b, c, d, e, f in self.images:
            det = a * d - b * c
            if det:
                uncovered -= {(x, y) for x, y in uncovered
                              if 0 <= ((x - e) * d - (y - f) * c) / det <= 1
                              and 0 <= ((y - f) * a - (x - e) * b) / det <= 1}
                if len(uncovered) <= 60:
                    return True
        return False


class _TextArchive(ZipFile):
    """Bound decompression of book and workbook text, excluding untouched illustrations."""

    remaining = 128 * 1024 * 1024

    def read(self, name, pwd=None):
        info = self.getinfo(name) if isinstance(name, str) else name
        if info.flag_bits & 1:
            raise ValueError(f"{info.filename} 已加密，需要先提供可读取的副本。")
        if info.file_size > 32 * 1024 * 1024 or info.file_size > self.remaining:
            raise ValueError("解压文本超过单文件 32 MiB 或累计 128 MiB，请拆分资料。")
        self.remaining -= info.file_size
        return super().read(info, pwd)


def _part(archive: ZipFile, filename: str) -> ET.Element:
    data = archive.read(filename)
    if b"<!ENTITY" in data.replace(b"\x00", b""):
        raise ValueError("无法读取含自定义 XML 实体的资料。")
    return ET.fromstring(data)


def _relationships(archive: ZipFile, part: str) -> dict[str, tuple[str, str]]:
    directory, filename = posixpath.split(part)
    relfile = posixpath.join(directory, "_rels", filename + ".rels")
    try:
        entries = _part(archive, relfile)
    except KeyError:
        return {}
    result = {}
    for entry in entries:
        if _attr(entry, "TargetMode") != "External":
            target = unquote(_attr(entry, "Target"))
            resolved = target.lstrip("/") if target.startswith("/") else posixpath.join(directory, target)
            result[_attr(entry, "Id")] = (_attr(entry, "Type").rsplit("/", 1)[-1], posixpath.normpath(resolved))
    return result


def _formula_property(element: ET.Element, name: str, default: str = "") -> str:
    for child in element:
        if _name(child.tag).endswith("Pr"):
            entries = _children(child, name)
            if entries:
                return _attr(entries[0], "val", default)
    return default


def _formula(element: ET.Element) -> str:
    """Approximate common Office Math constructs with readable LaTeX."""
    tag = _name(element.tag)

    def argument(name: str) -> str:
        return " ".join(_formula(child) for child in _children(element, name))

    if tag == "t":
        return element.text or ""
    if tag.endswith("Pr") or tag.endswith("PrChange"):
        return ""
    if tag == "f":
        return r"\frac" + f"{{{argument('num')}}}{{{argument('den')}}}"
    if tag in {"sSub", "sSup", "sSubSup", "sPre"}:
        base = argument("e")
        scripts = "".join(f"{mark}{{{argument(part)}}}" for part, mark in (("sub", "_"), ("sup", "^"))
                          if _children(element, part))
        return "{}" + scripts + "{" + base + "}" if tag == "sPre" else "{" + base + "}" + scripts
    if tag == "rad":
        degree = argument("deg")
        return r"\sqrt" + (f"[{degree}]" if degree else "") + "{" + argument("e") + "}"
    if tag == "nary":
        sign = _formula_property(element, "chr", "∫")
        symbols = {"∫": r"\int", "∑": r"\sum", "∏": r"\prod", "∪": r"\bigcup", "∩": r"\bigcap"}
        limits = "".join(f"{mark}{{{argument(part)}}}" for part, mark in (("sub", "_"), ("sup", "^"))
                         if argument(part))
        return symbols.get(sign, sign) + limits + " " + argument("e")
    if tag == "m":
        rows = [" & ".join(_formula(cell) for cell in _children(row, "e")) for row in _children(element, "mr")]
        return r"\begin{matrix}" + r" \\ ".join(rows) + r"\end{matrix}"
    if tag == "d":
        begin = _formula_property(element, "begChr", "(") or "."
        end = _formula_property(element, "endChr", ")") or "."
        separator = _formula_property(element, "sepChr", "|")
        base = separator.join(_formula(child) for child in _children(element, "e"))
        return r"\left" + begin.replace("{", r"\{") + base + r"\right" + end.replace("}", r"\}")
    if tag in {"limLow", "limUpp"}:
        mark = "_" if tag == "limLow" else "^"
        return "{" + argument("e") + "}" + mark + "{" + argument("lim") + "}"
    if tag == "func":
        function = argument("fName")
        return ("\\" + function if function in MATH_FUNCTIONS else function) + " " + argument("e")
    if tag == "eqArr":
        return r"\begin{aligned}" + r" \\ ".join(_formula(child) for child in _children(element, "e")) + r"\end{aligned}"
    return "".join(_formula(child) for child in element)


def _inline(element: ET.Element) -> str:
    tag = _name(element.tag)
    if tag in {"del", "moveFrom", "instrText"}:
        return ""
    if tag == "t":
        return element.text or ""
    if tag in {"oMath", "oMathPara"}:
        math = _formula(element)
        if math:
            return f"${math}$"
        return ""
    if tag in {"tab", "ptab"}:
        return "\t"
    if tag in {"br", "cr"}:
        return "\n"
    if tag == "noBreakHyphen":
        return "‑"
    if tag == "softHyphen":
        return "\u00ad"
    if tag == "AlternateContent":
        # The compatibility fallback can duplicate content contained in Choice.
        choice = next(iter(element), None)
        return _inline(choice) if choice is not None else ""
    return "".join(_inline(child) for child in element)


def _word_blocks(element: ET.Element, *, marks: bool = False):
    for child in element:
        tag = _name(child.tag)
        if tag in {"p", "tbl", "oMath", "oMathPara", "altChunk"} or (marks and tag in COMMENT_MARKS):
            yield child
        elif tag in WORD_WRAPPERS:
            yield from _word_blocks(child, marks=marks)


def _word_text(element: ET.Element) -> str:
    if _name(element.tag) != "tbl":
        return _inline(element)
    rows = []
    for row in _children(element, "tr"):
        cells = []
        for cell in _children(row, "tc"):
            cells.append(" / ".join(text for block in _word_blocks(cell) if (text := _word_text(block).strip())))
        rows.append(" | ".join(cells))
    return "\n".join(rows) if any(line.strip(" |") for line in rows) else ""


def _strike_properties(element: ET.Element) -> dict[str, bool]:
    # Only current run properties count. rPrChange can contain obsolete formatting.
    values = {}
    for name, kind in (("dstrike", "double"), ("strike", "single")):
        prop = element.find(f"{{*}}rPr/{{*}}{name}")
        if prop is not None:
            values[kind] = _attr(prop, "val").strip().lower() not in {"0", "false", "off", "no"}
    return values


def _style_id(node: ET.Element, path: str) -> str:
    ref = node.find(path)
    return _attr(ref, "val") if ref is not None else ""


def _strike_styles(archive: ZipFile, relations, warnings: list[str]) -> dict[str, dict[str, bool]]:
    name = next((target for kind, target in relations if kind == "styles"), "word/styles.xml")
    if name not in archive.namelist():
        return {}
    try:
        root = _part(archive, name)
    except (KeyError, ValueError, ET.ParseError, BadZipFile) as exc:
        warnings.append(f"Word 样式读取失败（{exc}），请核对原件中的删除线。")
        return {}
    if not any(_name(node.tag) in {"strike", "dstrike"} for node in root.iter()):
        return {}
    styles = {_attr(style, "styleId"): style for style in _children(root, "style")
              if _attr(style, "styleId") and _attr(style, "type") in {"character", "paragraph", ""}}
    resolved = {}
    for key in styles:
        # Resolve each basedOn chain once. A malformed cycle must not loop forever.
        chain = {}
        while key in styles and key not in resolved and key not in chain:
            chain[key] = styles[key]
            key = _style_id(styles[key], "{*}basedOn")
        props = resolved.get(key, {})
        for style_id, style in reversed(chain.items()):
            props = props | _strike_properties(style)
            resolved[style_id] = props
            if _attr(style, "type") == "paragraph" and _attr(style, "default") in {"1", "true", "on"}:
                resolved[""] = props
    return resolved


def _word_marks(block: ET.Element, locator: str, anchors: dict, active: set[str], styles: dict) -> list[DocumentItem]:
    """Record comment ranges and replace struck runs in this in-memory block before flattening."""
    struck: list[DocumentItem] = []

    def capture(text: str) -> None:
        for key in active:
            anchor = anchors[key]
            excerpt = anchor.get("text", "")
            separator = ""
            if locator and locator != anchor.get("last"):
                anchor.setdefault("first", locator)
                anchor["last"] = locator
                if excerpt:
                    separator = "\n"
            # Keep excerpts bounded even when a comment covers an entire chapter.
            if len(excerpt) <= 320:
                value = excerpt + separator + text[:321]
                anchor["text"] = value if len(value) <= 320 else value[:320] + "…"

    def visit(node: ET.Element, paragraph: str = "", previous: str | None = None) -> str | None:
        tag = _name(node.tag)
        if tag in {"del", "moveFrom", "instrText", "rPr", "pPr"}:
            return
        if tag in COMMENT_MARKS:
            key = _attr(node, "id")
            anchor = anchors.setdefault(key, {})
            if locator:
                anchor.setdefault("first", locator)
            if tag == "commentRangeStart":
                active.add(key)
            else:
                active.discard(key)
            return
        if tag == "p" and styles:
            paragraph = _style_id(node, "{*}pPr/{*}pStyle")
        kind = ""
        if tag == "r":
            props = styles.get(paragraph, {})
            if styles and (style := _style_id(node, "{*}rPr/{*}rStyle")):
                props = props | styles.get(style, {})
            props = props | _strike_properties(node)
            kind = "double" if props.get("double") else "single" if props.get("single") else ""
        if kind and (text := _inline(node)):
            # Word often splits one phrase into adjacent runs when the font changes.
            if previous == kind:
                struck[-1]["text"] += text
                marker = ""
            else:
                number = len(struck) + 1
                label = "双删除线" if kind == "double" else "删除线"
                struck.append({"locator": f"{locator} · 划去 {number}（{label}）", "text": text,
                               "type": "strikethrough", "strike": kind, "review_only": True})
                marker = f"【划去 {number}】"
            if active:
                capture(f"【已划去「{text}」】")
            for child in node:
                if _name(child.tag) in COMMENT_MARKS:
                    visit(child)
            # A missing negation must not silently join its neighbors into a new instruction.
            node.clear()
            node.tag = "t"
            node.text = marker
            return kind
        if active and tag in {"t", "br", "tab", "cr", "ptab", "noBreakHyphen", "softHyphen"}:
            capture(_inline(node))
        previous = None
        for child in node:
            previous = visit(child, paragraph, previous)
            if tag == "AlternateContent":
                break

    visit(block)
    return struck


def _extract_word_blocks(root: ET.Element, prefix: str, items: list[DocumentItem], warnings: list[str],
                         anchors: dict, styles: dict, **metadata: str | int) -> None:
    counters: dict[str, int] = {}
    active: set[str] = set()
    labels = {"p": "段落", "tbl": "表格", "oMath": "公式", "oMathPara": "公式", "altChunk": "嵌入内容"}
    for block in _word_blocks(root, marks=True):
        if _name(block.tag) in COMMENT_MARKS:
            _word_marks(block, "", anchors, active, styles)
            continue
        label = labels[_name(block.tag)]
        counters[label] = counters.get(label, 0) + 1
        locator = f"{prefix}{label} {counters[label]}"
        tags = {_name(node.tag) for node in block.iter()}
        struck = []
        if styles or active or tags & (COMMENT_MARKS | {"strike", "dstrike"}):
            struck = _word_marks(block, locator, anchors, active, styles)
        text = _word_text(block)
        if struck:
            if re.sub(r"【划去 \d+】", "", text).strip(" \n\t/|"):
                _add_item(items, locator, text, has_strike=True, **metadata)
            items.extend(struck)
            warnings.append(f"{locator} 含删除线。划去的字句仅供核对，不能据此确定考试范围。")
        else:
            _add_item(items, locator, text, **metadata)
        if tags & VISUAL_WORD or "altChunk" in tags:
            warnings.append(f"{locator} 含图形、特殊符号或嵌入内容，请核对原文中的视觉信息。")
        if tags & {"oMath", "oMathPara"}:
            warnings.append(f"{locator} 的 Office 公式已尽量转为 LaTeX，请核对符号和结构。")


def _extract_docx(archive: ZipFile, items: list[DocumentItem], warnings: list[str]) -> None:
    part = next((target for kind, target in _relationships(archive, "").values() if kind == "officeDocument"),
                "word/document.xml")
    bodies = _children(_part(archive, part), "body")
    if not bodies:
        raise ValueError("DOCX 文件缺少正文结构。")
    anchors = {}
    relations = dict.fromkeys(_relationships(archive, part).values())
    styles = _strike_styles(archive, relations, warnings)
    _extract_word_blocks(bodies[0], "正文", items, warnings, anchors, styles)

    labels = {"header": "页眉", "footer": "页脚", "footnotes": "脚注", "endnotes": "尾注"}
    counts: dict[str, int] = {}
    for kind, target in relations:
        if kind not in labels:
            continue
        counts[kind] = counts.get(kind, 0) + 1
        root = _part(archive, target)
        if kind in {"footnotes", "endnotes"}:
            for note in root:
                if _attr(note, "type", "normal") == "normal":
                    _extract_word_blocks(note, f"{labels[kind]} {_attr(note, 'id')} · ", items, warnings, anchors, styles)
        else:
            _extract_word_blocks(root, f"{labels[kind]} {counts[kind]} · ", items, warnings, anchors, styles)

    comments = next((name for kind, name in relations if kind == "comments"), "word/comments.xml")
    if comments in archive.namelist():
        try:
            root = _part(archive, comments)
        except (KeyError, ValueError, ET.ParseError, BadZipFile) as exc:
            warnings.append(f"Word 批注读取失败（{exc}），请核对原文件。")
            return
        warnings.append("Word 批注单独保留。请结合批注对应的原文核实其适用范围。")
        for comment in _children(root, "comment"):
            key = _attr(comment, "id")
            anchor = anchors.pop(key, {})
            metadata: DocumentItem = {"type": "comment", "comment_id": key, "review_only": True}
            if first := anchor.get("first"):
                last = anchor.get("last", first)
                metadata["anchor_locator"] = first if first == last else f"{first} 至 {last}"
                if excerpt := anchor.get("text", "").strip():
                    metadata["anchor_text"] = excerpt
            else:
                warnings.append(f"批注 {key} 无法确定对应位置，请核对原文件。")
            _extract_word_blocks(comment, f"批注 {key} · ", items, warnings, {}, styles, **metadata)
    if anchors:
        warnings.append(f"有 {len(anchors)} 条批注引用未读到对应的批注内容，请核对原文件。")


def _extract_epub(archive: ZipFile, items: list[DocumentItem], warnings: list[str]) -> None:
    container = _part(archive, "META-INF/container.xml")
    package = next((_attr(node, "full-path") for node in container.iter() if _name(node.tag) == "rootfile"), "")
    if not package:
        raise ValueError("EPUB 缺少内容目录。")
    root = _part(archive, package)
    manifest = {node.get("id"): node for node in root.findall("{*}manifest/{*}item")}
    spine = root.findall("{*}spine/{*}itemref")
    if not spine:
        raise ValueError("EPUB 缺少正文阅读顺序。")
    seen = set()
    for index, entry in enumerate(spine, 1):
        label = f"EPUB 第 {index} 节"
        part = manifest.get(entry.get("idref"))
        if part is None or part.get("media-type") not in {"application/xhtml+xml", "text/html"}:
            warnings.append(f"{label} 缺失或并非 HTML 正文，请核对原书中的图文。")
            continue
        href = unquote(part.get("href", "").split("#")[0].split("?")[0])
        name = posixpath.normpath(posixpath.join(posixpath.dirname(package), href))
        if not href or ":" in href or name.startswith(("/", "../")) or "\\" in name:
            warnings.append(f"{label} 的地址超出书内范围，已跳过。")
            continue
        if name in seen:
            continue
        seen.add(name)
        try:
            text = _decode_text(archive.read(name), name, warnings)
            extract_html(text, items, warnings, f"{label}（{name}）· ")
        except (ValueError, KeyError, BadZipFile, zlib.error) as exc:
            warnings.append(f"{label}（{name}）提取失败：{exc}")


def _extract_csv(text: str, items: list[DocumentItem]) -> None:
    # Parse quote boundaries, but retain the original fields, empty columns and precision.
    lines = StringIO(text, newline="").readlines()
    reader = csv.reader(lines, strict=True)
    first = 1
    for row in reader:
        if any(field.strip() for field in row):
            items.append({"locator": _line_range(first, reader.line_num - first + 1),
                          "text": "".join(lines[first - 1:reader.line_num]).rstrip("\r\n")})
        first = reader.line_num + 1


def _rich_text(element: ET.Element) -> str:
    # Exclude phonetic guides attached to Chinese/Japanese cell text.
    return "".join(node.text or "" for child in element if _name(child.tag) in {"t", "r"}
                   for node in child.iter() if _name(node.tag) == "t")


def _cell_value(cell: ET.Element, strings: list[str]) -> str:
    value = cell.findtext("{*}v", "")
    kind = cell.get("t")
    formula = cell.find("{*}f")
    if formula is not None:
        expr = "=" + formula.text if formula.text else "[公式未展开]"
        return expr + (f"（缓存值 {value}）" if value else "")
    if kind == "inlineStr":
        return "".join(_rich_text(node) for node in _children(cell, "is"))
    if kind == "s":
        if not value.isdecimal() or len(value) > 9 or int(value) >= len(strings):
            raise ValueError("无效的共享字符串序号")
        return strings[int(value)]
    if kind == "b":
        return {"0": "FALSE", "1": "TRUE"}.get(value, value)
    return value


def _extract_xlsx(archive: ZipFile, items: list[DocumentItem], warnings: list[str]) -> None:
    part = next((target for kind, target in _relationships(archive, "").values() if kind == "officeDocument"),
                "xl/workbook.xml")
    sheets = _part(archive, part).findall("{*}sheets/{*}sheet")
    if not sheets:
        raise ValueError("XLSX 缺少工作表目录。")
    relations = _relationships(archive, part)
    shared = next((name for kind, name in relations.values() if kind == "sharedStrings"), "xl/sharedStrings.xml")
    strings = []
    if shared in archive.namelist():
        strings = [_rich_text(node) for node in _children(_part(archive, shared), "si")]
    warnings.append("XLSX 保留单元格原值及公式，不执行计算。缓存值可能过期，日期、百分数和格式请核对原表。")
    remaining = 16_000_000  # Shared strings may be reused arbitrarily often.
    for index, sheet in enumerate(sheets, 1):
        label = f"工作表 {index}「{sheet.get('name', '')}」"
        try:
            kind, target = relations[_attr(sheet, "id")]
            if kind != "worksheet":
                warnings.append(f"{label} 并非常规数据表，请核对原图表。")
                continue
            root = _part(archive, target)
        except (ET.ParseError, KeyError, ValueError) as exc:
            warnings.append(f"{label} 提取失败：{exc}")
            continue
        if any(_name(node.tag) in {"drawing", "legacyDrawing", "picture", "oleObjects"} for node in root):
            warnings.append(f"{label} 含图表、图片或嵌入对象，需核对原表。")
        for number, row in enumerate(root.findall("{*}sheetData/{*}row"), 1):
            locator = f"{label} · 第 {row.get('r', number)} 行"
            cells = []
            for position, cell in enumerate(_children(row, "c"), 1):
                ref = cell.get("r", f"第 {position} 格")
                try:
                    value = _cell_value(cell, strings)
                except ValueError as exc:
                    warnings.append(f"{locator} {ref} 读取失败：{exc}")
                    continue
                if value.strip():
                    remaining -= len(value) + len(ref) + 4
                    if remaining < 0:
                        raise ValueError("XLSX 展开后的文字过多，请按工作表拆分。")
                    cells.append(f"{ref}: {value}")
            _add_item(items, locator, " | ".join(cells))


def _slide_paragraphs(element: ET.Element) -> str:
    return "\n".join(value for para in _children(element, "p") if (value := _inline(para).strip()))


def _slide_text(tree: ET.Element, *, notes: bool = False) -> tuple[str, bool]:
    sections = []
    graphics = False
    for shape in tree:
        tag = _name(shape.tag)
        if notes and any(_name(node.tag) == "ph" and _attr(node, "type") in {"sldImg", "sldNum", "dt", "hdr", "ftr"}
                         for node in shape.iter()):
            continue
        if tag == "grpSp":
            text, group_graphics = _slide_text(shape, notes=notes)
            graphics |= group_graphics
            sections.append(text)
            continue
        if tag == "graphicFrame":
            tables = [node for node in shape.iter() if _name(node.tag) == "tbl"]
            for table in tables:
                for row in _children(table, "tr"):
                    cells = [" / ".join(_slide_paragraphs(body).splitlines())
                             for cell in _children(row, "tc") for body in _children(cell, "txBody")]
                    if any(cells):
                        sections.append(" | ".join(cells))
            graphics |= not tables
            continue
        bodies = _children(shape, "txBody")
        body_text = [_slide_paragraphs(body) for body in bodies]
        has_geometry = any(_name(node.tag) == "custGeom" or
                           (_name(node.tag) == "prstGeom" and (_attr(node, "prst") != "rect" or not any(body_text)))
                           for node in shape.iter())
        graphics |= tag in VISUAL_SLIDE or has_geometry
        sections.extend(body_text)
        if tag == "AlternateContent":
            choice = next(iter(shape), None)
            if choice is not None:
                text, _ = _slide_text(choice, notes=notes)
                sections.append(text)
    return "\n".join(section for section in sections if section), graphics


def _slide_hidden(slide: ET.Element) -> bool:
    return _attr(slide, "show").strip().lower() in {"0", "false", "off"}


def _extract_pptx(archive: ZipFile, items: list[DocumentItem], warnings: list[str]) -> None:
    part = next((target for kind, target in _relationships(archive, "").values() if kind == "officeDocument"),
                "ppt/presentation.xml")
    root = _part(archive, part)
    slide_lists = _children(root, "sldIdLst")
    if not slide_lists:
        return
    relations = _relationships(archive, part)
    warnings.append("PowerPoint 按演示文稿页序和 XML 形状顺序提取。排版、图表、箭头和特殊字体请核对原页。")
    for number, slide_id in enumerate(_children(slide_lists[0], "sldId"), 1):
        locator = f"第 {number} 页幻灯片"
        rel_id = next((value for key, value in slide_id.attrib.items() if key.startswith("{") and _name(key) == "id"), "")
        try:
            _, target = relations[rel_id]
            slide = _part(archive, target)
        except (KeyError, ET.ParseError) as exc:
            warnings.append(f"{locator} 提取失败（{exc}），请核对原页。")
            continue
        hidden = _slide_hidden(slide)
        if hidden:
            locator += "（隐藏）"
            warnings.append(f"{locator} 及其备注仅供核对，不能据此确定考试范围。")
        _add_slide(slide, locator, items, warnings, hidden=hidden)
        try:
            related = _relationships(archive, target)
        except ET.ParseError as exc:
            warnings.append(f"{locator} 的备注关联信息无法读取（{exc}），请核对原文件。")
            continue
        for kind, note in related.values():
            if kind == "notesSlide":
                try:
                    _add_slide(_part(archive, note), f"{locator}备注", items, warnings, hidden=hidden, notes=True)
                except (KeyError, ET.ParseError) as exc:
                    warnings.append(f"{locator}备注提取失败（{exc}），请核对原文件。")


def _add_slide(slide: ET.Element, locator: str, items: list[DocumentItem],
               warnings: list[str], *, hidden: bool, notes: bool = False) -> None:
    tree = next((node for node in slide.iter() if _name(node.tag) == "spTree"), None)
    if tree is None:
        warnings.append(f"{locator} 缺少形状树，请核对原页。")
        return
    text, graphics = _slide_text(tree, notes=notes)
    metadata: DocumentItem = {"hidden": True, "review_only": True} if hidden else {}
    if notes:
        metadata["type"] = "notes"
    _add_item(items, locator, text, **metadata)
    if graphics or (not notes and not text):
        warnings.append(f"{locator} 含视觉元素或无可读文本，请视觉核对。")
    if any(_name(node.tag) in {"oMath", "oMathPara"} for node in tree.iter()):
        warnings.append(f"{locator} 的 Office 公式已尽量转为 LaTeX，请核对符号和结构。")


def _read_text(path: Path, warnings: list[str]) -> str:
    return _decode_text(path.read_bytes(), path.name, warnings)


def _decode_text(data: bytes, name: str, warnings: list[str]) -> str:
    if data.startswith((codecs.BOM_UTF32_BE, codecs.BOM_UTF32_LE)):
        return data.decode("utf-32")
    if data.startswith((codecs.BOM_UTF16_BE, codecs.BOM_UTF16_LE)):
        return data.decode("utf-16")
    if b"\x00" in data:
        raise ValueError(f"无法识别 {name} 的纯文本编码。若原文件为 UTF-16 或 UTF-32，请保留 BOM。")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("gb18030")
        warnings.append(f"{name} 不是有效的 UTF-8，已按 GB18030 解码，请核对文字。")
        return text


def _blocks(text: str):
    lines = []
    first = 1
    for number, line in enumerate(text.splitlines(), 1):
        if line.strip():
            if not lines:
                first = number
            lines.append(line)
        elif lines:
            yield first, lines
            lines = []
    if lines:
        yield first, lines


def _line_range(first: int, length: int) -> str:
    return f"第 {first} 行" if length == 1 else f"第 {first}–{first + length - 1} 行"


def _extract_code(text: str, items: list[DocumentItem]) -> None:
    """Keep source lines intact, including indentation, blank lines and line endings."""
    if not text.strip():
        return
    block = ""
    first = 1
    for number, line in enumerate(StringIO(text, newline=""), 1):
        if block and len(block) + len(line) > 1600:
            items.append({"locator": _line_range(first, number - first), "text": block})
            first = number
            block = ""
        block += line
    items.append({"locator": _line_range(first, number - first + 1), "text": block})


def _millis(timestamp: str) -> int:
    total = 0
    seconds, fraction = re.split(r"[.,]", timestamp)
    for component in seconds.split(":"):
        total = total * 60 + int(component)
    return total * 1000 + int(fraction)


def _extract_captions(text: str, kind: str, items: list[DocumentItem], warnings: list[str]) -> None:
    if kind == "vtt" and text.strip() and not re.match(r"WEBVTT(?:[ \t]|$)", text.splitlines()[0]):
        warnings.append("VTT 缺少 WEBVTT 文件头，已尝试保留实际字幕内容。")
    for first, lines in _blocks(text):
        if kind == "vtt":
            header = lines[0].split(maxsplit=1)[0]
            if header in {"NOTE", "STYLE", "REGION"}:
                continue
            if header == "WEBVTT":
                if not any("-->" in line for line in lines):
                    continue
                warnings.append(f"第 {first} 行的 WEBVTT 文件头后缺少空行，已尝试读取同块字幕。")
                first += 1
                lines = lines[1:]
        location = _line_range(first, len(lines))
        timing_lines = [index for index, line in enumerate(lines) if "-->" in line]
        if len(timing_lines) == 1 and timing_lines[0] <= 1:
            timing_index = timing_lines[0]
            match = CAPTION_TIMING[kind].fullmatch(lines[timing_index])
            if match and timing_index + 1 < len(lines):
                start_ms, end_ms = _millis(match[1]), _millis(match[2])
                if start_ms < end_ms:
                    items.append({"locator": f"{match[1]}–{match[2]} · {location}",
                                  "text": "\n".join(lines[timing_index + 1:]).strip(),
                                  "start_ms": start_ms, "end_ms": end_ms})
                    continue
        _add_item(items, location, "\n".join(lines))
        warnings.append(f"{location} 无法确定字幕时间段，已保留原文。")
