"""「优化建议」: the agent's advice about the tool itself, reviewed one row at a time.

The feature's promise is that an agent can suggest improvements but cannot make them: every
suggestion is staged, and this dialog is the surface where the user decides. It therefore follows
the other review dialogs in shape (one list, one detail pane, one button per verdict) and adds the
one thing this queue has that the others do not - a **lifecycle**: 接受 writes the accepted row,
拒绝 writes nothing and remembers the refusal, and 标记已实现 moves an accepted suggestion to
``implemented`` after the change actually lands.

Two readings are deliberately kept apart in the column and in the detail pane:

* ``status`` says where the *suggestion* is in its own lifecycle (待确认 / 已接受 / 已拒绝 / 已实现);
* the row's actions say what the *user* can do next, and only the actions the backend offers for
  that status are enabled. A rejected or implemented row cannot be clicked into a second verdict.

The filter defaults to 全部 rather than 待确认: accepted suggestions are the record of what the
agent asked for and the user agreed to, so they must be visible without an extra click (and the
API's ``GET /v1/suggestions`` can ask for either status explicitly).
"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
)

from knowledge_base.ui.constants import ROLE_ID

#: Window and copy text. Kept as constants because the help text quotes the same wording.
OPTIMIZATION_TITLE = "优化建议"
OPTIMIZATION_EMPTY = "还没有优化建议：智能体读 GET /v1/implementation 后可以用 POST /v1/suggestions 提议。"
OPTIMIZATION_RULE = (
    "建议全部来自智能体，尚未生效。接受一条才记录一条；拒绝不会写任何东西，而且同一建议不会再被提议；"
    "已接受的条目在你真正改进之后可以标记为已实现。"
)
OPTIMIZATION_NO_SELECTION = "先选中一条建议。"
OPTIMIZATION_COPIED = "已复制这条优化建议。"

#: The status filter. ``all`` is the default: accepted suggestions are part of the record.
FILTERS: tuple[tuple[str, str], ...] = (
    ("全部", "all"),
    ("待确认", "pending"),
    ("已接受", "accepted"),
    ("已拒绝", "rejected"),
    ("已实现", "implemented"),
)

SEVERITY_LABELS = {"low": "低", "medium": "中", "high": "高"}
STATUS_LABELS = {
    "pending": "待确认",
    "accepted": "已接受",
    "rejected": "已拒绝",
    "implemented": "已实现",
    "already_present": "已存在",
}

#: Column widths: the title takes the remaining space.
_COLUMN_WIDTHS = (140, 90, 420, 90)


class OptimizationMixin:
    """Opens, renders and acts on the optimisation-suggestion queue."""

    # ------------------------------------------------------------------ entry point

    def open_optimization_suggestions(self) -> None:
        """Open (or re-raise) the dialog and ask for the list in the current filter."""
        self.run_light("optimization_suggestions", status=self._optimization_filter_status())
        self.run_light("optimization_counts")
        dialog = getattr(self, "optimization_dialog", None)
        if dialog is not None and dialog.isVisible():
            dialog.raise_()
            return
        self._build_optimization_dialog()
        self._render_optimization(getattr(self, "_optimization_payload", {}) or {})
        self.optimization_dialog.show()

    def _optimization_filter_status(self) -> str:
        combo = getattr(self, "optimization_filter", None)
        if combo is None:
            return "all"
        return str(combo.currentData() or "all")

    # ------------------------------------------------------------------ dialog build

    def _build_optimization_dialog(self) -> None:
        dialog = QDialog(self)
        dialog.setWindowTitle(OPTIMIZATION_TITLE)
        dialog.resize(1080, 680)
        dialog.setMinimumSize(860, 520)
        dialog.setObjectName("optimizationDialog")

        self.optimization_header = QLabel("查询中…")
        self.optimization_header.setObjectName("subtitle")
        self.optimization_header.setWordWrap(True)
        hint = QLabel(OPTIMIZATION_RULE)
        hint.setObjectName("subtitleSmall")
        hint.setWordWrap(True)

        self.optimization_filter = QComboBox()
        self.optimization_filter.setObjectName("optimizationFilter")
        self.optimization_filter.setToolTip("按建议状态筛选；默认「全部」，已接受的建议也在这里。")
        for label, value in FILTERS:
            self.optimization_filter.addItem(label, value)
        self.optimization_filter.currentIndexChanged.connect(
            lambda _index: self.run_light(
                "optimization_suggestions", status=self._optimization_filter_status()
            )
        )
        filter_row = QHBoxLayout()
        filter_row.addWidget(QLabel("状态："))
        filter_row.addWidget(self.optimization_filter)
        filter_row.addStretch(1)

        self.optimization_tree = QTreeWidget()
        self.optimization_tree.setObjectName("optimizationTree")
        self.optimization_tree.setHeaderLabels(["领域", "严重程度", "标题", "状态"])
        self.optimization_tree.setRootIsDecorated(False)
        self.optimization_tree.setColumnWidth(0, _COLUMN_WIDTHS[0])
        self.optimization_tree.setColumnWidth(1, _COLUMN_WIDTHS[1])
        self.optimization_tree.setColumnWidth(2, _COLUMN_WIDTHS[2])
        self.optimization_tree.setColumnWidth(3, _COLUMN_WIDTHS[3])
        self.optimization_tree.currentItemChanged.connect(self._show_optimization_detail)

        detail_label = QLabel("选中的建议")
        detail_label.setObjectName("sectionLabel")
        self.optimization_detail = QPlainTextEdit()
        self.optimization_detail.setObjectName("optimizationDetail")
        self.optimization_detail.setReadOnly(True)
        self.optimization_detail.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        self.optimization_detail.setPlainText(OPTIMIZATION_EMPTY)

        self.optimization_result = QLabel("")
        self.optimization_result.setObjectName("subtitleSmall")
        self.optimization_result.setWordWrap(True)

        self.optimization_accept_button = QPushButton("接受")
        self.optimization_accept_button.setObjectName("primaryButton")
        self.optimization_accept_button.setToolTip(
            "接受这条建议：写入 optimization_suggestions 一行，并在「待审核变更」里标记为已接受。"
        )
        self.optimization_accept_button.clicked.connect(self.optimization_accept_selected)
        self.optimization_reject_button = QPushButton("拒绝")
        self.optimization_reject_button.setToolTip(
            "拒绝这条建议：什么都不写，并记住它；同一条建议不会再被提议。"
        )
        self.optimization_reject_button.clicked.connect(self.optimization_reject_selected)
        self.optimization_implement_button = QPushButton("标记已实现")
        self.optimization_implement_button.setToolTip(
            "建议已经落实时点这里：状态从「已接受」变为「已实现」，不写其它内容。"
        )
        self.optimization_implement_button.clicked.connect(self.optimization_implement_selected)
        self.optimization_copy_button = QPushButton("复制")
        self.optimization_copy_button.setToolTip("把选中建议的领域、标题、说明、依据和预期效果复制到剪贴板。")
        self.optimization_copy_button.clicked.connect(self.optimization_copy_selected)
        refresh = QPushButton("刷新")
        refresh.clicked.connect(
            lambda: self.run_light(
                "optimization_suggestions", status=self._optimization_filter_status()
            )
        )
        close = QPushButton("关闭")
        close.clicked.connect(dialog.close)

        actions = QHBoxLayout()
        for widget in (
            self.optimization_accept_button,
            self.optimization_reject_button,
            self.optimization_implement_button,
            self.optimization_copy_button,
        ):
            actions.addWidget(widget)
        actions.addStretch()
        actions.addWidget(refresh)
        actions.addWidget(close)

        layout = QVBoxLayout(dialog)
        layout.addWidget(self.optimization_header)
        layout.addWidget(hint)
        layout.addLayout(filter_row)
        layout.addWidget(self.optimization_tree, 2)
        layout.addWidget(detail_label)
        layout.addWidget(self.optimization_detail, 3)
        layout.addWidget(self.optimization_result)
        layout.addLayout(actions)

        self.optimization_dialog = dialog
        self._refresh_optimization_actions()

    # ------------------------------------------------------------------ rendering

    def _finish_optimization_suggestions(self, _purpose: str, _rid: int, data: object) -> None:
        self._render_optimization(data if isinstance(data, dict) else {})

    def _finish_optimization_counts(self, _purpose: str, _rid: int, data: object) -> None:
        payload = data if isinstance(data, dict) else {}
        self._render_optimization_counts(payload.get("counts") or payload)

    def _render_optimization(self, payload: dict) -> None:
        """Draw the list, keep the selection if it still exists, and fill the detail pane."""
        self._optimization_payload = payload if isinstance(payload, dict) else {}
        items = list(self._optimization_payload.get("suggestions") or [])
        self._optimization_items = items
        counts = self._optimization_payload.get("counts") or {}
        self._render_optimization_counts(counts)
        tree = getattr(self, "optimization_tree", None)
        if tree is None:
            self._optimization_by_id = {self._optimization_key(item): item for item in items}
            return
        current_key = self._optimization_key_for(tree.currentItem())
        self._optimization_by_id = {
            self._optimization_key(item): item for item in items
        }
        tree.blockSignals(True)
        tree.clear()
        for item in items:
            row = QTreeWidgetItem(
                [
                    str(item.get("area") or ""),
                    str(item.get("severity_label") or SEVERITY_LABELS.get(str(item.get("severity")), "")),
                    str(item.get("title") or ""),
                    str(item.get("status_label") or STATUS_LABELS.get(str(item.get("status")), "")),
                ]
            )
            row.setData(0, ROLE_ID, self._optimization_key(item))
            row.setToolTip(2, str(item.get("detail") or item.get("title") or ""))
            row.setToolTip(1, f"严重程度：{item.get('severity_label') or item.get('severity')}")
            tree.addTopLevelItem(row)
        tree.blockSignals(False)
        target = self._optimization_by_id.get(current_key)
        if target is not None and tree.topLevelItemCount():
            # Select the row that was selected before the refresh, by identity rather than index.
            for index in range(tree.topLevelItemCount()):
                if tree.topLevelItem(index).data(0, ROLE_ID) == current_key:
                    tree.setCurrentItem(tree.topLevelItem(index))
                    break
        elif tree.topLevelItemCount():
            tree.setCurrentItem(tree.topLevelItem(0))
        else:
            self.optimization_detail.setPlainText(OPTIMIZATION_EMPTY)
            self.optimization_result.setText(OPTIMIZATION_EMPTY if not items else "")
        self._refresh_optimization_actions()

    @staticmethod
    def _optimization_key(item: dict) -> str:
        """Staged ids and live ids are separate sequences, so the row key names which one it is."""
        staged_id = item.get("staged_id")
        if staged_id:
            return f"staged:{int(staged_id)}"
        return f"live:{int(item.get('live_id') or item.get('id') or 0)}"

    @classmethod
    def _optimization_key_for(cls, tree_item: QTreeWidgetItem | None) -> str:
        if tree_item is None:
            return ""
        return str(tree_item.data(0, ROLE_ID) or "")

    def _render_optimization_counts(self, counts: dict) -> None:
        counts = counts if isinstance(counts, dict) else {}
        self._optimization_counts = counts
        pending = int(counts.get("pending") or 0)
        accepted = int(counts.get("accepted") or 0)
        rejected = int(counts.get("rejected") or 0)
        implemented = int(counts.get("implemented") or 0)
        button = getattr(self, "optimization_button", None)
        if button is not None:
            button.setText(f"优化建议 ({pending})" if pending else "优化建议")
            button.setToolTip(
                "打开优化建议：智能体读 /v1/implementation 后提交的改进建议都先放在这里。\n"
                f"待确认 {pending} · 已接受 {accepted} · 已拒绝 {rejected} · 已实现 {implemented}\n"
                "接受才写入；拒绝不写且不会再被提议。"
            )
        header = getattr(self, "optimization_header", None)
        if header is not None:
            header.setText(
                f"待确认 {pending} 条 · 已接受 {accepted} 条 · 已拒绝 {rejected} 条 · 已实现 {implemented} 条"
            )

    def _show_optimization_detail(
        self, current: QTreeWidgetItem | None, _previous: QTreeWidgetItem | None
    ) -> None:
        """Fill the detail pane (detail, evidence, expected effect) from the selected row."""
        entry = (getattr(self, "_optimization_by_id", {}) or {}).get(
            self._optimization_key_for(current)
        )
        if entry is None:
            return
        detail = getattr(self, "optimization_detail", None)
        if detail is not None:
            detail.setPlainText(self._optimization_detail_text(entry))
        self._refresh_optimization_actions()

    @staticmethod
    def _optimization_detail_text(entry: dict) -> str:
        """The pane's text: identity, then the three prose fields under their own headings."""
        severity = str(entry.get("severity_label") or SEVERITY_LABELS.get(str(entry.get("severity")), ""))
        status = str(entry.get("status_label") or STATUS_LABELS.get(str(entry.get("status")), ""))
        lines = [
            f"领域：{entry.get('area') or '（未填写）'}    严重程度：{severity or '（未填写）'}    状态：{status}",
            f"建议：{entry.get('title') or ''}",
            "",
            "详细说明：",
            str(entry.get("detail") or "（未填写）"),
            "",
            "依据：",
            str(entry.get("evidence") or "（未填写）"),
            "",
            "预期效果：",
            str(entry.get("expected_effect") or "（未填写）"),
        ]
        return "\n".join(lines)

    def _selected_optimization(self) -> dict | None:
        tree = getattr(self, "optimization_tree", None)
        if tree is None:
            return None
        return (getattr(self, "_optimization_by_id", {}) or {}).get(
            self._optimization_key_for(tree.currentItem())
        )

    def _refresh_optimization_actions(self) -> None:
        """Enable only the verdicts the selected row's status actually offers."""
        entry = self._selected_optimization() or {}
        actions = set(entry.get("actions") or [])
        for name, action in (
            ("optimization_accept_button", "accept"),
            ("optimization_reject_button", "reject"),
            ("optimization_implement_button", "implement"),
        ):
            button = getattr(self, name, None)
            if button is not None:
                button.setEnabled(action in actions)
        copy = getattr(self, "optimization_copy_button", None)
        if copy is not None:
            copy.setEnabled(bool(entry))

    # ------------------------------------------------------------------ actions

    def _optimization_status(self, message: str) -> None:
        label = getattr(self, "optimization_result", None)
        if label is not None:
            label.setText(message)
        self.statusBar().showMessage(message, 8000)

    def optimization_accept_selected(self) -> None:
        entry = self._selected_optimization()
        if entry is None or not entry.get("staged_id"):
            self._optimization_status(OPTIMIZATION_NO_SELECTION)
            return
        self.run_light("optimization_accept", ids=[int(entry["staged_id"])])

    def optimization_reject_selected(self) -> None:
        entry = self._selected_optimization()
        if entry is None or not entry.get("staged_id"):
            self._optimization_status(OPTIMIZATION_NO_SELECTION)
            return
        self.run_light("optimization_reject", ids=[int(entry["staged_id"])])

    def optimization_implement_selected(self) -> None:
        entry = self._selected_optimization()
        if entry is None or not entry.get("live_id"):
            self._optimization_status(OPTIMIZATION_NO_SELECTION)
            return
        self.run_light("optimization_implement", id=int(entry["live_id"]))

    def optimization_copy_selected(self) -> None:
        entry = self._selected_optimization()
        if entry is None:
            self._optimization_status(OPTIMIZATION_NO_SELECTION)
            return
        QApplication.clipboard().setText(self._optimization_copy_text(entry))
        self._optimization_status(OPTIMIZATION_COPIED)

    @staticmethod
    def _optimization_copy_text(entry: dict) -> str:
        severity = str(entry.get("severity_label") or SEVERITY_LABELS.get(str(entry.get("severity")), ""))
        status = str(entry.get("status_label") or STATUS_LABELS.get(str(entry.get("status")), ""))
        return "\n".join(
            (
                f"【优化建议】{entry.get('title') or ''}",
                f"领域：{entry.get('area') or ''}    严重程度：{severity}    状态：{status}",
                f"详细说明：{entry.get('detail') or ''}",
                f"依据：{entry.get('evidence') or ''}",
                f"预期效果：{entry.get('expected_effect') or ''}",
            )
        )

    def _finish_optimization_write(self, purpose: str, _rid: int, data: object) -> None:
        """Report the verdict, refresh the counts, then re-ask for the current filter."""
        payload = data if isinstance(data, dict) else {}
        counts = payload.get("counts") or {}
        self._render_optimization_counts(counts)
        if purpose == "optimization_accept":
            done = int(payload.get("accepted") or 0)
            message = f"已接受 {done} 条优化建议。" if done else "没有可接受的优化建议。"
        elif purpose == "optimization_reject":
            done = int(payload.get("rejected") or 0)
            message = f"已拒绝 {done} 条优化建议；它们不会再被提议。" if done else "没有可拒绝的优化建议。"
        else:
            message = "已标记为已实现。" if payload.get("implemented") else "这条建议不是「已接受」，无法标记。"
        self._optimization_status(message)
        self.run_light("optimization_suggestions", status=self._optimization_filter_status())
        self.run_light("optimization_counts")
        # Accepting/implementing also changes the 待审核变更 count (the staged row is decided).
        self.run_light("staged_counts")
