"""The filing-suggestion dialog: review what the analysis proposed, then accept it.

Accepting is a backend operation (it assigns the documents and marks the rows), so the dialog is a
view over the last reply - which is also why it can be reopened without re-querying anything.

The default check state is the load-bearing decision here. Every row used to start checked, so
「全部接受」 could file 120 documents in one click with no undo and no reading - the riskiest default
in the program. Now only rows at or above :data:`~knowledge_base.ui.panels.SUGGESTION_AUTOCHECK`
start checked: those are the ones the classifier is actually confident about, while everything else
stays visible, one 「全选」 click away. The hint line says how many were pre-selected and why, so the
state of the list is never a mystery, and a bulk accept asks once before it runs.
"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
)

from knowledge_base.ui.constants import HEADLESS, ROLE_ID
from knowledge_base.ui.panels import (
    SUGGESTION_AUTOCHECK,
    SUGGESTION_CONFIRM_ABOVE,
    suggestion_tooltip,
)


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
        self.suggestion_list.itemChanged.connect(lambda _item, _column: self._refresh_suggestion_hint())
        self.suggestion_hint = QLabel("")
        self.suggestion_hint.setObjectName("subtitle")
        self.suggestion_hint.setWordWrap(True)
        accept_all = QPushButton("全部接受")
        accept_all.setObjectName("primaryButton")
        accept_all.setToolTip("接受全部建议（包括低分项）；超过 20 条会先确认一次。")
        accept_all.clicked.connect(lambda: self._apply_suggestions(all_of=True))
        accept_checked = QPushButton("接受所选")
        accept_checked.setToolTip("只接受勾选的建议。")
        accept_checked.clicked.connect(lambda: self._apply_suggestions(all_of=False))
        select_all = QPushButton("全选")
        select_all.setToolTip(f"勾选全部建议（包括分数低于 {SUGGESTION_AUTOCHECK} 的低置信项）。")
        select_all.clicked.connect(lambda: self._set_suggestion_checks(True))
        select_none = QPushButton("全不选")
        select_none.clicked.connect(lambda: self._set_suggestion_checks(False))
        close = QPushButton("关闭")
        close.clicked.connect(self.suggestion_dialog.close)
        hint = QLabel("建议来自种子示例与你的确认记录；接受后文档会被归入对应分类。")
        hint.setObjectName("subtitle")
        hint.setWordWrap(True)
        buttons = QHBoxLayout()
        buttons.addWidget(select_all)
        buttons.addWidget(select_none)
        buttons.addWidget(accept_all)
        buttons.addWidget(accept_checked)
        buttons.addStretch()
        buttons.addWidget(close)
        layout = QVBoxLayout(self.suggestion_dialog)
        layout.addWidget(hint)
        layout.addWidget(self.suggestion_hint)
        layout.addWidget(self.suggestion_list, 1)
        layout.addLayout(buttons)
        # Redraw from whatever the window already holds: the dialog may be reopened long before the
        # reply to the request above arrives, and an empty tree in the meantime looks broken.
        self._render_suggestions({"suggestions": list(getattr(self, "_suggestions", []))})
        self.suggestion_dialog.show()

    def _set_suggestion_checks(self, checked: bool) -> None:
        """「全选」/「全不选」: one state for every row, without emitting a click per row."""
        if getattr(self, "suggestion_list", None) is None:
            return
        self.suggestion_list.blockSignals(True)
        state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
        for index in range(self.suggestion_list.topLevelItemCount()):
            self.suggestion_list.topLevelItem(index).setCheckState(0, state)
        self.suggestion_list.blockSignals(False)
        self._refresh_suggestion_hint()

    def _refresh_suggestion_hint(self) -> None:
        """Say how many rows are pre-selected, and that the rest can be taken with one click."""
        hint = getattr(self, "suggestion_hint", None)
        if hint is None:
            return
        total = self.suggestion_list.topLevelItemCount() if getattr(self, "suggestion_list", None) else 0
        if not total:
            hint.setText("")
            return
        checked = sum(
            1
            for index in range(total)
            if self.suggestion_list.topLevelItem(index).checkState(0) == Qt.CheckState.Checked
        )
        hint.setText(
            f"共 {total} 条：已默认勾选分数 ≥ {SUGGESTION_AUTOCHECK} 的 {checked} 条"
            "（高置信度），其余未被勾选，确认过再手动勾上或点「全选」。"
            f"\n接受会把文档真正归入对应分类；一次接受超过 {SUGGESTION_CONFIRM_ABOVE} 条会先让你确认。"
        )

    def _confirm_bulk_accept(self, count: int) -> bool:
        """Ask once before a large accept. Headless runs skip the box (nothing can click it)."""
        if HEADLESS or count <= SUGGESTION_CONFIRM_ABOVE:
            return True
        answer = QMessageBox.question(
            self,
            "确认批量接受",
            f"即将一次接受 {count} 条建议，把对应文档归入各分类。\n"
            "归类不会删除文档，但一次改这么多很难逐条撤销——确定继续吗？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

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
        # 「全部接受」 sends an empty id list, which the backend reads as "every pending row" - so
        # the confirmation cannot count the checked rows here, it has to count the last reply.
        if not self._confirm_bulk_accept(len(self._suggestions) if all_of else len(ids)):
            count = len(self._suggestions) if all_of else len(ids)
            self.statusBar().showMessage(f"已取消：未接受 {count} 条建议。", 6000)
            return
        self.run_heavy("apply_suggestions", ids=ids)

    def _render_suggestions(self, payload: dict) -> None:
        suggestions = (payload or {}).get("suggestions") or []
        self._suggestions = list(suggestions)
        self.suggestion_button.setText(f"归档建议 ({len(suggestions)})" if suggestions else "归档建议")
        # The explanation of a zero count lives with the button: a "0" with no reason reads as a
        # broken feature. The toolbar hint is set from the same helper, so the two never disagree.
        self.suggestion_button.setToolTip(suggestion_tooltip(len(suggestions)))
        hint = getattr(self, "suggestion_hint", None)
        if hint is not None:
            hint.setVisible(not suggestions)
            hint.setText(
                ""
                if suggestions
                else "暂无归档建议：先给分类写「种子文本」或「分类说明」，再点「智能梳理」。"
            )
        if getattr(self, "suggestion_list", None) is None:
            return
        self.suggestion_list.blockSignals(True)
        self.suggestion_list.clear()
        for entry in suggestions:
            score = float(entry["score"])
            item = QTreeWidgetItem(
                ["", entry["title"], entry["collection_name"], f"{score:.3f}", entry["method"]]
            )
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            # Only the high-confidence rows start checked; 0.9 is where "accept unread" is
            # defensible (see SUGGESTION_AUTOCHECK for the measured scores behind the number).
            item.setCheckState(
                0,
                Qt.CheckState.Checked if score >= SUGGESTION_AUTOCHECK else Qt.CheckState.Unchecked,
            )
            item.setData(0, ROLE_ID, entry["id"])
            item.setToolTip(1, entry["rel_path"])
            item.setToolTip(0, f"分数 {score:.3f}：≥{SUGGESTION_AUTOCHECK} 默认勾选，其余请先确认。")
            self.suggestion_list.addTopLevelItem(item)
        self.suggestion_list.blockSignals(False)
        self._refresh_suggestion_hint()
