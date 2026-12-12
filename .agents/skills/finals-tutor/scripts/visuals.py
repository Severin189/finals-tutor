"""Collect local visual evidence for review. No inference from filenames or slide layouts."""

import re
import subprocess
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile

IMAGE_TYPES = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
MAX_IMAGE = 32 * 1024**2
BOARD = re.compile(
    r"黑板|板书|板書|投影上|如图|图中|看(?:这[个张幅]?|屏幕上[的这]*)图|"
    r"改(?:成了?|为)(?:这里|这[个条项]|下[面边])|这(?:个|条|道)(?:式子|公式|图像|图表)|"
    r"看屏幕|注意[这个里的]*(?:正负|负号|下标|上标)|on the (?:board|screen)|as shown", re.I)


def evenly(values, count):
    """Bound preview cost without ignoring the end of a long lecture."""
    if len(values) <= count:
        return values
    if count <= 1:
        return values[:count]
    return [values[round(i * (len(values) - 1) / (count - 1))] for i in range(count)]


def image_row(data, assets, stem, locator):
    # Use a generated name and detected raster format, never an archive path.
    if data.startswith(b"\x89PNG\r\n\x1a\n") and data[12:16] == b"IHDR" and b"IEND" in data[-32:]:
        suffix = ".png"
    elif data.startswith(b"\xff\xd8\xff") and b"\xff\xd9" in data[-1024:]:
        suffix = ".jpg"
    elif data.startswith(b"RIFF") and data[8:15] == b"WEBPVP8":
        suffix = ".webp"
    elif data.startswith((b"GIF87a", b"GIF89a")) and len(data) > 13:
        suffix = ".gif"
    elif data.startswith(b"BM") and len(data) >= 26:
        suffix = ".bmp"
    else:
        raise ValueError("缺少可识别的位图数据，需检查文件或查看原页。")
    assets.mkdir(parents=True, exist_ok=True)
    target = assets / (stem + suffix)
    target.write_bytes(data)
    return {"locator": locator, "type": "image", "image": str(target.resolve()), "text": ""}


def read_image(path, assets):
    if path.stat().st_size > MAX_IMAGE:
        raise ValueError("单图超过 32 MiB，请用宿主查看原图或按题拆分。")
    row = image_row(path.read_bytes(), assets, "original", "原图")
    return {"kind": "image", "items": [row], "warnings": []}


def _blocks(archive, kind):
    from documents import _children, _name, _part, _relationships, _word_blocks

    default = "word/document.xml" if kind == "docx" else "ppt/presentation.xml"
    main = next((p for rel, p in _relationships(archive, "").values() if rel == "officeDocument"), default)
    root = _part(archive, main)
    rels = _relationships(archive, main)
    if kind == "docx":
        counters = {}
        for block in _word_blocks(_children(root, "body")[0]):
            label = {"p": "段落", "tbl": "表格"}.get(_name(block.tag))
            if label:
                counters[label] = counters.get(label, 0) + 1
                yield f"正文{label} {counters[label]}", block, rels
    else:
        for group in _children(root, "sldIdLst"):
            for page, slide in enumerate(_children(group, "sldId"), 1):
                for rid in slide.attrib.values():
                    rel, part = rels.get(rid, ("", ""))
                    if rel == "slide" and part in archive.namelist():
                        yield f"第 {page} 页幻灯片", _part(archive, part), _relationships(archive, part)
                        break


def office_images(path, assets, result):
    """Collect only referenced, embedded rasters. The slide itself may crop or rotate them."""
    from documents import _attr, _name, _slide_hidden

    seen = {}
    size = 0
    warnings = result["warnings"]
    try:
        with ZipFile(path) as archive:
            if not any("/media/" in n for n in archive.namelist()):
                return
            for locator, block, rels in _blocks(archive, result["kind"]):
                flags = {}
                if result["kind"] == "pptx" and _slide_hidden(block):
                    locator += "（隐藏）"
                    flags = {"hidden": True, "review_only": True}
                used = set()
                for node in block.iter():
                    field = {"blip": "embed", "imagedata": "id"}.get(_name(node.tag))
                    if not field:
                        continue
                    rel, part = rels.get(_attr(node, field), ("", ""))
                    if rel != "image" or part in used:
                        continue
                    used.add(part)
                    if part not in seen:
                        try:
                            info = archive.getinfo(part)
                            if size + info.file_size > 128 * 1024**2 or len(seen) >= 120:
                                warnings.append(f"从{locator}起有未提取的配图，已到预览上限，请核对原件。")
                                return
                            if info.file_size > MAX_IMAGE:
                                raise ValueError("配图超过 32 MiB")
                            size += info.file_size
                            row = image_row(archive.read(info), assets, f"figure-{len(seen)+1:03d}", locator)
                            seen[part] = row["image"]
                        except (ValueError, KeyError, BadZipFile, OSError, RuntimeError) as error:
                            warnings.append(f"{locator} 配图未读取，请查看原件。{error}")
                            continue
                    result["items"].append({**flags, "type": "image", "locator": f"{locator} · 配图 {len(used)}",
                                            "image": seen[part], "text": ""})
    except (OSError, KeyError, ValueError, IndexError, BadZipFile, ET.ParseError, RuntimeError) as error:
        warnings.append(f"提取配图不完整，请核对原件。{error}")


def board_frames(path, assets, result, mode):
    """Pair timed visual references with a nearby frame, keeping the original cues."""
    if result["kind"] != "video" or mode == "frames":
        return
    from media import extract_frame_at

    rows = result["items"]
    frames = [r for r in rows if r.get("image")]
    if not frames:
        return
    cues = []
    for row in rows:
        if row.get("type") != "transcript" or not BOARD.search(row["text"]):
            continue
        row["check_visual"] = True
        if row.get("end_ms", 0) > row.get("start_ms", 0) and "start_ms" in row:
            cues.append(row)
    selected = evenly(cues, 12 if mode == "quick" else 32)
    failures = 0
    for cue in selected:
        start, end = cue["start_ms"], cue["end_ms"]
        middle = (start + end) // 2
        frame = min(frames, key=lambda r: abs(r["start_ms"] - middle))
        if not (start <= frame["start_ms"] < end and abs(frame["start_ms"] - middle) <= 500):
            try:
                frame = extract_frame_at(path, assets, middle / 1000)
            except (OSError, ValueError, subprocess.SubprocessError):
                failures += 1
                continue
            if not start <= frame["start_ms"] < end:
                failures += 1
                continue
            rows.append(frame)
            frames.append(frame)
        frame["check_visual"] = True
        cue["frame_ms"] = frame["start_ms"]
    if len(selected) < len(cues) or failures:
        result["warnings"].append(f"{len(cues)-len(selected)+failures} 处画面指代缺对应帧，可按字幕时间单独补帧。")
    if failures:
        result["cacheable"] = False
    rows.sort(key=lambda r: r.get("start_ms", -1))
