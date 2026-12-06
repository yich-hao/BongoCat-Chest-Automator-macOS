"""Build only the native helpers needed by a runtime invocation."""

import subprocess
import tempfile
import uuid
from hashlib import sha256
from pathlib import Path


def build_typing_helper(root):
    root = Path(root)
    build = root / ".build"
    build.mkdir(exist_ok=True)
    sources = [root / "src/tapping" / name for name in ("type_transcript.swift", "type_window.swift")]
    output = build / "type-window"
    if not output.exists() or any(p.stat().st_mtime > output.stat().st_mtime for p in sources):
        with tempfile.TemporaryDirectory(dir=build) as directory:
            binary = Path(directory) / output.name
            subprocess.run(
                [
                    "xcrun",
                    "swiftc",
                    "-O",
                    "-module-cache-path",
                    str(build / "ModuleCache"),
                    *(str(p) for p in sources),
                    "-o",
                    str(binary),
                ],
                check=True,
                cwd=root,
            )
            binary.replace(output)
    return output


def build_helpers(root):
    root = Path(root)
    build = root / ".build"
    build.mkdir(exist_ok=True)
    output = build / "runtime.dylib"
    sources = [root / "src/runtime" / name for name in ("adapter.m", "ipc.m")]
    if not output.exists() or any(
        source.stat().st_mtime > output.stat().st_mtime for source in [*sources, Path(__file__)]
    ):
        with tempfile.TemporaryDirectory(dir=build) as directory:
            binary = Path(directory) / output.name
            subprocess.run(
                [
                    "xcrun",
                    "clang",
                    "-dynamiclib",
                    "-arch",
                    "arm64",
                    "-arch",
                    "x86_64",
                    "-fobjc-arc",
                    "-fvisibility=hidden",
                    f"-DBongoRuntimeConnection=BongoRuntimeConnection_{uuid.uuid4().hex}",
                    "-O2",
                    "-Wall",
                    "-Wextra",
                    "-framework",
                    "Foundation",
                    *(str(source) for source in sources),
                    "-o",
                    str(binary),
                ],
                check=True,
                cwd=root,
            )
            binary.replace(output)


def runtime_image(root):
    build = Path(root).resolve() / ".build"
    payload = (build / "runtime.dylib").read_bytes()
    image = build / f"bongo-runtime-{sha256(payload).hexdigest()}.dylib"
    if not image.exists():
        with tempfile.TemporaryDirectory(dir=build) as directory:
            copy = Path(directory) / image.name
            copy.write_bytes(payload)
            copy.replace(image)
    return image
