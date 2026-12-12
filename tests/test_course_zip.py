from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".agents/skills/finals-tutor/scripts"))
from course_zip import unpack_course


class CourseZipTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / "课程资料.zip"
        self.out = self.root / "解包"

    def test_preserves_folders_and_orders_chapters_naturally(self):
        with ZipFile(self.path, "w", ZIP_DEFLATED) as archive:
            archive.writestr("课件/", "")
            archive.writestr("课件/第10讲.pptx", b"slides")
            archive.writestr(".\\课件\\第2讲.mp4", b"movie")
            archive.writestr("课件/第2讲.srt", "字幕")
        self.out.mkdir()
        files, warnings = unpack_course(self.path, self.out)
        self.assertEqual(warnings, [])
        self.assertEqual([p.relative_to(self.out).as_posix() for p in files],
                         ["课件/第2讲.mp4", "课件/第2讲.srt", "课件/第10讲.pptx"])
        self.assertEqual(files[1].read_text(encoding="utf-8"), "字幕")

    def test_legacy_chinese_windows_filename(self):
        name = "教材/数学讲义.pdf"
        encoded = name.encode("gbk")
        placeholder = b"a" * len(encoded)
        with ZipFile(self.path, "w") as archive:
            archive.writestr(placeholder.decode(), b"lesson")
        self.path.write_bytes(self.path.read_bytes().replace(placeholder, encoded))
        files, warnings = unpack_course(self.path, self.out)
        self.assertEqual(warnings, [])
        self.assertEqual(files, [self.out / name])

    def test_bad_members_do_not_overwrite_or_block_the_good_one(self):
        link = ZipInfo("link")
        link.create_system = 3
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        invalid = ["../escaped.txt", r"folder\..\..\escaped.txt", "/root.txt",
                   "C:/root.txt", "NUL.txt", "x.txt:stream", "nested.ZIP"]
        with ZipFile(self.path, "w") as archive:
            for name in invalid:
                archive.writestr(name, b"bad")
            archive.writestr(link, "../")
            archive.writestr("A.txt", b"good")
            archive.writestr("a.txt", b"bad")
        files, warnings = unpack_course(self.path, self.out)
        self.assertEqual(files, [self.out / "A.txt"])
        self.assertEqual(files[0].read_bytes(), b"good")
        self.assertFalse((self.root / "escaped.txt").exists())
        self.assertEqual(len(warnings), len(invalid) + 2)
        self.assertTrue(any("link" in warning and "链接" in warning for warning in warnings))

    def test_corrupt_member_removed_and_next_file_kept(self):
        with ZipFile(self.path, "w") as archive:
            archive.writestr("坏.txt", b"corrupt-me")
            archive.writestr("好.txt", b"ok")
        self.path.write_bytes(self.path.read_bytes().replace(b"corrupt-me", b"corrupt-it"))
        files, warnings = unpack_course(self.path, self.out)
        self.assertEqual(files, [self.out / "好.txt"])
        self.assertFalse((self.out / "坏.txt").exists())
        self.assertIn("坏.txt", warnings[0])

    def test_password_protected_item_is_skipped(self):
        with ZipFile(self.path, "w") as archive:
            archive.writestr("locked.pdf", b"locked")
            archive.writestr("题目.txt", b"ok")
        data = bytearray(self.path.read_bytes())
        data[data.index(b"PK\x03\x04") + 6] |= 1
        data[data.index(b"PK\x01\x02") + 8] |= 1
        self.path.write_bytes(data)
        files, warnings = unpack_course(self.path, self.out)
        self.assertEqual(files, [self.out / "题目.txt"])
        self.assertIn("加密", warnings[0])
        self.assertFalse((self.out / "locked.pdf").exists())

    def test_limits_on_size_ratio_and_entry_count(self):
        with ZipFile(self.path, "w") as archive:
            archive.writestr("big.txt", b"a" * 1024)
            archive.writestr("dense.txt", b"a" * 100, ZIP_DEFLATED)
            archive.writestr("one.txt", b"a" * 60)
            archive.writestr("two.txt", b"a" * 60)
            archive.writestr("beyond.txt", b"b")
        with patch.multiple("course_zip", MAX_FILE_BYTES=100, MAX_TOTAL_BYTES=100,
                            MAX_RATIO=5, MAX_ENTRIES=4):
            files, warnings = unpack_course(self.path, self.out)
        self.assertEqual(files, [self.out / "one.txt"])
        self.assertEqual(len(warnings), 4)
        self.assertTrue(any("比例" in warning for warning in warnings))

    def test_bad_archive_and_nonempty_destination_refused(self):
        self.path.write_bytes(b"not a zip")
        with self.assertRaises(ValueError):
            unpack_course(self.path, self.out)
        with ZipFile(self.path, "w") as archive:
            archive.writestr("note.txt", b"changed")
        note = self.out / "note.txt"
        note.write_bytes(b"original")
        with self.assertRaisesRegex(ValueError, "空目录"):
            unpack_course(self.path, self.out)
        self.assertEqual(note.read_bytes(), b"original")
