"""Build the hybrid standalone application bundle (Go hot-path + PyInstaller worker)."""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

from package_standalone import package


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=Path("dist/enhanced-second-brain"))
    parser.add_argument("--zip", dest="zip_path", type=Path)
    parser.add_argument("--go", default="go")
    args = parser.parse_args()

    repo = Path(__file__).resolve().parents[1]
    stage = repo / "dist" / "esb-py"
    if stage.exists():
        shutil.rmtree(stage)

    excludes = [
        "fastembed", "onnxruntime", "numpy", "tiktoken", "pytest",
        "mcp", "pydantic", "starlette", "uvicorn", "networkx", "cryptography",
    ]
    pyi_cmd = [
        sys.executable, "-m", "PyInstaller", "--noconfirm", "--onedir",
        "--name", "esb-py",
        *[arg for mod in excludes for arg in ("--exclude-module", mod)],
        "standalone.py",
    ]
    subprocess.run(pyi_cmd, cwd=repo, check=True)
    exe_name = "enhanced-second-brain.exe" if os.name == "nt" else "enhanced-second-brain"
    env = dict(os.environ, CGO_ENABLED="0")
    subprocess.run(
        [args.go, "build", "-ldflags=-s -w", "-o", str((stage / exe_name).resolve()), "./cmd/esb"],
        cwd=repo / "native",
        env=env,
        check=True,
    )
    out_dir = args.output_dir.resolve()
    if out_dir != stage.resolve():
        if out_dir.exists():
            shutil.rmtree(out_dir)
        shutil.copytree(stage, out_dir)
    if args.zip_path:
        package(out_dir, args.zip_path)
    print(f"Built hybrid bundle at {out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
