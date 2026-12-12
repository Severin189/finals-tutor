import io
import json
import os
from collections import namedtuple
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".agents" / "skills" / "finals-tutor" / "scripts"))
import setup_tools as tools


class ToolSetupTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name) / "本地 工具"
        self.folder = self.root / f"venv-{sys.version_info.major}.{sys.version_info.minor}"
        self.python = self.folder / ("Scripts/python.exe" if os.name == "nt" else "bin/python")

    def invoke(self, *args):
        output = io.StringIO()
        with redirect_stdout(output):
            status = tools.main(["--root", str(self.root), *args])
        report = json.loads(output.getvalue())
        self.assertEqual(status, 0 if report["ready"] else 1)
        return report

    def test_suffixes_select_only_basic_features(self):
        sources = ["笔记.docx", "板书.jpg", "课件.PDF", "字幕.srt", "讲座.M4A"]
        self.assertEqual(tools.required_features(sources, []), {"pdf", "media"})
        self.assertEqual(tools.required_features(["BV123456789A"], []), {"media"})
        self.assertEqual(tools.required_features(["https://www.bilibili.com/video/BV123456789A/?p=2"], []),
                         {"media"})
        self.assertEqual(tools.required_features([], ["ocr", "render", "asr"]),
                         {"pdf", "render", "media", "asr", "ocr"})

    def test_folder_and_zip_members_select_features_without_opening_payloads(self):
        course = self.root.parent / "本学期 课程"
        chapter = course / "第一讲"
        chapter.mkdir(parents=True)
        (chapter / "讲义.PDF").touch()
        recordings = chapter / "录播.ZIP"
        with ZipFile(recordings, "w") as archive:
            archive.writestr(r".\录像\第一节.MTS", b"movie")
            archive.writestr("实验.py", b"raise RuntimeError()")
        with patch.object(ZipFile, "open", side_effect=AssertionError("should not open any member")), \
                patch.object(tools.course_zip, "unpack_course", side_effect=AssertionError("no extraction")), \
                patch.object(tools.shutil, "which", return_value=None), patch.object(tools, "run"):
            report = self.invoke(str(course))
            direct = self.invoke(str(recordings))
        self.assertEqual(report["features"], ["media", "pdf"])
        self.assertEqual(direct["features"], ["media"])
        self.assertEqual(report["intake_command"][-1], str(course))
        self.assertEqual(direct["intake_command"][-1], str(recordings))
        self.assertEqual(report["missing"], ["ffmpeg", "ffprobe"])
        switches = [part.lstrip("-").lower() for part in report["bootstrap_command"]]
        self.assertIn("media", switches)
        self.assertNotIn("render", switches)
        self.assertFalse(any("补选" in step for step in direct["next_steps"]))
        self.assertFalse(self.root.exists())
        self.assertEqual(set(chapter.iterdir()), {chapter / "讲义.PDF", recordings})

    def test_folder_obeys_intake_exclusions_and_preserves_other_inputs(self):
        course = self.root.parent / "课程.pdf"
        for name in (".temp", "node_modules", "finals-intake-old", "venv"):
            part = course / name
            part.mkdir(parents=True)
            (part / "缓存.mp4").touch()
        (course / "venv" / "pyvenv.cfg").touch()
        (course / "~$草稿.pdf").touch()
        (course / "课程.txt").touch()
        (course / "损坏.zip").write_bytes(b"bad")
        self.assertEqual(tools.required_features([course], []), set())
        self.assertEqual(tools.required_features([course / "finals-intake-old", course, "教材.PDF"], []),
                         {"pdf"})

    def test_unsafe_or_nested_members_are_skipped_while_other_entries_are_checked(self):
        package = self.root.parent / "试卷.zip"
        link = ZipInfo("link.mp4")
        link.create_system = 3
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        nested = io.BytesIO()
        with ZipFile(nested, "w") as archive:
            archive.writestr("课件.mp4", "video")
        with ZipFile(package, "w") as archive:
            archive.writestr("../outside.mp4", "video")
            archive.writestr("C:/outside.mp4", "video")
            archive.writestr(link, "target")
            archive.writestr("嵌套.zip", nested.getvalue())
            archive.writestr("试题/原卷.PDF", "exam")
        self.assertEqual(tools.required_features([package], []), {"pdf"})
        self.assertFalse((package.parent / "outside.mp4").exists())

    def test_archive_limits_match_intake_and_broken_archives_do_not_block_other_materials(self):
        broken = self.root.parent / "损坏.zip"
        broken.write_bytes(b"not a zip")
        package = self.root.parent / "实验.zip"
        with ZipFile(package, "w") as archive:
            archive.writestr("large.pdf", b"X" * 200)
            archive.writestr("dense.pdf", b"X" * 100, ZIP_DEFLATED)
            archive.writestr("extra.dat", b"X" * 50)
            archive.writestr("EXTRA.dat", b"X" * 50)
            archive.writestr("lecture.wav", b"X" * 40)
            archive.writestr("cumulative.pdf", b"X" * 20)
            archive.writestr("too-many.pdf", b"X")
        with patch.multiple(tools.course_zip, MAX_FILE_BYTES=100, MAX_TOTAL_BYTES=100,
                            MAX_RATIO=5, MAX_ENTRIES=6):
            self.assertEqual(tools.required_features([broken, package], []), {"media"})
            self.assertEqual(tools.required_features([broken, package, "补充.pdf"], []), {"media", "pdf"})

    def test_no_install_or_read_of_plain_materials_even_if_install_allowed(self):
        with patch.object(tools, "run") as run, patch.object(tools.prepare_sensevoice, "prepare") as model:
            report = self.invoke("不存在的文件.txt", "课件.pptx", "扫描件.png", "--install")
        self.assertTrue(report["ready"])
        self.assertEqual(report["features"], [])
        self.assertFalse(self.root.exists())
        run.assert_not_called()
        model.assert_not_called()
        check = self.invoke()
        result = subprocess.run(check["intake_command"], capture_output=True, timeout=30, check=True)
        self.assertIn("modules", json.loads(result.stdout))

    def test_check_missing_dependencies_is_offline_and_does_not_create_directories(self):
        with patch.object(tools.shutil, "which", return_value=None), \
                patch.object(tools, "run", side_effect=RuntimeError("no module")) as run, \
                patch.object(tools.prepare_sensevoice, "urlopen") as request:
            report = self.invoke("课件.pdf", "一节课.mp4", "--feature", "asr")
        self.assertFalse(report["ready"])
        self.assertIn("pypdf", report["missing"])
        self.assertIn("SenseVoice", report["missing"])
        self.assertIn("ffprobe", report["missing"])
        self.assertIn("--install", " ".join(report["errors"]))
        self.assertTrue(all("-c" in call.args[0] for call in run.call_args_list))
        request.assert_not_called()
        self.assertFalse(self.root.exists())

    def test_install_cannot_be_triggered_by_abbreviated_option(self):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exit_code:
            self.invoke("--inst", "课件.txt")
        self.assertEqual(exit_code.exception.code, 2)

    def test_unsupported_ocr_python_suggests_bootstrap_before_install(self):
        version = namedtuple("Version", "major minor")(3, 14)
        with patch.object(sys, "version_info", version), \
                patch.object(tools, "package_errors", return_value={"ocr": "missing"}), \
                patch.object(tools, "run") as run:
            report = self.invoke("--feature", "ocr", "--install", "原图.png")
        self.assertFalse(report["ready"])
        self.assertIn("3.12", " ".join(report["next_steps"]))
        self.assertTrue(report["bootstrap_command"])
        run.assert_not_called()

    def test_bootstrap_only_requests_missing_programs_and_uses_explicit_pixi(self):
        pixi = self.root / "my pixi"
        with patch.object(tools.shutil, "which", side_effect=lambda name: None if name == "pdftoppm" else name), \
                patch.object(tools, "run") as run:
            report = self.invoke("讲义.pdf", "课堂.wav", "--feature", "render", "--pixi", str(pixi), "--install")
        self.assertEqual(report["missing"], ["pdftoppm"])
        command = report["bootstrap_command"]
        self.assertIn(str(pixi), command)
        self.assertIn(str(self.root), command)
        self.assertIn("render", [value.lstrip("-").lower() for value in command])
        self.assertNotIn("media", [value.lstrip("-").lower() for value in command])
        self.assertFalse(any("pip" in call.args[0] for call in run.call_args_list))

    def test_install_uses_own_virtualenv_rechecks_and_reuses_it(self):
        commands = []
        installed = False

        def simulate(cmd, **kwargs):
            nonlocal installed
            commands.append(cmd)
            if "venv" in cmd:
                self.python.parent.mkdir()
                self.python.touch()
            if "pip" in cmd:
                installed = True
            if "-c" in cmd and (cmd[0] == sys.executable or not installed):
                raise RuntimeError("missing")

        with patch.object(tools, "run", side_effect=simulate):
            first = self.invoke("讲义 1.pdf", "--install")
            second = self.invoke("讲义 2.pdf", "--install")
        self.assertTrue(first["ready"] and second["ready"])
        self.assertEqual(first["python"], str(self.python))
        self.assertEqual(second["intake_command"][0], str(self.python))
        self.assertEqual(second["intake_command"][-1], "讲义 2.pdf")
        pip, = [cmd for cmd in commands if "pip" in cmd]
        self.assertEqual(pip[0], str(self.python))
        self.assertIn("--require-virtualenv", pip)
        self.assertIn("--only-binary=:all:", pip)
        self.assertEqual([Path(arg).name for arg in pip if arg.endswith(".txt")], ["requirements.txt"])
        self.assertFalse(any("讲义" in str(cmd) for cmd in commands))

    def test_existing_unrelated_environment_is_never_used_as_an_install_target(self):
        self.python.parent.mkdir(parents=True)
        self.python.write_text("keep", encoding="utf-8")
        with patch.object(tools, "run", side_effect=RuntimeError("missing")) as run:
            report = self.invoke("--feature", "pdf", "--install")
        self.assertFalse(report["ready"])
        self.assertIn("另选 --root", " ".join(report["errors"]))
        self.assertEqual(self.python.read_text(encoding="utf-8"), "keep")
        self.assertEqual(run.call_count, 1)

    def test_existing_bootstrap_environment_takes_priority_over_new_download(self):
        runtime = self.root / "runtime"
        interpreter = runtime / ".pixi/envs/default" / ("python.exe" if os.name == "nt" else "bin/python")
        interpreter.parent.mkdir(parents=True)
        interpreter.touch()
        (runtime / "pixi.toml").write_text("# finals-tutor private runtime v1\n", encoding="utf-8")
        with patch.object(tools.shutil, "which", side_effect=lambda cmd: "pixi" if cmd == "pixi" else None):
            result = self.invoke("课件 01.mp4")
        self.assertFalse(result["bootstrap_command"])
        self.assertIn("--as-is", result["reuse_command"])
        self.assertNotIn("--install", result["reuse_command"])
        self.assertEqual(result["reuse_command"][-1], "课件 01.mp4")

    def test_bad_install_does_not_trigger_large_download(self):
        def fail_pip(cmd, **kwargs):
            if "pip" in cmd:
                raise RuntimeError("pip failed")

        with patch.object(tools.shutil, "which", side_effect=lambda name: name), \
                patch.object(tools, "package_errors", return_value={"asr": "missing"}), \
                patch.object(tools, "run", side_effect=fail_pip), \
                patch.object(tools.prepare_sensevoice, "urlopen") as request:
            result = self.invoke("录播.mp4", "--feature", "asr", "--install")
        self.assertIn("pip failed", " ".join(result["errors"]))
        self.assertFalse(result["ready"])
        request.assert_not_called()

    def test_asr_model_only_requested_explicitly_and_reuse_hint_is_offline(self):
        model = self.root / "sensevoice"
        model.mkdir(parents=True)
        for name in tools.prepare_sensevoice.FILES:
            (model / name).touch()
        with patch.object(tools.shutil, "which", side_effect=lambda name: name), patch.object(tools, "run"), \
                patch.object(tools.prepare_sensevoice, "prepare") as prepare:
            basic = self.invoke("录播.mp4", "--install")
            self.assertIn("--feature asr", " ".join(basic["next_steps"]))
            self.assertNotIn("--asr-model", basic["intake_command"])
            prepare.assert_not_called()
            speech = self.invoke("--feature", "asr", "--feature", "ocr", "--install", "录播.mp4")
            prepare.assert_called_once_with(model, download=True)
        self.assertTrue(speech["ready"])
        self.assertEqual(speech["intake_command"][-5:],
                         ["--ocr", "rapidocr", "--asr-model", str(model), "录播.mp4"])

    def test_pixi_activated_runtime_remains_in_intake_command(self):
        manifest = self.root / "runtime" / "pixi.toml"
        manifest.parent.mkdir(parents=True)
        manifest.touch()
        pixi = self.root / "pixi"
        with patch.dict(os.environ, {"PIXI_PROJECT_ROOT": str(manifest.parent)}):
            report = self.invoke("--pixi", str(pixi), "文档.txt")
        self.assertEqual(report["intake_command"][:4], [str(pixi), "run", "--manifest-path", str(manifest)])


if __name__ == "__main__":
    unittest.main()
