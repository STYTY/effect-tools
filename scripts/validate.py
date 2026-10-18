from __future__ import annotations

import compileall
import pathlib
import subprocess
import sys
import tomllib


ROOT = pathlib.Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
TOOLS = ROOT / "tools"
TESTS = ROOT / "tests"


def run(command: list[str]) -> None:
    print("+", " ".join(command))
    subprocess.run(command, cwd=ROOT, check=True)


def main() -> int:
    tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))

    if not compileall.compile_dir(SRC, quiet=1):
        print("Python compilation failed.", file=sys.stderr)
        return 1

    if TOOLS.exists() and not compileall.compile_dir(TOOLS, quiet=1):
        print("Python compilation failed.", file=sys.stderr)
        return 1

    run([sys.executable, "-m", "pytest", str(TESTS)])
    # The parallel default deselects the serial-marked tests by marker expression, so a second lane
    # is required or the worker/IPC path (the most fragile part of the architecture) would never run
    # in CI. The marker is visible with `--collect-only -m serial`.
    run([sys.executable, "-m", "pytest", str(TESTS), "-n0", "-m", "serial"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
