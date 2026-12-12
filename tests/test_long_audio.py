import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from importlib.util import find_spec
from io import StringIO
from pathlib import Path
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".agents/skills/finals-tutor/scripts"))
import intake
import media
import media_cache
from speech_progress import SpeechProgress


class CheckpointTests(unittest.TestCase):
    def test_late_checkpoint_bounds_decoding_and_retains_fast_flac_seek(self):
        for name, start in (("讲座.mp4", 43174.8), ("课堂.flac", 120.7)):
            command = media._audio_command(Path(name), start, None, "-f", "s16le", "pipe:1", resume_from=0)
            self.assertLess(command.index("-ss"), command.index("-i"))
            self.assertEqual(float(command[command.index("-ss") + 1]), start)

    def test_automatic_caption_lookup_and_cache_key_skip_symlinks_but_explicit_transcript_is_read(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "讲座.wav"
            path.touch()
            caption = path.with_suffix(".srt")
            caption.write_text("1\n00:00:00,000 --> 00:00:03,000\n另一个目录\n", encoding="utf-8")
            probe = {"streams": [{"codec_type": "audio", "duration": "3"}]}
            # Simulate a link even on Windows accounts without symlink privileges.
            with patch.object(Path, "is_symlink", lambda item: item == caption), patch("media._probe", return_value=probe):
                original = media_cache.media_key([path], None, None, None, "quick")
                self.assertFalse(media.extract_media(path, path.parent)["items"])
                explicit = media.extract_media(path, path.parent, transcript=caption)
                self.assertEqual(explicit["items"][0]["text"], "另一个目录")
                caption.write_text("更新字幕", encoding="utf-8")
                self.assertEqual(original, media_cache.media_key([path], None, None, None, "quick"))

    def test_only_a_matching_intact_bounded_checkpoint_is_read(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "lesson.json"
            saved = SpeechProgress(path, [], (1,))
            saved.segments.append([0, 20100, "讲解"])
            saved.save(40200)
            self.assertEqual(SpeechProgress(path, [], (1,)).segments, saved.segments)
            self.assertEqual(SpeechProgress(path, [(0, 120)], (1,)).cursor_ms, 0)
            self.assertEqual(SpeechProgress(path, [], (2,)).cursor_ms, 0)
            other = path.with_name("other.json")
            shutil.copyfile(path, other)
            self.assertEqual(SpeechProgress(other, [], (1,)).cursor_ms, 0)
            with patch("speech_progress._MAX_BYTES", 10):
                self.assertEqual(SpeechProgress(path, [], (1,)).cursor_ms, 0)
                saved.save(60300)
                self.assertEqual(path.read_bytes(), other.read_bytes())
            data = path.read_bytes()
            for broken in (data.replace(b"40200", b"60200"), data[:-1], b"{}"):
                path.write_bytes(broken)
                self.assertEqual(SpeechProgress(path, [], (1,)).cursor_ms, 0)


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe") and find_spec("numpy"),
                     "Long recording tests require FFmpeg and optional numpy")
class LongAudioTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="录播 断点-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.path = self.root / "课堂.flac"
        self.checkpoint = self.root / "进度" / "lesson.json"
        (self.root / "model.int8.onnx").touch()
        (self.root / "tokens.txt").write_text("<unk> 0\n", encoding="utf-8")
        factory = patch("media._sense_recognizer")
        self.model = factory.start().return_value
        self.addCleanup(factory.stop)
        self.stream = self.model.create_stream.return_value
        self.stream.result.text = "更正为负三点五。"

    def synthesize(self, source):
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", source,
                        "-c:a", "flac", str(self.path)], timeout=30, check=True)

    def extract(self, checkpoint):
        return media.extract_media(self.path, self.root, asr_model=str(self.root), checkpoint=checkpoint)

    def test_aac_resume_preserves_exact_pcm_at_fractional_cut_with_and_without_gap(self):
        path = self.root / "课堂.m4a"
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                        "sine=sample_rate=44100:duration=9", "-c:a", "aac", str(path)], timeout=20, check=True)

        def decode(start, anchor):
            command = media._audio_command(path, start, 8, "-f", "s16le", "pipe:1", resume_from=anchor)
            return subprocess.check_output(command, timeout=20)

        for offset in (0, 2):
            expected = decode(offset, None)[int(3.7 * 16000) * 2:]
            actual = decode(offset + 3.7, offset)
            self.assertTrue(actual == expected, f"anchor {offset}, bytes {len(actual)} vs {len(expected)}")

    def test_cli_disables_progress_on_request_and_only_replaces_it_after_success(self):
        self.synthesize("sine=sample_rate=16000:duration=36")
        state = self.root / "cache"

        def run(*extra):
            with patch("media_cache.state_directory", return_value=state), patch("sys.stdout", new=StringIO()) as output:
                code = intake.main([str(self.path), "--asr-model", str(self.root), "-o", str(self.root), *extra])
            self.assertEqual(code, 0)
            manifest = Path(output.getvalue().strip())
            entry, = json.loads(manifest.read_text(encoding="utf-8"))["sources"]
            return entry, json.loads((manifest.parent / entry["evidence"]).read_text(encoding="utf-8"))

        self.model.decode_stream.side_effect = [None, RuntimeError("interrupted"), None, None, None]
        partial, first = run()
        self.assertEqual((partial["status"], partial["cache_status"]), ("partial", "partial"))
        self.assertTrue(partial["asr_incomplete"])
        checkpoint, = (state / "progress").iterdir()
        saved = checkpoint.read_bytes()
        self.stream.result.text = "从头重跑"
        disabled, rows = run("--no-cache")
        self.assertEqual(disabled["cache_status"], "disabled")
        self.assertEqual([row["text"] for row in rows], ["从头重跑", "从头重跑"])
        self.assertEqual(checkpoint.read_bytes(), saved)
        self.stream.result.text = "续录"
        complete, rows = run()
        self.assertEqual((complete["status"], complete["cache_status"]), ("available", "stored"))
        self.assertNotIn("asr_incomplete", complete)
        self.assertEqual(rows[0], first[0])
        self.assertEqual(rows[1]["text"], "续录")
        self.assertFalse(checkpoint.exists())
        hit, cached = run()
        self.assertEqual(hit["cache_status"], "hit")
        self.assertEqual(cached, rows)
        self.assertEqual(self.model.decode_stream.call_count, 5)

    def test_hour_with_silence_resumes_at_the_failed_tail_and_matches_an_uncached_pass(self):
        self.synthesize("sine=sample_rate=16000:duration=1,apad=whole_dur=3600.125[head];"
                        "sine=sample_rate=16000:frequency=880:duration=2[tail];"
                        "[head][tail]concat=n=2:v=0:a=1")
        self.model.decode_stream.side_effect = [None, RuntimeError("interrupted"), None]
        with patch("speech_progress._writing", wraps=media_cache._writing) as writes:
            partial = self.extract(self.checkpoint)
        self.assertLess(writes.call_count, 20)  # Silent spans do not rewrite the whole file every 20 s.
        self.assertFalse(partial["cacheable"])
        self.assertIn("interrupted", partial["warnings"][0])
        self.assertIn("已保存进度", partial["warnings"][0])
        self.assertEqual(len(partial["items"]), 1)
        self.assertEqual(list(self.checkpoint.parent.iterdir()), [self.checkpoint])
        self.assertLess(self.checkpoint.stat().st_size, 1024)
        with patch("media._audio_command", wraps=media._audio_command) as command:
            resumed = self.extract(self.checkpoint)
        command.assert_called_once()
        seek = command.call_args.args[1]
        self.assertGreater(seek, 3570)
        self.assertEqual(self.model.decode_stream.call_count, 3)
        self.assertTrue(resumed["cacheable"])
        head, tail = resumed["items"]
        self.assertEqual(head, partial["items"][0])
        self.assertEqual((tail["start_ms"], tail["end_ms"]), (round(seek * 1000), 3602125))
        interrupted, replayed = self.stream.accept_waveform.call_args_list[-2:]
        self.assertEqual(interrupted.args[1].tobytes(), replayed.args[1].tobytes())
        self.model.decode_stream.side_effect = None
        with patch("speech_progress._writing", side_effect=AssertionError("disabled cache")):
            fresh = self.extract(None)
        self.assertEqual(fresh, resumed)
        self.assertEqual(self.model.decode_stream.call_count, 5)

    def test_ctrl_c_skips_completed_gaps_and_resumes_inside_the_next_gap(self):
        self.synthesize("sine=sample_rate=16000:duration=150")
        ranges = [(3, 19), (80, 145)]
        warnings = []
        self.model.decode_stream.side_effect = [None, None, KeyboardInterrupt()]
        with self.assertRaises(KeyboardInterrupt):
            media._sense_voice(self.path, self.root, warnings, ranges, self.checkpoint)
        self.model.decode_stream.side_effect = None
        with patch("media._audio_command", wraps=media._audio_command) as command:
            rows = media._sense_voice(self.path, self.root, warnings, ranges, self.checkpoint)
        command.assert_called_once()
        self.assertFalse(warnings)
        self.assertEqual(rows[0]["locator"], "00:00:03.000–00:00:19.000")
        self.assertEqual(rows[1]["start_ms"], 80000)
        self.assertEqual(rows[2]["start_ms"], round(command.call_args.args[1] * 1000))
        self.assertEqual(rows[-1]["end_ms"], 145000)
        self.assertEqual(rows, media._sense_voice(self.path, self.root, warnings, ranges))

    def test_failed_ffmpeg_tail_cannot_be_reused_as_a_complete_gap(self):
        self.synthesize("sine=sample_rate=16000:duration=36")
        wait = subprocess.Popen.wait

        def fail_after_wait(process, **options):
            wait(process, **options)
            return 1

        with patch.object(subprocess.Popen, "wait", fail_after_wait):
            warnings = []
            media._sense_voice(self.path, self.root, warnings, [(0, 10), (21, 36)], self.checkpoint)
        self.assertIn("FFmpeg", warnings[0])
        self.assertFalse(self.checkpoint.exists())

    def test_unwritable_checkpoint_does_not_interfere_with_transcription(self):
        self.synthesize("sine=sample_rate=16000:duration=36")
        self.checkpoint.parent.touch()
        result = self.extract(self.checkpoint)
        self.assertTrue(result["cacheable"])
        self.assertFalse(result["warnings"])
        self.assertEqual(result["items"][-1]["end_ms"], 36000)
