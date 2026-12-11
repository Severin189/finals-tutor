"""Build a local, source-located material bundle for the finals-tutor skill."""

import argparse
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from urllib.parse import parse_qs, urlsplit

from documents import extract_document
from media import extract_media


MEDIA = {".mp4", ".m4v", ".mov", ".mkv", ".webm", ".avi", ".ts", ".mp3", ".m4a",
         ".aac", ".wav", ".flac", ".ogg", ".opus", ".wma", ".wmv", ".m4b", ".mpeg", ".mpg", ".mts"}
BV = re.compile(r"BV[0-9A-Za-z]{10}")


def parse_bv(value):
    if BV.fullmatch(value):
        return value, 1
    if not value.startswith(("http://", "https://")):
        return None
    url = urlsplit(value)
    if url.netloc.lower() not in {"www.bilibili.com", "bilibili.com", "m.bilibili.com"}:
        raise ValueError("站外入口仅接受 B 站 BV 号或标准视频链接。")
    match = re.fullmatch(r"/video/(BV[0-9A-Za-z]{10})/?", url.path)
    if not match:
        raise ValueError("请输入完整 BV 号或 /video/BV… 形式的视频链接。")
    pages = parse_qs(url.query, keep_blank_values=True).get("p", ["1"])
    if len(pages) != 1 or not re.fullmatch(r"[1-9][0-9]{0,5}", pages[0]):
        raise ValueError("分 P 参数需要一个正整数。")
    return match[1], int(pages[0])


def save_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")


def read_bcc(path):
    """Read creator-exported Bilibili subtitle JSON without contacting the site."""
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict) or not isinstance(data.get("body"), list):
        raise ValueError("字幕 JSON 应含 BCC 格式的 body 数组。")
    items = []
    warnings = []
    for index, row in enumerate(data["body"], 1):
        try:
            start, end = float(row["from"]), float(row["to"])
            if not math.isfinite(start) or not math.isfinite(end) or not 0 <= start < end:
                raise ValueError
            content = row["content"]
            if not isinstance(content, str) or not content.strip():
                raise ValueError
        except (KeyError, TypeError, ValueError):
            warnings.append(f"第 {index} 条字幕无有效文字或时间区间。")
            continue
        items.append({"locator": f"{start:g}–{end:g} 秒", "text": content.strip(),
                      "start_ms": round(start * 1000), "end_ms": round(end * 1000)})
    return {"kind": "bcc", "items": items, "warnings": warnings}


def import_file(path, assets, transcript=None, asr_model=None):
    if not path.is_file():
        raise ValueError(f"找不到本地文件：{path}")
    suffix = path.suffix.lower()
    if suffix in MEDIA:
        return extract_media(path.resolve(), assets, transcript, asr_model)
    if suffix in {".bcc", ".json"}:
        return read_bcc(path)
    if suffix in {".doc", ".ppt"}:
        raise ValueError("请先将旧 Office 文件另存为 .docx、.pptx 或 PDF，再重新导入。")
    return extract_document(path)


def render_pages(path, page_numbers, assets):
    """Render only requested pages; preserve the normal cost of long textbook intake."""
    executable = shutil.which("pdftoppm")
    if not executable:
        return [], ["无法生成指定页截图。需安装 Poppler 的 pdftoppm 或用宿主 PDF 查看器核对。"]
    items, warnings = [], []
    assets.mkdir(parents=True, exist_ok=True)
    for page in dict.fromkeys(page_numbers):
        prefix = assets / f"page-{page}"
        result = subprocess.run([executable, "-f", str(page), "-l", str(page), "-r", "150",
                                 "-png", "-singlefile", str(path.resolve()), str(prefix)],
                                capture_output=True, timeout=120, check=False)
        image = prefix.with_suffix(".png")
        if result.returncode or not image.is_file():
            warnings.append(f"未能生成 PDF 第 {page} 页截图，请核对页码和原件。")
            continue
        items.append({"locator": f"PDF 第 {page} 页（图像）", "text": "",
                      "image": str(image.resolve())})
    return items, warnings


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sources", nargs="+", help="本地文件、BV 号或 B 站视频链接")
    parser.add_argument("-o", "--output", type=Path, help="资料包的父目录，默认为系统临时目录")
    parser.add_argument("--transcript", type=Path, help="为单个本地音视频指定现成的转写文件")
    parser.add_argument("--asr-model", help="为音视频启用可选 faster-whisper 转写，传模型名或路径")
    parser.add_argument("--bv-material", type=Path, help="与单个 BV/分 P 对应的本地视频或字幕")
    parser.add_argument("--pdf-page", type=int, action="append", help="将单份 PDF 的指定页渲染成图片，可重复")
    parser.add_argument("--frame-at", type=float, action="append", help="额外读取指定秒数的画面，可重复")
    args = parser.parse_args(argv)
    try:
        bvs = [parse_bv(value) for value in args.sources]
    except ValueError as error:
        parser.error(str(error))
    if args.bv_material and (len(bvs) != 1 or not bvs[0]):
        parser.error("--bv-material 只能与一个 BV 来源配对")
    paths = [args.bv_material if bv else Path(value) for value, bv in zip(args.sources, bvs)]
    if args.transcript and (len(paths) != 1 or not paths[0] or paths[0].suffix.lower() not in MEDIA):
        parser.error("--transcript 需要指定唯一一个音视频文件")
    if args.pdf_page and (len(paths) != 1 or not paths[0] or paths[0].suffix.lower() != ".pdf"
                          or min(args.pdf_page) < 1):
        parser.error("--pdf-page 需要一份 PDF 和从 1 开始的页码")
    if args.frame_at and (len(paths) != 1 or not paths[0] or paths[0].suffix.lower() not in MEDIA
                          or any(not math.isfinite(t) or t < 0 for t in args.frame_at)):
        parser.error("--frame-at 需要一份视频和非负的秒数")
    if args.output:
        args.output.mkdir(parents=True, exist_ok=True)
    bundle = Path(tempfile.mkdtemp(prefix="finals-intake-", dir=args.output)).resolve()
    manifest = {"schema_version": 1, "sources": []}
    for index, (value, bv, path) in enumerate(zip(args.sources, bvs, paths), 1):
        sid = f"S{index:02d}"
        entry = {"id": sid, "name": Path(value).name if not bv else bv[0]}
        assets = bundle / sid
        if bv:
            entry["origin"] = f"https://www.bilibili.com/video/{bv[0]}/?p={bv[1]}"
            if path:
                entry["supplied_material"] = path.name
        if args.transcript:
            entry["supplied_transcript"] = args.transcript.name
        if path is None:
            entry.update(status="reference_only", items=0, warnings=[
                "离线导入仅记录 BV 与分 P。按技能的 B 站观看流程在官方播放器读取，或配对对应分 P 的本地字幕、视频。"])
        else:
            try:
                result = import_file(path, assets, args.transcript, args.asr_model)
                items, warnings = result["items"], list(result["warnings"])
                if args.pdf_page:
                    visuals, notes = render_pages(path, args.pdf_page, assets)
                    items = [*items, *visuals]
                    warnings.extend(notes)
                if args.frame_at:
                    from media import extract_frame_at
                    for seconds in dict.fromkeys(args.frame_at):
                        try:
                            items.append(extract_frame_at(path, assets, seconds))
                        except (ValueError, OSError, subprocess.SubprocessError) as error:
                            warnings.append(f"{seconds:g} 秒补帧失败：{error}")
                for item in items:
                    if item.get("image"):
                        item["image"] = Path(item["image"]).resolve().relative_to(bundle).as_posix()
                usable = any(item.get("text", "").strip() or item.get("image") for item in items)
                entry.update(kind=result["kind"], status="available" if usable else "empty",
                             evidence=f"{sid}.json", items=len(items), warnings=warnings)
                save_json(bundle / entry["evidence"], items)
            except (OSError, ValueError, RuntimeError, ImportError, subprocess.SubprocessError) as error:
                entry.update(status="error", items=0, warnings=[str(error)])
        manifest["sources"].append(entry)
    save_json(bundle / "manifest.json", manifest)
    print(os.fspath(bundle / "manifest.json"))
    return int(any(s["status"] == "error" for s in manifest["sources"]))


if __name__ == "__main__":
    sys.exit(main())
