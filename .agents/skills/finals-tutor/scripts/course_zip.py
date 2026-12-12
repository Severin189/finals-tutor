"""Unpack one local course ZIP without following links or opening nested archives."""

from pathlib import Path
import re
import shutil
import stat
from zipfile import BadZipFile, ZIP_DEFLATED, ZIP_STORED, ZipFile, ZipInfo
import zlib


MAX_ENTRIES = 4096
MAX_FILE_BYTES = 8 * 1024**3
MAX_TOTAL_BYTES = 16 * 1024**3
MAX_RATIO = 500
ARCHIVES = {".zip", ".rar", ".7z", ".tar", ".gz", ".bz2", ".xz", ".tgz"}


def _name(info: ZipInfo) -> str:
    name = info.orig_filename
    if "\0" not in name and info.filename.replace("\\", "/") != name.replace("\\", "/"):
        # Newer Python releases honor the validated Info-ZIP Unicode path field.
        name = info.filename
    elif not info.flag_bits & 0x800 and not name.isascii():
        # zipfile interprets legacy Windows filenames as CP437. Recover their
        # original bytes before converting separators (GBK may contain 0x5c).
        raw = name.encode("cp437")
        for encoding in ("utf-8", "gb18030"):
            try:
                name = raw.decode(encoding)
                break
            except UnicodeDecodeError:
                pass
    return re.sub(r"^(?:\./)+", "", name.replace("\\", "/"))


def _natural_key(path: Path):
    return tuple(int(part) if i % 2 else part
                 for i, part in enumerate(re.split(r"([0-9]+)", path.as_posix().casefold())))


def _validate(info: ZipInfo, name: str, remaining: int) -> None:
    if (stat.S_IFMT(info.external_attr >> 16) not in (0, stat.S_IFREG)
            or info.external_attr & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError("跳过链接或特殊文件")
    parts = name.split("/")
    if len(parts) > 64 or any(
        not part or len(part) > 255 or part.endswith((" ", "."))
        or re.search(r'[\x00-\x1f<>:"|?*]', part)
        or re.fullmatch(r"CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:LPT|COM)[0-9¹²³]",
                        part.partition(".")[0].rstrip().upper())
        for part in parts
    ):
        raise ValueError("不安全或过长的文件路径")
    if info.flag_bits & 1:
        raise ValueError("无法读取加密文件")
    if info.compress_type not in (ZIP_STORED, ZIP_DEFLATED):
        raise ValueError("不支持此压缩方式")
    if Path(name).suffix.lower() in ARCHIVES:
        raise ValueError("仅展开一层，跳过内嵌压缩包")
    if info.file_size > MAX_FILE_BYTES or info.file_size > remaining:
        raise ValueError("超过单文件或累计解压大小限制")
    if info.file_size > MAX_RATIO * info.compress_size:
        raise ValueError("解压比例过高")


def _copy(archive: ZipFile, info: ZipInfo, target: Path) -> None:
    with archive.open(info) as source:
        output = target.open("xb")
        try:
            with output:
                shutil.copyfileobj(source, output, length=1024 * 1024)
                if output.tell() != info.file_size:
                    raise ValueError("文件长度不完整")
        except Exception:
            target.unlink(missing_ok=True)
            raise


def unpack_course(path: Path, destination: Path) -> tuple[list[Path], list[str]]:
    """Return usable paths and per-member warnings. The destination must be empty."""
    try:
        destination.mkdir(parents=True, exist_ok=True)
        attrs = destination.lstat()
        if (stat.S_ISLNK(attrs.st_mode)
                or getattr(attrs, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                or any(destination.iterdir())):
            raise ValueError("解压位置必须是空目录，不能使用链接。")
        root = destination.resolve()
        archive = ZipFile(path)
    except (BadZipFile, OSError, UnicodeError) as exc:
        raise ValueError(f"无法打开课程 ZIP 或解压目录：{exc}") from exc

    files = []
    warnings = []
    seen = set()
    remaining = MAX_TOTAL_BYTES
    with archive:
        entries = archive.infolist()
        if len(entries) > MAX_ENTRIES:
            warnings.append(f"ZIP 条目过多，第 {MAX_ENTRIES + 1} 项起共 {len(entries) - MAX_ENTRIES} 项未读取。")
        for info in entries[:MAX_ENTRIES]:
            name = _name(info)
            if name.endswith("/") and not info.file_size:
                continue
            try:
                _validate(info, name, remaining)
                if name.casefold() in seen:
                    raise ValueError("同名文件已导入，未覆盖")
                target = destination / name
                if not target.resolve().is_relative_to(root):
                    raise ValueError("路径超出解压目录")
                target.parent.mkdir(parents=True, exist_ok=True)
                # Charge failed reads too. ZipExtFile bounds reads by file_size.
                remaining -= info.file_size
                _copy(archive, info, target)
                seen.add(name.casefold())
                files.append(target)
            except (ValueError, BadZipFile, OSError, RuntimeError, zlib.error, EOFError) as exc:
                warnings.append(f"{name!r} 未导入：{exc}")
    return sorted(files, key=_natural_key), warnings
