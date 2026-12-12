"""Index Bilibili desktop caches by BV and part, then prepare selected local media."""

from dataclasses import dataclass
import json
from pathlib import Path
import re
import subprocess
import tempfile

from bili_roots import is_linked


@dataclass(frozen=True)
class LocalPart:
    root: Path
    folder: Path
    number: int
    title: str
    cid: str
    status: str


def _scan(root: Path, bvid: str):
    root = root.absolute()
    if root.drive.startswith("\\\\") or is_linked(root) or not root.is_dir():
        return
    for folder in [root, *root.iterdir()]:
        metadata = folder / "videoInfo.json"
        try:
            if is_linked(folder) or not folder.is_dir() or is_linked(metadata) or not metadata.is_file():
                continue
            info = json.loads(metadata.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError, RecursionError):
            continue
        if not isinstance(info, dict) or info.get("bvid") != bvid:
            continue
        number = str(info.get("p"))
        if not (number.isdecimal() and len(number) <= 6 and int(number) > 0):
            continue
        yield LocalPart(root, folder, int(number), str(info.get("title") or ""),
                        str(info.get("cid") or ""), str(info.get("status") or ""))


def find_parts(roots, bvid: str) -> dict[int, list[LocalPart]]:
    """Keep ambiguous matches visible, including copies on different drives."""
    matches = {}
    seen = set()
    for root in roots:
        try:
            for part in _scan(root, bvid):
                if part.folder not in seen:
                    seen.add(part.folder)
                    matches.setdefault(part.number, []).append(part)
        except OSError:
            continue
    return dict(sorted(matches.items()))


def select_part(matches, bvid: str, number: int) -> LocalPart:
    parts = matches.get(number, [])
    if not parts:
        raise ValueError(f"指定缓存目录中未找到 {bvid} 第 {number} P 的有效记录。")
    if len(parts) > 1:
        raise ValueError(f"{bvid} 第 {number} P 有多份缓存，请指定其中一个分 P 目录。")
    part = parts[0]
    if part.status and part.status.lower() not in {"completed", "complete", "finished", "done"}:
        raise ValueError(f"{bvid} 第 {number} P 未确认下载完成，请检查客户端的离线缓存。")
    return part


def _input_options(path: Path) -> list[str]:
    """Accept ordinary MP4 or the known zero-prefixed desktop track layout."""
    with path.open("rb") as media:
        prefix = media.read(9)
        offset = 9 if path.suffix.lower() == ".m4s" and prefix == b"000000000" else 0
        media.seek(offset)
        if media.read(8)[4:] != b"ftyp":
            raise ValueError("仅支持可直接读取的本地 MP4 或音视频双轨缓存。")
        # Inspect movie metadata only, skipping potentially very large mdat boxes.
        media.seek(offset)
        while header := media.read(8):
            size, box = int.from_bytes(header[:4], "big"), header[4:]
            if size < 8 or box == b"pssh":
                break
            if box == b"moov":
                if size > 32 * 1024 * 1024:
                    break
                data = media.read(size - 8)
                # Ordinary MP4 sample tables can have absolute byte offsets. Only
                # skip a prefix for fragmented tracks with their own movie fragments.
                if len(data) != size - 8 or (offset and b"mvex" not in data):
                    break
                if any(tag in data for tag in (b"enca", b"encv", b"pssh", b"tenc")):
                    break
                return ["-protocol_whitelist", "file", "-f", "mov", "-skip_initial_bytes", str(offset),
                        "-i", str(path)]
            media.seek(size - 8, 1)
    raise ValueError("缓存格式不支持、受保护或未下载完整，请提供可读的原片或字幕。")


def _run(command: list[str]) -> bytes:
    try:
        return subprocess.run(command, capture_output=True, check=True, timeout=180).stdout
    except FileNotFoundError as error:
        raise ValueError("合并本地音视频轨需要 FFmpeg 和 ffprobe。") from error
    except subprocess.SubprocessError as error:
        raise ValueError("本地缓存音视频轨读取失败，请检查下载是否完整或提供字幕。") from error


def part_files(part: LocalPart) -> list[Path]:
    """Identify the inputs before spending time or space on a remux."""
    files = [path for path in part.folder.iterdir() if path.suffix.lower() in {".mp4", ".m4s"}
             and not is_linked(path) and path.is_file()]
    if len(files) == 1 and files[0].suffix.lower() == ".mp4":
        _input_options(files[0])
        for suffix in (".srt", ".vtt"):
            sidecar = files[0].with_suffix(suffix)
            if is_linked(sidecar):
                raise ValueError("同名字幕是文件链接，请另行提供实际的字幕或视频。")
        return files
    if len(files) != 2 or any(path.suffix.lower() != ".m4s" for path in files):
        raise ValueError("无法唯一确定分 P 的单个 MP4 或两条音视频轨，请指定对应文件。")
    # Desktop tracks often use <cid>-<segment>-<quality>.m4s.
    cids = {match[1] for path in files if (match := re.fullmatch(r"(\d+)-\d+-\d+", path.stem))}
    if part.cid:
        cids.add(part.cid)
    if len(cids) > 1:
        raise ValueError("音视频轨的 CID 与分 P 不一致，请检查对应缓存。")
    return sorted(files)


def prepare_video(files: list[Path], assets: Path) -> Path:
    if len(files) == 1:
        return files[0]
    tracks = {}
    for path in files:
        options = _input_options(path)
        stream = _run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type",
                       "-of", "csv=p=0", *options])
        tracks[stream.strip()] = options
    if set(tracks) != {b"video", b"audio"}:
        raise ValueError("此分 P 需要一条视频轨和一条音频轨。")

    assets.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=assets, suffix=".mp4", delete=False) as target:
        output = Path(target.name)
    try:
        _run(["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-y", *tracks[b"video"], *tracks[b"audio"],
              "-map", "0:v:0", "-map", "1:a:0", "-c", "copy", str(output)])
        return output
    except BaseException:
        output.unlink(missing_ok=True)
        raise


def resolve_local_part(root: Path, bvid: str, part: int, assets: Path) -> Path:
    """Read a specific local part without automatic discovery or persistence."""
    selected = select_part(find_parts([root], bvid), bvid, part)
    return prepare_video(part_files(selected), assets)
