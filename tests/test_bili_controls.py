import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch


SCRIPTS = Path(__file__).resolve().parents[1] / ".agents/skills/finals-tutor/scripts"
sys.path.insert(0, str(SCRIPTS))
import bili_watch


class BackgroundControlTests(unittest.TestCase):
    def test_replies_are_complete_one_time_commands_scoped_to_each_handoff(self):
        with TemporaryDirectory() as tmp:
            folder = Path(tmp) / "session"
            control = bili_watch.ControlFiles(folder)
            with self.assertRaises(FileExistsError):
                bili_watch.ControlFiles(folder)

            control.emit({"event": "choice_required", "options": ["guest", "signin", "stop"]})
            first = folder / json.loads(control.log.read_text(encoding="utf-8"))["reply_file"]
            first.write_bytes(b"sign")
            with patch.object(bili_watch, "sleep", side_effect=lambda _: first.write_bytes(b"signin\r\n")):
                self.assertEqual(control.choose(), "signin")
            self.assertFalse(first.exists())

            control.emit({"event": "signin_handoff", "options": ["done", "stop"]})
            second = folder / json.loads(control.log.read_text(encoding="utf-8").splitlines()[-1])["reply_file"]
            self.assertNotEqual(first, second)
            first.write_bytes(b"done\n")  # Late duplicate from the prior request.
            with patch.object(bili_watch, "sleep", side_effect=lambda _: second.write_bytes(b"stop\n")):
                self.assertEqual(control.choose(), "stop")

    def test_timed_out_choice_returns_without_entering_guest_mode(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            control = bili_watch.ControlFiles(root / "control", timeout=0)
            source = ("BV123456789A", 2)
            page = Mock(url=bili_watch.player_url(source))
            with patch.object(bili_watch, "inspect_player", return_value="login_prompt"), \
                 patch.object(bili_watch, "dismiss_login") as dismiss, \
                 patch.object(bili_watch, "sample_player") as sample:
                status = bili_watch.watch(page, source, "ask", [None], root, control.choose, control.emit)
            self.assertEqual(status, "reply_timeout")
            self.assertEqual(json.loads(control.log.read_text(encoding="utf-8").splitlines()[-1])["status"], status)
            dismiss.assert_not_called()
            sample.assert_not_called()


if __name__ == "__main__":
    unittest.main()
