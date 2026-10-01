from __future__ import annotations

import pathlib
import subprocess
import sys


ROOT = pathlib.Path(__file__).resolve().parent
PROJECT_ROOT = ROOT.parents[1]
ENTRYPOINT = ROOT / "reminder_tool" / "__main__.py"
ICON = PROJECT_ROOT / "assets" / "icons" / "reminder-tool.ico"


def run(command: list[str]) -> None:
    print("+", " ".join(command))
    subprocess.run(command, cwd=PROJECT_ROOT, check=True)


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
            "reminder-tool",
            "--distpath",
            str(ROOT / "dist"),
            "--workpath",
            str(ROOT / "build"),
            "--specpath",
            str(ROOT),
            "--paths",
            str(ROOT),
            "--icon",
            str(ICON),
            str(ENTRYPOINT),
        ]
    )
    print(f"Built {ROOT / 'dist' / 'reminder-tool.exe'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
