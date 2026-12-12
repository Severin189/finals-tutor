"""Reuse extracted evidence across sessions. Never store the source video here."""

import argparse
from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from zipfile import BadZipFile, ZipFile


def state_directory() -> Path:
    if override := os.environ.get("FINALS_TUTOR_CACHE_DIR"):
        return Path(override).expanduser().absolute()
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local")
    elif sys.platform == "darwin":
        base = Path.home() / "Library/Caches"
    else:
        base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return base / "finals-tutor"


def _stamp(path):
    stat = path.stat()
    return str(path.resolve()), stat.st_size, stat.st_mtime_ns


def _digest(value):
    return sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def media_key(files, origin, cid, transcript, mode):
    # A large recording need not be reread to check its fingerprint. Hash the
    # small companion files as well, even if an editor preserved timestamps.
    companions = [transcript] if transcript else []
    if len(files) == 1:
        candidates = (files[0].with_suffix(ext) for ext in (".srt", ".vtt"))
        companions.extend(path for path in candidates if not path.is_symlink())
        bcc = files[0].with_suffix(".bcc")
        if not bcc.is_symlink() and bcc.is_file():
            companions.append(bcc)
    captions = [(_stamp(path), sha256(path.read_bytes()).hexdigest()) if path.is_file() else str(path)
                for path in companions]
    # Earlier explicit documents did not retain deletion/visibility markers.
    revision = 3 if transcript and transcript.suffix.lower() in {".html", ".htm", ".epub", ".docx", ".pptx"} else 2
    return _digest([revision, origin, cid, [_stamp(path) for path in files], mode, captions])


def progress_path(state, key, model):
    return state / "progress" / (_digest([key, model]) + ".json")


def model_key(model):
    if not model:
        return None
    directory = Path(model)
    onnx = directory / "model.int8.onnx"
    tokens = directory / "tokens.txt"
    if onnx.is_file() and tokens.is_file():
        return _digest(["sensevoice-v1", _stamp(onnx), _stamp(tokens)])
    weights = Path(model) / "model.bin"
    return _digest(["whisper-v2", _stamp(weights) if weights.is_file() else str(model)])


@contextmanager
def _writing(path):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        scratch = Path(temp.name)
    try:
        yield scratch
        scratch.replace(path)
    finally:
        scratch.unlink(missing_ok=True)


def store(state, key, model, result):
    rows = []
    with _writing(state / "media" / (key + ".zip")) as target, ZipFile(target, "w") as archive:
        for index, item in enumerate(result["items"]):
            row = dict(item)
            if "image" in row:
                row["image"] = f"frame-{index:04d}.jpg"
                archive.write(item["image"], row["image"])
            rows.append(row)
        payload = {**result, "items": rows, "model": model}
        payload["analysis_id"] = _digest([key, payload])
        archive.writestr("evidence.json", json.dumps(payload, ensure_ascii=False))
    return payload["analysis_id"]


def restore(state, key, model, assets):
    """Rebuild independent paths inside this intake, even if the source ID changed."""
    path = state / "media" / (key + ".zip")
    if not path.is_file():
        return None
    try:
        with ZipFile(path) as archive:
            result = json.loads(archive.read("evidence.json"))
            analysis_id = result.pop("analysis_id")
            if analysis_id != _digest([key, result]):
                return None
            stored_model = result.pop("model")
            # Old subtitle-only entries have no gap check. Keep other recordings
            # reusable so a student need not transcribe an entire course again.
            coverage = result.get("transcript_coverage")
            if result["has_subtitles"] and not coverage:
                return None
            if model and stored_model != model and (
                    not result["has_subtitles"] or coverage["status"] == "partial"):
                return None
            for index, row in enumerate(result["items"]):
                if "image" in row:
                    name = f"frame-{index:04d}.jpg"
                    assets.mkdir(parents=True, exist_ok=True)
                    (assets / name).write_bytes(archive.read(name))
                    row["image"] = str(assets / name)
            return result, analysis_id
    except (BadZipFile, KeyError, TypeError, ValueError, AttributeError, EOFError):
        return None


def restore_notes(state, analysis_id, assets):
    path = state / "notes" / (analysis_id + ".md")
    if path.is_file():
        assets.mkdir(parents=True, exist_ok=True)
        notes = assets / "analysis.md"
        notes.write_bytes(path.read_bytes())
        return notes


def save_notes(manifest, source, text):
    records = json.loads(manifest.read_text(encoding="utf-8"))["sources"]
    entry = next((row for row in records if row["id"] == source), {})
    identifier = entry.get("analysis_id", "")
    if not re.fullmatch("[0-9a-f]{64}", identifier):
        raise ValueError("该来源没有可复用的媒体记录。")
    if not text.strip():
        raise ValueError("请提供已核对的知识点和题型。")
    with _writing(state_directory() / "notes" / (identifier + ".md")) as target:
        target.write_text(text, encoding="utf-8", newline="")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="保存这一份录播的考点和题型，供下次复习使用。")
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--source", required=True, help="资料编号，如 S01")
    parser.add_argument("--notes", type=Path, required=True, help="该来源的 UTF-8 Markdown 文件")
    args = parser.parse_args()
    try:
        save_notes(args.manifest, args.source, args.notes.read_bytes().decode("utf-8-sig"))
    except (KeyError, OSError, ValueError) as error:
        parser.error(str(error))
