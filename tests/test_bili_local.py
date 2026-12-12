import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1] / ".agents" / "skills" / "finals-tutor" / "scripts"
sys.path.insert(0, str(SCRIPTS))
from bili_local import resolve_local_part

BVID = "BV123456789A"


class LocalPartTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name) / "缓存"
        self.assets = Path(directory.name) / "资料"
        self.folder = self.part("123", 2)

    def part(self, name, number):
        folder = self.root / name
        folder.mkdir(parents=True)
        metadata = json.dumps({"bvid": BVID, "p": number, "cid": 123})
        (folder / "videoInfo.json").write_text(metadata, encoding="utf-8")
        return folder

    def test_exact_part_only_and_duplicate_requires_selection(self):
        self.part("其它", 1)
        self.part("深层/不检查", 2)
        source = self.folder / "本节.mp4"
        source.write_bytes(b"\x00\x00\x00\x08ftyp\x00\x00\x00\x08moov")
        self.assertEqual(resolve_local_part(self.root, BVID, 2, self.assets), source)
        self.assertFalse(self.assets.exists())
        with self.assertRaisesRegex(ValueError, "未找到"):
            resolve_local_part(self.root, BVID.lower(), 2, self.assets)
        self.part("重复", "2")
        with self.assertRaisesRegex(ValueError, "多份"):
            resolve_local_part(self.root, BVID, 2, self.assets)
        self.assertEqual(resolve_local_part(self.folder, BVID, 2, self.assets), source)

    def test_rejects_protected_or_unknown_layout_before_running_tools(self):
        source = self.folder / "本节.mp4"
        with patch("bili_local.subprocess.run") as run:
            for content in (b"#EXTM3U", b"\x00\x00\x00\x08ftyp\x00\x00\x00\x0cmoovencv"):
                source.write_bytes(content)
                with self.assertRaises(ValueError):
                    resolve_local_part(self.root, BVID, 2, self.assets)
            run.assert_not_called()

    def test_tracks_must_belong_to_the_selected_part(self):
        (self.folder / "123-1-30080.m4s").touch()
        (self.folder / "456-1-30280.m4s").touch()
        with self.assertRaisesRegex(ValueError, "CID"):
            resolve_local_part(self.root, BVID, 2, self.assets)
        self.assertFalse(self.assets.exists())

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "需要 FFmpeg")
    def test_join_unencrypted_pair_without_modifying_inputs_or_leaving_partial_output(self):
        originals = {}
        for index, stream in enumerate(("sine=duration=1", "color=blue:s=80x80:d=1")):
            path = self.folder / f"123-1-{index}.m4s"
            subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-f", "lavfi", "-i", stream,
                            "-c:v", "mpeg4", "-movflags", "empty_moov+default_base_moof",
                            "-f", "mp4", str(path)], check=True, timeout=15)
            originals[path] = b"000000000" + path.read_bytes()
            path.write_bytes(originals[path])
        result = resolve_local_part(self.root, BVID, 2, self.assets)
        self.assertEqual(result.parent, self.assets)
        streams = subprocess.check_output(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type",
                                           "-of", "csv=p=0", str(result)], timeout=15)
        self.assertEqual(streams.splitlines(), [b"video", b"audio"])
        subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-xerror", "-i", str(result),
                        "-f", "null", "-"], check=True, timeout=15)
        with patch("bili_local._run", side_effect=[b"video", b"audio", ValueError("合并失败")]):
            with self.assertRaisesRegex(ValueError, "合并失败"):
                resolve_local_part(self.root, BVID, 2, self.assets)
        self.assertEqual(list(self.assets.iterdir()), [result])
        for path, original in originals.items():
            self.assertEqual(path.read_bytes(), original)
