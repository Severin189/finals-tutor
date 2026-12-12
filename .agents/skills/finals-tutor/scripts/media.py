"""Extract local lecture evidence from recordings using their playback timeline."""

from __future__ import annotations

import json
import math
import re
import subprocess
import tempfile
from bisect import bisect_right
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from pathlib import Path


_VIDEO_SUFFIXES = {".avi", ".m4v", ".mkv", ".mov", ".mp4", ".mpeg", ".mpg", ".mts", ".ts", ".webm", ".wmv"}
_SUBTITLE_SUFFIXES = (".srt", ".vtt", ".bcc")
_IMAGE_SUBTITLES = {"dvb_subtitle", "dvd_subtitle", "hdmv_pgs_subtitle", "xsub"}
_TIME_RE = re.compile(r"(?:(\d+):)?(\d{2}):(\d{2})(?:[.,](\d{1,3}))?")
_SCENE_RE = re.compile(r"pts_time:\s*(\S+).*?lavfi\.scene_score=(\S+)", re.DOTALL)
_FRAME_RE = re.compile(r"\bpts_time:\s*(\S+)")
_MAX_SCENE_CHANGES = 12  # At most two frames per change, in addition to regular coverage.
_MAX_INTERVALS = 16
_MAX_PREVIEW_INTERVALS = 120
_ASR_BLOCK_SECONDS = 3600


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


def _stream_offset(track: dict, probe: dict) -> float:
    start = _seconds(track.get("start_time"))
    media_start = _seconds(probe.get("format", {}).get("start_time")) or 0.0
    return max(0.0, start - media_start) if start is not None else 0.0


def _stream_end(track: dict, probe: dict) -> float | None:
    stream_duration = _seconds(track.get("duration"))
    if stream_duration is not None and stream_duration > 0:
        return stream_duration + _stream_offset(track, probe)
    duration = _seconds(probe.get("format", {}).get("duration"))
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
        for field in ("review_only", "hidden", "has_strike", "check_visual"):
            if row.get(field):
                item[field] = row[field]
        if document["kind"] in {"srt", "vtt", "bcc"} and end is None:
            item["review_only"] = True
        item["transcript_source"] = str(path.resolve())
        items.append(item)
    if items and all(row.get("review_only") for row in items):
        warnings.append(f"转写 {path.name} 只有待核对内容，请单独核实原件，继续查找其他音轨证据。")
        return []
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


def _transcript_coverage(items: list[dict], audio: dict | None, probe: dict | None, warnings: list[str]) -> dict:
    """Check original cue intervals, without treating gaps as proof of speech or silence."""
    coverage = {"status": "unknown", "gaps_ms": [], "asr_items": 0}
    if probe is not None and audio is None:
        coverage["status"] = "not_applicable"
        return coverage

    intervals = sorted((row["start_ms"], row["end_ms"]) for row in items if "end_ms" in row)
    if not intervals:
        warnings.append("转写没有可定位的起止时间，音轨覆盖情况未知。请核对是否包含全部口述。")
        return coverage

    # FFmpeg and the subtitles use playback time. Exclude any lead-in before
    # the first audio stream and any video trailer after that stream ends.
    first = round(_stream_offset(audio, probe) * 1000) if audio else 0
    stop = _stream_end(audio, probe) if audio else None
    if stop is None or round(stop * 1000) <= first:
        warnings.append("无法确定音轨时长，字幕覆盖情况未知。")
        return coverage
    last = round(stop * 1000)

    # Ignore brief pauses. Scale with short clips, but still flag a 15 s
    # omission in a long lecture. A sentinel also checks the trailing gap.
    threshold = min(15000, max(2000, (last - first) // 10))
    cursor = first
    gaps = coverage["gaps_ms"]
    intervals.append((last, last))
    for start, end in intervals:
        if min(start, last) - cursor >= threshold:
            gaps.append([cursor, min(start, last)])
        cursor = max(cursor, end)
        if cursor >= last:
            break
    coverage["status"] = "partial" if gaps else "no_obvious_gaps"
    return coverage


def _gap_transcripts(rows: list[dict], gaps: list[list[int]]) -> list[dict]:
    """Keep whole ASR segments once, even when one segment intersects several gaps."""
    ends = [end for _, end in gaps]
    selected = []
    for row in rows:
        start, end = row["start_ms"], row["end_ms"]
        index = bisect_right(ends, start)
        if index == len(gaps) or end <= gaps[index][0]:
            continue
        if start < gaps[index][0] or end > gaps[index][1]:
            row.setdefault("asr_review", []).append("语段跨越空档边界，可能与原字幕重叠，请核对")
        selected.append(row)
    return selected


def _gap_warning(gaps: list[list[int]], count: int, attempted: bool) -> str:
    displayed = gaps if len(gaps) <= 3 else [gaps[0], gaps[1], gaps[-1]]
    labels = "、".join(f"{_time_label(start)}–{_time_label(end)}" for start, end in displayed)
    if len(gaps) > 3:
        labels += f" 等共 {len(gaps)} 处，详见 gaps_ms"
    if count:
        action = f"已保留与空档相交的 {count} 条本地转写，仍请逐段核对口述。"
    elif attempted:
        action = "未取得这些时段的本地转写，请核对原音轨。"
    else:
        action = "这些时段的口述尚未核对，可提供完整字幕或用 --asr-model 补录。"
    return f"原字幕未覆盖以下音轨时段（{labels}）。{action}"


def _asr_ranges(gaps: list[list[int]], duration: float | None) -> list[tuple[int, int]]:
    """Select short stretches of a long recording, or return [] for one full pass."""
    if not gaps or not duration or duration < 300:
        return []
    # Round outwards to whole seconds and keep two more seconds of context
    # on each side. Merge nearby windows to avoid decoding speech twice.
    ranges = []
    for start_ms, end_ms in gaps:
        start = max(0, start_ms // 1000 - 2)
        end = min(math.ceil(duration), math.ceil(end_ms / 1000) + 2)
        if ranges and ranges[-1][1] >= start:
            start = ranges.pop()[0]
        ranges.append((start, end))
    return ranges if sum(end - start for start, end in ranges) < duration / 2 else []


def _audio_command(path: Path, start: float, end: int | None, *output: str,
                   resume_from: int | None = None) -> list[str]:
    # Seeking directly into AAC can shift the resampled waveform by a millisecond.
    # Decode from the same anchor and discard the prefix before recognition. Bound
    # the extra decode work on long lectures, and retain fast lossless seeks.
    anchor = start
    discard = ()
    if (resume_from is not None and 0 < start - resume_from <= _ASR_BLOCK_SECONDS
            and path.suffix.lower() not in {".wav", ".flac"}):
        anchor = resume_from
        discard = ("-ss", str(round(start - anchor, 3)))
    seek = ("-ss", str(anchor)) if anchor else ()
    limit = ("-t", str(end - start)) if end is not None else ()
    return _ffmpeg(path, "-loglevel", "error", "-map", "0:a:0", "-ac", "1", "-ar", "16000",
                   "-af", "aresample=async=1:first_pts=0", *discard, *limit, *output, input_options=seek)


def _audio_parts(path: Path, duration: float | None, ranges: list[tuple[int, int]]):
    # Both faster-whisper paths decode an entire input into memory before VAD.
    # Keep only one hour of a long recording on disk and in memory at a time.
    if not ranges and (not duration or duration <= _ASR_BLOCK_SECONDS):
        yield 0, path
        return
    with tempfile.TemporaryDirectory(prefix="finals-tutor-asr-") as directory:
        part = Path(directory) / "audio.wav"
        for start, end in ranges or [(0, math.ceil(duration))]:
            for offset in range(start, end, _ASR_BLOCK_SECONDS):
                stop = min(end, offset + _ASR_BLOCK_SECONDS)
                _run(_audio_command(path, offset, stop, "-y", "-c:a", "pcm_s16le", str(part)), timeout=180)
                yield offset, part


def _asr_item(text: str, start: int, end: int, source: str, *, low_confidence: bool = False) -> dict:
    """Keep the recognition verbatim. Review hints are not corrections or error verdicts."""
    item = _transcript_item(text, f"{_time_label(start)}–{_time_label(end)}", start, end)
    item["transcript_source"] = f"本地 {source}"
    review = []
    if re.search(r"改成|改为|改為|应为|應為|更正|纠正|修正|口误|勘误|写错|说错|改错|\bcorrection\b", text, re.I):
        review.append("可能有口头更正")
    if re.search(r"\d|[±=<>≤≥≠×÷]|[零〇一二三四五六七八九十][点點][零〇一二三四五六七八九]|[正负負][零〇一二三四五六七八九十]"
                 r"|正负|正負|等于|等於|分之|次方|小于|大于|\b(?:minus|plus|negative|positive)\b", text, re.I):
        review.append("核对数字、符号或公式")
    if low_confidence:
        review.append("语音识别置信度偏低")
    if review:
        item["asr_review"] = review
    return item


class _IncompleteASR(list):
    """Usable transcript rows from a failed pass, distinct from a successful silent pass."""


def _speech_windows(stream, on_cut=None):
    """Bound CPU memory and split near a quiet 200 ms region of the last ten seconds."""
    import numpy as np

    rate = 16000
    window = 30 * rate
    offset = 0
    saved_at = 0
    pending = b""
    while True:
        # One extra sample distinguishes a complete final window from a long stream.
        data = pending + stream.read(2 * (window + 1) - len(pending))
        if not data:
            return
        audio = np.frombuffer(data, dtype="<i2").astype(np.float32) / 32768.0
        end = len(audio)
        if end > window:
            frame = rate // 5
            tail = audio[20 * rate:window].reshape(-1, frame)
            quietest = int(np.argmin(np.mean(tail * tail, axis=1)))
            end = 20 * rate + quietest * frame + frame // 2
        speech = np.max(np.abs(audio[:end])) > 1 / 32768
        if speech:
            # Coalesce silent stretches, then commit their exact end before
            # entering the recognizer, where a long-running call can fail.
            if on_cut is not None and offset > saved_at:
                on_cut(offset * 1000 // rate)
            yield offset * 1000 // rate, (offset + end) * 1000 // rate, audio[:end]
        pending = data[2 * end:]
        offset += end
        # Resuming the generator confirms that recognition succeeded. Count
        # silence too, but never checkpoint the unverified tail of an FFmpeg pipe.
        if pending and on_cut is not None and (speech or offset - saved_at >= 300 * rate):
            on_cut(offset * 1000 // rate)
            saved_at = offset


@lru_cache(maxsize=1)
def _sense_recognizer(weights: Path, tokens: Path, revision: tuple):
    # Initializing the native engine can take longer than a short lecture clip.
    # File stamps in the key invalidate it if a model is replaced between parts.
    with weights.open("rb") as handle:
        handle.seek(max(0, weights.stat().st_size - 65536))
        if b"sense_voice" not in handle.read():
            raise ValueError("model.int8.onnx 缺少 SenseVoice 模型信息，文件可能不完整或型号不符")
    import sherpa_onnx

    return sherpa_onnx.OfflineRecognizer.from_sense_voice(
        model=str(weights), tokens=str(tokens), language="auto", use_itn=True, num_threads=4,
    )


def _sense_voice(
    path: Path, directory: Path, warnings: list[str], ranges: list[tuple[int, int]],
    checkpoint: Path | None = None,
) -> list[dict]:
    """Stream mono PCM directly from FFmpeg. No playback, temporary video or network."""
    from speech_progress import SpeechProgress

    weights = directory / "model.int8.onnx"
    tokens = directory / "tokens.txt"
    progress = None
    items = []
    try:
        if not tokens.is_file() or not tokens.stat().st_size:
            raise ValueError("模型目录缺少完整的 tokens.txt")
        revision = tuple((file.stat().st_mtime_ns, file.stat().st_size) for file in (weights, tokens))
        progress = SpeechProgress(checkpoint, ranges, revision)
        recognizer = _sense_recognizer(weights, tokens, revision)
        for index, (offset, stop) in enumerate(ranges or [(0, None)], start=1):
            if stop is not None and stop * 1000 <= progress.cursor_ms:
                continue
            base_ms = max(offset * 1000, progress.cursor_ms)

            def save_cut(elapsed_ms):
                progress.save(base_ms + elapsed_ms)

            command = _audio_command(path, base_ms / 1000, stop, "-f", "s16le", "pipe:1",
                                     resume_from=offset)
            with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:
                try:
                    for start, end, audio in _speech_windows(process.stdout, save_cut if progress.path else None):
                        stream = recognizer.create_stream()
                        stream.accept_waveform(16000, audio)
                        recognizer.decode_stream(stream)
                        if text := stream.result.text.strip():
                            progress.segments.append([base_ms + start, base_ms + end, text])
                    if process.wait(timeout=30):
                        raise RuntimeError("FFmpeg 解码音轨失败")
                    if index < len(ranges):
                        progress.save(stop * 1000)
                finally:
                    if process.poll() is None:
                        process.kill()
    except Exception as error:
        message = f"本地 SenseVoice 转写未完成：{_error_detail(error)}。请检查 sherpa-onnx、numpy、FFmpeg 和模型目录。"
        if progress and progress.cursor_ms:
            message += f"已保存进度，可从 {_time_label(progress.cursor_ms)} 继续。"
        warnings.append(message)
        items = _IncompleteASR()
    else:
        if not progress.segments:
            warnings.append("本地 SenseVoice 未识别到可用的语音。")
    if progress:
        items.extend(_asr_item(text, start, end, "SenseVoice") for start, end, text in progress.segments)
    return items


def _transcribe_part(recognizer, path: Path, offset: int, **options) -> list[dict]:
    segments, _ = recognizer.transcribe(str(path), vad_filter=True, **options)
    items = []
    for segment in segments:
        text = segment.text.strip()
        if text:
            start = offset * 1000 + max(0, round(segment.start * 1000))
            end = max(start, offset * 1000 + round(segment.end * 1000))
            low = getattr(segment, "avg_logprob", 0) < -1.0 or getattr(segment, "no_speech_prob", 0) > 0.6
            items.append(_asr_item(text, start, end, "faster-whisper", low_confidence=low))
    return items


def _local_asr(
    path: Path, model_name: str, warnings: list[str], *, quick: bool, duration: float | None,
    ranges: list[tuple[int, int]] | None = None, checkpoint: Path | None = None,
) -> list[dict]:
    directory = Path(model_name).expanduser()
    ranges = ranges or []
    if (directory / "model.int8.onnx").is_file():
        return _sense_voice(path, directory.resolve(), warnings, ranges, checkpoint)
    try:
        from faster_whisper import WhisperModel
    except (ImportError, OSError) as error:
        warnings.append(f"未能加载本地 faster-whisper：{_error_detail(error)}。可安装 requirements-asr.txt 中的依赖，或提供现成转写。")
        return _IncompleteASR()

    items = []
    try:
        model = WhisperModel(model_name, device="cpu", compute_type="int8", local_files_only=True)
        batch = None
        if quick:
            try:
                from faster_whisper import BatchedInferencePipeline

                batch = BatchedInferencePipeline(model=model)
            except Exception as error:
                warnings.append(f"无法启用批量转写，改用逐段转写：{_error_detail(error)}。")
        for offset, part in _audio_parts(path, duration, ranges):
            if batch is not None:
                try:
                    # Collect a whole block before committing. A lazy decoder may
                    # fail after yielding some segments and require a retry.
                    items.extend(_transcribe_part(batch, part, offset, batch_size=8))
                    continue
                except Exception as error:
                    warnings.append(f"批量转写失败，从第 {offset} 秒改用逐段转写：{_error_detail(error)}。")
                    batch = None
            items.extend(_transcribe_part(model, part, offset))
    except Exception as error:
        warnings.append(f"本地转写未完成：{_error_detail(error)}。请核对 requirements-asr.txt 中的依赖和本机模型路径，或提供字幕。")
        return _IncompleteASR(items)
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


def _regular_times(duration: float | None, frame_period: float, *, spacing: int, limit: int) -> list[float]:
    if duration is None or duration <= 0:
        return [0.0]
    last = max(0.0, duration - max(frame_period, min(0.5, duration / 4)))
    intervals = min(limit, max(1, math.ceil(duration / spacing)))
    return [last * i / intervals for i in range(intervals + 1)]


def _capture_times(
    duration: float | None, changes: list[tuple[float, float]], sample_period: float = 0.5, frame_period: float = 0.04,
) -> list[float]:
    regular = _regular_times(duration, frame_period, spacing=30, limit=_MAX_INTERVALS)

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


def _read_frame(
    path: Path, track: int, time: float, frame: Path, *, through: float | None = None, preview: bool = False,
) -> dict:
    input_options = ("-ss", f"{time:.6f}")
    if preview:
        input_options += ("-threads", "1")
    width = 800 if preview else 1600
    filters = f"showinfo,scale='min(iw,{width})':-2"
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
    duration = _stream_end(video, probe)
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
    path: Path, assets_dir: Path, video: dict, duration: float | None, warnings: list[str], *, quick: bool,
) -> list[dict]:
    try:
        assets_dir.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        warnings.append(f"无法写入关键帧目录：{_error_detail(error)}。")
        return []

    track = video["index"]
    if quick:
        times = _regular_times(duration, _frame_period(video), spacing=60, limit=_MAX_PREVIEW_INTERVALS)
        if duration is None:
            warnings.append("无法确定时长，快速预览仅尝试取得开头画面。")
    else:
        # Limit the comparison rate on very long lectures while scanning the full timeline.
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
            item = _read_frame(path, track, time, frame, preview=quick)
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
    *, mode: str = "detailed", checkpoint: Path | None = None,
) -> dict:
    """Extract timestamped evidence using scene detection or a quick, sparse preview."""
    if mode not in {"detailed", "quick"}:
        raise ValueError("媒体模式应为 detailed 或 quick。")
    quick = mode == "quick"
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
    audio = next((track for track in tracks if track.get("codec_type") == "audio"), None)
    if probe is not None and (video is not None or audio):
        kind = "video" if video is not None else "audio"

    items = _document_transcript(transcript, warnings) if transcript is not None else []
    if not items:
        for suffix in _SUBTITLE_SUFFIXES:
            candidate = path.with_suffix(suffix)
            if candidate.is_symlink() or not candidate.is_file() or (transcript and candidate == transcript.resolve()):
                continue
            items = _document_transcript(candidate, warnings)
            if items:
                break
    if not items:
        items = _read_embedded_subtitles(path, [track for track in tracks if track.get("codec_type") == "subtitle"], warnings)

    has_subtitles = bool(items)
    cacheable = probe is not None and not warnings
    if probe is not None and not audio:
        warnings.append("媒体没有音轨。")
    coverage = _transcript_coverage(items, audio, probe, warnings) if has_subtitles else None
    if coverage and any(row.get("review_only") and "end_ms" not in row for row in items):
        coverage["status"] = "partial"
    gaps = coverage["gaps_ms"] if coverage else []
    needs_asr = bool(asr_model and (not items or gaps) and (audio or probe is None))
    frame_warnings = []

    def capture():
        if video is not None:
            return _capture_frames(path, assets_dir, video, _stream_end(video, probe), frame_warnings, quick=quick)
        if kind == "video":
            frame_warnings.append("没有可解码的视频画面。")
        return []

    def transcribe():
        if not needs_asr:
            return []
        duration = _stream_end(audio, probe) if audio else None
        ranges = _asr_ranges(gaps, duration)
        # Direct Whisper decoding starts at the first audio sample. Keep a
        # delayed track aligned with its captions through FFmpeg's first_pts.
        if gaps and not ranges and _stream_offset(audio, probe) > 0:
            ranges = [(0, math.ceil(duration))]
        return _local_asr(path, asr_model, warnings, quick=quick, duration=duration,
                          ranges=ranges, checkpoint=checkpoint)

    if quick and needs_asr and video is not None:
        with ThreadPoolExecutor(max_workers=1) as worker:
            pending = worker.submit(capture)
            recognized = transcribe()
            frames = pending.result()
    else:
        recognized = transcribe()
        frames = capture()
    asr_incomplete = isinstance(recognized, _IncompleteASR)
    if gaps:
        recognized = _gap_transcripts(recognized, gaps)
    items.extend(recognized)
    # Partial runs (tool failure, interrupted transcription, missing frames)
    # must be able to retry. An intentionally omitted ASR can be added later.
    if needs_asr and (not recognized or warnings):
        cacheable = False
    if gaps:
        coverage["asr_items"] = len(recognized)
        warnings.append(_gap_warning(gaps, len(recognized), needs_asr))
    if not items:
        warnings.append("没有可用转写，无法核对老师的口述；可提供字幕或显式选择本地 ASR 模型。")
    warnings.extend(frame_warnings)
    items.extend(frames)
    items.sort(key=lambda item: item.get("start_ms", -1))
    result = {"kind": kind, "items": items, "warnings": warnings,
              "audio_track": bool(audio) if probe is not None else None,
              "video_track": video is not None if probe is not None else None,
              "has_subtitles": has_subtitles, "cacheable": cacheable and not frame_warnings and bool(items)}
    if asr_incomplete:
        result["asr_incomplete"] = True
    if coverage:
        result["transcript_coverage"] = coverage
    return result
