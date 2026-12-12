import shutil
import subprocess
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch


SCRIPTS = Path(__file__).resolve().parents[1] / ".agents" / "skills" / "finals-tutor" / "scripts"
sys.path.insert(0, str(SCRIPTS))

from media import _capture_times, extract_frame_at, extract_media


def ffmpeg(*args: str) -> bytes:
    result = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", *args],
                            capture_output=True, timeout=20, check=False)
    if result.returncode:
        raise AssertionError(result.stderr.decode("utf-8", errors="replace"))
    return result.stdout


def subtitles(path: Path, caption: str) -> None:
    path.write_text(f"1\n00:00:01,000 --> 00:00:01,750\n{caption}\n", encoding="utf-8")


def frame_color(item: dict) -> bytes:
    image = Path(item["image"])
    return ffmpeg("-i", str(image), "-vf", "scale=1:1", "-frames:v", "1",
                  "-pix_fmt", "rgb24", "-f", "rawvideo", "pipe:1")


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg tests require local binaries")
class MediaIntegrationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="录播 测试-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def test_video_keeps_both_slides_and_matches_sidecar_timing(self):
        path = self.root / "讲义 录像.mp4"
        ffmpeg("-f", "lavfi", "-i", "color=red:s=160x96:r=8:d=2",
               "-f", "lavfi", "-i", "color=blue:s=160x96:r=8:d=2",
               "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0[lecture]",
               "-map", "[lecture]", "-c:v", "mpeg4", str(path))
        subtitles(path.with_suffix(".srt"), "先确认协方差定义。")

        result = extract_media(path, self.root / "关键 帧 100%")

        self.assertEqual(result["kind"], "video")
        self.assertTrue(any("没有音轨" in warning for warning in result["warnings"]))
        timestamps = [item["start_ms"] for item in result["items"]]
        self.assertEqual(timestamps, sorted(timestamps))
        caption = next(item for item in result["items"] if item["type"] == "transcript")
        self.assertEqual((caption["start_ms"], caption["end_ms"]), (1000, 1750))
        self.assertEqual(caption["text"], "先确认协方差定义。")

        frames = [item for item in result["items"] if item["type"] == "frame"]
        before = next(frame for frame in frames if frame["start_ms"] == 0)
        pre_change = next(frame for frame in frames if 1400 <= frame["start_ms"] < 2000)
        after = next(frame for frame in frames if 2000 <= frame["start_ms"] <= 2250)
        for item, color_channel in ((before, 0), (pre_change, 0), (after, 2)):
            image = Path(item["image"])
            self.assertTrue(image.is_absolute() and image.is_file())
            pixel = frame_color(item)
            self.assertEqual(len(pixel), 3)
            self.assertGreater(pixel[color_channel], 200)

        supplemental = self.root / "补帧"
        just_before = extract_frame_at(path, supplemental, 1.99)
        self.assertEqual(just_before["start_ms"], 1875)
        self.assertGreater(frame_color(just_before)[0], 200)
        just_after = extract_frame_at(path, supplemental, 2.01)
        self.assertEqual(just_after["start_ms"], 2000)
        self.assertGreater(frame_color(just_after)[2], 200)
        at_end = extract_frame_at(path, supplemental, 3.99)
        self.assertGreater(frame_color(at_end)[2], 200)
        with self.assertRaisesRegex(ValueError, "超出"):
            extract_frame_at(path, supplemental, 1000)

    def test_reads_embedded_text_then_honors_explicit_transcript(self):
        path = self.root / "内嵌 字幕.mp4"
        caption = self.root / "内轨.srt"
        subtitles(caption, "这行来自内嵌轨。")
        ffmpeg("-f", "lavfi", "-i", "color=white:s=160x96:r=8:d=2.5",
               "-f", "lavfi", "-i", "sine=frequency=440:duration=2.5",
               "-i", str(caption), "-map", "0:v", "-map", "1:a", "-map", "2:s",
               "-c:v", "mpeg4", "-c:a", "aac", "-c:s", "mov_text", str(path))

        embedded = extract_media(path, self.root / "内嵌帧", asr_model="未下载模型")
        embedded_text = next(item for item in embedded["items"] if item["type"] == "transcript")
        self.assertEqual((embedded_text["start_ms"], embedded_text["end_ms"]), (1000, 1750))
        self.assertEqual(embedded_text["text"], "这行来自内嵌轨。")
        self.assertFalse(embedded["warnings"])

        with patch("media._scene_times") as scan, patch("media._local_asr") as asr:
            quick = extract_media(path, self.root / "预览", asr_model="未下载模型", mode="quick")
            scan.assert_not_called()
            asr.assert_not_called()
        self.assertIn(embedded_text, quick["items"])
        self.assertEqual([item["start_ms"] for item in quick["items"] if item["type"] == "frame"], [0, 2000])

        transcript = self.root / "手工 转写.txt"
        transcript.write_text("这行来自手工转写。", encoding="utf-8")
        subtitles(path.with_suffix(".srt"), "这一行是自动发现的同名字幕。")
        external = extract_media(path, self.root / "手工帧", transcript=transcript)
        text_items = [item for item in external["items"] if item["type"] == "transcript"]
        self.assertEqual([item["text"] for item in text_items], ["这行来自手工转写。"])
        self.assertNotIn("start_ms", text_items[0])
        self.assertEqual(text_items[0]["transcript_source"], str(transcript.resolve()))

    def test_quick_asr_retries_only_the_failed_block_and_keeps_video_timestamps(self):
        path = self.root / "分段转写.mp4"
        ffmpeg("-f", "lavfi", "-i", "color=white:s=160x96:r=8:d=4",
               "-f", "lavfi", "-i", "sine=frequency=440:duration=4",
               "-c:v", "mpeg4", "-c:a", "aac", str(path))
        whisper = Mock()
        model = whisper.WhisperModel.return_value
        batch = whisper.BatchedInferencePipeline.return_value

        def incomplete():
            yield SimpleNamespace(text="失败前的一部分", start=0, end=1)
            raise RuntimeError("batch failed")

        batch.transcribe.side_effect = [
            ([SimpleNamespace(text="第一段", start=0.5, end=1)], None),
            (incomplete(), None),
        ]

        def retry(audio, **options):
            with wave.open(audio) as stream:
                self.assertEqual(stream.getnchannels(), 1)
                self.assertEqual(stream.getframerate(), 16000)
                self.assertAlmostEqual(stream.getnframes() / 16000, 2, places=2)
            return [SimpleNamespace(text="第二段", start=0.25, end=1.5)], None

        model.transcribe.side_effect = retry
        with patch.dict(sys.modules, {"faster_whisper": whisper}), patch("media._ASR_BLOCK_SECONDS", 2):
            result = extract_media(path, self.root / "预览", asr_model="local", mode="quick")
        self.assertEqual(batch.transcribe.call_count, 2)
        model.transcribe.assert_called_once()
        self.assertTrue(any("batch failed" in warning for warning in result["warnings"]))
        self.assertEqual([item["start_ms"] for item in result["items"]], [0, 500, 2250, 3500])
        self.assertEqual([item["text"] for item in result["items"] if item["type"] == "transcript"],
                         ["第一段", "第二段"])

    def test_audio_without_transcript_reports_the_gap(self):
        path = self.root / "仅 音频.wav"
        ffmpeg("-f", "lavfi", "-i", "sine=frequency=440:duration=1", str(path))
        assets = self.root / "不会产生的帧"
        result = extract_media(path, assets)
        self.assertEqual(result["kind"], "audio")
        self.assertFalse(result["items"])
        self.assertFalse(assets.exists())
        self.assertTrue(any("没有可用转写" in warning for warning in result["warnings"]))
        with self.assertRaisesRegex(ValueError, "视频画面"):
            extract_frame_at(path, assets, 0.5)

        with patch.dict(sys.modules, {"faster_whisper": None}):
            missing_asr = extract_media(path, assets, asr_model="tiny")
        self.assertTrue(any("faster-whisper" in warning for warning in missing_asr["warnings"]))


class MediaTimingTests(unittest.TestCase):
    def test_long_recordings_keep_bounded_coverage_from_start_to_end(self):
        duration = 10_000.0
        changes = [(float(t), 0.1) for t in range(20, 6500)] + [(9_984.0, 0.80)]
        times = _capture_times(duration, changes)
        self.assertEqual(times, sorted(set(times)))
        self.assertLessEqual(len(times), 41)
        self.assertEqual(times[0], 0.0)
        self.assertIn(9_984.0, times)
        self.assertEqual(times[-1], 9999.5)
        self.assertIn(9_983.5, times)


if __name__ == "__main__":
    unittest.main()
