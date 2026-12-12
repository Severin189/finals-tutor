import io
import shutil
import sys
import tempfile
import unittest
import wave
from importlib.util import find_spec
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".agents" / "skills" / "finals-tutor" / "scripts"))
import media


class SpeechTests(unittest.TestCase):
    def test_review_flags_do_not_rewrite_words_or_claim_a_correction(self):
        text = "刚才说错了，应为负三点五。"
        row = media._asr_item(text, 4500, 5500, "SenseVoice")
        self.assertEqual(row["text"], text)
        self.assertEqual(row["asr_review"], ["可能有口头更正", "核对数字、符号或公式"])
        self.assertNotIn("asr_review", media._asr_item("再讲一点基础知识。", 0, 2500, "SenseVoice"))

    def test_whisper_confidence_and_timestamps_are_independent(self):
        recognizer = Mock()
        recognizer.transcribe.return_value = ([
            SimpleNamespace(text="课堂说明", start=2.25, end=3.75, avg_logprob=-1.5, no_speech_prob=0.2),
            SimpleNamespace(text="The value is -3.5.", start=4, end=6),
        ], None)
        first, second = media._transcribe_part(recognizer, Path("input.mp4"), 3600)
        self.assertEqual(first["asr_review"], ["语音识别置信度偏低"])
        self.assertEqual(first["locator"], "01:00:02.250–01:00:03.750")
        self.assertEqual(second["asr_review"], ["核对数字、符号或公式"])

    def test_incomplete_local_model_is_reported_without_loading_or_downloading(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(sys.modules, {"sherpa_onnx": None}):
            weights = Path(directory) / "model.int8.onnx"
            weights.write_bytes(b"incomplete")
            for problem in ("tokens.txt", "model.int8.onnx"):
                warnings = []
                result = media._local_asr(Path("input.mp4"), directory, warnings, quick=True, duration=30)
                self.assertFalse(result)
                self.assertIn(problem, warnings[0])
                (weights.parent / "tokens.txt").write_bytes(b"<unk> 0\n")


@unittest.skipUnless(find_spec("numpy"), "Streaming PCM tests require optional numpy")
class StreamingSpeechTests(unittest.TestCase):
    def test_pause_cut_preserves_every_sample_across_windows(self):
        import numpy as np

        pcm = np.full(65 * 16000, 4096, dtype="<i2")
        pcm[22 * 16000:22 * 16000 + 3200] = 0
        windows = list(media._speech_windows(io.BytesIO(pcm.tobytes())))
        self.assertEqual(windows[0][:2], (0, 22100))
        self.assertEqual(windows[-1][1], 65000)
        self.assertTrue(all(end - start <= 30000 for start, end, _ in windows))
        self.assertEqual([end for _, end, _ in windows[:-1]], [start for start, _, _ in windows[1:]])
        np.testing.assert_array_equal(np.concatenate([audio for _, _, audio in windows]) * 32768, pcm)

    def test_silence_is_skipped_but_does_not_shift_following_speech(self):
        pcm = bytes(16000 * 2 * 30)
        self.assertFalse(list(media._speech_windows(io.BytesIO(pcm))))
        window, = media._speech_windows(io.BytesIO(pcm + b"\x00\x10" * 16000))
        self.assertGreater(window[0], 0)
        self.assertEqual(window[1], 31000)
        self.assertEqual(window[0] + len(window[2]) // 16, 31000)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "Requires FFmpeg")
    def test_sense_voice_streaming_reuses_model_and_keeps_partial_transcript_on_failure(self):
        with tempfile.TemporaryDirectory(prefix="课堂 录音-") as directory:
            root = Path(directory)
            (root / "model.int8.onnx").write_bytes(b"sense_voice_ctc")
            (root / "tokens.txt").write_bytes(b"<unk> 0\n")
            path = root / "录音.wav"
            with wave.open(str(path), "wb") as source:
                source.setparams((1, 2, 16000, 0, "NONE", ""))
                source.writeframes(b"\x00\x10" * (16000 * 36))
            sherpa = Mock()
            factory = sherpa.OfflineRecognizer.from_sense_voice
            model = factory.return_value
            model.create_stream.return_value.result.text = "应为负三点五。"
            model.decode_stream.side_effect = [None, RuntimeError("decoder failed"), None, None]
            self.addCleanup(media._sense_recognizer.cache_clear)
            with patch.dict(sys.modules, {"sherpa_onnx": sherpa, "faster_whisper": None}):
                partial = media.extract_media(path, root, asr_model=directory, mode="quick")
                fresh = media.extract_media(path, root, asr_model=directory)
            self.assertFalse(partial["cacheable"])
            self.assertIn("decoder failed", partial["warnings"][0])
            self.assertEqual(partial["items"], fresh["items"][:1])
            self.assertTrue(fresh["cacheable"])
            self.assertEqual(fresh["items"][-1]["end_ms"], 36000)
            self.assertEqual(fresh["items"][0]["transcript_source"], "本地 SenseVoice")
            factory.assert_called_once()
            self.assertEqual(factory.call_args.kwargs["language"], "auto")
            self.assertEqual(model.create_stream.return_value.accept_waveform.call_args.args[0], 16000)
