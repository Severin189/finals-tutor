"""Show likely math in context. A second reading is a search hint, never a correction."""

from itertools import islice
from math import ceil, floor
import re


SYMBOL = re.compile(r"[=＝±+×÷*<>→^¹²³⁰-₉Α-Ωα-ω\u2200-\u22ff]|-(?=\s*[0-9A-Za-z(]|$)")
REVIEW = re.compile(r"\d|公式|系数|正负|负号|上标|下标")
MAX_REGIONS = 3


def _priority(text, score):
    if SYMBOL.search(text):
        return 2
    if re.search(r"\d[.,]\d|[A-Za-z][\d_(]|\d[A-Za-z]", text) or (
            score < 0.85 and re.fullmatch(r"[-~:./?A-Za-z0-9]{1,3}", text.strip())):
        return 1
    return 0


def _groups(lines):
    """Join close fragments on one line, even when OCR returns the variable last."""
    boxes = []
    for points, text, score, *_ in lines:
        if len(points) != 4:
            continue
        xs, ys = zip(*points)
        left, top, right, bottom = floor(min(xs)), floor(min(ys)), ceil(max(xs)), ceil(max(ys))
        if left < right and top < bottom:
            boxes.append((left, top, right, bottom, text, score))

    # Start with symbols, then ambiguous short tokens. Only scan for neighbours
    # around the few selected anchors, not every pair on a large scanned page.
    boxes.sort()
    seeds = sorted(boxes, key=lambda b: (-_priority(b[4], b[5]), b[5]))
    used = set()
    for seed in seeds:
        if seed in used or not _priority(seed[4], seed[5]):
            continue
        _, top, _, bottom, *_ = seed
        height = bottom - top
        group = []
        for box in boxes:
            left, y1, _, y2, *_ = box
            if box in used or min(bottom, y2) - max(top, y1) < min(height, y2 - y1) / 2:
                continue
            if group and left - group[-1][2] > height:
                if seed in group:
                    break
                group = []
            group.append(box)
        used.update(group)
        yield group


def _retry(engine, crop):
    # A single recognizer pass skips detection and rotation. Extreme aspect
    # ratios can trigger a very large resize inside RapidOCR.
    if not 0.5 <= crop.width / crop.height <= 32:
        return ""
    try:
        readings, _ = engine(crop, use_det=False, use_cls=False)
        if readings and readings[0][1] >= 0.5:  # RapidOCR's usual text threshold
            return readings[0][0].strip()
    except Exception:
        pass  # Keep the original crop if this optional pass fails.
    return ""


def regions(root, path, lines, engine):
    """Save bounded, unmarked crops. Coordinates refer to the original raster."""
    groups = list(islice(_groups(lines), MAX_REGIONS))
    if not groups:
        return []
    from PIL import Image

    root = root.resolve()
    path = path.resolve()
    path.relative_to(root)
    result = []
    with Image.open(path) as source:
        mode = "RGBA" if "A" in source.getbands() or "transparency" in source.info else "RGB"
        for index, group in enumerate(groups, 1):
            lefts, tops, rights, bottoms, texts, _ = zip(*group)
            left, top = max(0, min(lefts)), max(0, min(tops))
            right, bottom = min(source.width, max(rights)), min(source.height, max(bottoms))
            if left >= right or top >= bottom:
                continue
            height = bottom - top

            def padded(dx, dy):
                return (max(0, left - dx), max(0, top - dy),
                        min(source.width, right + dx), min(source.height, bottom + dy))

            # Re-read a split expression as one line. For a single detection
            # include a small margin for clipped signs and super/subscripts.
            core = padded(0, 0) if len(group) > 1 else padded(height // 4, height // 8)
            retry = _retry(engine, source.crop(core))
            first = " ".join(texts)
            status = "unreadable"
            if retry:
                status = "same" if "".join(first.split()) == "".join(retry.split()) else "different"
            box = padded(height, height // 3)
            crop = source.crop(box).convert(mode)
            scale = min(3, 1600 / crop.width, 480 / crop.height)
            zoom = crop.resize(tuple(max(1, round(n * scale)) for n in crop.size), Image.Resampling.BICUBIC)
            zoom.info.clear()
            target = path.with_name(f"{path.name}-math-{index}.png")
            zoom.save(target, "PNG")
            result.append({"image": target.relative_to(root).as_posix(), "box": list(box),
                           "ocr_text": first, "retry_text": retry, "status": status})
    return result
