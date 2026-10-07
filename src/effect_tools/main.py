from __future__ import annotations

import sys
import subprocess
from pathlib import Path

from PySide6.QtGui import QColor, QFont, QPalette
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QPushButton,
    QSizePolicy,
    QStatusBar,
    QVBoxLayout,
    QWidget,
)

from effect_tools import __version__ as APP_VERSION
from effect_tools.catalog import ALL_CATEGORY, CATEGORIES, TOOLS, ToolItem
from effect_tools.icons import asset_icon
from effect_tools.notices import show_about

#: 窗口标题与「关于」对话框里显示的程序名。
APP_NAME = "effect-tools 工具箱"
#: assets/icons 里对应的图标文件名（不含扩展名）。
APP_ICON = "effect-tools"


class ToolCard(QFrame):
    def __init__(self, item: ToolItem, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.item = item
        self.setObjectName("toolCard")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        title = QLabel(item.name)
        title.setObjectName("cardTitle")

        description = QLabel(item.description)
        description.setObjectName("cardDescription")
        description.setWordWrap(True)

        badge = QLabel(item.category)
        badge.setObjectName("categoryBadge")

        status = QLabel(item.status)
        status.setObjectName("cardStatus")

        launch = QPushButton("启动")
        launch.setObjectName("launchButton")
        launch.clicked.connect(self._launch_tool)

        top_row = QHBoxLayout()
        top_row.addWidget(title)
        top_row.addStretch()
        top_row.addWidget(badge)

        bottom_row = QHBoxLayout()
        bottom_row.addWidget(status)
        bottom_row.addStretch()
        bottom_row.addWidget(launch)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(10)
        layout.addLayout(top_row)
        layout.addWidget(description)
        layout.addStretch()
        layout.addLayout(bottom_row)

    def _launch_tool(self) -> None:
        window = self.window()
        if isinstance(window, ToolboxWindow):
            window.launch_tool(self.item)


class ToolboxWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle(APP_NAME)
        self.setWindowIcon(asset_icon(APP_ICON))
        self.setMinimumSize(980, 640)
        self.cards: list[ToolCard] = []

        self._build_ui()
        self._apply_theme()
        self._filter_tools(ALL_CATEGORY)

    def _build_ui(self) -> None:
        root = QWidget()
        root_layout = QHBoxLayout(root)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)

        sidebar = self._build_sidebar()
        content = self._build_content()

        root_layout.addWidget(content, 1)
        root_layout.addWidget(sidebar)
        self.setCentralWidget(root)

        status_bar = QStatusBar()
        status_bar.showMessage("就绪")
        self.setStatusBar(status_bar)

    def _build_sidebar(self) -> QWidget:
        sidebar = QFrame()
        sidebar.setObjectName("sidebar")
        sidebar.setFixedWidth(210)

        app_name = QLabel("菜单")
        app_name.setObjectName("appName")

        subtitle = QLabel("effect-tools")
        subtitle.setObjectName("appSubtitle")

        self.category_list = QListWidget()
        self.category_list.setObjectName("categoryList")
        for category in CATEGORIES:
            item = QListWidgetItem(category)
            self.category_list.addItem(item)
        self.category_list.setCurrentRow(0)
        self.category_list.currentTextChanged.connect(self._filter_tools)

        footer = QLabel("本地可执行工具")
        footer.setObjectName("sidebarFooter")

        layout = QVBoxLayout(sidebar)
        layout.setContentsMargins(18, 20, 18, 16)
        layout.setSpacing(14)
        layout.addWidget(app_name)
        layout.addWidget(subtitle)
        layout.addSpacing(12)
        layout.addWidget(self.category_list, 1)
        layout.addWidget(footer)
        return sidebar

    def _build_content(self) -> QWidget:
        content = QWidget()
        content.setObjectName("content")

        header = self._build_header()
        self.grid = QGridLayout()
        self.grid.setContentsMargins(0, 0, 0, 0)
        self.grid.setHorizontalSpacing(14)
        self.grid.setVerticalSpacing(14)

        for tool in TOOLS:
            card = ToolCard(tool)
            self.cards.append(card)

        layout = QVBoxLayout(content)
        layout.setContentsMargins(24, 22, 24, 18)
        layout.setSpacing(18)
        layout.addWidget(header)
        layout.addLayout(self.grid, 1)
        layout.addStretch()
        return content

    def _build_header(self) -> QWidget:
        header = QFrame()
        header.setObjectName("header")

        self.page_title = QLabel(ALL_CATEGORY)
        self.page_title.setObjectName("pageTitle")

        summary = QLabel("各工具以独立程序方式启动，可从左侧切换分类。")
        summary.setObjectName("pageSummary")
        summary.setWordWrap(True)

        refresh = QPushButton("刷新")
        refresh.setObjectName("secondaryButton")
        refresh.clicked.connect(lambda: self.statusBar().showMessage("工具列表已刷新。", 3000))

        about = QPushButton("关于")
        about.setObjectName("secondaryButton")
        about.clicked.connect(self._show_about)

        title_group = QVBoxLayout()
        title_group.setSpacing(4)
        title_group.addWidget(self.page_title)
        title_group.addWidget(summary)

        layout = QHBoxLayout(header)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.addLayout(title_group, 1)
        layout.addWidget(about)
        layout.addWidget(refresh)
        return header

    def _filter_tools(self, category: str) -> None:
        while self.grid.count():
            item = self.grid.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)

        visible_cards = [
            card
            for card in self.cards
            if category == ALL_CATEGORY or card.item.category == category
        ]
        for index, card in enumerate(visible_cards):
            self.grid.addWidget(card, index // 2, index % 2)

        self.page_title.setText("全部工具" if category == ALL_CATEGORY else category)
        self.statusBar().showMessage(
            f"当前显示「{category}」下的 {len(visible_cards)} 个工具。", 2500
        )

    def launch_tool(self, item: ToolItem) -> None:
        exe_path = self._tool_executable_path(item)
        if not exe_path.exists():
            self.statusBar().showMessage(f"缺少可执行文件：{exe_path}", 8000)
            return

        subprocess.Popen([str(exe_path)], cwd=exe_path.parent)
        self.statusBar().showMessage(f"已启动 {item.name}。", 4000)

    def _show_about(self) -> None:
        show_about(self, APP_NAME, APP_ICON, APP_VERSION)

    @staticmethod
    def _tool_executable_path(item: ToolItem) -> Path:
        for candidate in ToolboxWindow._tool_executable_candidates(item):
            if candidate.exists():
                return candidate
        return ToolboxWindow._tool_executable_candidates(item)[0]

    @staticmethod
    def _tool_executable_candidates(item: ToolItem) -> list[Path]:
        if getattr(sys, "frozen", False):
            base_dir = Path(sys.executable).resolve().parent
            return [base_dir / item.executable]

        project_root = Path(__file__).resolve().parents[2]
        executable_path = Path(item.executable)
        tool_dir = project_root / executable_path.parent
        return [
            project_root / "release" / "effect-tools" / item.executable,
            project_root / item.executable,
            tool_dir / "dist" / executable_path.name,
        ]

    def _apply_theme(self) -> None:
        palette = self.palette()
        palette.setColor(QPalette.ColorRole.Window, QColor("#f4f6f8"))
        palette.setColor(QPalette.ColorRole.WindowText, QColor("#1f2328"))
        self.setPalette(palette)

        base_font = QFont("Microsoft YaHei UI", 10)
        QApplication.instance().setFont(base_font)

        self.setStyleSheet(
            """
            QMainWindow {
                background: #f4f6f8;
            }
            #sidebar {
                background: #1f2933;
                border-right: 1px solid #111827;
            }
            #appName {
                color: #f8fafc;
                font-size: 22px;
                font-weight: 700;
            }
            #appSubtitle, #sidebarFooter {
                color: #9fb0c3;
            }
            #categoryList {
                background: transparent;
                border: none;
                color: #d7dee8;
                outline: 0;
            }
            #categoryList::item {
                border-radius: 6px;
                margin: 3px 0;
                padding: 10px 12px;
            }
            #categoryList::item:selected {
                background: #2f80ed;
                color: white;
            }
            #categoryList::item:hover {
                background: #334155;
            }
            #content {
                background: #f4f6f8;
            }
            #header, #toolCard {
                background: white;
                border: 1px solid #d8dee7;
                border-radius: 8px;
            }
            #pageTitle {
                color: #1f2328;
                font-size: 24px;
                font-weight: 700;
            }
            #pageSummary, #cardDescription, #cardStatus {
                color: #5d6778;
            }
            #cardTitle {
                color: #1f2328;
                font-size: 16px;
                font-weight: 700;
            }
            #categoryBadge {
                background: #e8f1ff;
                color: #1d5fbf;
                border-radius: 6px;
                padding: 4px 8px;
                font-size: 12px;
            }
            QPushButton {
                border-radius: 6px;
                padding: 7px 14px;
                font-weight: 600;
            }
            #launchButton {
                background: #2f80ed;
                color: white;
                border: 1px solid #2f80ed;
            }
            #launchButton:hover {
                background: #1f6fd1;
            }
            #secondaryButton {
                background: #f8fafc;
                color: #1f2328;
                border: 1px solid #cbd5e1;
            }
            QStatusBar {
                background: #ffffff;
                color: #5d6778;
                border-top: 1px solid #d8dee7;
            }
            """
        )


def main() -> int:
    app = QApplication(sys.argv)
    app.setWindowIcon(asset_icon(APP_ICON))
    window = ToolboxWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
