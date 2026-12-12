"""Probe local readers without installing anything or sending course material away."""

from functools import lru_cache
from importlib.util import find_spec
import re
import shutil
import subprocess
import sys


def _languages(binary):
    result = subprocess.run([binary, "--list-langs"], capture_output=True, timeout=10, check=True)
    return {s.strip() for s in result.stdout.decode("utf-8", "replace").splitlines()
            if re.fullmatch(r"[\w/]+", s.strip())}


def capabilities():
    tools = {name: bool(shutil.which(name)) for name in ("ffmpeg", "ffprobe", "pdftoppm", "tesseract")}
    result = {"python": sys.version.split()[0], "executables": tools,
              "modules": {name: find_spec(name) is not None
                          for name in ("pypdf", "faster_whisper", "sherpa_onnx", "numpy", "rapidocr_onnxruntime")},
              "ocr_languages": [], "host_vision": "需由当前会话实际查看图片确认"}
    if tools["tesseract"]:
        try:
            result["ocr_languages"] = sorted(_languages(shutil.which("tesseract")))
        except (OSError, subprocess.SubprocessError):
            result["ocr_error"] = "Tesseract 语言清单不可读。"
    return result


@lru_cache(maxsize=1)
def _rapid_engine():
    from rapidocr_onnxruntime import RapidOCR
    return RapidOCR(intra_op_num_threads=2, inter_op_num_threads=1)


def _reader(language):
    if language == "rapidocr":
        return _rapid_engine()
    binary = shutil.which("tesseract")
    if not binary:
        raise ValueError("未找到 Tesseract")
    missing = set(language.split("+")) - _languages(binary)
    if missing:
        raise ValueError(f"OCR 缺少语言数据 {', '.join(sorted(missing))}")

    def read(path):
        result = subprocess.run([binary, str(path), "stdout", "-l", language],
                                capture_output=True, check=True, timeout=45)
        return result.stdout.decode("utf-8", "replace").strip()
    return read


def _read_image(root, path, language, read):
    import math_visual

    if language == "rapidocr":
        lines, _ = read(str(path))
        text = "\n".join(line[1] for line in lines or [])
    else:
        text = read(path)
    if not text.strip():
        return {}
    result = {"ocr_engine": language if language == "rapidocr" else f"tesseract:{language}",
              "ocr_text": text}
    if math_visual.REVIEW.search(text) or math_visual.SYMBOL.search(text):
        result["ocr_review"] = "数字、变量和符号请查看原图，尤其留意漏掉的负号。"
    if language == "rapidocr":
        try:
            regions = math_visual.regions(root, path, lines, read)
        except Exception:
            result["ocr_review"] = "局部放大失败，请查看原图核对负号、变量和上下标。"
        else:
            if regions:
                result["ocr_regions"] = regions
                notes = []
                if any(r["status"] == "different" for r in regions):
                    notes.append("局部复读有分歧。")
                if any(r["status"] == "unreadable" for r in regions):
                    notes.append("部分区域未能复读。")
                result["ocr_review"] = "".join(notes) + "请对照放大图和原图核对负号、变量和上下标。"
    return result


def ocr_images(root, rows, language, warnings):
    """Keep machine readings separate from original text. Limit long-video costs."""
    from visuals import evenly

    try:
        read = _reader(language)
    except Exception as error:
        warnings.append(f"OCR 无法启动，原图仍可查看。{error}")
        return
    priority = [r for r in rows if r.get("check_visual")]
    rest = [r for r in rows if not r.get("check_visual")]
    selected = evenly(priority, 32)
    selected = selected + evenly(rest, 32 - len(selected))
    if len(selected) < len(rows):
        warnings.append(f"本次 OCR 抽取 {len(selected)}/{len(rows)} 张，请按需要单独核对其余原图。")
    cache = {}
    for row in selected:
        image = row["image"]
        if image not in cache:
            try:
                cache[image] = _read_image(root, root / image, language, read)
            except Exception:
                cache[image] = {}
        if cache[image]:
            row.update(cache[image])
        else:
            row["ocr_review"] = "未识别出文字，请查看原图。"
            warnings.append(f"{row['locator']} {row['ocr_review']}")
