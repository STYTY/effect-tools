from __future__ import annotations

import pathlib
import subprocess
import sys


ROOT = pathlib.Path(__file__).resolve().parents[1]
ENTRYPOINT = ROOT / "src" / "effect_tools" / "__main__.py"


def run(command: list[str]) -> None:
    print("+", " ".join(command))
    subprocess.run(command, cwd=ROOT, check=True)


def main() -> int:
    run([sys.executable, "scripts/validate.py"])
    run(
        [
            sys.executable,
            "-m",
            "PyInstaller",
            "--noconfirm",
            "--clean",
            "--windowed",
            "--onefile",
            "--name",
            "effect-tools",
            "--paths",
            str(ROOT / "src"),
            str(ENTRYPOINT),
        ]
    )
    print(f"Built {ROOT / 'dist' / 'effect-tools.exe'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
