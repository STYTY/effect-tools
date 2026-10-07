"""窗口图标的加载助手。

图标必须随程序一起分发，否则 QIcon 只会得到一个空图标，因此按下面的顺序查找：

1. PyInstaller 解包目录 ``sys._MEIPASS``（打包运行时，构建脚本用
   ``--add-data "<repo>/assets/icons;assets/icons"`` 把整个目录装进包里）；
2. 可执行文件所在目录及其上级目录（便携版把资源放在程序目录附近时）；
3. 源码树中的 ``assets/icons``（开发时直接运行）。

注意：本文件在三个独立打包的应用中各有一份完全相同的副本（effect-tools 主程序、
erofs-parser、reminder-tool）。三个程序分别打包、互不依赖，无法共享同一个模块，
修改时请同步三份副本。
"""

from __future__ import annotations

import sys
from pathlib import Path

from PySide6.QtGui import QIcon

#: Qt 对这两种格式都能直接读取，优先使用带多分辨率的 .ico。
ICON_SUFFIXES = (".ico", ".png")


def asset_icon(name: str) -> QIcon:
    """按名称加载 assets/icons 里的图标，文件缺失时返回空图标而不抛异常。"""
    for candidate in _icon_candidates(name):
        if candidate.is_file():
            icon = QIcon(str(candidate))
            if not icon.isNull():
                return icon
    return QIcon()


def _icon_candidates(name: str):
    for directory in _icon_directories():
        for suffix in ICON_SUFFIXES:
            yield directory / f"{name}{suffix}"


def _icon_directories() -> list[Path]:
    directories: list[Path] = []

    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        directories.append(Path(meipass) / "assets" / "icons")

    if getattr(sys, "frozen", False):
        executable_dir = Path(sys.executable).resolve().parent
        directories.append(executable_dir / "assets" / "icons")
        directories.append(executable_dir.parent / "assets" / "icons")

    package_dir = Path(__file__).resolve().parent
    directories.extend(base / "assets" / "icons" for base in list(package_dir.parents)[:4])
    return directories
