"""Read a bounded window of a long local materials bundle."""

import argparse
from itertools import islice
import json
from pathlib import Path
import re
import sys
import unicodedata

from course_bundle import read_rows
from visuals import evenly

SCOPE = re.compile(r"考试|考[纲点]|范围[内外]|不(?:会|用)?考|不要求|无需(?:证明|掌握|编程)|"
                   r"不在.{0,8}范围|[只必选会要]考|期末|考核|题型|更正|改[成为]|纠正|笔误|"
                   r"不出题|闭卷|开卷|final *exam|exam *scope|not *(?:tested|assessed)", re.I)


def text_fields(row):
    return [row.get("text", ""), row.get("ocr_text", ""), row.get("anchor_text", ""),
            *(box.get("retry_text", "") for box in row.get("ocr_regions", []))]


def needs_review(row):
    return bool(row.get("review_only") or row.get("has_strike") or row.get("check_visual")
                or row.get("asr_review") or row.get("ocr_review") or
                any(SCOPE.search(t) for t in text_fields(row)))


def overview(source, rows):
    excerpts = []
    visible = [r for r in rows if r.get("type") != "frame" and r.get("text") and not r.get("review_only")]
    for row in evenly(visible, 3):
        excerpts.append({"locator": row["locator"], "text": row["text"][:100], "ref": row.get("ref")})
    return {**{key: value for key, value in source.items() if key not in {"warnings", "sha256"}},
            "warning_count": len(source.get("warnings", [])),
            "review_count": sum(needs_review(r) for r in rows), "samples": excerpts}


def nearby_images(row, frames):
    """Link speech to candidate images, not to assumed slide contents."""
    if row.get("type") != "transcript" or "start_ms" not in row:
        return []
    start = row["start_ms"]
    end = row.get("end_ms", start)
    middle = (start + end) // 2
    candidates = [frame for frame in frames if start - 30000 <= frame["start_ms"] <= end + 30000]
    candidates.sort(key=lambda f: (f["start_ms"] != row.get("frame_ms"), abs(f["start_ms"] - middle)))
    return [{"image": f["image"], "start_ms": f["start_ms"], "in_interval": start <= f["start_ms"] < end}
            for f in candidates[:2]]


def chunks(manifest, sources, query, *, summarize=False, review=False, refs=()):
    root = manifest.resolve().parent
    records = json.loads(manifest.read_text(encoding="utf-8"))["sources"]
    unknown = (set(sources) | {ref.split("#")[0] for ref in refs}) - {record["id"] for record in records}
    if unknown:
        raise ValueError(f"无此来源编号：{', '.join(sorted(unknown))}")
    for source in records:
        if sources and source["id"] not in sources:
            continue
        if refs and not any(ref.startswith(source["id"] + "#") for ref in refs):
            continue
        if source.get("superseded_by") and not (summarize or sources or refs):
            continue
        if "evidence" not in source:
            if summarize:
                yield overview(source, [])
            continue
        rows = read_rows(root, source)
        for number, row in enumerate(rows, 1):
            row["ref"] = f"{source['id']}#{number}"
        if summarize:
            yield overview(source, rows)
            continue
        identity = {key: source[key] for key in ("origin", "part", "title", "archive", "member", "folder",
                                                "relative_path", "duplicate_of", "superseded_by", "candidate_for") if key in source}
        frames = [r for r in rows if r.get("image") and "start_ms" in r]
        for row in rows:
            if refs and row["ref"] not in refs:
                continue
            if review and not needs_review(row):
                continue
            text = row.get("text", "")
            ocr = row.get("ocr_text", "")
            if query and query.casefold() not in "\n".join([row["locator"], *text_fields(row)]).casefold():
                continue
            if (review or query or refs) and (nearby := nearby_images(row, frames)):
                row = {**row, "nearby_images": nearby}
            for start in range(0, max(1, len(text), len(ocr)), 1600):
                item = {**row, **identity, "source": source["id"], "name": source["name"],
                        "char_offset": start, "text": text[start:start + 1600]}
                if ocr:
                    item["ocr_text"] = ocr[start:start + 1600]
                yield item


def _compact(text):
    # Fold full-width punctuation only for retrieval. Never rewrite quoted evidence.
    return "".join(unicodedata.normalize("NFKC", ch) if unicodedata.east_asian_width(ch) == "F"
                   else ch for ch in text if not ch.isspace()).casefold()


def matching_passages(text, needles):
    """Return distinct hits in long pages including late corrections on the same page."""
    compact = _compact(text)
    if needles:
        positions = (pos for word in needles if (pos := compact.find(word)) >= 0)
        first = min(positions, default=-1)
        if first < 0:
            return
    else:
        match = SCOPE.search(compact)
        if not match:
            return
        first = match.start()
    # Track source offsets only on a match. Keep original line breaks and symbols.
    cursor = index = stop = 0
    while first >= 0:
        while index < len(text) and cursor <= first:
            cursor += len(_compact(text[index]))
            index += 1
        if index > stop:
            start = max(0, index - 76)
            stop = start + 185
            yield start, text[start:start + 220]
        # Skip hits already included in this excerpt, leaving room for context.
        while index < min(stop, len(text)):
            cursor += len(_compact(text[index]))
            index += 1
        if index >= len(text):
            break
        if needles:
            first = min((pos for term in needles if (pos := compact.find(term, cursor)) >= 0), default=-1)
        else:
            match = SCOPE.search(compact, cursor)
            first = match.start() if match else -1


def focused(manifest, sources, terms):
    """One matching excerpt per source per round, so one long book cannot bury an exam."""
    root = manifest.resolve().parent
    records = json.loads(manifest.read_text(encoding="utf-8"))["sources"]
    if set(sources) - {r["id"] for r in records}:
        raise ValueError("无此来源编号")
    needles = [_compact(t) for t in terms]
    groups = []
    for source in records:
        if "evidence" not in source or (sources and source["id"] not in sources):
            continue
        if not sources and (source.get("superseded_by") or source.get("duplicate_of") or source.get("candidate_for")):
            continue
        rows = read_rows(root, source)
        hits = []
        for number, row in enumerate(rows, 1):
            for i, text in enumerate(text_fields(row)):
                if not text:
                    continue
                for start, excerpt in matching_passages(text, needles):
                    hit = {"ref": f"{source['id']}#{number}", "locator": row["locator"],
                           "name": source["name"], "excerpt": excerpt, "char_offset": start,
                           "channel": ("text", "ocr", "anchor")[i] if i < 3 else "ocr_retry"}
                    for key in ("image", "review_only", "hidden", "asr_review", "ocr_review", "has_strike"):
                        if row.get(key):
                            hit[key] = row[key]
                    for key in ("member", "relative_path", "duplicate_of", "superseded_by", "candidate_for", "part"):
                        if key in source:
                            hit[key] = source[key]
                    hits.append(hit)
        if hits:
            hits.sort(key=lambda h: bool(h.get("review_only")))
            groups.append(iter(hits))
    while groups:
        pending = []
        for group in groups:
            hit = next(group, None)
            if hit is not None:
                yield hit
                pending.append(group)
        groups = pending


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--source", action="append", default=[], help="来源编号，例如 S01")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--overview", action="store_true", help="每份来源的状态、待核对数量和原文抽样")
    mode.add_argument("--review", action="store_true", help="初筛考试范围、更正、板书指代等片段")
    mode.add_argument("--scope", action="store_true", help="跨来源轮流摘取范围、题型及更正线索")
    mode.add_argument("--focus", action="append", help="跨来源摘取考点片段，重复提供同义词")
    mode.add_argument("--ref", action="append", help="取回原条目，例 S01#2，可重复")
    parser.add_argument("--find", default="", help="在定位或整条正文中匹配字串")
    parser.add_argument("--offset", type=int, default=0)
    parser.add_argument("--limit", type=int, default=8)
    args = parser.parse_args()
    if args.find and (args.overview or args.scope or args.focus or args.ref):
        parser.error("--find 仅与普通检索或 --review 配合")
    if args.focus and any(not t.strip() for t in args.focus):
        parser.error("考点词不能为空")
    if args.offset < 0 or not 1 <= args.limit <= 100:
        parser.error("offset 需非负；limit 在 1 至 100 之间")
    try:
        report = json.loads(args.manifest.read_text(encoding="utf-8"))
        if args.ref:
            for ref in args.ref:
                sid, _, n = ref.partition("#")
                source = next((s for s in report["sources"] if s["id"] == sid), None)
                if (not source or not re.fullmatch("[1-9][0-9]{0,8}", n) or int(n) > source["items"]
                        or (args.source and sid not in args.source)):
                    raise ValueError(f"无此来源条目：{ref}")
        if args.scope or args.focus:
            rows = focused(args.manifest, args.source, args.focus or [])
        else:
            rows = chunks(args.manifest, args.source, args.find, summarize=args.overview,
                          review=args.review, refs=args.ref or ())
        window = list(islice(rows, args.offset, args.offset + args.limit + 1))
    except (ValueError, OSError, KeyError) as error:
        parser.exit(1, f"{error}\n")
    next_offset = args.offset + args.limit if len(window) > args.limit else None
    result = {"items": window[:args.limit], "next_offset": next_offset}
    if report.get("in_progress"):
        result["in_progress"] = True
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    main()
