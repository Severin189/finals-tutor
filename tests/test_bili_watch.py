import base64
from contextlib import nullcontext
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / ".agents/skills/finals-tutor/scripts"))
import bili_page
import bili_watch

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None


SOURCE = ("BV123456789A", 2)
URL = "https://www.bilibili.com/video/BV123456789A/?p=2"


class LoginChoiceTests(unittest.TestCase):
    def setUp(self):
        self.page = Mock(url=URL)
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.output = Path(scratch.name)
        self.events = []

    def run_watch(self, choose, moments=(2.0,), mode="ask"):
        return bili_watch.watch(self.page, SOURCE, mode, list(moments), self.output, choose=choose,
                                emit=self.events.append)

    def test_visitor_only_dismisses_optional_prompt_after_choice_and_remembers_it(self):
        blocked = True
        samples = []

        def choose():
            self.assertFalse(samples)
            return "guest"

        def dismiss(_page):
            nonlocal blocked
            blocked = False
            return True

        def sample(_page, seconds, _directory):
            nonlocal blocked
            self.assertFalse(blocked)
            samples.append(seconds)
            blocked = True  # The site offers sign-in again for the next part of the video.
            return dict(status="sampled", time_seconds=seconds, image=f"{seconds}.png",
                        caption="课堂字幕", duration_seconds=8.0)

        ask = Mock(side_effect=choose)
        with patch.object(bili_watch, "inspect_player", side_effect=lambda _: "login_prompt" if blocked else "ready"), \
             patch.object(bili_watch, "dismiss_login", side_effect=dismiss) as close, \
             patch.object(bili_watch, "sample_player", side_effect=sample):
            status = self.run_watch(ask, moments=(2.0, 4.0))

        self.assertEqual(status, "ok")
        ask.assert_called_once()
        self.assertEqual(close.call_count, 2)
        self.assertEqual(samples, [2.0, 4.0])

    def test_visitor_cannot_read_a_required_login_screen(self):
        with patch.object(bili_watch, "inspect_player", return_value="login_required"), \
             patch.object(bili_watch, "dismiss_login") as dismiss, \
             patch.object(bili_watch, "sample_player") as sample:
            status = self.run_watch(lambda: "guest", mode="guest")
        self.assertNotEqual(status, "ok")
        dismiss.assert_not_called()
        sample.assert_not_called()
        self.assertNotIn("sample", [event["event"] for event in self.events])

    def test_signin_handoff_requires_user_returning_to_the_requested_part(self):
        choices = iter(["signin", "done"])

        def choose():
            answer = next(choices)
            if answer == "done":
                self.assertIn("signin_handoff", [e["event"] for e in self.events])
                self.page.url = URL.replace("p=2", "p=1")
            return answer

        with patch.object(bili_watch, "inspect_player", return_value="login_prompt"), \
             patch.object(bili_watch, "sample_player") as sample:
            status = self.run_watch(choose)
        self.assertEqual(status, "target_changed")
        sample.assert_not_called()

    def test_confirmed_signin_resumes_on_the_same_part(self):
        signed_in = False

        def choose():
            nonlocal signed_in
            if self.events[-1]["event"] == "choice_required":
                return "signin"
            self.assertEqual(self.events[-1]["event"], "signin_handoff")
            signed_in = True
            return "done"

        def sample(_page, seconds, _directory):
            self.assertTrue(signed_in)
            return dict(status="sampled", time_seconds=seconds, image="2.jpg",
                        caption="课堂字幕", duration_seconds=8.0)

        with patch.object(bili_watch, "inspect_player", side_effect=lambda _: "ready" if signed_in else "login_prompt"), \
             patch.object(bili_watch, "sample_player", side_effect=sample):
            self.assertEqual(self.run_watch(choose), "ok")
        self.page.goto.assert_not_called()
        self.assertEqual([e["origin"] for e in self.events if e["event"] == "sample"], [URL])


@unittest.skipUnless(sync_playwright, "Browser fixture needs optional Playwright")
class PlayerPageTests(unittest.TestCase):
    """Exercise real DOM, video playback and screenshots without contacting Bilibili."""

    @classmethod
    def setUpClass(cls):
        if not shutil.which("ffmpeg"):
            raise unittest.SkipTest("The player fixture needs FFmpeg to generate a short video")
        pw = sync_playwright().start()
        cls.addClassCleanup(pw.stop)
        browser = os.environ.get("FINALS_TEST_BROWSER", pw.chromium.executable_path)
        if not Path(browser).is_file():
            raise unittest.SkipTest("Set FINALS_TEST_BROWSER to a local Chromium browser executable")
        cls.tools = pw
        cls.executable = browser
        cls.browser = pw.chromium.launch(executable_path=browser, headless=True)
        cls.addClassCleanup(cls.browser.close)
        with TemporaryDirectory() as scratch:
            clip = Path(scratch) / "pattern.webm"
            subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i",
                            "testsrc2=size=96x64:rate=8:duration=8", "-c:v", "libvpx", str(clip)],
                           check=True, timeout=20)
            cls.media = base64.b64encode(clip.read_bytes()).decode("ascii")

    def setUp(self):
        self.context = self.browser.new_context()
        self.addCleanup(self.context.close)
        self.context.route("**/*", lambda route: route.abort())
        self.page = self.context.new_page()
        self.page.route(URL, lambda route: route.fulfill(content_type="text/html", body="<body></body>"))
        self.page.goto(URL)
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.output = Path(scratch.name)
        self.page.set_content(f"""
            <header><button>登录</button></header>
            <div class="bpx-player-container" style="position:relative;width:480px;height:270px">
              <video muted playsinline loop autoplay style="width:100%;height:100%"
                     src="data:video/webm;base64,{self.media}"></video>
              <div class="bpx-player-subtitle-panel-text"
                   style="position:absolute;bottom:24px;color:white">先看系数的符号</div>
              <button aria-label="进度" role="slider" style="position:absolute;inset:auto 0 0;width:100%;height:12px"
                      onclick="const v=this.parentNode.querySelector('video');
                               v.currentTime=v.duration*(event.clientX-this.getBoundingClientRect().left)/this.offsetWidth;">
              </button>
            </div>""")
        self.page.wait_for_function("document.querySelector('video').currentTime > 0", timeout=6000)

    def show_modal(self, dismissible):
        button = '<button aria-label="关闭" onclick="this.parentNode.remove()">×</button>' if dismissible else ""
        self.page.locator(".bpx-player-container").evaluate("""(p, close) => {
            const d = document.createElement('div');
            d.setAttribute('role', 'dialog');
            d.style = 'position:absolute;inset:0;background:white;z-index:10';
            d.innerHTML = '请登录后观看视频。扫码登录' + close;
            p.append(d);
        }""", button)

    def test_header_login_button_does_not_block_a_real_video_sample(self):
        self.assertEqual(bili_page.inspect_player(self.page), "ready")
        item = bili_page.sample_player(self.page, 2.0, self.output)
        self.assertEqual(item["status"], "sampled", item)
        self.assertTrue((self.output / item["image"]).is_file())
        self.assertIn("系数", item["caption"])
        self.assertLess(abs(item["time_seconds"] - 2), 2)

    def test_only_a_dismissible_login_modal_can_be_closed_and_no_modal_is_captured(self):
        self.show_modal(dismissible=True)
        self.assertEqual(bili_page.inspect_player(self.page), "login_prompt")
        self.assertEqual(bili_page.sample_player(self.page, 2.0, self.output)["status"], "login_prompt")
        self.assertTrue(bili_page.dismiss_login(self.page))
        self.assertEqual(bili_page.inspect_player(self.page), "ready")
        self.show_modal(dismissible=False)
        self.assertEqual(bili_page.inspect_player(self.page), "login_required")
        self.assertFalse(bili_page.dismiss_login(self.page))
        self.assertTrue(self.page.get_by_role("dialog").is_visible())
        self.assertEqual(bili_page.sample_player(self.page, 2.0, self.output)["status"], "login_required")
        self.assertEqual(list(self.output.iterdir()), [])

    def test_prompt_covering_video_during_playback_yields_no_evidence(self):
        self.assertEqual(bili_page.inspect_player(self.page), "ready")
        self.page.evaluate("""() => setTimeout(() => {
            const gate = document.createElement('dialog');
            gate.innerHTML = '扫码登录<button aria-label="关闭">关闭</button>';
            document.body.append(gate);
            gate.showModal();
        }, 90)""")
        self.assertEqual(bili_page.sample_player(self.page, None, self.output)["status"], "login_prompt")
        self.assertFalse(list(self.output.iterdir()))

    def test_guest_choice_resumes_the_visible_part_and_returns_course_material(self):
        self.show_modal(dismissible=True)
        events = []

        def choose():
            self.assertEqual(events[-1]["event"], "choice_required")
            self.assertTrue(self.page.get_by_role("dialog").is_visible())
            return "guest"

        status = bili_watch.watch(self.page, SOURCE, "ask", [2.0], self.output,
                                  choose=choose, emit=events.append)
        self.assertEqual(status, "ok", events)
        sample, = [event for event in events if event["event"] == "sample"]
        self.assertEqual(sample["origin"], URL)
        self.assertEqual(sample["caption"], "先看系数的符号")
        self.assertGreater(Path(sample["image"]).stat().st_size, 0)

    def test_cli_reopens_signed_in_profile_and_keeps_explicit_guest_separate(self):
        from playwright.sync_api import BrowserType

        # This fixture stores and reads its own dummy marker, like a first-party site.
        fixture = self.page.content() + """
            <dialog><p>扫码登录</p><button id="sign">模拟站内登录</button>
              <button aria-label="关闭" onclick="this.parentNode.close()">×</button></dialog>
            <script>
              const dialog = document.querySelector('dialog');
              if (!localStorage.getItem('fixture-signed-in')) dialog.showModal();
              document.querySelector('#sign').onclick = () => {
                localStorage.setItem('fixture-signed-in', 'yes');
                dialog.close();
              };
            </script>"""
        open_context = BrowserType.launch_persistent_context
        profiles = []
        active = []
        events = []

        def launch(engine, user_data_dir, **kwargs):
            profiles.append(Path(user_data_dir))
            ctx = open_context(engine, user_data_dir, executable_path=self.executable,
                               headless=True, accept_downloads=False)
            ctx.route("**/*", lambda route: route.abort())
            ctx.route(URL, lambda route: route.fulfill(content_type="text/html; charset=utf-8", body=fixture))
            active[:] = [ctx]
            return ctx

        def reply():
            if events[-1]["event"] == "choice_required":
                return "signin"
            self.assertEqual(events[-1]["event"], "signin_handoff")
            # The student performs the site action during handoff.
            active[0].pages[0].get_by_role("button", name="模拟站内登录").click()
            return "done"

        profile = self.output / "account"
        args = [URL, "--profile-dir", str(profile), "-o", str(self.output / "evidence")]
        with patch("playwright.sync_api.sync_playwright", return_value=nullcontext(self.tools)), \
             patch.object(BrowserType, "launch_persistent_context", new=launch), \
             patch.object(bili_watch, "print_json", side_effect=events.append), \
             patch("builtins.input", side_effect=reply) as choices:
            self.assertEqual(bili_watch.main(args), 0, events)
            self.assertEqual(choices.call_count, 2)
            self.assertIn("sample", [e["event"] for e in events])
            choices.reset_mock()
            events.clear()
            self.assertEqual(bili_watch.main(args), 0, events)
            choices.assert_not_called()
            self.assertIn("sample", [e["event"] for e in events])
            self.assertNotIn("guest_continued", [e["event"] for e in events])
            events.clear()
            self.assertEqual(bili_watch.main(args + ["--mode", "guest"]), 0, events)
            choices.assert_not_called()
            self.assertIn("guest_continued", [e["event"] for e in events])
            self.assertIn("sample", [e["event"] for e in events])
        self.assertEqual(profiles[:2], [profile, profile])
        self.assertNotEqual(profiles[2], profile)


if __name__ == "__main__":
    unittest.main()
