"""Validate an assistant's structured course notes against this exact evidence bundle.

This checks references, scope boundaries and prerequisite order. A human or model
still needs to compare a claim with its cited passage. It never executes source text.
"""

import argparse
import json
from pathlib import Path
import re
import sys

from course_bundle import previous_topic_ids, read_rows
from media_cache import _writing
from read_evidence import _compact

ROLES = {"本班范围", "本班课堂", "试题", "教材", "参考", "无关", "待核实"}
BASES = {"学生", "本班", "建议", "基础"}


def question_label(text):
    label = _compact(text).removesuffix("题")
    return {"写代码": "编程", "编写代码": "编程", "程序设计": "编程"}.get(label, label)


def strings(values, name):
    if not isinstance(values, list) or any(not isinstance(s, str) or not s.strip() for s in values):
        raise ValueError(f"{name} 需要非空字符串组成的列表")
    return list(dict.fromkeys(s.strip() for s in values))


def required_text(record, field):
    if not isinstance(record, dict) or not isinstance(record.get(field), str) or not record[field].strip():
        raise ValueError(f"缺少 {field} 的具体说明")
    return record[field].strip()


def source_index(records, roles):
    if not isinstance(roles, dict):
        raise ValueError("sources 需要以来源编号为键")
    known = {s["id"]: s for s in records if not s.get("superseded_by")}
    unknown = set(roles) - set(known)
    if unknown:
        raise ValueError(f"引用了未知或已替换的来源 {sorted(unknown)}")
    roles = dict(roles)
    for sid, source in known.items():
        if sid not in roles and source.get("duplicate_of") in roles:
            roles[sid] = roles[source["duplicate_of"]]
        if sid not in roles and (not source.get("evidence") or source.get("candidate_for")):
            roles[sid] = "待核实"
        if source.get("candidate_for") and roles[sid] not in {"无关", "待核实"}:
            raise ValueError(f"{sid} 新版尚未完整取得，需先核实，暂时不能替换原件")
        if roles.get(sid) not in ROLES:
            raise ValueError(f"尚未判断来源 {sid} 的用途，请从 {sorted(ROLES)} 中选择")
    return known, roles


def citations(root, by_id, roles, refs):
    groups = {}
    for ref in refs:
        sid, _, index = ref.partition("#")
        source = by_id.get(sid)
        if not source or not re.fullmatch(r"[1-9]\d{0,8}", index) or "evidence" not in source:
            raise ValueError(f"无效或已替换的证据编号 {ref}")
        if roles[sid] in {"无关", "待核实"}:
            raise ValueError(f"{ref} 的来源尚不能直接作为依据")
        groups.setdefault(sid, []).append((ref, int(index)))
    details = {}
    for sid, refs_for_source in groups.items():
        rows = read_rows(root, by_id[sid])
        for ref, index in refs_for_source:
            if index > len(rows):
                raise ValueError(f"找不到证据条目 {ref}")
            row = rows[index - 1]
            verify = bool(row.get("review_only") or row.get("asr_review") or row.get("has_strike")
                          or row.get("image") or row.get("ocr_review") or row.get("check_visual"))
            details[ref] = {"source": sid, "locator": row["locator"], "needs_check": verify,
                            "review_only": bool(row.get("review_only"))}
    return details


def add_outline(registry, draft, result):
    """Check course order independently of the prerequisite-ordered study plan."""
    groups = draft.get("outline")
    if not isinstance(groups, list) or not groups:
        raise ValueError("分章大纲 outline 需要提供章、节与知识点编号")
    # Reserve even retired IDs so that removing a topic cannot redirect an old follow-up.
    owners = {_compact(code): _compact(name) for name, code in registry.items()}
    previous = {_compact(name): code for name, code in registry.items()}
    if len(owners) != len(registry) or len(previous) != len(registry):
        raise ValueError("旧资料包的知识点编号表有重复")
    active = {}
    for raw, topic in zip(draft["topics"], result["topics"]):
        name = topic["name"]
        label = _compact(name)
        code = required_text(raw, "id") if "id" in raw else previous.get(label)
        if not code or not re.fullmatch(r"[\w.-]+", code):
            raise ValueError(f"{name} 缺少有效知识点编号 id，例如 2.1.3 或 K01")
        key = _compact(code)
        if key in owners and owners[key] != label:
            raise ValueError(f"知识点编号 {code} 重复或已被其他考点使用")
        if label in previous and previous[label] != code:
            raise ValueError(f"{name} 应沿用原编号 {previous[label]}")
        if label not in previous:
            registry[name] = code
        owners[key] = label
        topic["id"] = code
        if topic["basis"] != "基础":
            topic["priority"] = required_text(raw, "priority")
            if not topic["question_types"]:
                raise ValueError(f"{name} 需说明题型，暂不清楚时写待核实")
            active[code] = name

    outline, listed = [], set()
    for group in groups:
        item = {"chapter": required_text(group, "chapter")}
        if "section" in group:
            item["section"] = required_text(group, "section")
        codes = strings(group.get("ids"), "ids")
        if not codes or len(codes) != len(group["ids"]):
            raise ValueError("章节的知识点编号不可为空或重复，未知内容单列在 pending")
        for code in codes:
            if code not in active or code in listed:
                raise ValueError(f"目录编号 {code} 未知、重复或仅属补基础")
            listed.add(code)
        outline.append({**item, "ids": codes})
    if missing := active.keys() - listed:
        raise ValueError(f"分章大纲遗漏知识点 {sorted(missing)}")
    result.update(outline=outline, review_order=[t["id"] for t in result["topics"]],
                  topic_ids=registry)


def build_map(manifest, draft):
    report = json.loads(manifest.read_text(encoding="utf-8"))
    course = required_text(draft, "course")
    sources, roles = source_index(report["sources"], draft.get("sources"))
    scope = draft.get("scope", {})
    if not isinstance(scope, dict):
        raise ValueError("scope 需要按 student、only、include、exclude 记录学生的要求")
    only, included, excluded, banned = [
        {_compact(name) for name in strings(scope.get(key, []), key)}
        for key in ("only", "include", "exclude", "exclude_types")]
    student = scope.get("student", "")
    if not isinstance(student, str) or ((only or included or excluded or banned) and not student.strip()):
        raise ValueError("请保留学生明确的范围原话，没有说明时留空")
    if (only | included) & excluded or (only and included - only):
        raise ValueError("学生指定范围相互矛盾，请先按最新更正处理")
    topics = draft.get("topics")
    if not isinstance(topics, list) or not topics:
        raise ValueError("需要按复习顺序提供 topics")
    checked = draft.get("checked", {})
    if not isinstance(checked, dict) or any(not isinstance(v, str) or not v.strip() for v in checked.values()):
        raise ValueError("checked 需注明逐条核对结果")
    pending = strings(draft.get("pending", []), "pending")
    if report.get("in_progress"):
        pending.append("仍在导入中，完成后需要重新汇总")
    for sid, src in sources.items():
        if roles[sid] != "无关" and (roles[sid] == "待核实" or src.get("status") != "available"):
            pending.append(f"{sid} 本次取得的内容或归属仍需核对")
    declared = set()
    for topic in topics:
        required_text(topic, "name")
        declared.update(strings(topic.get("refs", []), "refs"))
    evidence = citations(manifest.resolve().parent, sources, roles, declared)
    if set(checked) - declared:
        raise ValueError("核对记录必须指向本次引用的条目")
    output, seen, planned = [], set(), set()
    for topic in topics:
        name = required_text(topic, "name")
        goal = required_text(topic, "goal")
        basis = required_text(topic, "basis")
        if basis not in BASES:
            raise ValueError(f"{name} 需要标明依据，选学生、本班、建议或基础")
        label = _compact(name)
        if label in seen or label in excluded:
            raise ValueError(f"{name} 重复或属于学生已排除的内容")
        if basis != "基础":
            if only and label not in only:
                raise ValueError(f"{name} 超出学生限定的考点")
            planned.add(label)
        if basis == "学生" and not student.strip():
            raise ValueError(f"{name} 缺少学生明确说明")
        needs = strings(topic.get("requires", []), "requires")
        missing_needs = [n for n in needs if _compact(n) not in seen]
        if missing_needs:
            raise ValueError(f"{name} 引用了尚未讲过的前置项 {missing_needs}")
        question_types = strings(topic.get("question_types", []), "question_types")
        if set(map(question_label, banned)).intersection(map(question_label, question_types)):
            raise ValueError(f"{name} 包含学生已排除的题型")
        refs = strings(topic.get("refs", []), "refs")
        if basis == "本班" and not any(
                roles[evidence[r]["source"]] == "本班范围" and not evidence[r]["review_only"]
                and (not evidence[r]["needs_check"] or r in checked) for r in refs):
            raise ValueError(f"{name} 缺少本班明确且已核对的范围依据，不可仅凭往年卷、参考资料或隐藏页判定")
        if not refs and basis != "基础":
            pending.append(f"{name} 暂无原件依据，补充讲法须与考试要求分开")
        for ref in refs:
            if evidence[ref]["needs_check"] and ref not in checked:
                pending.append(f"{ref} 需核对原图、原音或修订信息")
        seen.add(label)
        output.append({"name": name, "goal": goal, "basis": basis, "requires": needs, "refs": refs,
                       "conditions": strings(topic.get("conditions", []), "conditions"),
                       "question_types": question_types})
    missing = (included | only) - planned
    if missing:
        raise ValueError(f"遗漏学生要求的考点 {sorted(missing)}")
    if not planned:
        raise ValueError("至少保留一项复习目标")
    result = {"schema_version": 1, "course": course, "scope": scope, "sources": roles,
              "topics": output, "evidence": dict(sorted(evidence.items())), "checked": checked,
              "pending": list(dict.fromkeys(pending))}
    registry = previous_topic_ids(manifest.resolve().parent)
    if "outline" in draft or any("id" in topic for topic in topics) or registry:
        add_outline(registry, draft, result)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("draft", type=Path, help="助手为本轮编写的 UTF-8 课程摘要 JSON")
    args = parser.parse_args(argv)
    try:
        target = args.manifest.resolve().parent / "course-map.json"
        if target in (args.draft.resolve(), args.manifest.resolve()):
            raise ValueError("草稿、清单和产出请使用不同文件")
        result = build_map(args.manifest, json.loads(args.draft.read_text(encoding="utf-8-sig")))
        with _writing(target) as tmp:
            tmp.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    except (ValueError, OSError, TypeError, AttributeError, KeyError) as error:
        parser.exit(1, f"{error}\n")
    print(json.dumps({"path": str(target), "topics": len(result["topics"]),
                      "pending": result["pending"]}, ensure_ascii=False))


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    main()
