"""Read only the visible player on a Bilibili watch page using Playwright."""

import math
from pathlib import Path
import re
from time import monotonic, sleep
from uuid import uuid4


_PLAYER = ":is(#bilibili-player, .bpx-player-container)"
_VIDEO = _PLAYER + " video:visible"
_DIALOG = (
    '[role="dialog"], [aria-modal="true"], dialog[open], .bili-mini-mask, '
    '.bili-mini-login, .bpx-player-dialog, .bpx-player-limit-mask, .bpx-player-error-message'
)
_LOGIN = re.compile(r"登[录錄陆]|扫码登|sign\s*in|log\s*in", re.I)
_CLOSE = (
    '.bili-mini-close-icon, .bpx-player-dialog-close, [aria-label="关闭"], '
    '[title="关闭"], [aria-label="Close" i], [title="Close" i]'
)
_LATER = re.compile(r"^(?:关闭(?:弹窗)?|稍后(?:再说|登录)?|暂不登录|游客(?:模式|观看)|继续以游客身份观看|×|close|not now)$", re.I)
_CAPTION = ".bpx-player-subtitle-panel-text, .bpx-player-subtitle-panel .subtitle-item-text"


def _visible(root, selector):
    return root.locator(f":is({selector}):visible")


def _blocks_player(element):
    # A header popover can be visible and even have role=dialog without
    # blocking the player. A real modal also blocks controls outside its box.
    return element.evaluate("""(el, selector) => {
        for (let n = el; n; n = n.parentElement) {
            if (getComputedStyle(n).opacity === '0' || n.getAttribute('aria-hidden') === 'true')
                return false;
        }
        if (el.matches(':modal, [aria-modal="true"]')) return true;
        const video = document.querySelector(selector);
        if (!video) return true;
        const a = el.getBoundingClientRect(), b = video.getBoundingClientRect();
        return a.left < b.right && a.right > b.left && a.top < b.bottom && a.bottom > b.top;
    }""", _PLAYER + " video", timeout=1600)


def _login_dialog(page):
    for dialog in _visible(page, _DIALOG).all():
        if not _blocks_player(dialog):
            continue
        if dialog.locator("iframe[src*='passport.bilibili.com']:visible").count():
            return dialog
        if dialog.filter(has_text=_LOGIN).count():
            return dialog
    return None


def _guest_control(dialog):
    control = _visible(dialog, _CLOSE)
    if control.count():
        return control.first
    later = dialog.get_by_text(_LATER, exact=True)
    return next((item for item in later.all() if item.is_visible()), None)


def inspect_player(page):
    """Classify rendered UI without looking at account fields or private player state."""
    dialog = _login_dialog(page)
    if dialog is not None:
        return "login_prompt" if _guest_control(dialog) is not None else "login_required"
    if any(_blocks_player(el) for el in _visible(page, _DIALOG).all()):
        return "unavailable"
    if any(_blocks_player(el) for el in _visible(page, 'iframe[src*="passport.bilibili.com"]').all()):
        return "login_required"
    if page.locator(_VIDEO).count():
        return "ready"
    return "loading"


def dismiss_login(page):
    """Click only an offered guest/dismiss control inside the login dialog."""
    dialog = _login_dialog(page)
    if dialog is None:
        return False
    control = _guest_control(dialog)
    if control is None:
        return False
    from playwright.sync_api import TimeoutError as BrowserTimeout

    try:
        control.click(timeout=1800)
    except BrowserTimeout:
        return False
    deadline = monotonic() + 1.8
    while _login_dialog(page) is not None and monotonic() < deadline:
        sleep(0.12)
    return inspect_player(page) not in {"login_prompt", "login_required"}


def _clock(video):
    return video.evaluate("""v => ({
        time: v.currentTime, duration: Number.isFinite(v.duration) ? v.duration : null,
        paused: v.paused, seeking: v.seeking, decoded: v.readyState >= 2 && v.videoWidth > 0
    })""", timeout=1600)


def _show_controls(page, video, x_fraction=0.5):
    video.scroll_into_view_if_needed(timeout=1600)
    box = video.bounding_box(timeout=1600)
    if box:
        page.mouse.move(box["x"] + box["width"] * x_fraction, box["y"] + box["height"] * 0.9)


def _visible_play(page, video):
    _show_controls(page, video)
    controls = _visible(page, _PLAYER + " .bpx-player-ctrl-play, " + _PLAYER + ' [aria-label="播放"]')
    if not _clock(video)["paused"]:
        return
    if controls.count():
        controls.first.click(timeout=1600)
    else:
        video.click(timeout=1600)


def _seek_with_controls(page, video, seconds, duration):
    """Return the approximate seconds per CSS pixel of the displayed timeline."""
    from playwright.sync_api import TimeoutError as BrowserTimeout

    timeline = page.locator(_PLAYER).locator(
        ":is(.bpx-player-progress-schedule, .bpx-player-progress-wrap, "
        ".bpx-player-progress, [role=slider][aria-label*=进度]):visible"
    ).first
    # Controls can mount after the media starts: send a fresh mousemove on
    # each attempt rather than waiting on a hover the player never received.
    for x_fraction in (0.5, 0.55, 0.45, 0.6, 0.4):
        if inspect_player(page) != "ready":
            break
        try:
            _show_controls(page, video, x_fraction)
            timeline.wait_for(state="visible", timeout=850)
            box = timeline.bounding_box(timeout=700)
            if box and box["width"] > 1:
                timeline.click(position={"x": min(box["width"] - 1, box["width"] * seconds / duration),
                                         "y": box["height"] / 2}, timeout=900)
                return duration / box["width"]
        except BrowserTimeout:
            continue
    return None


def _wait_for_playback(page, video, seconds=None, tolerance=1.25):
    """Observe two advancing decoded frames, ignoring jumps caused by a seek."""
    baseline = None
    start = monotonic()
    tried_play = False
    while monotonic() - start < 8:
        status = inspect_player(page)
        if status != "ready":
            return {"status": status}
        clock = _clock(video)
        if clock["paused"] and not tried_play and monotonic() - start > 0.65:
            _visible_play(page, video)
            tried_play = True
        elif clock["decoded"] and not clock["paused"] and not clock["seeking"]:
            if seconds is None or abs(clock["time"] - seconds) <= tolerance:
                if baseline is not None and 0.08 <= clock["time"] - baseline < 2:
                    return {"status": "playing", **clock}
                if baseline is None or not 0 <= clock["time"] - baseline < 2:
                    baseline = clock["time"]
        sleep(0.12)
    return {"status": "unavailable", "reason": "未确认指定位置的画面正在播放。"}


def sample_player(page, seconds: float | None, output_dir: Path):
    """Return one timestamped sample only after the visible video actually plays."""
    from playwright.sync_api import TimeoutError as BrowserTimeout

    status = inspect_player(page)
    if status != "ready":
        return {"status": status}
    video = page.locator(_VIDEO).first
    try:
        clock = _wait_for_playback(page, video)
        if clock["status"] != "playing":
            return clock
        if seconds is not None:
            if clock["duration"] is None:
                return {"status": "unavailable", "reason": "视频尚未提供可定位的时长。"}
            if not math.isfinite(seconds) or seconds < 0 or seconds >= clock["duration"]:
                return {"status": "unavailable", "reason": "时间超出可播放范围。"}
            if abs(clock["time"] - seconds) > 0.6:
                pixel_seconds = _seek_with_controls(page, video, seconds, clock["duration"])
                if pixel_seconds is None:
                    state = inspect_player(page)
                    return {"status": "unavailable" if state == "ready" else state,
                            "reason": "播放器没有可用于定位该时刻的进度条。"}
                # Real timelines quantize long lectures to whole horizontal pixels.
                clock = _wait_for_playback(page, video, seconds, tolerance=1.25 + pixel_seconds)
                if clock["status"] != "playing":
                    return clock

        before = _clock(video)["time"]
        image = video.screenshot(type="jpeg", quality=88, timeout=1800,
                                 mask=[_visible(page, _DIALOG + ', iframe[src*="passport.bilibili.com"]')])
        status = inspect_player(page)
        if status != "ready":
            return {"status": status}
        after = _clock(video)["time"]
        if after < before or after - before > 2:
            return {"status": "unavailable", "reason": "截图时视频位置已改变。"}
        caption = " ".join(_visible(page.locator(_PLAYER), _CAPTION).all_inner_texts()).strip()
    except BrowserTimeout:
        status = inspect_player(page)
        return {"status": "unavailable" if status == "ready" else status,
                "retryable": status == "ready",
                "reason": "未能操作可见播放器。"}
    output_dir.mkdir(parents=True, exist_ok=True)
    timestamp = round((before + after) / 2, 3)
    path = output_dir / f"frame-{timestamp:.3f}-{uuid4().hex[:8]}.jpg"
    path.write_bytes(image)
    return {"status": "sampled", "requested_time_seconds": seconds, "time_seconds": timestamp,
            "duration_seconds": clock["duration"], "image": str(path.resolve()), "caption": caption}
