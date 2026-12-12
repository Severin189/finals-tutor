"""A bounded text-only checkpoint for the current SenseVoice pass."""

import json
from pathlib import Path

from media_cache import _digest, _writing


_MAX_BYTES = 4 * 1024 * 1024


class SpeechProgress:
    def __init__(self, path: Path | None, ranges, revision):
        self.path = path
        self.cursor_ms = 0
        self.segments = []
        if path is None:
            return

        # Intake derives the filename from both media and model keys. Temporary
        # remuxes of the same recording can have different paths on each run.
        self.key = _digest(["sensevoice-progress-v1", path.name, ranges, revision])
        try:
            if not path.is_file() or path.is_symlink():
                return
            with path.open("rb") as handle:
                data = handle.read(_MAX_BYTES + 1)
            if len(data) > _MAX_BYTES:
                return
            stamp, cursor, segments = json.loads(data)
            if type(cursor) is not int or cursor <= 0 or not isinstance(segments, list):
                return
            if stamp != _digest([self.key, cursor, segments]):
                return
            previous = 0
            for start, end, text in segments:
                if (type(start) is not int or type(end) is not int or not isinstance(text, str)
                        or not previous <= start < end <= cursor or end - start > 30000):
                    return
                previous = end
            self.cursor_ms, self.segments = cursor, segments
        except (OSError, ValueError, TypeError, RecursionError):
            pass  # Missing, corrupt or unreadable progress never blocks a fresh pass.

    def save(self, cursor_ms: int):
        if self.path is None:
            return
        stamp = _digest([self.key, cursor_ms, self.segments])
        data = json.dumps([stamp, cursor_ms, self.segments], ensure_ascii=False).encode()
        if len(data) > _MAX_BYTES:
            self.path = None
            return
        try:
            with _writing(self.path) as target:
                target.write_bytes(data)
            self.cursor_ms = cursor_ms
        except OSError:
            self.path = None  # A read-only or full cache must not stop recognition.
