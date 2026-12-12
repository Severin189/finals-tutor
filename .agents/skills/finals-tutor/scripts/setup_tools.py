"""按本次资料检查本地读取工具。只有 --install 才会在专用目录补装依赖。"""

import argparse
from http.client import HTTPException
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from zipfile import BadZipFile, ZipFile

import course_bundle
import course_zip
from intake import MEDIA, parse_bv, supported_files
from media_cache import state_directory
import prepare_sensevoice


SCRIPTS = Path(__file__).resolve().parent
PACKAGES = {
    "pdf": ("pypdf", "requirements.txt", "from pypdf import PdfReader; from pypdf.errors import PyPdfError"),
    "ocr": ("rapidocr-onnxruntime", "requirements-ocr.txt", "from rapidocr_onnxruntime import RapidOCR"),
    "asr": ("sherpa-onnx + numpy", "requirements-sensevoice.txt",
            "import numpy; from sherpa_onnx import OfflineRecognizer; OfflineRecognizer.from_sense_voice"),
}
PROGRAMS = {"media": ("ffmpeg", "ffprobe"), "render": ("pdftoppm",)}


def _zip_suffixes(path, supported):
    """Read the member directory only. Leave extraction and diagnostics to intake."""
    try:
        if not path.is_file():
            return
        with ZipFile(path) as archive:
            remaining = course_zip.MAX_TOTAL_BYTES
            seen = set()
            for info in archive.infolist()[:course_zip.MAX_ENTRIES]:
                try:
                    name = course_zip._name(info)
                    course_zip._validate(info, name, remaining)
                except ValueError:
                    continue
                if name.casefold() in seen:
                    continue
                seen.add(name.casefold())
                # Intake charges even unsupported file types against the archive budget.
                remaining -= info.file_size
                suffix = Path(name).suffix.lower()
                if suffix in supported:
                    yield suffix
    except (BadZipFile, OSError, ValueError, RuntimeError, EOFError, OverflowError):
        return


def _source_suffixes(path, supported):
    try:
        if path.is_dir():
            files, _ = course_bundle.folder_files(path, supported | {".zip"})
            paths = (path / relative for relative in files)
        else:
            paths = (path,)
    except (OSError, ValueError, RuntimeError):
        return
    for member in paths:
        suffix = member.suffix.lower()
        if suffix == ".zip":
            yield from _zip_suffixes(member, supported)
        elif suffix in supported:
            yield suffix


def required_features(sources, requested):
    features = set(requested)
    if "render" in features:
        features.add("pdf")
    if "asr" in features:
        features.add("media")
    supported = supported_files()
    for source in sources:
        if parse_bv(str(source)):
            features.add("media")
        elif not {"pdf", "media"} <= features:
            for suffix in _source_suffixes(Path(source), supported):
                if suffix in MEDIA:
                    features.add("media")
                elif suffix == ".pdf":
                    features.add("pdf")
                if {"pdf", "media"} <= features:
                    break
    return features


def run(command, timeout=30):
    # Never search the course directory for Python modules or run a shell.
    try:
        result = subprocess.run(command, cwd=SCRIPTS, stdin=subprocess.DEVNULL, capture_output=True,
                                timeout=timeout, env={**os.environ, "PIP_CONFIG_FILE": os.devnull})
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(str(exc)) from exc
    if result.returncode:
        detail = (result.stderr or result.stdout).decode("utf-8", "replace").strip()
        raise RuntimeError(detail[-1000:] or f"{command[0]} 退出码 {result.returncode}")


def package_errors(python, features):
    errors = {}
    for feature, (_, _, probe) in PACKAGES.items():
        if feature in features:
            try:
                run([python, "-B", "-E", "-c", probe])
            except RuntimeError as exc:
                errors[feature] = str(exc).splitlines()[-1]
    return errors


def prepare_python(root, features, install):
    """Use one interpreter for all requested features, never pip into the caller."""
    current = sys.executable
    failures = package_errors(current, features)
    if not failures:
        return current, {}, []

    folder = root / f"venv-{sys.version_info.major}.{sys.version_info.minor}"
    marker = folder / ".finals-tutor"
    python = str(folder / ("Scripts/python.exe" if os.name == "nt" else "bin/python"))
    if marker.is_file() and Path(python).is_file():
        failures = package_errors(python, features)
        current = python
    if not failures or not install:
        return current, failures, []

    try:
        if not marker.is_file():
            if folder.exists():
                raise RuntimeError(f"工具目录已有其他环境，已保留。请另选 --root。{folder}")
            folder.mkdir(parents=True)
            marker.touch()
        if not Path(python).is_file():
            run([sys.executable, "-I", "-m", "venv", str(folder)], timeout=180)
            # A fresh venv doesn't inherit packages found in the original interpreter.
            failures = package_errors(python, features)
        current = python
        if failures:
            command = [python, "-I", "-m", "pip", "--isolated", "--require-virtualenv",
                       "--disable-pip-version-check", "--no-input", "--no-cache-dir",
                       "install", "--only-binary=:all:"]
            for feature in failures:
                command.extend(["-r", str(SCRIPTS.parent / PACKAGES[feature][1])])
            run(command, timeout=900)
            failures = package_errors(python, features)
    except (OSError, RuntimeError) as exc:
        return current, failures, [f"准备独立 Python 环境失败。{exc}"]
    return current, failures, []


def find_pixi(root, explicit):
    if explicit:
        return str(explicit.expanduser().absolute())
    local = root / "bin" / ("pixi.exe" if os.name == "nt" else "pixi")
    return str(local) if local.is_file() else shutil.which("pixi")


def bootstrap_command(root, pixi, needed):
    if os.name == "nt":
        command = ["powershell", "-NoProfile", "-File", str(SCRIPTS / "bootstrap.ps1"), "-Install",
                   "-Root", str(root)]
        if pixi:
            command.extend(["-Pixi", pixi])
        return command + ["-" + name.title() for name in sorted(needed)]
    command = ["sh", str(SCRIPTS / "bootstrap.sh"), "--install", "--root", str(root)]
    if pixi:
        command.extend(["--pixi", pixi])
    return command + ["--" + name for name in sorted(needed)]


def runtime_prefix(root, pixi):
    # Preserve the native PATH when the returned command is used outside pixi run.
    manifest = root / "runtime" / "pixi.toml"
    if pixi and manifest.is_file() and (
            Path(sys.base_prefix).is_relative_to(manifest.parent)
            or os.environ.get("PIXI_PROJECT_MANIFEST") == str(manifest)
            or os.environ.get("PIXI_PROJECT_ROOT") == str(manifest.parent)):
        return [pixi, "run", "--manifest-path", str(manifest), "--as-is"]
    return []


def existing_runtime(root, pixi, features, sources):
    """Offer an offline recheck in a previously bootstrapped environment."""
    manifest = root / "runtime" / "pixi.toml"
    interpreter = manifest.parent / ".pixi/envs/default" / ("python.exe" if os.name == "nt" else "bin/python")
    if not pixi or not interpreter.is_file() or runtime_prefix(root, pixi):
        return []
    try:
        with manifest.open(encoding="utf-8") as stream:
            if stream.readline().strip() != "# finals-tutor private runtime v1":
                return []
    except (OSError, ValueError):
        return []
    result = [pixi, "run", "--manifest-path", str(manifest), "--as-is", "python",
              str(SCRIPTS / "setup_tools.py"), "--root", str(root), "--pixi", pixi]
    for feature in sorted(features):
        result.extend(["--feature", feature])
    return result + ["--", *sources]


def setup(args, features):
    root = (args.root or state_directory() / "tools").expanduser().absolute()
    pixi = find_pixi(root, args.pixi)
    model = root / "sensevoice"
    missing, errors, steps, options = [], [], [], []
    native = set()
    for feature, programs in PROGRAMS.items():
        if feature in features:
            for program in programs:
                executable = shutil.which(program)
                if executable:
                    try:
                        run([executable, "-v" if program == "pdftoppm" else "-version"])
                        continue
                    except RuntimeError as exc:
                        errors.append(f"{program} 无法启动。{exc}")
                missing.append(program)
                native.add(feature)

    # Do not install into a Python environment which the next step would replace.
    incompatible = "ocr" in features and sys.version_info >= (3, 13)
    python, failed, issues = prepare_python(root, features, args.install and not (native or incompatible))
    errors.extend(issues)
    for feature, reason in failed.items():
        package = PACKAGES[feature][0]
        missing.append(package)
        errors.append(f"{package} 不可用。{reason}")
    needs_python = incompatible and bool(failed)
    if needs_python:
        steps.append("本包 RapidOCR 依赖适用 Python 3.10–3.12，请改用专用 Python 3.12。")

    if "ocr" in features:
        options.extend(["--ocr", "rapidocr"])
    if "asr" in features:
        try:
            prepare_sensevoice.prepare(model, download=args.install and not missing)
        except (ValueError, OSError, HTTPException) as exc:
            missing.append("SenseVoice")
            errors.append(f"SenseVoice 校验或下载失败。{str(exc).replace('--download', '--install')}")
        options.extend(["--asr-model", str(model)])
    elif "media" in features and all((model / name).is_file() for name in prepare_sensevoice.FILES):
        steps.append(f"发现本地 SenseVoice 文件。需要转写时加 --feature asr 校验并复用 {model}。")

    bootstrap = []
    reuse = existing_runtime(root, pixi, features, args.sources) if missing else []
    if reuse:
        steps.insert(0, "先用 reuse_command 在已有独立环境中离线复查。")
    elif native or needs_python:
        bootstrap = bootstrap_command(root, pixi, native)
        steps.append("获准后运行 bootstrap_command，再用返回的 Pixi 环境重跑本命令。")
    elif missing and not args.install:
        steps.append("获准联网后加 --install 重试。只安装所选功能需要的依赖。")
    elif missing:
        steps.append("按 errors 核对网络、磁盘空间及 Python 版本，再重试。已有可读材料可先导入。")
    command = runtime_prefix(root, pixi) + [python, "-E", str(SCRIPTS / "intake.py")]
    if args.sources:
        command.extend(options)
        if any(source.startswith("-") for source in args.sources):
            command.append("--")
        command.extend(args.sources)
    else:
        command.append("--check")
    return {"ready": not missing, "features": sorted(features), "root": str(root), "python": python,
            "missing": missing, "errors": errors, "next_steps": steps,
            "reuse_command": reuse, "bootstrap_command": bootstrap, "intake_command": command}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("sources", nargs="*", help="文件、课程目录、ZIP 或 BV 号，按文件名检查依赖，不解压课程资料")
    parser.add_argument("--feature", action="append", choices=[*PACKAGES, *PROGRAMS], default=[],
                        help="可重复。render 包含 PDF，asr 包含媒体及约 240 MB 的 SenseVoice 模型")
    parser.add_argument("--root", type=Path, help="专用工具目录，默认在用户缓存目录下的 tools")
    parser.add_argument("--pixi", type=Path, help="本机 Pixi 可执行文件路径，供环境引导命令使用")
    parser.add_argument("--install", action="store_true", help="允许联网安装缺少的依赖及所选模型")
    args = parser.parse_args(argv)
    try:
        features = required_features(args.sources, args.feature)
    except ValueError as exc:
        parser.error(str(exc))
    result = setup(args, features)
    print(json.dumps(result, ensure_ascii=False))
    return int(not result["ready"])


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
