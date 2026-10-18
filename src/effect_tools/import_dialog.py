"""导入工具对话框。

界面只负责选择来源、展示检测到的候选入口，并把确认信息（绝对路径 + SHA-256）摆到用户面前。
真正的检测/解包/清单读写在 :mod:`effect_tools.toolkit`，因此那部分可以脱离 Qt 测试。

安全上的约定：

* 入口不唯一时**不预选**，必须由用户点一个；
* 导入完成后立即显示入口的绝对路径与摘要；
* 启动导入的工具前再次显示路径与摘要并要求确认（见 :func:`confirm_launch`），启动器还会
  重新计算摘要，文件被替换时拒绝启动。
"""

from __future__ import annotations

from pathlib import Path
from typing import Iterable

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from effect_tools.catalog import ToolItem
from effect_tools.toolkit import (
    Candidate,
    Detection,
    ImportedTool,
    KIND_EXE,
    KIND_PYTHON,
    ToolkitError,
    detect_source,
    import_tool,
)

#: 候选列表里给两种入口类型的中文名。
_KIND_LABELS = {KIND_EXE: "可执行文件", KIND_PYTHON: "Python 工具"}


def _candidate_label(candidate: Candidate) -> str:
    return f"{candidate.entry}（{_KIND_LABELS.get(candidate.kind, candidate.kind)}）"


class ToolImportDialog(QDialog):
    """选择 ``.exe`` / ``.zip`` / 文件夹，确认入口后导入。"""

    def __init__(
        self,
        tools_dir: Path,
        reserved_names: Iterable[str] = (),
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.tools_dir = Path(tools_dir)
        self.reserved_names = tuple(reserved_names)
        self.detection: Detection | None = None
        self.imported: ImportedTool | None = None
        self.setWindowTitle("导入工具")
        self.setMinimumWidth(680)
        self._build_ui()

    # ------------------------------------------------------------------------------ layout
    def _build_ui(self) -> None:
        intro = QLabel(
            "导入外部工具，无需修改源码。支持 .exe、.zip 压缩包，或包含入口文件的文件夹。"
        )
        intro.setWordWrap(True)

        hint = QLabel("检测规则：.exe 本身即入口；压缩包和文件夹在根目录找 *.exe，否则找 __main__.py。")
        hint.setObjectName("importHint")
        hint.setWordWrap(True)

        self.source_edit = QLineEdit()
        self.source_edit.setReadOnly(True)
        self.source_edit.setPlaceholderText("尚未选择文件或文件夹")
        self.source_edit.setObjectName("importSource")

        file_button = QPushButton("选择文件…")
        file_button.setObjectName("secondaryButton")
        file_button.clicked.connect(self._browse_file)

        folder_button = QPushButton("选择文件夹…")
        folder_button.setObjectName("secondaryButton")
        folder_button.clicked.connect(self._browse_folder)

        source_row = QHBoxLayout()
        source_row.addWidget(self.source_edit, 1)
        source_row.addWidget(file_button)
        source_row.addWidget(folder_button)

        candidates_title = QLabel("检测到的入口：")
        candidates_title.setObjectName("importSectionTitle")

        self.candidates_list = QListWidget()
        self.candidates_list.setObjectName("importCandidates")
        self.candidates_list.setMinimumHeight(96)
        self.candidates_list.currentItemChanged.connect(self._on_candidate_changed)

        self.note_label = QLabel("")
        self.note_label.setObjectName("importNote")
        self.note_label.setWordWrap(True)

        self.error_label = QLabel("")
        self.error_label.setObjectName("importError")
        self.error_label.setWordWrap(True)

        self.buttons = QDialogButtonBox()
        self.import_button = self.buttons.addButton("导入", QDialogButtonBox.ButtonRole.AcceptRole)
        self.import_button.setObjectName("launchButton")
        self.import_button.setEnabled(False)
        self.cancel_button = self.buttons.addButton("取消", QDialogButtonBox.ButtonRole.RejectRole)
        self.buttons.accepted.connect(self._accept)
        self.buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 16)
        layout.setSpacing(10)
        layout.addWidget(intro)
        layout.addWidget(hint)
        layout.addLayout(source_row)
        layout.addWidget(candidates_title)
        layout.addWidget(self.candidates_list)
        layout.addWidget(self.note_label)
        layout.addWidget(self.error_label)
        layout.addWidget(self.buttons)

    # ----------------------------------------------------------------------------- browsing
    def _browse_file(self) -> None:
        path, _selected = QFileDialog.getOpenFileName(
            self,
            "选择要导入的可执行文件或压缩包",
            "",
            "可执行文件或压缩包 (*.exe *.zip);;所有文件 (*.*)",
        )
        if path:
            self.load_source(Path(path))

    def _browse_folder(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "选择要导入的工具文件夹")
        if path:
            self.load_source(Path(path))

    # ------------------------------------------------------------------------------ loading
    def load_source(self, source: Path) -> bool:
        """检测来源并填入候选列表；失败时把原因写进对话框并返回 False。"""
        self.detection = None
        self.imported = None
        self.candidates_list.clear()
        self.note_label.clear()
        self.error_label.clear()
        self.import_button.setEnabled(False)
        self.source_edit.setText(str(source))

        try:
            detection = detect_source(source)
        except ToolkitError as exc:
            self._show_error(str(exc))
            return False

        self.detection = detection
        for candidate in detection.candidates:
            item = QListWidgetItem(_candidate_label(candidate))
            item.setData(Qt.ItemDataRole.UserRole, candidate)
            self.candidates_list.addItem(item)

        if detection.note:
            self.note_label.setText(detection.note)
        if len(detection.candidates) == 1:
            self.candidates_list.setCurrentRow(0)
        else:
            self.note_label.setText(
                f"发现 {len(detection.candidates)} 个候选入口，请选择一个再导入。"
            )
        self.import_button.setEnabled(True)
        return True

    def candidate_labels(self) -> list[str]:
        """候选入口的显示文本（测试直接读它，避免解析控件内部结构）。"""
        return [self.candidates_list.item(row).text() for row in range(self.candidates_list.count())]

    def selected_candidate(self) -> Candidate | None:
        item = self.candidates_list.currentItem()
        if item is None:
            return None
        candidate = item.data(Qt.ItemDataRole.UserRole)
        return candidate if isinstance(candidate, Candidate) else None

    def select_candidate(self, row: int) -> None:
        self.candidates_list.setCurrentRow(row)

    def _on_candidate_changed(self, current: QListWidgetItem | None) -> None:
        self.error_label.clear()
        self.import_button.setEnabled(current is not None)

    # ------------------------------------------------------------------------------ import
    def perform_import(self) -> ImportedTool:
        """执行导入（不弹出任何模态窗口，方便测试）。"""
        if self.detection is None:
            raise ToolkitError("请先选择要导入的文件、压缩包或文件夹。")
        candidate = self.selected_candidate()
        if candidate is None:
            raise ToolkitError("有多个候选入口，请先在列表里选择一个。")
        self.imported = import_tool(
            self.detection.source,
            self.tools_dir,
            entry=candidate.entry,
            reserved_names=self.reserved_names,
        )
        return self.imported

    def _accept(self) -> None:
        try:
            imported = self.perform_import()
        except ToolkitError as exc:
            self._show_error(str(exc))
            return
        QMessageBox.information(self, "导入完成", self.confirmation_text(imported))
        self.accept()

    @staticmethod
    def confirmation_text(imported: ImportedTool) -> str:
        """导入完成后显示：绝对路径 + SHA-256。"""
        entry = imported.entry_path
        sha256 = imported.manifest.sha256 if imported.manifest is not None else "（未记录）"
        return (
            f"已导入「{imported.name}」。\n\n"
            f"入口文件（绝对路径）：\n{entry}\n\n"
            f"SHA-256：\n{sha256}\n\n"
            "启动前会再次显示该路径与校验值，并要求确认后才运行。"
        )

    def _show_error(self, message: str) -> None:
        self.error_label.setText(message)
        self.import_button.setEnabled(False)


# --------------------------------------------------------------------------------- launch
def launch_confirmation_text(item: ToolItem) -> str:
    """启动导入工具前的确认文本：绝对路径 + 记录的 SHA-256。"""
    sha256 = item.sha256 or "（未记录）"
    return (
        f"即将启动导入的工具「{item.name}」。\n\n"
        f"程序路径（绝对路径）：\n{item.executable}\n\n"
        f"SHA-256：\n{sha256}\n\n"
        "这是从外部导入的可执行程序，请确认来源可信。是否启动？"
    )


def confirm_launch(parent: QWidget | None, item: ToolItem) -> bool:
    """模态确认框；默认按钮是「否」，避免误按回车就运行外部程序。"""
    answer = QMessageBox.question(
        parent,
        "确认启动导入的工具",
        launch_confirmation_text(item),
        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        QMessageBox.StandardButton.No,
    )
    return answer == QMessageBox.StandardButton.Yes
