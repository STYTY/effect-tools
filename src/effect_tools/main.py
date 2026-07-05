from __future__ import annotations

import sys
from dataclasses import dataclass

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QFont, QIcon, QPalette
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


@dataclass(frozen=True)
class ToolItem:
    name: str
    description: str
    category: str
    status: str = "Ready"


TOOLS: tuple[ToolItem, ...] = (
    ToolItem("System Overview", "View CPU, memory, OS, and runtime basics.", "System"),
    ToolItem("Process Viewer", "Inspect active processes and resource usage.", "System"),
    ToolItem("Disk Inspector", "Check drives, partitions, and space pressure.", "Storage"),
    ToolItem("Cleanup Planner", "Find cache and temporary files before removal.", "Storage"),
    ToolItem("Network Probe", "Run quick ping, DNS, and port checks.", "Network"),
    ToolItem("Route Trace", "Trace network path and latency hotspots.", "Network"),
    ToolItem("Effect Presets", "Manage reusable visual or media effect presets.", "Effects"),
    ToolItem("Batch Runner", "Queue effect-related helper tasks.", "Effects"),
    ToolItem("Preferences", "Configure toolbox behavior and local paths.", "Settings"),
)

CATEGORIES = ("All", "System", "Storage", "Network", "Effects", "Settings")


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

        launch = QPushButton("Open")
        launch.setObjectName("launchButton")
        launch.clicked.connect(self._show_placeholder_status)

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

    def _show_placeholder_status(self) -> None:
        window = self.window()
        if isinstance(window, ToolboxWindow):
            window.statusBar().showMessage(f"{self.item.name} is a placeholder for now.", 4000)


class ToolboxWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("effect-tools")
        self.setMinimumSize(980, 640)
        self.cards: list[ToolCard] = []

        self._build_ui()
        self._apply_theme()
        self._filter_tools("All")

    def _build_ui(self) -> None:
        root = QWidget()
        root_layout = QHBoxLayout(root)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)

        sidebar = self._build_sidebar()
        content = self._build_content()

        root_layout.addWidget(sidebar)
        root_layout.addWidget(content, 1)
        self.setCentralWidget(root)

        status_bar = QStatusBar()
        status_bar.showMessage("Ready")
        self.setStatusBar(status_bar)

    def _build_sidebar(self) -> QWidget:
        sidebar = QFrame()
        sidebar.setObjectName("sidebar")
        sidebar.setFixedWidth(210)

        app_name = QLabel("effect-tools")
        app_name.setObjectName("appName")

        subtitle = QLabel("Utility Toolbox")
        subtitle.setObjectName("appSubtitle")

        self.category_list = QListWidget()
        self.category_list.setObjectName("categoryList")
        for category in CATEGORIES:
            item = QListWidgetItem(category)
            self.category_list.addItem(item)
        self.category_list.setCurrentRow(0)
        self.category_list.currentTextChanged.connect(self._filter_tools)

        footer = QLabel("Local tools first")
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

        title = QLabel("Toolbox")
        title.setObjectName("pageTitle")

        summary = QLabel("Quick access to diagnostics, cleanup, network checks, and effect helpers.")
        summary.setObjectName("pageSummary")
        summary.setWordWrap(True)

        refresh = QPushButton("Refresh")
        refresh.setObjectName("secondaryButton")
        refresh.clicked.connect(lambda: self.statusBar().showMessage("Tool list refreshed.", 3000))

        title_group = QVBoxLayout()
        title_group.setSpacing(4)
        title_group.addWidget(title)
        title_group.addWidget(summary)

        layout = QHBoxLayout(header)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.addLayout(title_group, 1)
        layout.addWidget(refresh)
        return header

    def _filter_tools(self, category: str) -> None:
        while self.grid.count():
            item = self.grid.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)

        visible_cards = [
            card for card in self.cards if category == "All" or card.item.category == category
        ]
        for index, card in enumerate(visible_cards):
            self.grid.addWidget(card, index // 2, index % 2)

        self.statusBar().showMessage(f"Showing {len(visible_cards)} tools in {category}.", 2500)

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
    app.setWindowIcon(QIcon())
    window = ToolboxWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
