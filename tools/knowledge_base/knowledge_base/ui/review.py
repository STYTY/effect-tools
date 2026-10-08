"""The 「变更提案」 dialog: review a gated change before it becomes the library's content.

Structure follows the filing-suggestion dialog on purpose - one tree, a checkbox per row, one
button per verdict - because the two dialogs ask the user the same kind of question ("accept this,
or not?") and a second interaction idiom would only have to be learned twice.

The one thing this dialog adds is the comparison: the stored text and the proposed text are shown
side by side and read-only, so a decision is made by looking at the change rather than by trusting
a summary line. Accept/reject themselves go to the backend (acceptance rewrites bodies and
rebuilds the index), and the reply carries the remaining queue, so the dialog redraws from the
answer instead of guessing.

Accepting is not a neutral choice, so the dialog says so in one plain sentence: the new text is
written **and the chunk is re-locked at the new hash**, which is what decides whether later syncs
may touch it again. Rejecting changes nothing and does not re-queue the same proposal. That
consequence used to be implicit in the schema; a user cannot be expected to infer it.

The same module owns the preview pane's lock button, because locking is the action that *creates*
the situation this dialog reviews: you lock what you have read, and everything else follows.
"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from knowledge_base.ui.constants import ROLE_ID


class ReviewMixin:
    """Shows the pending change proposals and sends the accepted/rejected ones back."""

    # ---------------------------------------------------------------- preview locks

    def _toggle_chunk_lock(self) -> None:
        """Lock what the reader selected, or - with nothing selected - the chunk the backend named.

        Two ways in, because both are natural:

        * **With a selection**, the selection decides which chunk is locked. This is the fix for the
          old behaviour, where the button always acted on whatever chunk the pane happened to be
          showing, so a reviewer who had highlighted a paragraph could lock a different one and
          never notice. ``lock_at`` also records the selected text as the note, and reports whether
          the selection was the whole chunk or only part of it.
        * **With nothing selected**, the walk continues: ``list_locks`` supplies the next unlocked
          chunk and the direction, so repeated clicks review the document one chunk at a time.

        Unlocking only ever happens through the second path - unlocking "the text I selected" would
        be ambiguous, since a selection can straddle two chunks.
        """
        document = self._current_document or {}
        document_id = int(document.get("id") or 0)
        selection = self._preview_selection()
        if selection and not getattr(self, "_lock_target_locked", False):
            if not document_id:
                self.statusBar().showMessage("请先打开一篇文档。", 5000)
                return
            self._submit("lock_at", "lock_at", document_id=document_id, text=selection)
            return

        chunk_id = getattr(self, "_lock_target_chunk_id", None)
        if not chunk_id:
            self.statusBar().showMessage("请先打开一篇文档。", 5000)
            return
        if getattr(self, "_lock_target_locked", False):
            self._submit("unlock_chunk", "unlock_chunk", chunk_id=int(chunk_id))
        else:
            self._submit(
                "lock_chunk",
                "lock_chunk",
                chunk_id=int(chunk_id),
                document_id=document_id,
            )

    def _preview_selection(self) -> str:
        """The text the reader highlighted in the reading pane, stripped.

        Returns ``""`` when nothing is selected, and also in source view - the Markdown source is
        not what the chunk bodies hold, so matching a selection from there would be a guess.
        """
        if not getattr(self, "_rendered_view", True):
            return ""
        preview = getattr(self, "preview", None)
        if preview is None:
            return ""
        cursor = preview.textCursor()
        if cursor is None or not cursor.hasSelection():
            return ""
        return str(cursor.selectedText()).replace("\u2029", "\n").strip()

    def _finish_lock_at(self, _purpose: str, _rid: int, data: object) -> None:
        """Report what the selection locked, including when it widened to a whole chunk."""
        payload = data if isinstance(data, dict) else {}
        if not payload.get("ok"):
            self.statusBar().showMessage(str(payload.get("reason") or "锁定失败"), 8000)
            return
        heading = str(payload.get("heading_path") or "").strip()
        where = f"（{heading}）" if heading else ""
        if payload.get("exact"):
            message = f"已锁定所选内容{where}，之后的改动会变成变更提案。"
        else:
            # The lock covers the whole chunk because that is the unit the sync gate compares, so
            # say so instead of letting the reader believe only their fragment is protected.
            message = (
                f"已锁定包含所选内容的整个文本块{where}；"
                "锁定以文本块为单位，所选文字已记录为本次检阅内容。"
            )
        self.statusBar().showMessage(message, 10000)
        # Refresh the lock state so the button and the label describe what just happened; the
        # selection is still in place, so the button label is set again from the fresh reply.
        document = self._current_document or {}
        if document.get("id"):
            self._submit("list_locks", "list_locks", document_id=int(document["id"]))

    # ------------------------------------------------------------ change proposals

    def open_proposals(self) -> None:
        """Open (or re-raise) the review dialog and refresh its list."""
        self._submit("list_proposals", "list_proposals", status="pending")
        self.run_light("proposal_counts")
        if self.proposals_dialog is not None and self.proposals_dialog.isVisible():
            self.proposals_dialog.raise_()
            return

        dialog = QDialog(self)
        dialog.setWindowTitle("变更提案")
        dialog.resize(1120, 720)
        dialog.setMinimumSize(880, 560)

        self.proposals_list = QTreeWidget()
        self.proposals_list.setHeaderLabels(["接受", "文档", "类型", "变化", "时间"])
        self.proposals_list.setRootIsDecorated(False)
        self.proposals_list.setColumnWidth(0, 52)
        self.proposals_list.setColumnWidth(1, 300)
        self.proposals_list.setColumnWidth(2, 120)
        self.proposals_list.setColumnWidth(3, 160)
        self.proposals_list.currentItemChanged.connect(self._show_proposal)

        previous_label = QLabel("当前内容（库中已检阅版本）")
        previous_label.setObjectName("sectionLabel")
        self.proposal_previous = QPlainTextEdit()
        self.proposal_previous.setReadOnly(True)
        self.proposal_previous.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        proposed_label = QLabel("提案内容（尚未写入）")
        proposed_label.setObjectName("sectionLabel")
        self.proposal_proposed = QPlainTextEdit()
        self.proposal_proposed.setReadOnly(True)
        self.proposal_proposed.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)

        # Two plain panels inside a splitter: the comparison is the whole point, so neither side
        # may collapse when the dialog is resized.
        left = QWidget()
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.addWidget(previous_label)
        left_layout.addWidget(self.proposal_previous, 1)
        right = QWidget()
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.addWidget(proposed_label)
        right_layout.addWidget(self.proposal_proposed, 1)
        comparison = QSplitter(Qt.Orientation.Horizontal)
        comparison.addWidget(left)
        comparison.addWidget(right)
        comparison.setSizes([560, 560])

        self.proposal_hint = QLabel("等待审阅。")
        self.proposal_hint.setObjectName("subtitleSmall")
        self.proposal_hint.setWordWrap(True)

        accept_all = QPushButton("全部接受")
        accept_all.setObjectName("primaryButton")
        accept_all.clicked.connect(lambda: self._apply_proposals(all_of=True, accept=True))
        accept_checked = QPushButton("接受所选")
        accept_checked.clicked.connect(lambda: self._apply_proposals(all_of=False, accept=True))
        reject_checked = QPushButton("拒绝所选")
        reject_checked.clicked.connect(lambda: self._apply_proposals(all_of=False, accept=False))
        close = QPushButton("关闭")
        close.clicked.connect(dialog.close)
        buttons = QHBoxLayout()
        buttons.addWidget(accept_all)
        buttons.addWidget(accept_checked)
        buttons.addWidget(reject_checked)
        buttons.addStretch()
        buttons.addWidget(close)

        # The consequence of accepting is a *write* plus a *re-lock*, which is what decides whether
        # future syncs may still touch this chunk. It used to be implicit in the schema; it is one
        # sentence here because it changes what the tool will do to the file afterwards.
        note = QLabel(
            "接受后会采用新内容并重新锁定，之后的增量同步不会再覆盖它；"
            "拒绝则保持现状，同一提案不会再次出现。"
        )
        note.setObjectName("subtitle")
        note.setWordWrap(True)
        # The mechanism, one line further down, for the reader who wants the why as well as the what.
        mechanism = QLabel(
            "已检阅的内容不会被静默覆盖：源文件或智能体的改动会先出现在这里，"
            "由你逐条决定是否写入。"
        )
        mechanism.setObjectName("subtitleSmall")
        mechanism.setWordWrap(True)

        layout = QVBoxLayout(dialog)
        layout.addWidget(note)
        layout.addWidget(mechanism)
        layout.addWidget(self.proposals_list, 2)
        layout.addWidget(comparison, 3)
        layout.addWidget(self.proposal_hint)
        layout.addLayout(buttons)

        self.proposals_dialog = dialog
        self._render_proposals({"proposals": list(self._proposals), "counts": self._proposal_counts})
        dialog.show()

    def _show_proposal(self, current: QTreeWidgetItem | None, _previous: QTreeWidgetItem | None) -> None:
        """Fill the comparison panes from the selected row."""
        if current is None:
            return
        entry = self._proposal_by_id.get(int(current.data(0, ROLE_ID) or -1))
        if entry is None:
            return
        self.proposal_previous.setPlainText(entry.get("previous_text") or "")
        self.proposal_proposed.setPlainText(entry.get("proposed_text") or "")
        summary = entry.get("summary") or {}
        self.proposal_hint.setText(
            f"#{entry['id']} · {entry['document_title']} · {entry['kind_label']}（{entry['source_label']}）"
            f" · +{summary.get('added_lines', 0)} / -{summary.get('removed_lines', 0)} 行"
            + (f"\n{entry['title']}" if entry.get("title") else "")
        )

    def _apply_proposals(self, *, all_of: bool, accept: bool) -> None:
        """Send the verdict. Acceptance is heavy; rejection is a couple of UPDATEs."""
        ids = []
        if not all_of:
            for index in range(self.proposals_list.topLevelItemCount()):
                item = self.proposals_list.topLevelItem(index)
                if item.checkState(0) == Qt.CheckState.Checked:
                    ids.append(int(item.data(0, ROLE_ID)))
        if not all_of and not ids:
            self.statusBar().showMessage("没有勾选任何提案。", 5000)
            return
        if accept:
            self.run_heavy("accept_proposals", ids=ids)
        else:
            self._submit("reject_proposals", "reject_proposals", ids=ids)

    def _render_proposals(self, payload: dict) -> None:
        self._proposals = list((payload or {}).get("proposals") or [])
        self._proposal_by_id = {int(entry["id"]): entry for entry in self._proposals}
        counts = (payload or {}).get("counts") or self._proposal_counts or {}
        self._render_proposal_count(counts)
        if getattr(self, "proposals_list", None) is None:
            return
        self.proposals_list.clear()
        for entry in self._proposals:
            summary = entry.get("summary") or {}
            item = QTreeWidgetItem(
                [
                    "",
                    entry["document_title"] or entry["rel_path"],
                    entry["kind_label"],
                    f"+{summary.get('added_lines', 0)} / -{summary.get('removed_lines', 0)} 行",
                    entry["created_at"],
                ]
            )
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(0, Qt.CheckState.Checked)
            item.setData(0, ROLE_ID, entry["id"])
            item.setToolTip(1, entry["rel_path"])
            item.setToolTip(4, entry.get("title") or "")
            self.proposals_list.addTopLevelItem(item)
        if self.proposals_list.topLevelItemCount():
            self.proposals_list.setCurrentItem(self.proposals_list.topLevelItem(0))
        else:
            self.proposal_previous.setPlainText("")
            self.proposal_proposed.setPlainText("")
            self.proposal_hint.setText("没有待审阅的变更提案。")

    def _render_proposal_count(self, counts: dict) -> None:
        self._proposal_counts = counts if isinstance(counts, dict) else {}
        pending = int(self._proposal_counts.get("pending") or 0)
        if getattr(self, "proposal_button", None) is not None:
            self.proposal_button.setText(f"变更提案 ({pending})" if pending else "变更提案")
        if getattr(self, "proposal_hint", None) is not None and not self._proposals:
            self.proposal_hint.setText("没有待审阅的变更提案。")
