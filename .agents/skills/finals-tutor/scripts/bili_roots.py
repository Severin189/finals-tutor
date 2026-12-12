"""Find likely desktop video folders using bounded local lookups."""

from collections.abc import Iterator
import json
import os
from pathlib import Path
import stat
import sys
import tempfile


_LAST_ROOT = "bili-root.json"


def is_linked(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    # Windows junctions can redirect reads even when is_symlink() is false.
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _fixed_drive(anchor: str) -> bool:
    if os.name != "nt":
        return True
    import ctypes

    return ctypes.windll.kernel32.GetDriveTypeW(anchor) == 3  # DRIVE_FIXED


def _local(path: Path) -> bool:
    if (not path.is_absolute() or not path.name or ".." in path.parts
            or path.anchor.startswith(("\\\\", "//")) or not _fixed_drive(path.anchor)):
        return False
    # Check parents first so even a redirected parent isn't traversed.
    return not any(is_linked(parent) for parent in reversed(path.parents)) and not is_linked(path)


def _read_settings(path: Path) -> dict:
    try:
        if not _local(path) or not path.is_file() or path.stat().st_size > 1024 * 1024:
            return {}
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, RecursionError):
        return {}


def _client_settings(home: Path) -> Path:
    if os.name == "nt":
        parent = Path(os.environ.get("APPDATA") or home / "AppData/Roaming")
    elif sys.platform == "darwin":
        parent = home / "Library/Application Support"
    else:
        parent = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config")
    return parent / "bilibili"


def _drive_roots() -> Iterator[Path]:
    if os.name == "nt":
        import ctypes

        mask = ctypes.windll.kernel32.GetLogicalDrives()
        for index, letter in enumerate("ABCDEFGHIJKLMNOPQRSTUVWXYZ"):
            anchor = f"{letter}:/"
            if mask & (1 << index) and _fixed_drive(anchor):
                yield Path(anchor)


def _locations(state_dir: Path | None, home: Path) -> Iterator[Path]:
    if state_dir is not None:
        saved = _read_settings(state_dir / _LAST_ROOT).get("root")
        if isinstance(saved, str):
            yield Path(saved)
    for parent in ("Videos", "Movies", "Downloads"):
        yield home / parent / "bilibili"

    # Only consume explicit download settings from plain JSON. Other client
    # formats and account/browser storage are outside the discovery scope.
    settings = _client_settings(home)
    for filename in ("settings.json", "config.json"):
        data = _read_settings(settings / filename)
        for key in ("downloadPath", "downloadDir", "offlinePath", "offlineDir"):
            value = data.get(key)
            if isinstance(value, str):
                yield Path(value)

    for drive in _drive_roots():
        for relative in ("bilibili", "Videos/bilibili", "Downloads/bilibili"):
            yield drive / relative


def candidate_roots(state_dir: Path | None) -> Iterator[Path]:
    """Yield existing, distinct cache locations in order of preference."""
    home = Path.home()
    seen = {home}
    for path in _locations(state_dir, home):
        if path in seen:
            continue
        seen.add(path)
        try:
            if _local(path) and path.is_dir():
                yield path
        except (OSError, ValueError):
            continue


def remember_root(state_dir: Path, root: Path) -> None:
    """Replace the last successful location without exposing a partial file."""
    root = Path(os.path.abspath(root))
    if not _local(root) or not root.is_dir() or root == Path.home():
        return
    state_dir.mkdir(parents=True, exist_ok=True)
    stream = tempfile.NamedTemporaryFile(dir=state_dir, mode="w", encoding="utf-8", delete=False)
    temporary = Path(stream.name)
    try:
        with stream:
            json.dump({"root": str(root)}, stream, ensure_ascii=False)
        temporary.replace(state_dir / _LAST_ROOT)
    finally:
        temporary.unlink(missing_ok=True)
