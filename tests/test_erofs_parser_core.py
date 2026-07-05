import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "erofs_parser"))

from erofs_parser.core import build_extract_command, process_environment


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
