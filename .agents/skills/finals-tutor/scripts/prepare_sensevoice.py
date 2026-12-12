"""Check or fetch a pinned CPU conversion of the FunAudioLLM SenseVoiceSmall model.

Original authors: FunAudioLLM / SenseVoice team (https://github.com/QwenAudio/SenseVoice).
Model terms: https://github.com/modelscope/FunASR/blob/main/MODEL_LICENSE
Conversion: csukuangfj, see MODEL below. No lecture material is ever requested.
"""

import argparse
from hashlib import sha256
from pathlib import Path
import tempfile
from urllib.request import urlopen

MODEL = "https://huggingface.co/csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17"
FILES = {
    "tokens.txt": (315894, "f449eb28dc567533d7fa59be34e2abca8784f771850c78a47fb731a31429a1dc"),
    "model.int8.onnx": (239233841, "c71f0ce00bec95b07744e116345e33d8cbbe08cef896382cf907bf4b51a2cd51"),
}


def checked_copy(source, target, size, digest):
    actual = sha256()
    remaining = size
    while block := source.read(1024 * 1024):
        remaining -= len(block)
        if remaining < 0:
            raise ValueError("文件大于预期，已停止。")
        actual.update(block)
        if target:
            target.write(block)
    if remaining or actual.hexdigest() != digest:
        raise ValueError("校验不符，请核对模型版本并使用新的空目录。")


def prepare(directory, download=False):
    for name, (size, digest) in FILES.items():
        path = directory / name
        if path.exists():
            with path.open("rb") as source:
                checked_copy(source, None, size, digest)
        elif download:
            directory.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=directory) as folder:
                partial = Path(folder) / name
                with urlopen(f"{MODEL}/resolve/main/{name}", timeout=90) as source, partial.open("xb") as out:
                    checked_copy(source, out, size, digest)
                if path.exists():
                    raise ValueError(f"目标已存在，请重新校验 {name}。")
                partial.rename(path)
        else:
            raise ValueError(f"本机缺少 {name}。使用 --download 可从指定模型仓库下载。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--download", action="store_true", help="下载缺失的模型文件，约 240 MB")
    args = parser.parse_args()
    try:
        prepare(args.directory, args.download)
    except (ValueError, OSError) as error:
        parser.exit(1, f"{error}\n")
    print(f"FunAudioLLM SenseVoiceSmall (int8, csukuangfj) OK: {args.directory.resolve()}")
