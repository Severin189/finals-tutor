"""Read a bounded window of a long local materials bundle."""

import argparse
from itertools import islice
import json
from pathlib import Path
import sys


def chunks(manifest, sources, query):
    root = manifest.resolve().parent
    records = json.loads(manifest.read_text(encoding="utf-8"))["sources"]
    unknown = set(sources) - {record["id"] for record in records}
    if unknown:
        raise ValueError(f"无此来源编号：{', '.join(sorted(unknown))}")
    for source in records:
        if (sources and source["id"] not in sources) or "evidence" not in source:
            continue
        path = (root / source["evidence"]).resolve()
        if not path.is_relative_to(root):
            raise ValueError("资料条目路径超出资料包目录")
        for row in json.loads(path.read_text(encoding="utf-8")):
            text = row.get("text", "")
            if query and query.casefold() not in (row["locator"] + "\n" + text).casefold():
                continue
            for start in range(0, max(1, len(text)), 1600):
                yield {**row, "source": source["id"], "name": source["name"],
                       "char_offset": start, "text": text[start:start + 1600]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--source", action="append", default=[], help="来源编号，例如 S01")
    parser.add_argument("--find", default="", help="在定位或整条正文中匹配字串")
    parser.add_argument("--offset", type=int, default=0)
    parser.add_argument("--limit", type=int, default=8)
    args = parser.parse_args()
    if args.offset < 0 or not 1 <= args.limit <= 100:
        parser.error("offset 需非负；limit 在 1 至 100 之间")
    try:
        rows = chunks(args.manifest, args.source, args.find)
        window = list(islice(rows, args.offset, args.offset + args.limit + 1))
    except (ValueError, OSError, KeyError) as error:
        parser.exit(1, f"{error}\n")
    next_offset = args.offset + args.limit if len(window) > args.limit else None
    print(json.dumps({"items": window[:args.limit], "next_offset": next_offset}, ensure_ascii=False))


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    main()
