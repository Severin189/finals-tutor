import shutil
import subprocess
import sys
import tempfile
import unittest
import wave
from importlib.util import find_spec
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".agents/skills/finals-tutor/scripts"))
import media


class CaptionGapTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="录播字幕-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.path = self.root / "课堂.mp4"
        self.caption = self.path.with_suffix(".srt")
        self.caption.write_text("1\n00:00:00,000 --> 00:00:01,000\n导言\n", encoding="utf-8")
        self.audio = {"codec_type": "audio", "duration": "9.621"}
        self.probe = {"format": {"duration": "9.700"}, "streams": [{"codec_type": "video"}, self.audio]}

    def extract(self, **options):
        with patch("media._probe", return_value=self.probe), patch("media._capture_frames", return_value=[]):
            return media.extract_media(self.path, self.root, **options)

    def test_bcc_companion_and_explicit_json_keep_real_milliseconds_and_refresh_cache(self):
        import media_cache
        self.path.touch()
        self.caption.unlink()
        before = media_cache.media_key([self.path], None, None, None, "quick")
        bcc = self.path.with_suffix(".bcc")
        bcc.write_text('{"body":[{"from":0.25,"to":9.621,"content":"更正为归并"}]}', encoding="utf-8")
        self.assertNotEqual(before, media_cache.media_key([self.path], None, None, None, "quick"))
        explicit = self.root / "教师.json"
        explicit.write_bytes(bcc.read_bytes())
        for result in (self.extract(), self.extract(transcript=explicit)):
            row, = result["items"]
            self.assertEqual((row["text"], row["start_ms"], row["end_ms"]), ("更正为归并", 250, 9621))
            self.assertEqual(result["transcript_coverage"]["status"], "no_obvious_gaps")

    def test_attached_script_preserves_hidden_and_struck_markers(self):
        doc = self.root / "教师.html"
        doc.write_text("<p>第3章<del>不</del>考</p><p hidden>只考第2章</p>", encoding="utf-8")
        result = self.extract(transcript=doc)
        hidden, = [row for row in result["items"] if "只考" in row["text"]]
        self.assertTrue(hidden["review_only"])
        self.assertTrue(any(row.get("has_strike") for row in result["items"]))

    def test_intro_only_marks_audio_tail_even_without_model(self):
        with patch("media._local_asr") as asr:
            result = self.extract()
        asr.assert_not_called()
        self.assertEqual(result["transcript_coverage"], {
            "status": "partial", "gaps_ms": [[1000, 9621]], "asr_items": 0,
        })
        self.assertIn("00:00:01.000–00:00:09.621", result["warnings"][0])
        self.assertIn("--asr-model", result["warnings"][0])
        self.assertEqual(result["items"][0]["text"], "导言")
        self.assertTrue(result["cacheable"])

    def test_quick_asr_preserves_crossing_correction_and_selected_original(self):
        chosen = self.root / "教师.vtt"
        chosen.write_text("WEBVTT\n\n00:00.000 --> 00:01.000\n教师原文\n", encoding="utf-8")
        crossing = media._asr_item("教师原文，更正为负三点五。", 0, 5200, "SenseVoice")
        rows = [media._asr_item("已覆盖", 0, 1000, "SenseVoice"), crossing,
                media._asr_item("总结", 5300, 9621, "SenseVoice")]
        with patch("media._local_asr", return_value=rows) as asr:
            result = self.extract(transcript=chosen, asr_model="local", mode="quick")
        asr.assert_called_once()
        self.assertTrue(asr.call_args.kwargs["quick"])
        original, correction, closing = result["items"]
        self.assertEqual(original["transcript_source"], str(chosen.resolve()))
        self.assertEqual((original["text"], original["start_ms"], original["end_ms"]), ("教师原文", 0, 1000))
        self.assertEqual(correction["locator"], "00:00:00.000–00:00:05.200")
        self.assertEqual((correction["start_ms"], correction["end_ms"]), (0, 5200))
        self.assertIn("可能有口头更正", correction["asr_review"])
        self.assertTrue(any("重叠" in hint for hint in correction["asr_review"]))
        self.assertEqual(closing["text"], "总结")
        self.assertNotIn("asr_review", closing)
        self.assertEqual(result["transcript_coverage"]["asr_items"], 2)
        self.assertEqual(result["transcript_coverage"]["status"], "partial")
        self.assertTrue(result["has_subtitles"])
        self.assertTrue(result["cacheable"])

    def test_unsorted_nested_cues_locate_leading_interior_and_trailing_gaps(self):
        self.audio.pop("duration")
        self.probe["format"]["duration"] = "3600"
        self.caption.write_text(
            "1\n00:03:00,000 --> 00:59:40,000\n下半段\n\n"
            "2\n00:00:20,000 --> 00:02:40,000\n上半段\n\n"
            "3\n00:01:00,000 --> 00:01:01,000\n嵌套\n", encoding="utf-8")
        rows = [media._asr_item("跨两处", 0, 165000, "faster-whisper"),
                media._asr_item("整段已覆盖", 180000, 3580000, "faster-whisper")]
        with patch("media._local_asr", return_value=rows):
            result = self.extract(asr_model="local")
        self.assertEqual(result["transcript_coverage"]["gaps_ms"],
                         [[0, 20000], [160000, 180000], [3580000, 3600000]])
        self.assertEqual([row["text"] for row in result["items"]], ["跨两处", "上半段", "嵌套", "下半段"])
        self.assertIn("00:02:40.000–00:03:00.000", result["warnings"][0])

    def test_short_pauses_and_video_outside_audio_time_do_not_trigger_asr(self):
        self.audio["start_time"] = "8"
        self.probe["format"] = {"start_time": "3", "duration": "20"}
        self.caption.write_text(
            "1\n00:00:05,000 --> 00:00:09,000\n第一句\n\n"
            "2\n00:00:10,500 --> 00:00:14,600\n第二句\n", encoding="utf-8")
        with patch("media._local_asr") as asr:
            result = self.extract(asr_model="local")
        asr.assert_not_called()
        self.assertFalse(result["warnings"])
        self.assertEqual(result["transcript_coverage"]["status"], "no_obvious_gaps")

    def test_untimed_text_unknown_duration_and_missing_audio_remain_distinct(self):
        notes = self.root / "教师.txt"
        notes.write_text("教师指定文本", encoding="utf-8")
        with patch("media._local_asr") as asr:
            untimed = self.extract(transcript=notes, asr_model="local")
            self.audio.pop("duration")
            self.probe.pop("format")
            unknown = self.extract(asr_model="local")
            self.probe["streams"].remove(self.audio)
            silent = self.extract(asr_model="local")
        asr.assert_not_called()
        self.assertEqual([item["text"] for item in untimed["items"]], ["教师指定文本"])
        for result in (untimed, unknown):
            self.assertEqual(result["transcript_coverage"]["status"], "unknown")
            self.assertIn("覆盖情况未知", result["warnings"][0])
        self.assertEqual(silent["transcript_coverage"]["status"], "not_applicable")
        self.assertIn("没有音轨", silent["warnings"][0])

    def test_recognition_only_inside_original_cue_does_not_cache_a_failed_supplement(self):
        with patch("media._local_asr", return_value=[media._asr_item("导言", 0, 1000, "SenseVoice")]):
            result = self.extract(asr_model="local")
        self.assertEqual(result["transcript_coverage"]["asr_items"], 0)
        self.assertFalse(result["cacheable"])
        self.assertIn("未取得", result["warnings"][0])
        self.assertEqual([row["text"] for row in result["items"]], ["导言"])

    def test_context_windows_merge_and_dense_or_short_recordings_use_one_pass(self):
        gaps = [[0, 17250], [20100, 36000], [280000, 300000]]
        self.assertEqual(media._asr_ranges(gaps, 300), [(0, 38), (278, 300)])
        self.assertEqual(media._asr_ranges([[1000, 280000]], 300), [])
        self.assertEqual(media._asr_ranges([[1000, 20000]], 60), [])

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "需要 FFmpeg")
    def test_delayed_audio_supplement_keeps_leading_silence_on_playback_clock(self):
        path = self.path.with_suffix(".mov")
        subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-f", "lavfi", "-i",
                        "color=black:s=32x32:r=1:d=12", "-itsoffset", "4", "-f", "lavfi", "-i",
                        "sine=duration=6:sample_rate=16000", "-c:v", "mpeg4", "-c:a", "pcm_s16le",
                        str(path)], timeout=15, check=True)
        self.caption.write_text("1\n00:00:04,000 --> 00:00:05,000\n导言\n", encoding="utf-8")
        decoded = []

        def transcribe(audio, **options):
            with wave.open(audio) as stream:
                decoded.append((stream.getnframes(), any(stream.readframes(64000)), any(stream.readframes(1_000))))
            return [SimpleNamespace(text="补录", start=6.0, end=7.5)], None

        whisper = Mock()
        whisper.WhisperModel.return_value.transcribe.side_effect = transcribe
        with patch.dict(sys.modules, {"faster_whisper": whisper}), patch("media._capture_frames", return_value=[]):
            result = media.extract_media(path, self.root, asr_model="local")
        self.assertEqual(result["transcript_coverage"]["gaps_ms"], [[5000, 10000]])
        self.assertEqual(decoded, [(160000, False, True)])
        self.assertEqual(result["items"][-1]["locator"], "00:00:06.000–00:00:07.500")


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "需要 FFmpeg")
class LongRecordingTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="录音补录-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.path = self.root / "讲座.wav"
        with wave.open(str(self.path), "wb") as stream:
            stream.setparams((1, 2, 16000, 0, "NONE", ""))
            # Each second has a distinct sample value, so a bad seek is detectable.
            for second in range(300):
                stream.writeframesraw(second.to_bytes(2, "little") * 16000)
        self.path.with_suffix(".srt").write_text(
            "1\n00:00:00,000 --> 00:01:04,250\n上\n\n"
            "2\n00:01:19,750 --> 00:02:05,500\n中\n\n"
            "3\n00:02:21,000 --> 00:05:00,000\n下\n", encoding="utf-8")

    def test_whisper_only_receives_gap_audio_with_context_and_returns_playback_times(self):
        decoded = []

        def transcribe(path, **options):
            with wave.open(path) as stream:
                decoded.append((int.from_bytes(stream.readframes(1), "little"), stream.getnframes()))
            return [SimpleNamespace(text="补录", start=3.25, end=4.5)], None

        whisper = Mock()
        whisper.WhisperModel.return_value.transcribe.side_effect = transcribe
        with patch.dict(sys.modules, {"faster_whisper": whisper}):
            result = media.extract_media(self.path, self.root, asr_model="local")
        whisper.WhisperModel.assert_called_once()
        self.assertEqual(decoded, [(62, 20 * 16000), (123, 20 * 16000)])
        self.assertEqual([row["locator"] for row in result["items"] if row["text"] == "补录"],
                         ["00:01:05.250–00:01:06.500", "00:02:06.250–00:02:07.500"])

    @unittest.skipUnless(find_spec("numpy"), "需要 numpy")
    def test_sensevoice_keeps_whole_context_windows_on_playback_clock(self):
        (self.root / "model.int8.onnx").touch()
        (self.root / "tokens.txt").write_text("<unk> 0\n", encoding="utf-8")
        with patch("media._sense_recognizer") as factory:
            stream = factory.return_value.create_stream.return_value
            stream.result.text = "口头更正"
            result = media.extract_media(self.path, self.root, asr_model=str(self.root), mode="quick")
        factory.assert_called_once()
        audio = [call.args[1] for call in stream.accept_waveform.call_args_list]
        self.assertEqual([(int(samples[0] * 32768), len(samples)) for samples in audio],
                         [(62, 20 * 16000), (123, 20 * 16000)])
        self.assertEqual([row["locator"] for row in result["items"] if row["text"] == "口头更正"],
                         ["00:01:02.000–00:01:22.000", "00:02:03.000–00:02:23.000"])
