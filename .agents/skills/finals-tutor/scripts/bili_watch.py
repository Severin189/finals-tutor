"""Watch a Bilibili part in its visible player. Accept choices via stdin or local control files."""

import argparse
import json
import math
import os
from pathlib import Path
import sys
import tempfile
from time import monotonic, sleep
from urllib.parse import urlsplit
from uuid import uuid4

from bili_page import dismiss_login, inspect_player, sample_player
from intake import parse_bv


def print_json(data):
    # Machine-readable even through a Windows pipe using a legacy code page.
    print(json.dumps(data, ensure_ascii=True), flush=True)


class ControlFiles:
    """Local reply channel for hosts that cannot keep an interactive stdin open."""

    def __init__(self, directory, timeout=900):
        self.directory = directory
        self.timeout = timeout
        self.reply = None
        directory.mkdir(mode=0o700)
        self.log = directory / "events.jsonl"
        self.log.touch(exist_ok=False)

    def emit(self, event):
        if event["event"] in ("choice_required", "signin_handoff"):
            self.reply = self.directory / f"reply-{uuid4().hex}.txt"
            event = {**event, "reply_file": self.reply.name}
        with self.log.open("a", encoding="utf-8", newline="\n") as stream:
            stream.write(json.dumps(event, ensure_ascii=False) + "\n")

    def choose(self):
        reply = self.reply
        if reply is None:
            raise RuntimeError("没有待回复的观看选择。")
        self.reply = None
        deadline = monotonic() + self.timeout
        while monotonic() < deadline:
            # A host may have opened a new file without finishing the write.
            # Require a complete, newline-terminated short command.
            if reply.is_symlink():
                return "invalid"
            if reply.is_file():
                try:
                    with reply.open("rb") as stream:
                        raw = stream.read(16)
                except (FileNotFoundError, PermissionError):
                    raw = b""
                if b"\n" in raw or len(raw) == 16:
                    reply.unlink(missing_ok=True)
                    if len(raw) == 16 or not raw.endswith(b"\n"):
                        return "invalid"
                    return raw.rstrip(b"\r\n").decode("ascii", errors="replace")
            sleep(0.2)
        raise TimeoutError("等待观看选择超时。")


def player_url(source):
    bv, part = source
    return f"https://www.bilibili.com/video/{bv}/?p={part}"


def on_target(url, source):
    try:
        return url.startswith("https://") and parse_bv(url) == source
    except ValueError:
        return False


def player_state(page, source):
    # A redirect to the official passport page is a sign-in gate, not a playable video.
    if urlsplit(page.url).netloc == "passport.bilibili.com" and page.url.startswith("https://"):
        return "login_required"
    if not on_target(page.url, source):
        return "target_changed"
    return inspect_player(page)


def read_choice(choose):
    try:
        return choose().strip().lower()
    except (EOFError, KeyboardInterrupt):
        return ""
    except TimeoutError:
        return None


def watch(page, source, mode, moments, output_dir, choose=input, emit=print_json):
    """Operate a page already navigated to source, returning one terminal status."""
    count = 0

    def finish(status, reason=None):
        event = {"event": "finished", "status": status, "samples": count, "origin": player_url(source)}
        if reason:
            event["reason"] = reason
        emit(event)
        return status

    for seconds in moments:
        dismissals = 0
        retried_control = False
        just_signed_in = False
        while True:
            reason = None
            state = player_state(page, source)
            # The player mounts asynchronously. After an explicit handback the
            # official page may also need a moment to dismiss its login dialog.
            pending_states = {"loading", "unavailable"}
            if just_signed_in:
                pending_states.update(("login_prompt", "login_required"))
            for _ in range(20):
                if state not in pending_states:
                    break
                page.wait_for_timeout(400)
                state = player_state(page, source)
            if state == "ready":
                result = sample_player(page, seconds, output_dir)
                state = result["status"]
                reason = result.get("reason")
                if state == "unavailable" and result.get("retryable") and not retried_control:
                    retried_control = True
                    page.wait_for_timeout(650)
                    continue
                if state == "sampled":
                    if not on_target(page.url, source):
                        image = Path(result["image"])
                        if image.parent == output_dir:
                            image.unlink(missing_ok=True)
                        return finish("target_changed")
                    emit({"event": "sample", "origin": player_url(source), **result})
                    count += 1
                    break
            if state not in ("login_prompt", "login_required"):
                return finish(state, reason)
            if just_signed_in:
                return finish("login_unconfirmed")

            options = ["guest", "signin", "stop"] if state == "login_prompt" else ["signin", "stop"]
            choice = mode
            if mode == "ask":
                emit({"event": "choice_required", "reason": state, "options": options})
                choice = read_choice(choose)
                if choice is None:
                    return finish("reply_timeout")
                if not choice:
                    return finish("awaiting_choice")
            if choice == "stop":
                return finish("stopped")
            if choice == "guest" and state == "login_required":
                return finish("login_required")
            if choice not in options:
                return finish("invalid_choice")
            if choice == "guest":
                if dismissals >= 2 or not dismiss_login(page):
                    return finish("dismiss_failed")
                mode = "guest"
                dismissals += 1
                emit({"event": "guest_continued"})
                continue

            # No inspection, screenshots, input observation or polling during handoff.
            page.bring_to_front()
            emit({"event": "signin_handoff", "options": ["done", "stop"]})
            answer = read_choice(choose)
            if answer is None:
                return finish("reply_timeout")
            if answer != "done":
                return finish("stopped" if answer == "stop" else "signin_incomplete")
            if not on_target(page.url, source):
                page.goto(player_url(source), wait_until="domcontentloaded", timeout=30000)
            just_signed_in = True
            mode = "ask"
    return finish("ok")


def default_profile(channel):
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local")
    elif sys.platform == "darwin":
        base = Path.home() / "Library/Application Support"
    else:
        base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
    return base / "finals-tutor" / f"bilibili-{channel}"


def prepare_profile(directory, channel):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    marker = directory / ".finals-tutor-profile"
    if any(path != marker for path in directory.iterdir()) and not marker.is_file():
        raise ValueError("请选择专属于本技能的空目录，或复用上次同一浏览器的复习目录。")
    try:
        with marker.open("x", encoding="ascii") as stream:
            stream.write(channel)
    except FileExistsError:
        # A competing initializer cannot replace the owner. Chromium itself locks the active profile.
        if marker.read_text(encoding="ascii") != channel:
            raise ValueError("该目录正由另一个浏览器配置初始化或使用。")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", help="BV 号或带分 P 的标准链接")
    parser.add_argument("--mode", choices=["ask", "guest", "signin"], default="ask")
    parser.add_argument("--at", type=float, nargs="+", action="extend", help="核对一个或多个播放秒数")
    parser.add_argument("--channel", choices=["msedge", "chrome", "chromium"],
                        default="msedge" if sys.platform == "win32" else "chromium")
    parser.add_argument("--profile-dir", type=Path, help="专用的浏览器配置目录")
    parser.add_argument("-o", "--output", type=Path, help="本次证据目录的父目录")
    parser.add_argument("--control-dir", type=Path, help="后台运行的新目录，通过 events.jsonl 的一次性文件回复")
    args = parser.parse_args(argv)
    try:
        source = parse_bv(args.source)
    except ValueError as error:
        parser.error(str(error))
    if source is None:
        parser.error("请输入 BV 号或 B 站标准播放页链接。")
    if args.at and any(not math.isfinite(value) or value < 0 for value in args.at):
        parser.error("核对时刻应是非负的有限秒数。")
    profile = (args.profile_dir or default_profile(args.channel)).resolve()
    output_parent = args.output.resolve() if args.output else None
    if output_parent and output_parent.is_relative_to(profile):
        parser.error("证据目录应放在浏览器配置以外。")
    emit, choose = print_json, input
    if args.control_dir:
        directory = args.control_dir.resolve()
        if (directory.is_relative_to(profile) or profile.is_relative_to(directory)
                or (output_parent and output_parent.is_relative_to(directory))):
            parser.error("请将控制目录与浏览器配置、证据目录分开。")
        try:
            control = ControlFiles(directory)
        except OSError:
            print_json({"event": "finished", "status": "control_dir_unavailable",
                        "hint": "请在可写目录下指定一个还不存在的新目录，并检查本次进程日志。"})
            return 1
        emit, choose = control.emit, control.choose
        emit({"event": "started", "origin": player_url(source)})
    try:
        from playwright.sync_api import Error as BrowserError, sync_playwright
    except ImportError:
        emit({"event": "finished", "status": "playwright_missing"})
        return 1

    try:
        if args.output:
            args.output.mkdir(parents=True, exist_ok=True)
        output_dir = Path(tempfile.mkdtemp(prefix="finals-bv-", dir=args.output)).resolve()
        with tempfile.TemporaryDirectory(prefix="finals-bv-guest-") as guest_dir, sync_playwright() as tools:
            # Explicit guest runs do not reuse a student's signed-in browser.
            active_profile = Path(guest_dir) if args.mode == "guest" else profile
            prepare_profile(active_profile, args.channel)
            context = tools.chromium.launch_persistent_context(
                user_data_dir=str(active_profile), headless=False, accept_downloads=False,
                channel=None if args.channel == "chromium" else args.channel,
            )
            try:
                page = context.pages[0] if context.pages else context.new_page()
                page.goto(player_url(source), wait_until="domcontentloaded", timeout=30000)
                status = watch(page, source, args.mode, args.at or [None], output_dir, choose=choose, emit=emit)
                return 0 if status in ("ok", "stopped") else 1
            finally:
                context.close()
    except (BrowserError, OSError, ValueError) as error:
        # Browser errors can contain full redirect URLs. Keep session details local.
        emit({"event": "finished", "status": "browser_error", "error_type": type(error).__name__,
              "hint": "核对浏览器是否已安装、专用目录是否正在使用或播放页是否可访问。"})
        return 1


if __name__ == "__main__":
    sys.exit(main())
