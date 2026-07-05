from __future__ import annotations

import os
import sys
from pathlib import Path


def app_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[1]


def candidate_binary_dirs() -> list[Path]:
    root = app_dir()
    return [root, root / "bin"]


def find_fsck_erofs() -> Path | None:
    names = ("fsck.erofs.exe", "fsck.erofs")
    for directory in candidate_binary_dirs():
        for name in names:
            candidate = directory / name
            if candidate.exists():
                return candidate
    return None


def find_mkfs_erofs() -> Path | None:
    names = ("mkfs.erofs.exe", "mkfs.erofs")
    for directory in candidate_binary_dirs():
        for name in names:
            candidate = directory / name
            if candidate.exists():
                return candidate
    return None


def find_cygwin_dll() -> Path | None:
    for directory in candidate_binary_dirs():
        for name in ("cygwin.dll", "cygwin1.dll"):
            candidate = directory / name
            if candidate.exists():
                return candidate
    return None


def build_extract_command(fsck_path: Path, image_path: Path, output_dir: Path) -> list[str]:
    return [str(fsck_path), f"--extract={output_dir}", str(image_path)]


def build_mkfs_command(mkfs_path: Path, image_path: Path, source_dir: Path) -> list[str]:
    return [str(mkfs_path), str(image_path), str(source_dir)]


def default_output_dir(image_path: Path) -> Path:
    return image_path.with_name(f"{image_path.stem}_output")


def process_environment(fsck_path: Path) -> dict[str, str]:
    env = os.environ.copy()
    binary_dir = str(fsck_path.parent)
    env["PATH"] = binary_dir + os.pathsep + env.get("PATH", "")
    return env
