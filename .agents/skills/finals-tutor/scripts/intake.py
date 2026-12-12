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

from course_bundle import extend_bundle, fingerprint, folder_files, mark_copies
from visuals import IMAGE_TYPES, board_frames, evenly, office_images, read_image

MEDIA = {".mp4", ".m4v", ".mov", ".mkv", ".webm", ".avi", ".ts", ".mp3", ".m4a",
         ".aac", ".wav", ".flac", ".ogg", ".opus", ".wma", ".wmv", ".m4b", ".mpeg", ".mpg", ".mts"}
BV = re.compile(r"BV[0-9A-Za-z]{10}")
SCAN_BATCH = 24


def pdf_selection(values):
    pages = {}
    for value in values or []:
        if not re.fullmatch(r"[1-9][0-9]{0,6}(?:-[1-9][0-9]{0,6})?", value):
            raise ValueError("PDF 页码请用 3 或 3-8 这样的格式。")
        start, _, last = value.partition("-")
        first, end = int(start), int(last or start)
        if end < first or end - first >= 64:
            raise ValueError("请按页码升序指定范围，每段最多 64 页。")
        pages.update(dict.fromkeys(range(first, end + 1)))
    return list(pages)


def page_ranges(pages):
    """Compact consecutive page numbers into reusable --pdf-page arguments."""
    from itertools import groupby

    selections = []
    for _, group in groupby(enumerate(sorted(set(pages))), key=lambda pair: pair[1] - pair[0]):
        run = [n for _, n in group]
        for offset in range(0, len(run), SCAN_BATCH):
            first, last = run[offset], run[min(len(run), offset + SCAN_BATCH) - 1]
            selections.append(str(first) if first == last else f"{first}-{last}")
    return selections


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


def import_file(path, assets, transcript=None, asr_model=None, *, media_mode="detailed", checkpoint=None):
    if not path.is_file():
        raise ValueError(f"找不到本地文件：{path}")
    suffix = path.suffix.lower()
    if suffix in IMAGE_TYPES:
        return read_image(path, assets)
    if suffix in MEDIA:
        if media_mode == "frames":
            return {"kind": "video", "items": [], "warnings": []}
        from media import extract_media
        return extract_media(path.resolve(), assets, transcript, asr_model, mode=media_mode, checkpoint=checkpoint)
    if suffix in {".doc", ".ppt"}:
        raise ValueError("请先将旧 Office 文件另存为 .docx、.pptx 或 PDF，再重新导入。")
    from documents import extract_document
    result = extract_document(path)
    if suffix in {".docx", ".pptx"}:
        office_images(path, assets, result)
    return result


def render_pages(path, page_numbers, assets):
    """Render selected pages only, even when a long textbook has no text layer."""
    executable = shutil.which("pdftoppm")
    if not executable:
        return [], ["无法生成指定页截图。需安装 Poppler 的 pdftoppm 或用宿主 PDF 查看器核对。"]
    items, warnings = [], []
    assets.mkdir(parents=True, exist_ok=True)
    for page in dict.fromkeys(page_numbers):
        prefix = assets / f"page-{page}"
        try:
            result = subprocess.run([executable, "-f", str(page), "-l", str(page), "-scale-to", "1800",
                                     "-png", "-singlefile", str(path.resolve()), str(prefix)],
                                    capture_output=True, timeout=60, check=False)
        except (OSError, subprocess.SubprocessError) as error:
            warnings.append(f"PDF 第 {page} 页截图失败：{error}")
            continue
        image = prefix.with_suffix(".png")
        if result.returncode or not image.is_file() or not image.stat().st_size:
            warnings.append(f"未能生成 PDF 第 {page} 页截图，请核对页码和原件。")
            continue
        items.append({"locator": f"PDF 第 {page} 页（图像）", "page": page, "text": "",
                      "image": str(image.resolve())})
    return items, warnings


def supported_files():
    from documents import FORMATS
    return set(FORMATS) | IMAGE_TYPES | MEDIA | {".bcc", ".json", ".doc", ".ppt"}


def archive_sources(path):
    """Keep temporary archive members together for sibling transcripts."""
    from course_zip import unpack_course
    known = supported_files()
    with tempfile.TemporaryDirectory(prefix="finals-zip-") as folder:
        root = Path(folder).resolve()
        try:
            files, warnings = unpack_course(path, root)
        except (ValueError, OSError) as error:
            yield {"name": path.name, "status": "error", "items": 0, "warnings": [str(error)]}, None, None
            return
        supported = []
        for member in files:
            if member.suffix.lower() in known:
                supported.append(member)
            else:
                warnings.append(f"未处理的格式：{member.relative_to(root).as_posix()}")
        if not supported or warnings:
            yield {"name": path.name, "kind": "zip", "status": "partial" if supported else "empty",
                   "items": 0, "warnings": warnings or ["压缩包内没有可读取的课程资料。"]}, None, None
        for member in supported:
            yield {"name": member.name, "archive": path.name,
                   "member": member.relative_to(root).as_posix()}, member, None


def folder_sources(path):
    try:
        files, warnings = folder_files(path, supported_files() | {".zip"})
    except (ValueError, OSError) as error:
        yield {"name": path.name, "status": "error", "items": 0, "warnings": [str(error)]}, None, None
        return
    if not files or warnings:
        yield {"name": path.name, "kind": "folder", "status": "partial" if files else "empty",
               "items": 0, "warnings": warnings or ["课程目录内没有可读取的资料。"]}, None, None
    for relative in files:
        member = path / relative
        location = {"folder": path.name, "relative_path": relative.as_posix()}
        if member.suffix.lower() == ".zip":
            for entry, actual, matches in archive_sources(member):
                yield {**entry, **location}, actual, matches
        else:
            yield {"name": member.name, **location}, member, None


def expand_sources(args, bvs, state):
    """Expand a collection in place so non-video materials keep their order."""
    from bili_local import find_parts
    from bili_roots import candidate_roots

    indexes = {}
    for value, bv in zip(args.sources, bvs):
        if not bv:
            if Path(value).is_dir():
                yield from folder_sources(Path(value))
            elif Path(value).suffix.lower() == ".zip":
                yield from archive_sources(Path(value))
            else:
                yield {"name": Path(value).name}, Path(value), None
            continue
        bvid, selected = bv
        if args.bv_material:
            matches = {}
        else:
            if bvid not in indexes:
                roots = [args.bv_cache] if args.bv_cache else candidate_roots(state)
                indexes[bvid] = find_parts(roots, bvid)
            matches = indexes[bvid]
        explicit_part = "p" in parse_qs(urlsplit(value).query)
        # Keep the original single-part --bv-cache CLI, including --frame-at.
        whole = not explicit_part and not args.frame_at and not args.transcript and (
            args.all_parts or args.list_parts or not args.bv_cache)
        numbers = list(matches) if whole and matches else [selected]
        for number in numbers:
            entry = {"name": bvid, "part": number,
                     "origin": f"https://www.bilibili.com/video/{bvid}/?p={number}"}
            if args.bv_material:
                entry["supplied_material"] = args.bv_material.name
                yield entry, args.bv_material, None
            elif number in matches or args.bv_cache:
                yield entry, None, matches
            else:
                entry.update(status="reference_only", items=0, warnings=[
                    "常用位置未找到对应缓存。可指定缓存目录、提供视频或字幕，或按 B 站观看流程查看官方播放器。"])
                yield entry, None, None


def read_recording(files, entry, assets, args, state):
    import media_cache

    key = None
    model = None
    result = None
    cache_warnings = []
    if state and args.media_mode != "frames":
        try:
            key = media_cache.media_key(files, entry.get("origin"), entry.get("cid"),
                                        args.transcript, args.media_mode)
            model = media_cache.model_key(args.asr_model)
            saved = media_cache.restore(state, key, model, assets)
            if saved:
                result, entry["analysis_id"] = saved
                entry["cache_status"] = "hit"
                notes = media_cache.restore_notes(state, entry["analysis_id"], assets)
                if notes:
                    entry["analysis"] = notes.relative_to(assets.parent).as_posix()
        except OSError as error:
            key = None
            cache_warnings.append(f"未能读取分析缓存：{error}")

    if result is None:
        path = recording_path(files, entry, assets)
        checkpoint = media_cache.progress_path(state, key, model) if key and model else None
        result = import_file(path, assets, args.transcript, args.asr_model, media_mode=args.media_mode,
                             checkpoint=checkpoint)
        board_frames(path, assets, result, args.media_mode)
        if key and result["cacheable"]:
            try:
                current = media_cache.media_key(files, entry.get("origin"), entry.get("cid"),
                                                args.transcript, args.media_mode)
                if current == key:
                    entry["analysis_id"] = media_cache.store(state, key, model, result)
                    entry["cache_status"] = "stored"
                    if checkpoint:
                        try:
                            checkpoint.unlink(missing_ok=True)
                        except OSError:
                            cache_warnings.append("转写已完成，临时进度文件未能清理。")
                else:
                    cache_warnings.append("处理期间原文件发生变化，请重新导入该来源。")
            except OSError as error:
                cache_warnings.append(f"分析缓存未保存：{error}")
    entry["media_mode"] = args.media_mode
    if "transcript_coverage" in result:
        entry["transcript_coverage"] = result["transcript_coverage"]
    if result.get("asr_incomplete"):
        entry["asr_incomplete"] = True
    if args.media_mode != "frames":
        rows = result["items"]
        entry["audio_track"] = result.get("audio_track")
        entry["video_track"] = result.get("video_track")
        entry["transcript_items"] = sum(row.get("type") == "transcript" and not row.get("review_only")
                                        for row in rows)
        if not entry["transcript_items"] and entry["audio_track"] is not False:
            entry["speech_pending"] = True
        if entry["video_track"] and not any(row.get("image") for row in rows):
            entry["frames_pending"] = True
    entry.setdefault("cache_status", "partial" if key else "disabled")
    if "analysis_id" in entry:
        entry["analysis_status"] = "ready" if "analysis" in entry else "pending"
    result["warnings"].extend(cache_warnings)
    return result


def recording_path(files, entry, assets):
    if len(files) == 1:
        return files[0]
    if "local_video" in entry:
        return assets.parent / entry["local_video"]
    from bili_local import prepare_video
    path = prepare_video(files, assets)
    entry["local_video"] = path.relative_to(assets.parent).as_posix()
    return path


def process_source(entry, path, matches, assets, args, state):
    from bili_local import part_files, select_part
    from bili_roots import remember_root

    part = None
    if matches is not None:
        part = select_part(matches, entry["name"], entry["part"])
        entry.update(title=part.title, cid=part.cid)
        if args.list_parts:
            entry.update(status="located", items=0, warnings=[])
            return
        files = part_files(part)
        if len(files) == 1:
            entry["supplied_material"] = files[0].name
    elif path.suffix.lower() in MEDIA:
        files = [path.resolve()]
    else:
        files = None

    if args.transcript:
        entry["supplied_transcript"] = args.transcript.name
    if files:
        result = read_recording(files, entry, assets, args, None if "archive" in entry else state)
    else:
        result = import_file(path, assets)
        digest = fingerprint(path)
        if digest:
            entry["sha256"] = digest
    items, warnings = result["items"], result["warnings"]
    missing = result.get("unreadable_pages", [])
    visual = result.get("visual_pages", [])
    needed = sorted(set(missing) | set(visual))
    pages = args.pdf_page or (needed if len(needed) <= SCAN_BATCH else evenly(needed, 12))
    if pages:
        visuals, notes = render_pages(path, pages, assets)
        items.extend(visuals)
        warnings.extend(notes)
        entry["pages_without_text"] = len(missing)
        if visual:
            entry["possible_scan_pages"] = page_ranges(visual)
        rendered = {r["page"] for r in visuals}
        entry["rendered_pages"] = page_ranges(rendered)
        pending = (set(needed) | set(pages)) - rendered
        if pending:
            entry["pending_pages"] = page_ranges(pending)
            warnings.append(f"还有 {len(pending)} 页未取得图片。按 pending_pages 分批补看，"
                            f"下一批可用 --pdf-page {entry['pending_pages'][0]}。")
    if args.frame_at:
        from media import extract_frame_at
        path = recording_path(files, entry, assets)
        for seconds in dict.fromkeys(args.frame_at):
            try:
                items.append(extract_frame_at(path, assets, seconds))
            except (ValueError, OSError, subprocess.SubprocessError) as error:
                warnings.append(f"{seconds:g} 秒补帧失败：{error}")
        items.sort(key=lambda item: item.get("start_ms", -1))
    for item in items:
        if item.get("image"):
            item["image"] = Path(item["image"]).resolve().relative_to(assets.parent).as_posix()
    images = [row for row in items if row.get("image")]
    if images:
        entry["images_to_review"] = len(images)
        if args.ocr:
            from intake_tools import ocr_images
            ocr_images(assets.parent, images, args.ocr, warnings)
    usable = [item for item in items if item.get("text", "").strip() or item.get("image")]
    review_only = usable and all(item.get("review_only") for item in usable)
    if review_only:
        warnings.append("只取得隐藏或待核对的内容，请查阅可见正文。")
    evidence = assets.with_suffix(".json")
    incomplete_captions = ((result["kind"] == "bcc" and warnings) or
                           (result["kind"] in {"srt", "vtt"} and any("start_ms" not in row for row in usable)))
    save_json(evidence, items)
    entry.update(kind=result["kind"], status="available" if usable else "empty",
                 evidence=evidence.name, items=len(items), warnings=warnings)
    if usable and (review_only or incomplete_captions or entry.get("pending_pages") or entry.get("asr_incomplete")
                   or entry.get("speech_pending") or entry.get("frames_pending") or
                   entry.get("transcript_coverage", {}).get("status") == "partial"):
        entry["status"] = "partial"
    if part and usable and state:
        try:
            remember_root(state, part.root)
        except OSError as error:
            warnings.append(f"未能记住缓存目录：{error}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("sources", nargs="*", help="本地文件、课程目录、BV 号或 B 站视频链接")
    parser.add_argument("--extend", type=Path, help="在既有 manifest.json 资料包的副本中追加资料")
    parser.add_argument("--replace-source", help="仅当确认是一份新版材料时，与 --extend 一起指定旧来源编号")
    parser.add_argument("--progress", action="store_true", help="提前在标准错误输出可续读的清单路径和进度")
    parser.add_argument("--check", action="store_true", help="仅检查本地读取工具，不处理材料")
    parser.add_argument("--ocr", metavar="ENGINE_OR_LANG", help="本机 rapidocr 或 Tesseract 语言名，如 chi_sim+eng")
    parser.add_argument("-o", "--output", type=Path, help="资料包的父目录，默认为系统临时目录")
    parser.add_argument("--transcript", type=Path, help="为单个本地音视频指定现成的转写文件")
    parser.add_argument("--asr-model", help="已下载的 SenseVoice 模型目录或本地 faster-whisper 模型")
    parser.add_argument("--media-mode", choices=["quick", "detailed", "frames"], default="detailed",
                        help="快速预览、按画面变化抽帧（默认）或只取 --frame-at 指定画面")
    local = parser.add_mutually_exclusive_group()
    local.add_argument("--bv-material", type=Path, help="与单个 BV/分 P 对应的本地视频或字幕")
    local.add_argument("--bv-cache", type=Path, help="在指定的本地缓存目录按 BV 与分 P 匹配")
    parser.add_argument("--all-parts", action="store_true", help="指定缓存目录时也按顺序导入未指定分 P 的 BV 全部本地分 P")
    parser.add_argument("--list-parts", action="store_true", help="仅清点 BV 的本地分 P，不读取音视频")
    parser.add_argument("--no-cache", action="store_true", help="本次跳过历史目录和分析缓存的读写")
    parser.add_argument("--pdf-page", action="append", help="指定 PDF 页码或范围，如 3 或 5-10，可重复")
    parser.add_argument("--frame-at", type=float, action="append", help="额外读取指定秒数的画面，可重复")
    args = parser.parse_args(argv)
    if args.check:
        if args.sources:
            parser.error("--check 仅做环境检查，请勿同时指定资料")
        from intake_tools import capabilities
        print(json.dumps(capabilities(), ensure_ascii=False))
        return 0
    if not args.sources:
        parser.error("请提供至少一份资料，或用 --check 检查环境")
    if args.ocr and not re.fullmatch(r"[a-zA-Z0-9_]+(?:\+[a-zA-Z0-9_]+)*", args.ocr):
        parser.error("--ocr 需要语言名，例如 chi_sim+eng")
    try:
        args.pdf_page = pdf_selection(args.pdf_page)
        bvs = [parse_bv(value) for value in args.sources]
    except ValueError as error:
        parser.error(str(error))
    if args.bv_material and (len(bvs) != 1 or not bvs[0]):
        parser.error("--bv-material 只能与一个 BV 来源配对")
    if args.bv_cache and not any(bvs):
        parser.error("--bv-cache 需要至少一个 BV 来源")
    if args.list_parts and (not all(bvs) or args.bv_material or args.transcript or args.frame_at or args.pdf_page):
        parser.error("--list-parts 仅用于清点本地 BV 来源")
    if args.all_parts and (not any(bvs) or args.bv_material or args.transcript or args.frame_at):
        parser.error("--all-parts 需要 BV，独立转写、补帧或直接配对请指定单个分 P")
    paths = [args.bv_material if bv else Path(value) for value, bv in zip(args.sources, bvs)]
    one_media = len(paths) == 1 and (
        (paths[0] is not None and paths[0].suffix.lower() in MEDIA) or bool(bvs[0] and not args.bv_material))
    if args.transcript and not one_media:
        parser.error("--transcript 需要指定唯一一个音视频文件")
    if args.pdf_page and (len(paths) != 1 or not paths[0] or paths[0].suffix.lower() != ".pdf"):
        parser.error("--pdf-page 需要一份 PDF 和从 1 开始的页码")
    if args.frame_at and (not one_media or any(not math.isfinite(t) or t < 0 for t in args.frame_at)):
        parser.error("--frame-at 需要一份视频和非负的秒数")
    if args.media_mode == "frames" and (not args.frame_at or args.transcript or args.asr_model):
        parser.error("frames 模式仅用于 --frame-at 补帧，请移除转写选项")
    if args.extend and args.list_parts:
        parser.error("清点分 P 时不能追加资料包")
    if args.replace_source and (not args.extend or args.media_mode == "frames" or len(paths) != 1
                                or any(bvs) or not paths[0]
                                or paths[0].is_dir() or paths[0].suffix.lower() == ".zip"):
        parser.error("--replace-source 需要 --extend 和一份明确的新版文件")
    if args.output:
        args.output.mkdir(parents=True, exist_ok=True)
    bundle = Path(tempfile.mkdtemp(prefix="finals-intake-", dir=args.output)).resolve()
    try:
        records = extend_bundle(args.extend, bundle) if args.extend else []
    except (ValueError, OSError, KeyError, TypeError, AttributeError) as error:
        parser.error(f"无法安全复用原资料包：{error}")
    replace = next((r for r in records if r["id"] == args.replace_source and not r.get("superseded_by")), None)
    if args.replace_source and not replace:
        parser.error("找不到指定的有效旧来源")
    first_new = len(records)
    manifest = {"schema_version": 1, "sources": records, "in_progress": True}
    target = bundle / "manifest.json"
    if args.progress:
        save_json(target, manifest)
        print(os.fspath(target), file=sys.stderr, flush=True)
    from media_cache import state_directory
    state = None if args.no_cache else state_directory()
    for index, (entry, path, matches) in enumerate(expand_sources(args, bvs, state), first_new + 1):
        entry["id"] = f"S{index:02d}"
        if "status" not in entry:
            try:
                process_source(entry, path, matches, bundle / entry["id"], args, state)
            except (OSError, ValueError, RuntimeError, ImportError, subprocess.SubprocessError) as error:
                entry.update(status="error", items=0, warnings=[str(error)])
        if replace and entry["status"] == "available":
            # A byte-for-byte backup of a retired notice must not re-enter the plan.
            for old in records:
                if not old.get("superseded_by") and (old is replace or
                        (replace.get("sha256") and replace["sha256"] == old.get("sha256"))):
                    old["superseded_by"] = entry["id"]
            entry["replaces"] = replace["id"]
        elif replace:
            entry["candidate_for"] = replace["id"]
            entry.setdefault("warnings", []).append("新版未完整取得，原版本仍保留，需核对后再替换。")
        records.append(entry)
        if args.progress and (index <= first_new + 10 or index % 20 == 0 or "media_mode" in entry):
            mark_copies(records)
            save_json(bundle / "progress.tmp", manifest)
            (bundle / "progress.tmp").replace(target)
            print(f"{entry['id']} {entry['status']}", file=sys.stderr, flush=True)
    mark_copies(records)
    manifest["in_progress"] = False
    save_json(bundle / "progress.tmp", manifest)
    (bundle / "progress.tmp").replace(target)
    print(os.fspath(target))
    return int(any(s["status"] == "error" for s in records[first_new:]))


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
