"""Extract course material with stable source locations and visual-review hints."""

from __future__ import annotations

import codecs
import posixpath
import re
from io import StringIO
from pathlib import Path
from urllib.parse import unquote
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile


FORMATS = {".pdf": "pdf", ".docx": "docx", ".pptx": "pptx", ".txt": "txt",
           ".md": "md", ".markdown": "md", ".srt": "srt", ".vtt": "vtt",
           ".py": "code", ".c": "code", ".h": "code", ".cpp": "code", ".hpp": "code", ".java": "code"}
WORD_WRAPPERS = {"customXml", "ins", "moveTo", "sdt", "sdtContent"}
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


def extract_document(path: Path) -> dict:
    """Return kind, locator-tagged text items, and warnings for a local source."""
    path = Path(path)
    kind = FORMATS.get(path.suffix.lower())
    if kind is None:
        raise ValueError(f"不支持的资料格式 {path.suffix or '（无扩展名）'}：{path.name}")

    items: list[DocumentItem] = []
    warnings: list[str] = []
    try:
        if kind == "pdf":
            _extract_pdf(path, items, warnings)
        elif kind in {"docx", "pptx"}:
            with ZipFile(path) as archive:
                parser = _extract_docx if kind == "docx" else _extract_pptx
                parser(archive, items, warnings)
        else:
            text = _read_text(path, warnings)
            if kind in CAPTION_TIMING:
                _extract_captions(text, kind, items, warnings)
            elif kind == "code":
                _extract_code(text, items)
            else:
                for first, lines in _blocks(text):
                    _add_item(items, _line_range(first, len(lines)), "\n".join(lines))
    except (OSError, BadZipFile, ET.ParseError, KeyError, UnicodeError) as exc:
        raise ValueError(f"无法读取 {kind.upper()} 文件 {path.name}：{exc}") from exc

    if not items:
        warnings.append(f"{path.name} 没有可提取的非空文本。")
    return {"kind": kind, "items": items, "warnings": warnings}


def _name(name: str) -> str:
    return name.rsplit("}", 1)[-1]


def _children(element: ET.Element, name: str) -> list[ET.Element]:
    return [child for child in element if _name(child.tag) == name]


def _attr(element: ET.Element, name: str, default: str = "") -> str:
    return next((value for key, value in element.attrib.items() if _name(key) == name), default)


def _add_item(items: list[DocumentItem], locator: str, text: str) -> None:
    if text.strip():
        items.append({"locator": locator, "text": text.strip()})


def _extract_pdf(path: Path, items: list[DocumentItem], warnings: list[str]) -> None:
    try:
        from pypdf import PdfReader
        from pypdf.errors import PyPdfError
    except ImportError as exc:
        raise ValueError("读取 PDF 需要安装 pypdf（python -m pip install pypdf）。") from exc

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
                    text = page.extract_text()
                except Exception as exc:
                    warnings.append(f"{locator} 文本提取失败（{type(exc).__name__}：{exc}），请视觉核对。")
                    continue
                _add_item(items, locator, text)
                if not text.strip():
                    warnings.append(f"{locator} 无可读文本层，可能为空白或扫描页，请视觉核对。")
                    continue
                try:
                    if _pdf_graphics(page):
                        warnings.append(f"{locator} 含图像或绘图，视觉内容未进入文本，请核对原页。")
                except Exception:
                    warnings.append(f"{locator} 的视觉内容无法检测，请核对原页。")
    except PyPdfError as exc:
        raise ValueError(f"无法读取 PDF 文件 {path.name}：{exc}") from exc


def _pdf_graphics(page) -> bool:
    resources = page.get("/Resources")
    if resources is not None:
        xobjects = resources.get_object().get("/XObject")
        if xobjects is not None and xobjects.get_object():
            return True
    contents = page.get_contents()
    return contents is not None and any(
        operator in {b"INLINE IMAGE", b"sh", b"S", b"s", b"f", b"F", b"f*", b"B", b"B*", b"b", b"b*"}
        for _, operator in contents.operations
    )


def _part(archive: ZipFile, filename: str) -> ET.Element:
    return ET.fromstring(archive.read(filename))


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


def _word_blocks(element: ET.Element):
    for child in element:
        tag = _name(child.tag)
        if tag in {"p", "tbl", "oMath", "oMathPara", "altChunk"}:
            yield child
        elif tag in WORD_WRAPPERS:
            yield from _word_blocks(child)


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


def _extract_word_blocks(root: ET.Element, prefix: str, items: list[DocumentItem], warnings: list[str]) -> None:
    counters: dict[str, int] = {}
    labels = {"p": "段落", "tbl": "表格", "oMath": "公式", "oMathPara": "公式", "altChunk": "嵌入内容"}
    for block in _word_blocks(root):
        label = labels[_name(block.tag)]
        counters[label] = counters.get(label, 0) + 1
        locator = f"{prefix}{label} {counters[label]}"
        _add_item(items, locator, _word_text(block))
        tags = {_name(node.tag) for node in block.iter()}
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
    _extract_word_blocks(bodies[0], "正文", items, warnings)

    labels = {"header": "页眉", "footer": "页脚", "footnotes": "脚注", "endnotes": "尾注"}
    counts: dict[str, int] = {}
    for kind, target in dict.fromkeys(_relationships(archive, part).values()):
        if kind not in labels:
            continue
        counts[kind] = counts.get(kind, 0) + 1
        root = _part(archive, target)
        if kind in {"footnotes", "endnotes"}:
            for note in root:
                if _attr(note, "type", "normal") == "normal":
                    _extract_word_blocks(note, f"{labels[kind]} {_attr(note, 'id')} · ", items, warnings)
        else:
            _extract_word_blocks(root, f"{labels[kind]} {counts[kind]} · ", items, warnings)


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
            _add_slide(archive, target, locator, items, warnings)
        except (KeyError, ET.ParseError) as exc:
            warnings.append(f"{locator} 提取失败（{exc}），请核对原页。")
            continue
        try:
            related = _relationships(archive, target)
        except ET.ParseError as exc:
            warnings.append(f"{locator} 的备注关联信息无法读取（{exc}），请核对原文件。")
            continue
        for kind, note in related.values():
            if kind == "notesSlide":
                try:
                    _add_slide(archive, note, f"{locator}备注", items, warnings, notes=True)
                except (KeyError, ET.ParseError) as exc:
                    warnings.append(f"{locator}备注提取失败（{exc}），请核对原文件。")


def _add_slide(archive: ZipFile, target: str, locator: str, items: list[DocumentItem],
               warnings: list[str], *, notes: bool = False) -> None:
    slide = _part(archive, target)
    tree = next((node for node in slide.iter() if _name(node.tag) == "spTree"), None)
    if tree is None:
        warnings.append(f"{locator} 缺少形状树，请核对原页。")
        return
    text, graphics = _slide_text(tree, notes=notes)
    _add_item(items, locator, text)
    if graphics or (not notes and not text):
        warnings.append(f"{locator} 含视觉元素或无可读文本，请视觉核对。")
    if any(_name(node.tag) in {"oMath", "oMathPara"} for node in tree.iter()):
        warnings.append(f"{locator} 的 Office 公式已尽量转为 LaTeX，请核对符号和结构。")


def _read_text(path: Path, warnings: list[str]) -> str:
    data = path.read_bytes()
    if data.startswith((codecs.BOM_UTF32_BE, codecs.BOM_UTF32_LE)):
        return data.decode("utf-32")
    if data.startswith((codecs.BOM_UTF16_BE, codecs.BOM_UTF16_LE)):
        return data.decode("utf-16")
    if b"\x00" in data:
        raise ValueError(f"无法识别 {path.name} 的纯文本编码。若原文件为 UTF-16 或 UTF-32，请保留 BOM。")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("gb18030")
        warnings.append(f"{path.name} 不是有效的 UTF-8，已按 GB18030 解码，请核对文字。")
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
