from __future__ import annotations

import pathlib
import shutil
import subprocess
import sys


ROOT = pathlib.Path(__file__).resolve().parents[1]
ENTRYPOINT = ROOT / "src" / "effect_tools" / "__main__.py"
EROFS_TOOL = ROOT / "tools" / "erofs_parser"
REMINDER_TOOL = ROOT / "tools" / "reminder"
RELEASE_DIR = ROOT / "release" / "effect-tools"


def run(command: list[str]) -> None:
    print("+", " ".join(command))
    subprocess.run(command, cwd=ROOT, check=True)


def main() -> int:
    run([sys.executable, "scripts/validate.py"])
    run([sys.executable, "tools/erofs_parser/build_exe.py"])
    run([sys.executable, "tools/reminder/build_exe.py"])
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
    print(f"Built {EROFS_TOOL / 'dist' / 'erofs-parser.exe'}")
    print(f"Built {REMINDER_TOOL / 'dist' / 'reminder-tool.exe'}")
    assemble_release()
    return 0


def assemble_release() -> None:
    if RELEASE_DIR.exists():
        shutil.rmtree(RELEASE_DIR)
    (RELEASE_DIR / "tools" / "erofs_parser").mkdir(parents=True)
    (RELEASE_DIR / "tools" / "reminder").mkdir(parents=True)

    shutil.copy2(ROOT / "dist" / "effect-tools.exe", RELEASE_DIR / "effect-tools.exe")
    shutil.copy2(
        EROFS_TOOL / "dist" / "erofs-parser.exe",
        RELEASE_DIR / "tools" / "erofs_parser" / "erofs-parser.exe",
    )
    shutil.copy2(
        REMINDER_TOOL / "dist" / "reminder-tool.exe",
        RELEASE_DIR / "tools" / "reminder" / "reminder-tool.exe",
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
