"""Extract local lecture evidence from recordings using their playback timeline."""

from __future__ import annotations

import json
import math
import re
import subprocess
import tempfile
from pathlib import Path


_VIDEO_SUFFIXES = {".avi", ".m4v", ".mkv", ".mov", ".mp4", ".mpeg", ".mpg", ".mts", ".ts", ".webm", ".wmv"}
_SUBTITLE_SUFFIXES = (".srt", ".vtt")
_IMAGE_SUBTITLES = {"dvb_subtitle", "dvd_subtitle", "hdmv_pgs_subtitle", "xsub"}
_TIME_RE = re.compile(r"(?:(\d+):)?(\d{2}):(\d{2})(?:[.,](\d{1,3}))?")
_SCENE_RE = re.compile(r"pts_time:\s*(\S+).*?lavfi\.scene_score=(\S+)", re.DOTALL)
_FRAME_RE = re.compile(r"\bpts_time:\s*(\S+)")
_MAX_SCENE_CHANGES = 12  # At most two frames per change, in addition to regular coverage.
_MAX_INTERVALS = 16


def _run(command: list[str], timeout: int) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command, capture_output=True, encoding="utf-8", errors="replace", timeout=timeout, check=True,
    )


def _ffmpeg(path: Path, *arguments: str, input_options: tuple[str, ...] = ()) -> list[str]:
    return [
        "ffmpeg", "-hide_banner", "-nostdin", "-protocol_whitelist", "file,pipe",
        *input_options, "-i", str(path), *arguments,
    ]


def _probe(path: Path) -> dict:
    result = _run([
        "ffprobe", "-v", "error", "-protocol_whitelist", "file,pipe", "-show_streams", "-show_format", "-of", "json",
        str(path),
    ], timeout=30)
    return json.loads(result.stdout)


def _video_track(tracks: list[dict]) -> dict | None:
    return next((track for track in tracks if track.get("codec_type") == "video"
                 and not track.get("disposition", {}).get("attached_pic")), None)


def _error_detail(error: BaseException) -> str:
    if isinstance(error, subprocess.TimeoutExpired):
        return "处理超时"
    if isinstance(error, subprocess.CalledProcessError) and (detail := (error.stderr or "").strip()):
        return detail.splitlines()[-1][:200]
    return str(error).strip().splitlines()[0][:200] if str(error).strip() else type(error).__name__


def _seconds(value: object) -> float | None:
    try:
        number = float(value)
    except (ValueError, TypeError):
        return None
    return number if math.isfinite(number) else None


def _video_duration(video: dict, probe: dict) -> float | None:
    properties = probe.get("format", {})
    stream_duration = _seconds(video.get("duration"))
    if stream_duration is not None and stream_duration > 0:
        stream_start = _seconds(video.get("start_time")) or 0.0
        media_start = _seconds(properties.get("start_time")) or 0.0
        return stream_duration + max(0.0, stream_start - media_start)
    duration = _seconds(properties.get("duration"))
    return duration if duration is not None and duration > 0 else None


def _frame_period(video: dict) -> float:
    rate = video.get("avg_frame_rate", "").split("/", maxsplit=1)
    if len(rate) == 2 and (num := _seconds(rate[0])) and (den := _seconds(rate[1])):
        return max(0.001, den / num)
    return 0.04


def _time_label(milliseconds: int) -> str:
    seconds, ms = divmod(milliseconds, 1000)
    hours, seconds = divmod(seconds, 3600)
    minutes, seconds = divmod(seconds, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}.{ms:03d}"


def _parse_timestamp(match: re.Match[str]) -> int:
    hours, minutes, seconds, fraction = match.groups()
    return ((int(hours or 0) * 60 + int(minutes)) * 60 + int(seconds)) * 1000 + int((fraction or "").ljust(3, "0"))


def _transcript_item(text: str, locator: str, start: int | None = None, end: int | None = None) -> dict:
    item = {"type": "transcript", "locator": locator, "text": text}
    if start is not None:
        item["start_ms"] = start
    if end is not None and start is not None and end >= start:
        item["end_ms"] = end
    return item


def _document_transcript(path: Path, warnings: list[str]) -> list[dict]:
    from documents import extract_document

    try:
        document = extract_document(path)
    except (ValueError, OSError, RuntimeError, ImportError) as error:
        warnings.append(f"读取转写 {path.name} 失败：{_error_detail(error)}")
        return []
    warnings.extend(document.get("warnings", []))
    items = []
    for row in document.get("items", []):
        text = row["text"].strip()
        if not text:
            continue
        locator = row["locator"]
        times = []
        if path.suffix.lower() in _SUBTITLE_SUFFIXES:
            times = [_parse_timestamp(match) for match in _TIME_RE.finditer(locator)]
        start = row.get("start_ms", times[0] if times else None)
        end = row.get("end_ms", times[1] if len(times) > 1 else None)
        item = _transcript_item(text, locator, start, end)
        item["transcript_source"] = str(path.resolve())
        items.append(item)
    if not items:
        warnings.append(f"转写 {path.name} 没有可用文字。")
    return items


def _read_embedded_subtitles(path: Path, streams: list[dict], warnings: list[str]) -> list[dict]:
    def priority(stream: dict) -> tuple[bool, bool, bool]:
        disposition = stream.get("disposition", {})
        language = stream.get("tags", {}).get("language", "").lower()
        chinese = language == "zh" or language.startswith("zh-") or language in {"chi", "zho", "cmn"}
        return bool(disposition.get("forced")), not chinese, not bool(disposition.get("default"))

    text_streams = [stream for stream in streams if stream.get("codec_name") not in _IMAGE_SUBTITLES]
    for stream in sorted(text_streams, key=priority):
        try:
            result = _run(
                _ffmpeg(path, "-map", f"0:{stream['index']}", "-c:s", "srt", "-f", "srt", "pipe:1"),
                timeout=120,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if not result.stdout.strip():
            continue
        with tempfile.TemporaryDirectory(prefix="finals-tutor-字幕-") as temp_dir:
            subtitle = Path(temp_dir) / "内嵌字幕.srt"
            subtitle.write_text(result.stdout, encoding="utf-8")
            items = _document_transcript(subtitle, warnings)
        if items:
            for item in items:
                item["transcript_source"] = f"内嵌字幕（轨道 {stream['index']}）"
            if stream.get("disposition", {}).get("forced"):
                warnings.append("使用了内嵌强制字幕，可能只覆盖部分讲解。")
            return items
    if streams:
        warnings.append("内嵌字幕没有可读取的文字轨。")
    return []


def _local_asr(path: Path, model_name: str, warnings: list[str]) -> list[dict]:
    try:
        from faster_whisper import WhisperModel
    except (ImportError, OSError) as error:
        warnings.append(f"未能加载本地 faster-whisper：{_error_detail(error)}。可安装 requirements-asr.txt 中的依赖，或提供现成转写。")
        return []

    try:
        model = WhisperModel(model_name, device="cpu", compute_type="int8", local_files_only=True)
        segments, _ = model.transcribe(str(path), vad_filter=True)
        items = []
        for segment in segments:
            text = segment.text.strip()
            if text:
                start = max(0, round(segment.start * 1000))
                end = max(start, round(segment.end * 1000))
                item = _transcript_item(text, f"{_time_label(start)}–{_time_label(end)}", start, end)
                item["transcript_source"] = "本地 faster-whisper"
                items.append(item)
    except Exception as error:
        warnings.append(f"本地转写失败：{_error_detail(error)}。请核对 requirements-asr.txt 中的依赖和本机模型路径，或提供字幕。")
        return []
    if not items:
        warnings.append("本地转写未识别到可用的语音。")
    return items


def _scene_times(path: Path, track: int, sample_fps: float, warnings: list[str]) -> list[tuple[float, float]]:
    filter_graph = (
        f"scale='min(iw,320)':-2,fps={sample_fps:.8f}:round=up,"
        "select='gte(scene,0.035)',metadata=print:key=lavfi.scene_score"
    )
    try:
        result = _run(
            _ffmpeg(path, "-loglevel", "info", "-nostats", "-map", f"0:{track}", "-an", "-sn", "-dn",
                    "-vf", filter_graph, "-f", "null", "-"),
            timeout=150,
        )
    except (OSError, subprocess.SubprocessError) as error:
        warnings.append(f"未能完成画面变化检测，改按时间抽帧：{_error_detail(error)}。")
        return []

    changes = []
    for match in _SCENE_RE.finditer(result.stderr):
        time = _seconds(match[1])
        score = _seconds(match[2])
        if time is not None and score is not None and time >= 0:
            changes.append((time, score))
    return changes


def _capture_times(
    duration: float | None, changes: list[tuple[float, float]], sample_period: float = 0.5, frame_period: float = 0.04,
) -> list[float]:
    if duration is not None and duration > 0:
        last = max(0.0, duration - max(frame_period, min(0.5, duration / 4)))
        intervals = min(_MAX_INTERVALS, max(1, math.ceil(duration / 30)))
        regular = [last * i / intervals for i in range(intervals + 1)]
    else:
        regular = [0.0]

    # A burst of transitions in a short section should not take the entire budget.
    span = duration or max((time for time, _ in changes), default=1.0) or 1.0
    buckets: dict[int, tuple[float, float]] = {}
    for time, score in changes:
        if duration is not None and time >= duration:
            continue
        bucket = min(_MAX_SCENE_CHANGES - 1, int(time / span * _MAX_SCENE_CHANGES))
        if bucket not in buckets or score > buckets[bucket][1]:
            buckets[bucket] = (time, score)
    # The preceding sample may be the only view of a board before it is erased.
    scene_frames = [stamp for time, _ in buckets.values() for stamp in (max(0.0, time - sample_period), time)]
    scene_frames = [stamp for stamp in scene_frames if all(abs(stamp - sampled) >= 0.15 for sampled in regular)]
    return sorted(set(regular + scene_frames))


def _read_frame(path: Path, track: int, time: float, frame: Path, *, through: float | None = None) -> dict:
    input_options = ("-ss", f"{time:.6f}")
    filters = "showinfo,scale='min(iw,1600)':-2"
    if through is not None:
        end = through - time
        input_options += ("-t", f"{end + 0.05:.6f}")
        # Keep the last visible frame at the requested time. The small tolerance
        # compensates for timestamp rounding by the container and seek timebase.
        filters = f"trim=end={end + 0.001:.6f},{filters},reverse"
    try:
        result = _run(
            _ffmpeg(path, "-y", "-loglevel", "info", "-nostats", "-map", f"0:{track}",
                    "-frames:v", "1", "-vf", filters, "-q:v", "2", "-update", "1", str(frame),
                    input_options=input_options),
            timeout=25,
        )
        if not frame.is_file() or not frame.stat().st_size:
            raise OSError("视频在此时刻没有可解码的画面")
    except (OSError, subprocess.SubprocessError):
        frame.unlink(missing_ok=True)
        raise

    # FFmpeg reports the frame PTS relative to the seek. Retain the actual
    # frame time even when the requested instant falls between two frames.
    timestamps = _FRAME_RE.findall(result.stderr)
    offset = _seconds(timestamps[-1] if through is not None else timestamps[0]) if timestamps else None
    milliseconds = max(0, round((time + (offset or 0.0)) * 1000))
    return {
        "type": "frame", "locator": _time_label(milliseconds), "start_ms": milliseconds,
        "image": str(frame.resolve()), "text": "视频关键帧，需查看图片识别画面内容。",
    }


def extract_frame_at(path: Path, assets_dir: Path, seconds: float) -> dict:
    """Extract the visible frame around a requested playback time."""
    if not math.isfinite(seconds) or seconds < 0:
        raise ValueError("补帧时间必须是大于或等于零的有限秒数。")
    path = path.resolve()
    try:
        probe = _probe(path)
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        raise ValueError(f"无法读取视频轨道：{_error_detail(error)}。") from error
    video = _video_track(probe.get("streams", []))
    if video is None:
        raise ValueError("媒体没有可解码的视频画面。")
    duration = _video_duration(video, probe)
    if duration is not None and seconds >= duration:
        raise ValueError(f"补帧时间超出视频范围（{duration:.3f} 秒）。")
    frame = assets_dir / f"requested-{round(seconds * 1000):012d}.jpg"
    try:
        assets_dir.mkdir(parents=True, exist_ok=True)
        if seconds > 0:
            search_window = max(0.35, min(8.0, 2 * _frame_period(video)))
            try:
                return _read_frame(path, video["index"], max(0.0, seconds - search_window), frame, through=seconds)
            except OSError:
                # A track may begin after the requested time. Return the first
                # available image and report its actual playback position.
                pass
        return _read_frame(path, video["index"], seconds, frame)
    except (OSError, subprocess.SubprocessError) as error:
        raise ValueError(f"无法提取指定时刻的画面：{_error_detail(error)}。") from error


def _capture_frames(
    path: Path, assets_dir: Path, video: dict, duration: float | None, warnings: list[str],
) -> list[dict]:
    try:
        assets_dir.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        warnings.append(f"无法写入关键帧目录：{_error_detail(error)}。")
        return []

    # Limit the comparison rate on very long lectures while scanning the full timeline.
    track = video["index"]
    sample_fps = min(2.0, 18000 / duration) if duration else 1.0
    changes = _scene_times(path, track, sample_fps, warnings)
    times = _capture_times(duration, changes, 1.0 / sample_fps, _frame_period(video))
    items = []
    seen_times = set()
    failures = 0
    consecutive_timeouts = 0
    for index, time in enumerate(times, start=1):
        frame = assets_dir / f"frame-{index:03d}.jpg"
        try:
            item = _read_frame(path, track, time, frame)
        except (OSError, subprocess.SubprocessError) as error:
            failures += 1
            consecutive_timeouts = consecutive_timeouts + 1 if isinstance(error, subprocess.TimeoutExpired) else 0
            if consecutive_timeouts == 3 or isinstance(error, (FileNotFoundError, PermissionError)):
                failures += len(times) - index
                break
            continue

        consecutive_timeouts = 0
        if item["start_ms"] in seen_times:
            frame.unlink()
            continue
        seen_times.add(item["start_ms"])
        items.append(item)

    if failures:
        warnings.append(f"有 {failures} 个候选时刻未能提取画面。")
    if not items:
        warnings.append("没有可用关键帧，当前结果不能用于核对画面。")
    return items


def extract_media(
    path: Path, assets_dir: Path, transcript: Path | None = None, asr_model: str | None = None,
) -> dict:
    """Return evidence with absolute image paths and millisecond positions when known."""
    path = path.resolve()
    warnings: list[str] = []
    kind = "video" if path.suffix.lower() in _VIDEO_SUFFIXES else "audio"
    probe = None
    try:
        probe = _probe(path)
    except FileNotFoundError:
        warnings.append("未找到 ffprobe，无法确认媒体轨道和时长。")
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        warnings.append(f"无法读取媒体轨道：{_error_detail(error)}。")

    tracks = probe.get("streams", []) if probe is not None else []
    video = _video_track(tracks)
    audio = any(track.get("codec_type") == "audio" for track in tracks)
    if probe is not None and (video is not None or audio):
        kind = "video" if video is not None else "audio"

    items = _document_transcript(transcript, warnings) if transcript is not None else []
    if not items:
        for suffix in _SUBTITLE_SUFFIXES:
            candidate = path.with_suffix(suffix)
            if candidate.is_file() and (transcript is None or candidate != transcript.resolve()):
                items = _document_transcript(candidate, warnings)
                if items:
                    break
    if not items:
        items = _read_embedded_subtitles(path, [track for track in tracks if track.get("codec_type") == "subtitle"], warnings)

    if probe is not None and not audio:
        warnings.append("媒体没有音轨。")
    if not items and asr_model and (audio or probe is None):
        items = _local_asr(path, asr_model, warnings)
    if not items:
        warnings.append("没有可用转写，无法核对老师的口述；可提供字幕或显式选择本地 ASR 模型。")

    if video is not None:
        items.extend(_capture_frames(path, assets_dir, video, _video_duration(video, probe), warnings))
    elif kind == "video":
        warnings.append("没有可解码的视频画面。")

    items.sort(key=lambda item: item.get("start_ms", -1))
    return {"kind": kind, "items": items, "warnings": warnings}
