from __future__ import annotations

import os
import pathlib
import subprocess
import sys


ROOT = pathlib.Path(__file__).resolve().parent
PROJECT_ROOT = ROOT.parents[1]
ENTRYPOINT = ROOT / "reminder_tool" / "__main__.py"
ICON = PROJECT_ROOT / "assets" / "icons" / "reminder-tool.ico"
PYPROJECT = PROJECT_ROOT / "pyproject.toml"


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
            # 窗口图标要在运行时从 assets/icons 读取，版本号从 pyproject.toml 读取，
            # 两个文件都必须随程序分发。
            "--add-data",
            f"{ICON.parent}{os.pathsep}assets/icons",
            "--add-data",
            f"{PYPROJECT}{os.pathsep}.",
            str(ENTRYPOINT),
        ]
    )
    print(f"Built {ROOT / 'dist' / 'reminder-tool.exe'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
