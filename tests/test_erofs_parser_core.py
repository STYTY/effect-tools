import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "erofs_parser"))

from erofs_parser.core import (
    build_extract_command,
    build_mkfs_command,
    default_output_dir,
    process_environment,
)


def test_build_extract_command_uses_fsck_extract_option() -> None:
    command = build_extract_command(
        Path("C:/tool/fsck.erofs.exe"),
        Path("C:/images/system.img"),
        Path("C:/out/system"),
    )

    assert Path(command[0]) == Path("C:/tool/fsck.erofs.exe")
    assert command[1] == f"--extract={Path('C:/out/system')}"
    assert Path(command[2]) == Path("C:/images/system.img")


def test_process_environment_prepends_binary_dir() -> None:
    env = process_environment(Path("C:/tool/fsck.erofs.exe"))

    assert env["PATH"].startswith("C:\\tool")


def test_default_output_dir_uses_img_name_with_output_suffix() -> None:
    assert default_output_dir(Path("C:/images/system.img")) == Path("C:/images/system_output")


def test_mkfs_then_extract_sample_img(tmp_path: Path) -> None:
    bin_dir = ROOT / "tools" / "erofs_parser" / "bin"
    mkfs_path = bin_dir / "mkfs.erofs.exe"
    fsck_path = bin_dir / "fsck.erofs.exe"

    assert mkfs_path.exists()
    assert fsck_path.exists()

    source_dir = tmp_path / "sample_source"
    source_dir.mkdir()
    (source_dir / "hello.txt").write_text("hello erofs\n", encoding="utf-8")

    image_path = tmp_path / "sample.img"
    output_dir = default_output_dir(image_path)

    subprocess.run(
        build_mkfs_command(mkfs_path, image_path, source_dir),
        check=True,
        env=process_environment(mkfs_path),
    )
    subprocess.run(
        build_extract_command(fsck_path, image_path, output_dir),
        check=True,
        env=process_environment(fsck_path),
    )

    assert (output_dir / "hello.txt").read_text(encoding="utf-8-sig") == "hello erofs\n"
