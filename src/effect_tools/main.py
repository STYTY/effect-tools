from __future__ import annotations

import sys
import subprocess
from pathlib import Path

from PySide6.QtGui import QColor, QFont, QPalette
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QStatusBar,
    QVBoxLayout,
    QWidget,
)

from effect_tools import __version__ as APP_VERSION
from effect_tools.catalog import ALL_CATEGORY, CATEGORIES, TOOLS, ToolItem
from effect_tools.icons import asset_icon
from effect_tools.import_dialog import ToolImportDialog, confirm_launch
from effect_tools.notices import show_about
from effect_tools.toolkit import (
    ToolkitError,
    default_data_dir,
    default_tool_roots,
    discover_imported_tools,
    launch_command,
    merge_tools,
    remove_tool as remove_imported_tool,
    sha256_file,
)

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
        if item.imported and item.removable:
            remove = QPushButton("移除")
            remove.setObjectName("dangerButton")
            remove.clicked.connect(self._remove_tool)
            bottom_row.addWidget(remove)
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

    def _remove_tool(self) -> None:
        window = self.window()
        if isinstance(window, ToolboxWindow):
            window.remove_tool(self.item)


class ToolboxWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle(APP_NAME)
        self.setWindowIcon(asset_icon(APP_ICON))
        self.setMinimumSize(980, 640)
        #: 内置工具 + 磁盘上的导入工具；``_reload_tools`` 是唯一重新计算它的地方。
        self.tools: tuple[ToolItem, ...] = tuple(TOOLS)
        self.data_dir = default_data_dir()
        self.cards: list[ToolCard] = []

        self._build_ui()
        self._apply_theme()
        self._reload_tools(announce=False)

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
        refresh.clicked.connect(lambda: self._reload_tools())

        import_button = QPushButton("导入工具…")
        import_button.setObjectName("secondaryButton")
        import_button.clicked.connect(self._import_tool)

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
        layout.addWidget(import_button)
        layout.addWidget(about)
        layout.addWidget(refresh)
        return header

    def _current_category(self) -> str:
        item = self.category_list.currentItem()
        return item.text() if item is not None else ALL_CATEGORY

    def _reload_tools(self, announce: bool = True) -> None:
        """重新扫描磁盘上的导入工具并重建卡片。

        内置工具来自 ``catalog.TOOLS``；导入工具每次都从 ``<data>/tools``（以及安装目录的
        ``tools``）读 ``tool.json``，因此关掉程序再打开、甚至换一台机器安装之后都还在。
        """
        self.tools = merge_tools(
            TOOLS, discover_imported_tools(default_tool_roots(self.data_dir))
        )
        for card in self.cards:
            card.setParent(None)
            card.deleteLater()
        self.cards = [ToolCard(tool) for tool in self.tools]
        self._filter_tools(self._current_category())
        if announce:
            imported = sum(1 for tool in self.tools if tool.imported)
            self.statusBar().showMessage(
                f"已刷新：{len(self.tools)} 个工具，其中 {imported} 个是导入的。", 4000
            )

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

    def _import_tool(self) -> None:
        dialog = ToolImportDialog(
            self.data_dir / "tools",
            reserved_names={tool.name for tool in self.tools},
            parent=self,
        )
        if dialog.exec() == QDialog.DialogCode.Accepted and dialog.imported is not None:
            imported = dialog.imported
            self._reload_tools(announce=False)
            self.statusBar().showMessage(
                f"已导入「{imported.name}」，入口：{imported.entry_path}", 8000
            )

    def remove_tool(self, item: ToolItem) -> None:
        """移除一个本地导入的工具（随安装包分发的工具没有这个按钮）。"""
        if not item.removable:
            self.statusBar().showMessage(f"「{item.name}」随安装包提供，无法在此移除。", 6000)
            return
        answer = QMessageBox.question(
            self,
            "移除导入的工具",
            f"确定要移除导入的工具「{item.name}」吗？\n\n{item.tool_dir}\n\n该目录将被删除。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            remove_imported_tool(item.tool_dir, self.data_dir / "tools")
        except (ToolkitError, OSError) as exc:
            QMessageBox.warning(self, "移除失败", str(exc))
            return
        self._reload_tools(announce=False)
        self.statusBar().showMessage(f"已移除「{item.name}」。", 5000)

    def launch_tool(self, item: ToolItem) -> None:
        if item.imported:
            self._launch_imported(item)
            return

        exe_path = self._tool_executable_path(item)
        if not exe_path.exists():
            self.statusBar().showMessage(f"缺少可执行文件：{exe_path}", 8000)
            return

        subprocess.Popen([str(exe_path)], cwd=exe_path.parent)
        self.statusBar().showMessage(f"已启动 {item.name}。", 4000)

    def _launch_imported(self, item: ToolItem) -> None:
        """导入工具的启动路径：校验摘要 → 确认路径/摘要 → 按类型构造命令。"""
        if not item.executable:
            self.statusBar().showMessage(f"无法启动「{item.name}」：{item.status}", 8000)
            return
        entry = Path(item.executable)
        if not entry.is_file():
            self.statusBar().showMessage(f"入口文件不存在：{entry}", 8000)
            return
        try:
            actual = sha256_file(entry)
        except OSError as exc:
            self.statusBar().showMessage(f"无法读取入口文件：{exc}", 8000)
            return
        if item.sha256 and actual.lower() != item.sha256.lower():
            QMessageBox.warning(
                self,
                "校验失败，已阻止启动",
                "入口文件的 SHA-256 与导入时记录的不一致，文件可能已被替换。\n\n"
                f"文件：{entry}\n\n记录：{item.sha256}\n实际：{actual}\n\n"
                "如果这是你有意更新的版本，请移除后重新导入。",
            )
            return
        if not confirm_launch(self, item):
            return
        try:
            command = launch_command(entry, item.kind, item.args)
        except ToolkitError as exc:
            QMessageBox.warning(self, "无法启动", str(exc))
            return
        try:
            subprocess.Popen(command, cwd=item.workdir or str(entry.parent))
        except OSError as exc:
            QMessageBox.warning(self, "启动失败", f"无法启动「{item.name}」：{exc}")
            return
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
            #dangerButton {
                background: #fef2f2;
                color: #b91c1c;
                border: 1px solid #fecaca;
            }
            #dangerButton:hover {
                background: #fee2e2;
            }
            #importHint, #importNote {
                color: #5d6778;
            }
            #importSectionTitle {
                color: #1f2328;
                font-weight: 600;
            }
            #importError {
                color: #b91c1c;
            }
            #importSource {
                background: #f8fafc;
                border: 1px solid #cbd5e1;
                border-radius: 6px;
                padding: 6px 8px;
            }
            #importCandidates {
                background: white;
                border: 1px solid #d8dee7;
                border-radius: 6px;
                padding: 4px;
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
