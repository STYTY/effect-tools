from __future__ import annotations

import os
import pathlib
import subprocess
import sys


ROOT = pathlib.Path(__file__).resolve().parent
PROJECT_ROOT = ROOT.parents[1]
ENTRYPOINT = ROOT / "knowledge_base" / "__main__.py"
ICON = PROJECT_ROOT / "assets" / "icons" / "knowledge-base.ico"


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
            "knowledge-base",
            "--distpath",
            str(ROOT / "dist"),
            "--workpath",
            str(ROOT / "build"),
            "--specpath",
            str(ROOT),
            "--paths",
            str(ROOT),
            # onnxruntime ships native libraries and fastembed ships its model registry;
            # both must travel with the executable or local inference fails at runtime.
            "--collect-all",
            "fastembed",
            "--collect-all",
            "sqlite_vec",
            "--copy-metadata",
            "fastembed",
            "--copy-metadata",
            "onnxruntime",
            "--icon",
            str(ICON),
            # The window icon is loaded from the assets directory at runtime, so the .ico has
            # to travel inside the bundle as well as being embedded in the executable.
            "--add-data",
            f"{ICON.parent}{os.pathsep}assets/icons",
            str(ENTRYPOINT),
        ]
    )
    print(f"Built {ROOT / 'dist' / 'knowledge-base.exe'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
