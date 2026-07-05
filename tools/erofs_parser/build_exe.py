from __future__ import annotations

import pathlib
import subprocess
import sys


ROOT = pathlib.Path(__file__).resolve().parent
PROJECT_ROOT = ROOT.parents[1]
ENTRYPOINT = ROOT / "erofs_parser" / "__main__.py"
BIN_DIR = ROOT / "bin"


def run(command: list[str]) -> None:
    print("+", " ".join(command))
    subprocess.run(command, cwd=PROJECT_ROOT, check=True)


def binary_args() -> list[str]:
    args: list[str] = []
    for name in ("fsck.erofs.exe", "fsck.erofs", "cygwin.dll", "cygwin1.dll"):
        candidate = BIN_DIR / name
        if candidate.exists():
            args.extend(["--add-binary", f"{candidate}{';.'}"])
    return args


def main() -> int:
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
            "erofs-parser",
            "--distpath",
            str(ROOT / "dist"),
            "--workpath",
            str(ROOT / "build"),
            "--specpath",
            str(ROOT),
            "--paths",
            str(ROOT),
            *binary_args(),
            str(ENTRYPOINT),
        ]
    )
    print(f"Built {ROOT / 'dist' / 'erofs-parser.exe'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
