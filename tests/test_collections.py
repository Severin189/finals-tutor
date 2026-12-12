import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


CLI = Path(__file__).resolve().parents[1] / ".agents/skills/finals-tutor/scripts/intake.py"
BV = "BV123456789A"
URL = f"https://www.bilibili.com/video/{BV}/?p="


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "需要 FFmpeg")
class CollectionTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="本地合集-")
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.downloads = self.root / "课程缓存"
        self.state = self.root / "分析缓存"
        self.env = {**os.environ, "FINALS_TUTOR_CACHE_DIR": str(self.state), "PYTHONIOENCODING": "utf-8"}

    def add_part(self, part, color, bvid=BV):
        folder = self.downloads / str(part)
        folder.mkdir(parents=True)
        metadata = {"bvid": bvid, "p": part, "cid": 100 + part, "status": "completed"}
        (folder / "videoInfo.json").write_text(json.dumps(metadata), encoding="utf-8")
        subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-f", "lavfi", "-i",
                        f"color={color}:s=80x80:r=8:d=2", "-f", "lavfi", "-i", "sine=duration=2",
                        "-c:v", "mpeg4", "-c:a", "aac", str(folder / "课.mp4")], check=True, timeout=15)
        subtitle = folder / "课.srt"
        subtitle.write_text(f"1\n00:00:00,500 --> 00:00:01,500\n第 {part} 讲\n", encoding="utf-8")
        return subtitle

    def intake(self, *args, code=0):
        proc = subprocess.run([sys.executable, "-B", str(CLI), *map(str, args), "--media-mode", "quick",
                               "-o", str(self.root)], capture_output=True, encoding="utf-8", env=self.env, timeout=45)
        self.assertEqual(proc.returncode, code, proc.stderr)
        manifest = Path(proc.stdout.strip())
        sources = json.loads(manifest.read_text(encoding="utf-8"))["sources"]
        return manifest.parent, sources

    def test_inventory_and_partial_download_do_not_cache_incomplete_part(self):
        self.add_part(1, "blue")
        pending = self.downloads / "2"
        pending.mkdir()
        (pending / "videoInfo.json").write_text(json.dumps(
            {"bvid": BV, "p": 2, "status": "downloading"}), encoding="utf-8")
        _, inventory = self.intake(BV, "--bv-cache", self.downloads, "--list-parts", code=1)
        self.assertEqual([s["status"] for s in inventory], ["located", "error"])
        self.assertFalse(self.state.exists())
        _, imported = self.intake(BV, "--bv-cache", self.downloads, "--all-parts", "--no-cache", code=1)
        self.assertEqual([s["status"] for s in imported], ["available", "error"])
        self.assertFalse(self.state.exists())

    def test_frames_without_speech_cannot_replace_an_older_complete_recording(self):
        subtitle = self.add_part(2, "orange")
        video = subtitle.with_suffix(".mp4")
        old, (previous,) = self.intake(video)
        self.assertTrue(previous["audio_track"])
        self.assertEqual(previous["transcript_items"], 1)
        subtitle.unlink()
        _, (source, new) = self.intake("--extend", old / "manifest.json", "--replace-source", "S01", video)
        self.assertEqual(new["status"], "partial")
        self.assertTrue(new["speech_pending"])
        self.assertGreater(new["images_to_review"], 0)
        self.assertEqual(new["candidate_for"], "S01")
        self.assertNotIn("superseded_by", source)
        _, (retry,) = self.intake(video)
        self.assertEqual((retry["cache_status"], retry["status"]), ("hit", "partial"))

    def test_notes_follow_the_recording_and_invalid_cache_is_rebuilt(self):
        subtitle = self.add_part(4, "green")
        video = subtitle.with_suffix(".mp4")
        folder, (first,) = self.intake(video)
        self.assertEqual(first["analysis_status"], "pending")
        notes = folder / "笔记.md"
        notes.write_bytes("本节考点和题型\n附条件\n".encode())
        subprocess.run([sys.executable, "-B", str(CLI.with_name("media_cache.py")),
                        str(folder / "manifest.json"), "--source", "S01", "--notes", str(notes)],
                       env=self.env, check=True, timeout=15)
        new, (cached,) = self.intake(video)
        self.assertEqual(cached["analysis_status"], "ready")
        self.assertEqual((new / cached["analysis"]).read_bytes(), notes.read_bytes())
        archive, = (self.state / "media").glob("*.zip")
        archive.write_bytes(b"broken")
        _, (retried,) = self.intake(video)
        self.assertEqual(retried["cache_status"], "stored")
        subtitle.write_text("1\n00:00:00,100 --> 00:00:00,500\n条件有改动\n", encoding="utf-8")
        _, (updated,) = self.intake(video)
        self.assertNotIn("analysis", updated)
        self.assertNotEqual(updated["analysis_id"], first["analysis_id"])

    def test_saved_root_and_incremental_collection_with_renumbered_sources(self):
        self.add_part(10, "red")
        second = self.add_part(2, "blue")
        self.add_part(3, "white", bvid="BV987654321Z")
        original, sources = self.intake(BV, "--bv-cache", self.downloads, "--all-parts")
        self.assertEqual([s["origin"] for s in sources], [URL + "2", URL + "10"])
        rows = json.loads((original / sources[1]["evidence"]).read_text(encoding="utf-8"))
        original_images = [(original / row["image"]).read_bytes() for row in rows if "image" in row]

        _, selected = self.intake(URL + "2")
        self.assertEqual([s["origin"] for s in selected], [URL + "2"])
        self.assertEqual(selected[0]["cache_status"], "hit")

        self.add_part(1, "green")
        second.write_text("1\n00:00:00,500 --> 00:00:01,500\n第 2 讲，订正符号\n", encoding="utf-8")
        bundle, sources = self.intake(BV)
        self.assertNotEqual(original, bundle)
        self.assertEqual([s["origin"] for s in sources], [URL + "1", URL + "2", URL + "10"])
        self.assertEqual([s["cache_status"] == "hit" for s in sources], [False, False, True])
        for source, caption in zip(sources, ["第 1 讲", "第 2 讲，订正符号", "第 10 讲"]):
            rows = json.loads((bundle / source["evidence"]).read_text(encoding="utf-8"))
            self.assertIn(caption, [row["text"] for row in rows])
            frames = [Path(row["image"]) for row in rows if "image" in row]
            self.assertTrue(frames)
            for frame in frames:
                self.assertFalse(frame.is_absolute())
                self.assertTrue((bundle / frame).resolve().is_relative_to(bundle.resolve()))
                self.assertGreater((bundle / frame).stat().st_size, 0)
            if source["origin"] == URL + "10":
                self.assertEqual([(bundle / frame).read_bytes() for frame in frames], original_images)
