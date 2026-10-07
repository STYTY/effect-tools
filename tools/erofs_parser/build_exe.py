from __future__ import annotations

import os
import pathlib
import shutil
import subprocess
import sys


ROOT = pathlib.Path(__file__).resolve().parent
PROJECT_ROOT = ROOT.parents[1]
ENTRYPOINT = ROOT / "erofs_parser" / "__main__.py"
BIN_DIR = ROOT / "bin"
ICON = PROJECT_ROOT / "assets" / "icons" / "erofs-parser.ico"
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
            "erofs-parser",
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
    dist_bin = ROOT / "dist" / "bin"
    if dist_bin.exists():
        shutil.rmtree(dist_bin)
    if BIN_DIR.exists():
        shutil.copytree(BIN_DIR, dist_bin)
    print(f"Built {ROOT / 'dist' / 'erofs-parser.exe'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
