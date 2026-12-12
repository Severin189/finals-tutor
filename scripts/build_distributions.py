"""Package the same tutor for local agents and browser chat interfaces."""

import argparse
import gzip
from io import BytesIO
import json
from pathlib import Path
import re
import tarfile
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo


ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / ".agents" / "skills" / "finals-tutor"
CLAUDE = ROOT / "adapters" / "claude"
MODULE_LINK = re.compile(r"\]\(modules/([a-z-]+)\.md\)")
RESOURCE_LINK = re.compile(r"\[([^\]]+)\]\((?:\.\./)?((?:references|modules)/[\w.-]+\.md)\)")


def skill_files(overrides=()):
    # Include only resources the tutor uses. A developer's cache or course
    # attachments in the workspace must never end up in an installation.
    files = [SKILL / "SKILL.md", SKILL / "agents/openai.yaml",
             SKILL / "requirements.txt", SKILL / "requirements-asr.txt", SKILL / "requirements-sensevoice.txt",
             SKILL / "requirements-ocr.txt"]
    files.extend(sorted((SKILL / "references").glob("*.md")))
    files.extend(sorted((SKILL / "scripts").glob("*.py")))
    files.extend(SKILL / "scripts" / script for script in ("bootstrap.ps1", "bootstrap.sh"))
    local = {path.relative_to(SKILL).as_posix(): path.read_bytes() for path in files}
    names = MODULE_LINK.findall(local["SKILL.md"].decode("utf-8"))
    choices = {}
    for override in overrides:
        name, separator, filename = override.partition("=")
        if name not in names or not separator or not filename:
            raise ValueError(f"请使用 模块名=文件路径，可用模块为 {', '.join(names)}")
        if name in choices:
            raise ValueError(f"模块 {name} 重复指定")
        choices[name] = Path(filename)
    for name in names:
        relative = f"modules/{name}.md"
        path = choices.get(name, SKILL / relative)
        content = path.read_bytes()
        if not content.decode("utf-8-sig").strip():
            raise ValueError(f"模块 {name} 为空")
        local[relative] = content
    return local


def web_instructions(local):
    text = local["SKILL.md"].decode("utf-8").replace("\r\n", "\n")
    frontmatter, body = text.split("\n---\n", 1)
    sections = {}

    def inline_reference(match):
        label, name = match.groups()
        if name not in sections:
            if name == "references/intake.md":
                content = (ROOT / "adapters/gemini/attachments.md").read_text(encoding="utf-8")
            elif name in local:
                content = local[name].decode("utf-8-sig").replace("\r\n", "\n")
            else:
                raise ValueError(f"缺少模块引用的文件 {name}")
            # Keep a heading in place while resolving nested or repeated links.
            content = content.strip()
            if not content.startswith("# "):
                content = f"# {label}\n\n{content}"
            sections[name] = content
            sections[name] = RESOURCE_LINK.sub(inline_reference, content)
        heading = sections[name].splitlines()[0].removeprefix("# ")
        if name.startswith("modules/") and label != heading:
            return f"{label}（见《{heading}》）"
        return f"《{heading}》"

    body = RESOURCE_LINK.sub(inline_reference, body)
    body = "\n\n".join([body.strip(), *sections.values()]) + "\n"
    return frontmatter + "\n---\n" + body, body


def claude_upload(local):
    """Preserve progressive loading in Claude, without bundling desktop tools."""
    header, body = local["SKILL.md"].decode("utf-8").replace("\r\n", "\n").split("\n---\n", 1)
    context = (CLAUDE / "context.md").read_text(encoding="utf-8").strip()
    entry = f"{header}\n---\n\n{context}\n\n{body.lstrip()}"
    files = {"SKILL.md": entry.encode("utf-8")}
    for path, content in local.items():
        if path.startswith("modules/") or path in (
            "references/ebooks.md", "references/figures.md", "references/worked-example.md"
        ):
            files[path] = content
    for name in ("intake.md", "bilibili.md"):
        files[f"references/{name}"] = (CLAUDE / name).read_bytes()
    for path, content in files.items():
        for _, target in RESOURCE_LINK.findall(content.decode("utf-8-sig")):
            if target not in files:
                raise ValueError(f"Claude 上传包中的 {path} 引用了缺失的文件 {target}")
    return {f"finals-tutor/{path}": content for path, content in files.items()}


def write_zip(path, members):
    with ZipFile(path, "w") as archive:
        for name, content in sorted(members.items()):
            entry = ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            entry.create_system = 3
            entry.external_attr = 0o100644 << 16
            archive.writestr(entry, content, compress_type=ZIP_DEFLATED)


def write_dsh_bundle(path, local):
    members = {"package.json": (ROOT / "package.json").read_bytes()}
    for pattern in json.loads(members["package.json"])["files"]:
        files = list(ROOT.glob(pattern))
        if not files:
            raise ValueError(f"DSH package.json includes a missing file pattern: {pattern}")
        for file in files:
            if file.is_relative_to(SKILL):
                relative = file.relative_to(SKILL).as_posix()
                if relative in local:
                    members[file.relative_to(ROOT).as_posix()] = local[relative]
            else:
                members[file.relative_to(ROOT).as_posix()] = file.read_bytes()
    for name in local:
        if f".agents/skills/finals-tutor/{name}" not in members:
            raise ValueError(f"DSH package.json omits part of the skill: {name}")
    # Use npm's package/ prefix; DSH accepts a .tgz directly in its plugin UI.
    with path.open("wb") as raw, gzip.GzipFile(filename="", fileobj=raw, mode="wb", mtime=0) as gz:
        with tarfile.open(fileobj=gz, mode="w") as archive:
            for name, content in sorted(members.items()):
                entry = tarfile.TarInfo(f"package/{name}")
                entry.size = len(content)
                entry.mode = 0o644
                archive.addfile(entry, BytesIO(content))


def build(output, overrides=()):
    local = skill_files(overrides)
    installed = {f"finals-tutor/{name}": data for name, data in local.items()}
    gemini, chat = web_instructions(local)
    output.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output, prefix=".build-") as scratch:
        stage = Path(scratch)
        write_zip(stage / "finals-tutor-skill.zip", installed)
        write_zip(stage / "finals-tutor-claude.zip", claude_upload(local))
        (stage / "Claude 使用说明.md").write_bytes((CLAUDE / "使用说明.md").read_bytes())
        write_dsh_bundle(stage / "finals-tutor-dsh.tgz", local)
        write_zip(stage / "finals-tutor-gemini.zip", {"SKILL.md": gemini.encode("utf-8")})
        (stage / "finals-tutor-chat.txt").write_bytes(chat.encode("utf-8"))
        (stage / "多平台试用说明.md").write_bytes((ROOT / "adapters/使用方式.md").read_bytes())
        (stage / "Gemini 使用说明.md").write_bytes((ROOT / "adapters/gemini/使用说明.md").read_bytes())
        # The checkout uses the shared .agents tree. Published Antigravity
        # assets use the native skills/ path because dot-directories are filtered.
        manifest = json.loads((ROOT / ".antigravity-plugin/plugin.json").read_text(encoding="utf-8"))
        del manifest["skills"]
        write_zip(stage / "finals-tutor-antigravity.zip", {
            **{f"finals-tutor/skills/{name}": data for name, data in installed.items()},
            "finals-tutor/plugin.json": (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
        })
        for artifact in sorted(stage.iterdir()):
            artifact.replace(output / artifact.name)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "dist")
    parser.add_argument("--module", action="append", default=[], metavar="NAME=FILE",
                        help="替换某个模块，例如 --module teach=我的讲法.md，可重复")
    args = parser.parse_args()
    try:
        build(args.output.resolve(), args.module)
    except (OSError, ValueError) as error:
        parser.error(str(error))
