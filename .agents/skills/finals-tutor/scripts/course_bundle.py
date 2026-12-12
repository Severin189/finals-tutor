"""Local course folders, source identity and immutable extension of existing bundles."""

from hashlib import sha256
import json
from pathlib import Path
import shutil
import stat

from course_zip import _natural_key

MAX_ENTRIES = 4096
EXCLUDED = {"node_modules", "__pycache__", "__macosx", "$recycle.bin", "system volume information"}


def _special(path):
    attrs = path.lstat()
    mask = stat.FILE_ATTRIBUTE_HIDDEN | stat.FILE_ATTRIBUTE_SYSTEM | stat.FILE_ATTRIBUTE_REPARSE_POINT
    return stat.S_ISLNK(attrs.st_mode) or bool(getattr(attrs, "st_file_attributes", 0) & mask)


def _previous_output(path):
    return path.name.startswith("finals-intake-") or (
        (path / "manifest.json").is_file() and (path / "S01.json").is_file())


def folder_files(folder, supported):
    """List one explicitly supplied course tree. Never follow links or enter app caches."""
    if _special(folder):
        raise ValueError("请指定实际课程目录，不要使用链接或隐藏目录。")
    root = folder.resolve()
    if root in (Path(root.anchor), Path.home().resolve()):
        raise ValueError("请限定到课程文件夹，不直接导入整个用户目录或磁盘。")
    if _previous_output(root):
        raise ValueError("这是已生成的资料包。请直接读清单，补交文件可用 --extend。")
    files, warnings = [], []
    todo = [root]
    visited = skipped = unsupported = 0
    while todo:
        parent = todo.pop()
        try:
            for path in parent.iterdir():
                visited += 1
                if visited > MAX_ENTRIES:
                    warnings.append(f"目录超过 {MAX_ENTRIES} 项，未全部展开，请按课程或章节分批导入。")
                    todo.clear()
                    break
                if path.name.startswith((".", "~$")) or path.name.casefold() in EXCLUDED:
                    skipped += 1
                    continue
                rel = path.relative_to(root)
                try:
                    if _special(path) or not path.resolve().is_relative_to(root):
                        skipped += 1
                    elif path.is_dir():
                        if _previous_output(path) or (path / "pyvenv.cfg").is_file():
                            continue
                        if len(rel.parts) >= 32:
                            warnings.append(f"目录层级过深，未读取 {rel.as_posix()}")
                        else:
                            todo.append(path)
                    elif path.suffix.lower() in supported and path.is_file():
                        files.append(rel)
                    else:
                        unsupported += 1
                        if unsupported <= 8:
                            warnings.append(f"未处理的格式：{rel.as_posix()}")
                except OSError as error:
                    warnings.append(f"无法确认 {rel.as_posix()}：{error}")
        except OSError as error:
            warnings.append(f"目录未读完：{error}")
    if skipped:
        warnings.append(f"已略过 {skipped} 个隐藏、临时或链接条目。")
    if unsupported > 8:
        warnings.append(f"另有 {unsupported - 8} 个不支持的条目，请检查原目录。")
    return sorted(files, key=_natural_key), warnings


def fingerprint(path):
    """Exact bytes only. Never infer a duplicate just because two filenames match."""
    if not path.is_file() or path.stat().st_size > 96 * 1024**2:
        return None
    digest = sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def mark_copies(records):
    seen, retired = {}, {}
    for entry in records:
        entry.pop("duplicate_of", None)
        digest = entry.get("sha256")
        if not digest:
            continue
        if entry.get("superseded_by"):
            retired[digest] = entry["superseded_by"]
            continue
        # An old file can reappear in an end-of-semester backup. Only an
        # explicit replacement may reinstate a version already retired.
        if digest in retired and digest not in seen and not entry.get("replaces"):
            entry["superseded_by"] = retired[digest]
            continue
        # Partial scans of the same PDF may cover different page ranges.
        if entry["status"] != "available":
            continue
        original = seen.setdefault(digest, entry["id"])
        if original != entry["id"]:
            entry["duplicate_of"] = original


def local_file(root, relative):
    if not isinstance(relative, str) or not relative or "\\" in relative or ":" in relative:
        raise ValueError("无效资料包路径")
    path = Path(relative)
    if path.is_absolute() or ".." in path.parts or path.anchor:
        raise ValueError("资料条目路径超出资料包目录")
    full = root / path
    if not full.resolve().is_relative_to(root) or not full.is_file():
        raise ValueError(f"资料包文件缺失或越界：{relative}")
    return full


def read_rows(root, source):
    path = local_file(root, source["evidence"])
    rows = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(rows, list) or not all(isinstance(r, dict) and isinstance(r.get("locator"), str) for r in rows):
        raise ValueError(f"{source['id']} 证据格式不正确")
    return rows


def _assets(source, rows):
    if "analysis" in source:
        yield source["analysis"]
    for row in rows:
        if "image" in row:
            yield row["image"]
        for region in row.get("ocr_regions", []):
            yield region["image"]


def previous_topic_ids(root):
    """Carry only the name/ID index. Old evidence and scope decisions need a fresh check."""
    for filename in ("course-map.json", "topic-ids.json"):
        if not (root / filename).is_file():
            continue
        data = json.loads(local_file(root, filename).read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict) or "topic_ids" not in data:
            continue
        ids = data["topic_ids"]
        if not isinstance(ids, dict) or not all(
                name.strip() and isinstance(code, str) and code.strip() for name, code in ids.items()):
            raise ValueError("旧资料包的知识点编号表无效")
        return ids
    return {}


def extend_bundle(previous, target):
    """Copy just the review evidence with stable references. Never mutate the original."""
    root = previous.resolve().parent
    manifest = json.loads(previous.read_text(encoding="utf-8-sig"))
    if not isinstance(manifest, dict) or manifest.get("schema_version") != 1 or manifest.get("in_progress"):
        raise ValueError("请使用已完成导入的本地资料包清单。")
    records = manifest.get("sources")
    if not isinstance(records, list):
        raise ValueError("原清单缺少来源列表。")
    for index, source in enumerate(records, 1):
        sid = f"S{index:02d}"
        if not isinstance(source, dict) or source.get("id") != sid or "status" not in source or "name" not in source:
            raise ValueError(f"原清单的来源编号或内容不完整：{sid}")
        source.pop("local_video", None)
        if "evidence" not in source:
            if "analysis" in source:
                raise ValueError(f"{sid} 缺少原始证据")
            continue
        if source["evidence"] != f"{sid}.json":
            raise ValueError(f"{sid} 证据文件不属于该来源")
        rows = read_rows(root, source)
        if len(rows) != source.get("items"):
            raise ValueError(f"{sid} 条目数不符，请重新导入缺损来源。")
        for relative in set(_assets(source, rows)):
            path = local_file(root, relative)
            if path.relative_to(root).parts[0] != sid or path.suffix.lower() not in {
                    ".png", ".jpg", ".jpeg", ".bmp", ".gif", ".webp", ".md"}:
                raise ValueError(f"{sid} 附件路径无效")
            output = target / relative
            output.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, output)
        shutil.copyfile(root / source["evidence"], target / source["evidence"])
    ids = previous_topic_ids(root)
    if ids:
        (target / "topic-ids.json").write_text(
            json.dumps({"topic_ids": ids}, ensure_ascii=False, indent=2), encoding="utf-8")
    return records
