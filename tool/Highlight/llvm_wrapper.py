"""CLI binding for the LLVM defect highlighter executable."""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path


def _resolve_highlighter_binary() -> Path:
    tool_dir = Path(__file__).resolve().parent
    candidates = (
        ["llvm_analyzer_linux", "llvm_analyzer"]
        if sys.platform.startswith("linux")
        else ["llvm_analyzer", "llvm_analyzer_linux"]
    )
    for name in candidates:
        candidate = tool_dir / name
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(
        f"LLVM highlighter binary not found in {tool_dir} (checked {', '.join(candidates)})"
    )


def analyze_file(input_file, output_file):
    binary = _resolve_highlighter_binary()
    input_path = Path(input_file).resolve()
    input_dir = str(input_path.parent)
    parent_dir = str(input_path.parent.parent)
    clang_bin = os.environ.get("CLOVER_CLANG", "clang-10")

    with tempfile.TemporaryDirectory() as temp:
        ir = Path(temp) / "input.ll"
        subprocess.run(
            [
                clang_bin,
                "-O0",
                "-g",
                "-emit-llvm",
                "-S",
                "-I",
                input_dir,
                "-I",
                parent_dir,
                str(input_path),
                "-o",
                str(ir),
            ],
            check=True,
        )
        subprocess.run(
            [str(binary), str(ir), "-o", str(output_file)],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        result = json.loads(Path(output_file).read_text(encoding="utf-8"))
    return {"status": "success", "data": {"data": result}}
