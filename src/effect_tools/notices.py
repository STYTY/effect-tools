"""「关于」对话框：应用名称、版本、许可证与第三方组件声明。

版本号从 ``pyproject.toml`` 读取（打包脚本用 ``--add-data`` 把它放进包里），
取不到时使用调用方传入的兜底常量。第三方组件声明直接读取随程序分发的
``THIRD_PARTY_NOTICES.md``，找不到时给出说明而不是一个空文本框。

注意：本文件在三个独立打包的应用中各有一份完全相同的副本（effect-tools 主程序、
erofs-parser、reminder-tool）。三个程序分别打包、互不依赖，无法共享同一个模块，
修改时请同步三份副本。
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QLabel,
    QPlainTextEdit,
    QVBoxLayout,
    QWidget,
)

from .icons import asset_icon

NOTICES_FILENAME = "THIRD_PARTY_NOTICES.md"
PYPROJECT_FILENAME = "pyproject.toml"

LICENSE_LINE = "本项目以 MIT 许可证发布，许可证全文见随程序分发的 LICENSE 文件。"
MODEL_LINE = (
    "知识库的语义检索模型 BAAI/bge-small-zh-v1.5（MIT 许可证）属于可选的按需下载，"
    "不包含在安装包内。"
)
MISSING_NOTICES_TEXT = (
    "未找到 THIRD_PARTY_NOTICES.md，无法显示第三方组件声明的完整内容。\n"
    "该文件随安装包一起分发，请确认它与本程序位于同一目录。\n"
    "随包的许可证文本也可以直接查看 licenses 目录。"
)

#: 页面底部固定展示的说明，避免打包后找不到文件时只看到一个空框。
NOTICES_HEADING = "第三方组件声明（节选自 THIRD_PARTY_NOTICES.md）："


def search_bases() -> list[Path]:
    """按优先级列出可能存放随包文件（声明、pyproject.toml）的目录。"""
    bases: list[Path] = []

    if getattr(sys, "frozen", False):
        executable_dir = Path(sys.executable).resolve().parent
        bases.extend(
            [
                executable_dir,
                executable_dir.parent,
                executable_dir.parent.parent,
            ]
        )

    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        bases.append(Path(meipass))

    package_dir = Path(__file__).resolve().parent
    bases.extend(list(package_dir.parents)[:4])
    return bases


def read_project_file(name: str) -> str | None:
    """在候选目录中查找并读取随程序分发的文件。"""
    for base in search_bases():
        candidate = base / name
        if not candidate.is_file():
            continue
        try:
            return candidate.read_text(encoding="utf-8")
        except OSError:
            continue
    return None


def project_version(fallback: str = "") -> str:
    """从 pyproject.toml 读取 project.version，失败时返回兜底值。"""
    text = read_project_file(PYPROJECT_FILENAME)
    if text is not None:
        match = re.search(r'(?m)^\s*version\s*=\s*"([^"]+)"', text)
        if match:
            return match.group(1)
    return fallback


def third_party_notices() -> str:
    """第三方组件声明全文，文件缺失时返回一段说明。"""
    text = read_project_file(NOTICES_FILENAME)
    if text is None or not text.strip():
        return MISSING_NOTICES_TEXT
    return text


class AboutDialog(QDialog):
    """展示应用名称、版本、许可证与第三方组件声明。"""

    def __init__(
        self,
        parent: QWidget | None,
        app_name: str,
        icon_name: str,
        fallback_version: str = "",
    ) -> None:
        super().__init__(parent)
        self.app_name = app_name
        version = project_version(fallback_version)

        self.setWindowTitle(f"关于 {app_name}")
        self.setWindowIcon(asset_icon(icon_name))
        self.setMinimumSize(620, 520)

        heading = QLabel(app_name)
        heading.setObjectName("aboutHeading")
        version_label = QLabel(f"版本：{version}" if version else "版本：未知")
        version_label.setObjectName("aboutVersion")
        license_label = QLabel(LICENSE_LINE)
        license_label.setWordWrap(True)
        model_label = QLabel(MODEL_LINE)
        model_label.setWordWrap(True)
        notices_heading = QLabel(NOTICES_HEADING)

        self.notices_view = QPlainTextEdit()
        self.notices_view.setObjectName("aboutNotices")
        self.notices_view.setReadOnly(True)
        self.notices_view.setPlainText(third_party_notices())
        self.notices_view.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        close_button = buttons.button(QDialogButtonBox.StandardButton.Close)
        if close_button is not None:
            close_button.setText("关闭")
        buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 16)
        layout.setSpacing(10)
        layout.addWidget(heading)
        layout.addWidget(version_label)
        layout.addWidget(license_label)
        layout.addWidget(model_label)
        layout.addWidget(notices_heading)
        layout.addWidget(self.notices_view, 1)
        layout.addWidget(buttons)

        self.setStyleSheet(
            """
            QDialog { background: #f4f6f8; }
            #aboutHeading { color: #1f2328; font-size: 20px; font-weight: 700; }
            #aboutVersion { color: #5d6778; }
            QLabel { color: #1f2328; }
            #aboutNotices {
                background: white;
                border: 1px solid #cbd5e1;
                border-radius: 6px;
                padding: 8px;
                font-family: Consolas, Microsoft YaHei UI;
            }
            QPushButton {
                border-radius: 6px;
                padding: 7px 14px;
                font-weight: 600;
                background: #f8fafc;
                color: #1f2328;
                border: 1px solid #cbd5e1;
            }
            """
        )


def show_about(
    parent: QWidget | None,
    app_name: str,
    icon_name: str,
    fallback_version: str = "",
) -> None:
    """以模态方式打开「关于」对话框。"""
    AboutDialog(parent, app_name, icon_name, fallback_version).exec()
