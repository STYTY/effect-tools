"""The filing-suggestion dialog: review what the analysis proposed, then accept it.

Accepting is a backend operation (it assigns the documents and marks the rows), so the dialog is a
view over the last reply - which is also why it can be reopened without re-querying anything.
"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
)

from knowledge_base.ui.constants import ROLE_ID


class SuggestionsMixin:
    """Shows the pending suggestions and sends the accepted ones back."""

    # ----------------------------------------------------------- suggestions

    def open_suggestions(self) -> None:
        self._submit("suggestions", "list_suggestions", status="pending")
        if self.suggestion_dialog is not None and self.suggestion_dialog.isVisible():
            self.suggestion_dialog.raise_()
            return
        self.suggestion_dialog = QDialog(self)
        self.suggestion_dialog.setWindowTitle("归档建议")
        self.suggestion_dialog.resize(760, 520)
        self.suggestion_list = QTreeWidget()
        self.suggestion_list.setHeaderLabels(["接受", "文档", "建议分类", "分数", "依据"])
        self.suggestion_list.setRootIsDecorated(False)
        self.suggestion_list.setColumnWidth(0, 52)
        self.suggestion_list.setColumnWidth(1, 260)
        accept_all = QPushButton("全部接受")
        accept_all.setObjectName("primaryButton")
        accept_all.clicked.connect(lambda: self._apply_suggestions(all_of=True))
        accept_checked = QPushButton("接受所选")
        accept_checked.clicked.connect(lambda: self._apply_suggestions(all_of=False))
        close = QPushButton("关闭")
        close.clicked.connect(self.suggestion_dialog.close)
        hint = QLabel("建议来自种子示例与你的确认记录；接受后文档会被归入对应分类。")
        hint.setObjectName("subtitle")
        hint.setWordWrap(True)
        buttons = QHBoxLayout()
        buttons.addWidget(accept_all)
        buttons.addWidget(accept_checked)
        buttons.addStretch()
        buttons.addWidget(close)
        layout = QVBoxLayout(self.suggestion_dialog)
        layout.addWidget(hint)
        layout.addWidget(self.suggestion_list, 1)
        layout.addLayout(buttons)
        self.suggestion_dialog.show()

    def _apply_suggestions(self, *, all_of: bool) -> None:
        ids = []
        if not all_of:
            for index in range(self.suggestion_list.topLevelItemCount()):
                item = self.suggestion_list.topLevelItem(index)
                if item.checkState(0) == Qt.CheckState.Checked:
                    ids.append(item.data(0, ROLE_ID))
        if not all_of and not ids:
            self.statusBar().showMessage("没有勾选任何建议。", 5000)
            return
        self.run_heavy("apply_suggestions", ids=ids)

    def _render_suggestions(self, payload: dict) -> None:
        suggestions = (payload or {}).get("suggestions") or []
        self.suggestion_button.setText(f"归档建议 ({len(suggestions)})" if suggestions else "归档建议")
        if getattr(self, "suggestion_list", None) is None:
            return
        self.suggestion_list.clear()
        for entry in suggestions:
            item = QTreeWidgetItem(["", entry["title"], entry["collection_name"], f"{entry['score']:.3f}", entry["method"]])
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(0, Qt.CheckState.Checked)
            item.setData(0, ROLE_ID, entry["id"])
            item.setToolTip(1, entry["rel_path"])
            self.suggestion_list.addTopLevelItem(item)
