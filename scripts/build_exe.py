from __future__ import annotations

import os
import pathlib
import shutil
import subprocess
import sys


ROOT = pathlib.Path(__file__).resolve().parents[1]
ENTRYPOINT = ROOT / "src" / "effect_tools" / "__main__.py"
EROFS_TOOL = ROOT / "tools" / "erofs_parser"
REMINDER_TOOL = ROOT / "tools" / "reminder"
KNOWLEDGE_TOOL = ROOT / "tools" / "knowledge_base"
RELEASE_DIR = ROOT / "release" / "effect-tools"
ICON = ROOT / "assets" / "icons" / "effect-tools.ico"
PYPROJECT = ROOT / "pyproject.toml"


def run(command: list[str]) -> None:
    print("+", " ".join(command))
    subprocess.run(command, cwd=ROOT, check=True)


def main() -> int:
    run([sys.executable, "scripts/validate.py"])
    run([sys.executable, "tools/erofs_parser/build_exe.py"])
    run([sys.executable, "tools/reminder/build_exe.py"])
    run([sys.executable, "tools/knowledge_base/build_exe.py"])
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
            "--icon",
            str(ICON),
            # 窗口图标和「关于」对话框都在运行时读取这些文件，因此除嵌入可执行文件外
            # 还要把它们装进包里：assets/icons 提供图标，pyproject.toml 提供版本号。
            "--add-data",
            f"{ICON.parent}{os.pathsep}assets/icons",
            "--add-data",
            f"{PYPROJECT}{os.pathsep}.",
            str(ENTRYPOINT),
        ]
    )
    print(f"Built {ROOT / 'dist' / 'effect-tools.exe'}")
    print(f"Built {EROFS_TOOL / 'dist' / 'erofs-parser.exe'}")
    print(f"Built {REMINDER_TOOL / 'dist' / 'reminder-tool.exe'}")
    print(f"Built {KNOWLEDGE_TOOL / 'dist' / 'knowledge-base.exe'}")
    assemble_release()
    return 0


def assemble_release() -> None:
    if RELEASE_DIR.exists():
        shutil.rmtree(RELEASE_DIR)
    (RELEASE_DIR / "tools" / "erofs_parser").mkdir(parents=True)
    (RELEASE_DIR / "tools" / "reminder").mkdir(parents=True)
    (RELEASE_DIR / "tools" / "knowledge_base").mkdir(parents=True)

    shutil.copy2(ROOT / "dist" / "effect-tools.exe", RELEASE_DIR / "effect-tools.exe")
    shutil.copy2(
        EROFS_TOOL / "dist" / "erofs-parser.exe",
        RELEASE_DIR / "tools" / "erofs_parser" / "erofs-parser.exe",
    )
    shutil.copy2(
        REMINDER_TOOL / "dist" / "reminder-tool.exe",
        RELEASE_DIR / "tools" / "reminder" / "reminder-tool.exe",
    )
    shutil.copy2(
        KNOWLEDGE_TOOL / "dist" / "knowledge-base.exe",
        RELEASE_DIR / "tools" / "knowledge_base" / "knowledge-base.exe",
    )

    source_bin = EROFS_TOOL / "dist" / "bin"
    if source_bin.exists():
        shutil.copytree(source_bin, RELEASE_DIR / "tools" / "erofs_parser" / "bin")

    shutil.copy2(ROOT / "LICENSE", RELEASE_DIR / "LICENSE")
    shutil.copy2(ROOT / "THIRD_PARTY_NOTICES.md", RELEASE_DIR / "THIRD_PARTY_NOTICES.md")
    if (ROOT / "licenses").exists():
        shutil.copytree(ROOT / "licenses", RELEASE_DIR / "licenses")

    print(f"Assembled {RELEASE_DIR}")


if __name__ == "__main__":
    raise SystemExit(main())
