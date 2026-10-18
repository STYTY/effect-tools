"""「待审核变更」: the git-merge review of what an agent proposed.

Absorption writes **nothing** to the live tables: every summary, tag, entity, section topic, label,
suggested category and content proposal lands in ``staged_changes`` first, inside one batch per task.
This dialog is the surface that makes that queue usable - it lists the batch grouped by **document →
field**, one checkbox per atomic change, and a decision is applied item by item:

* **接受所选** writes exactly the checked items. One facet item produces one ``chunk_facets`` row
  (an ``already_present`` item produces none), a ``new_label`` item creates/uses the category and
  files the document, and a ``content`` item goes through :mod:`knowledge_base.proposals` so its
  text lock semantics are unchanged.
* **拒绝所选** writes nothing and records a fingerprint, so the next absorption of the same task
  does not propose that item again. 「重新考虑」 clears that memory on purpose.
* **already_present** items are auto-classified by the server and shown greyed: "the agent agreed
  with what is already there" is information, not a question.
* Every row shows **what it will become** (「+ 实体 名称」, 「+ 分类 名称」, a tag/topic/summary value
  with its score, or the existing body-rewrite row) and carries a **出处 chip**. Clicking the chip
  opens that document at the chunk in the preview behind the dialog; the review stays open, so a
  doubtful item can be inspected and then accepted/rejected in place. A stale target says
  「出处已失效」 instead of offering a dead link.

There is deliberately **no auto-accept switch**. The whole point of the surface is that the user
looks at each item; a control that applies a batch without reviewing it would reintroduce the silent
write this feature exists to remove.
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

from knowledge_base.ui.constants import ROLE_ID, ROLE_KIND

#: Window and empty-state text. Kept as constants because the usage instructions and the help
#: topics quote them, and a surface whose empty state is a blank box is what "nothing happened"
#: looks like to a user.
STAGED_TITLE = "待审核变更"
STAGED_EMPTY = (
    "没有待审核的变更：智能体的结果吸收后会先出现在这里，"
    "逐条（或勾选后）接受才会写进库；拒绝的条目不会再被提议。"
)
STAGED_NO_PENDING = "没有待确认的条目。"
STAGED_NOTHING_CHECKED = "没有勾选任何条目。"
STAGED_RULE = (
    "这些内容全部来自智能体，尚未写入知识库。"
    "接受一条才写入一条：+ 表示新增，~ 表示会改动已有内容；已存在的条目已自动跳过。"
)

#: Fallbacks for the server-supplied labels (the payload already carries ``kind_label`` and
#: ``state_label``; these keep the dialog readable if an older reply omits them).
KIND_LABELS = {
    "tag": "标签",
    "topic": "主题",
    "entity": "实体",
    "label": "分类",
    "summary": "摘要",
    "new_label": "新分类",
    "content": "正文补充",
    # v10: a suggestion about the tool itself; it has no document, so it is grouped under 知识库.
    "suggestion": "优化建议",
}
STATE_LABELS = {
    "pending": "待确认",
    "accepted": "已接受",
    "rejected": "已拒绝",
    "already_present": "已存在",
    "stale": "已过期",
}

#: Widths for the four columns. The value column takes the remaining space.
_ITEM_COLUMN_WIDTHS = (380, 240, 70, 90)


class StagedReviewMixin:
    """Opens, renders and applies the staged agent queue (one item at a time)."""

    # ------------------------------------------------------------------ actions

    def open_staged_changes(self) -> None:
        """Open (or re-raise) the review surface and ask for the pending batch."""
        self._staged_tally = {"accepted": 0, "already": 0, "stale": 0, "rejected": 0, "failed": 0}
        self.run_light("staged_changes", states=["pending"])
        dialog = getattr(self, "staged_dialog", None)
        if dialog is not None and dialog.isVisible():
            dialog.raise_()
            return
        self._build_staged_dialog()
        self._render_staged(getattr(self, "_staged_payload", {}) or {})
        self.staged_dialog.show()

    def _refresh_staged(self) -> None:
        """Re-request the list only while the dialog is open (a closed dialog costs nothing)."""
        dialog = getattr(self, "staged_dialog", None)
        if dialog is not None and dialog.isVisible():
            self.run_light("staged_changes", states=["pending"])

    def staged_accept_selected(self) -> None:
        """Accept exactly the checked items - the batch's own state is what gets written."""
        ids = self._staged_selected_ids()
        if not ids:
            self._staged_status(STAGED_NOTHING_CHECKED)
            return
        self.run_heavy("accept_staged_changes", ids=ids)

    def staged_reject_selected(self) -> None:
        """Refuse exactly the checked items. Nothing is written; the refusal is remembered."""
        ids = self._staged_selected_ids()
        if not ids:
            self._staged_status(STAGED_NOTHING_CHECKED)
            return
        self.run_light("reject_staged_changes", ids=ids)

    def staged_clear_rejections(self) -> None:
        """「重新考虑」: forget remembered refusals so those items may be proposed again."""
        self.run_light("clear_staged_rejections")

    # ------------------------------------------------------------------ replies

    def _finish_staged_changes(self, _purpose: str, _rid: int, data: object) -> None:
        payload = data if isinstance(data, dict) else {}
        self._staged_payload = payload
        self._staged_counts = payload.get("summary") or getattr(self, "_staged_counts", {}) or {}
        self._render_staged_button(self._staged_counts)
        self._render_staged(payload)

    def _finish_staged_counts(self, _purpose: str, _rid: int, data: object) -> None:
        self._staged_counts = data if isinstance(data, dict) else {}
        self._render_staged_button(self._staged_counts)

    def _finish_accept_staged(self, _purpose: str, _rid: int, data: object) -> None:
        payload = data if isinstance(data, dict) else {}
        tally = self._staged_tally_value()
        tally["accepted"] += int(payload.get("accepted") or 0)
        tally["already"] += int(payload.get("already") or 0)
        tally["stale"] += int(payload.get("stale") or 0)
        tally["failed"] += int(payload.get("failed") or 0)
        line = self.staged_result_line(
            tally["accepted"],
            tally["already"],
            tally["rejected"],
            stale=tally["stale"],
            failed=tally["failed"],
        )
        failures = [str(item) for item in payload.get("failures") or []]
        self._show_staged_result(line, failures)
        self._staged_counts = payload.get("summary") or self._staged_counts
        self._render_staged_button(self._staged_counts)
        self._render_staged(payload)
        self._staged_after_accept()
        self.run_light("staged_counts")

    def _finish_reject_staged(self, _purpose: str, _rid: int, data: object) -> None:
        payload = data if isinstance(data, dict) else {}
        tally = self._staged_tally_value()
        tally["rejected"] += int(payload.get("rejected") or 0)
        line = self.staged_result_line(
            tally["accepted"],
            tally["already"],
            tally["rejected"],
            stale=tally["stale"],
            failed=tally["failed"],
        )
        self._show_staged_result(line, [])
        self._staged_counts = payload.get("summary") or self._staged_counts
        self._render_staged_button(self._staged_counts)
        self._render_staged(payload)
        self.run_light("staged_counts")

    def _finish_clear_staged_rejections(self, _purpose: str, _rid: int, data: object) -> None:
        payload = data if isinstance(data, dict) else {}
        cleared = int(payload.get("cleared") or 0)
        self._staged_status(
            f"已忘记 {cleared} 条拒绝记录：下次吸收会重新提议它们。" if cleared else "没有拒绝记录。"
        )
        self._render_staged(payload)
        self.run_light("staged_counts")

    def _staged_after_accept(self) -> None:
        """Bring the rest of the window up to date after live rows changed.

        Accepted facets, a new category or accepted content all show up outside this dialog, so the
        same refresh the proposals dialog performs after an accept is right here too. It also
        re-reads the document view, which is where a section topic or a label becomes visible.
        """
        self.refresh_all()
        document = getattr(self, "_current_document", None) or {}
        if document.get("id"):
            self._submit("document_facets", "document_facets", document_id=int(document["id"]))

    # ------------------------------------------------------------------ helpers

    def _staged_tally_value(self) -> dict:
        tally = getattr(self, "_staged_tally", None)
        if not isinstance(tally, dict):
            tally = {"accepted": 0, "already": 0, "stale": 0, "rejected": 0, "failed": 0}
            self._staged_tally = tally
        return tally

    @staticmethod
    def staged_result_line(
        accepted: int,
        skipped: int,
        rejected: int,
        *,
        stale: int = 0,
        failed: int = 0,
    ) -> str:
        """The one-line outcome: accepted / skipped because present / rejected.

        ``skipped`` is precisely the ``already_present`` items the server classified as no-ops;
        stale targets are reported separately (they are a different failure: the document changed),
        and so are items that could not be applied at all.
        """
        line = f"已接受 {int(accepted)} 项，跳过 {int(skipped)} 项（已存在），拒绝 {int(rejected)} 项"
        if stale:
            line += f"，已过期 {int(stale)} 项"
        if failed:
            line += f"，失败 {int(failed)} 项"
        return line

    @staticmethod
    def staged_counts_text(summary: dict) -> str:
        """The header's counts, grouped by kind, plus what happened to earlier refusals."""
        summary = summary if isinstance(summary, dict) else {}
        pending = summary.get("pending") or {}
        parts = [
            f"{KIND_LABELS.get(str(kind), str(kind))} {int(count)}"
            for kind, count in pending.items()
            if int(count or 0)
        ]
        total = int(summary.get("total") or 0)
        if total:
            text = f"待确认 {total} 项"
            if parts:
                text += "：" + " · ".join(parts)
        else:
            text = STAGED_NO_PENDING
        rejected = int(summary.get("rejected") or 0)
        if rejected:
            text += f"；已拒绝 {rejected} 项（不会再提议，可「重新考虑」）"
        return text

    def _staged_status(self, message: str) -> None:
        label = getattr(self, "staged_hint_label", None)
        if label is not None:
            label.setText(message)
        self.statusBar().showMessage(message, 8000)

    def _show_staged_result(self, line: str, failures: list[str]) -> None:
        label = getattr(self, "staged_result_label", None)
        if label is not None:
            text = line
            if failures:
                text += "\n未应用：" + "；".join(failures[:5])
            label.setText(text)
        self.statusBar().showMessage(line, 10000)

    def _render_staged_button(self, summary: dict) -> None:
        """Keep the queue dialog's entry point honest about how much is waiting."""
        button = getattr(self, "staged_button", None)
        if button is None:
            return
        total = int((summary or {}).get("total") or 0)
        button.setText(f"待审核变更 ({total})" if total else "待审核变更")

    def _staged_selected_ids(self) -> list[int]:
        tree = getattr(self, "staged_tree", None)
        if tree is None:
            return []
        ids: list[int] = []

        def visit(item: QTreeWidgetItem) -> None:
            if str(item.data(0, ROLE_KIND) or "") == "item":
                if item.checkState(0) == Qt.CheckState.Checked:
                    ids.append(int(item.data(0, ROLE_ID) or 0))
            for index in range(item.childCount()):
                visit(item.child(index))

        for index in range(tree.topLevelItemCount()):
            visit(tree.topLevelItem(index))
        return ids

    def _set_staged_checks(self, checked: bool) -> None:
        """全选 / 全不选: only pending items have a checkbox, so only those move."""
        tree = getattr(self, "staged_tree", None)
        if tree is None:
            return
        state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked

        def visit(item: QTreeWidgetItem) -> None:
            if str(item.data(0, ROLE_KIND) or "") == "item":
                if bool(item.data(0, ROLE_ID + 1)):
                    item.setCheckState(0, state)
            for index in range(item.childCount()):
                visit(item.child(index))

        for index in range(tree.topLevelItemCount()):
            visit(tree.topLevelItem(index))

    # ------------------------------------------------------------------ dialog

    def _build_staged_dialog(self) -> None:
        dialog = QDialog(self)
        dialog.setWindowTitle(STAGED_TITLE)
        dialog.resize(1080, 660)
        dialog.setMinimumSize(860, 520)
        dialog.setObjectName("stagedDialog")

        self.staged_header_label = QLabel("查询中…")
        self.staged_header_label.setObjectName("subtitle")
        self.staged_header_label.setWordWrap(True)
        self.staged_hint_label = QLabel(STAGED_RULE)
        self.staged_hint_label.setObjectName("subtitleSmall")
        self.staged_hint_label.setWordWrap(True)

        self.staged_tree = QTreeWidget()
        self.staged_tree.setObjectName("stagedTree")
        self.staged_tree.setHeaderLabels(["待确认的变更", "位置", "分数", "状态"])
        self.staged_tree.setRootIsDecorated(True)
        self.staged_tree.setColumnWidth(0, _ITEM_COLUMN_WIDTHS[0])
        self.staged_tree.setColumnWidth(1, _ITEM_COLUMN_WIDTHS[1])
        self.staged_tree.setColumnWidth(2, _ITEM_COLUMN_WIDTHS[2])
        self.staged_tree.setColumnWidth(3, _ITEM_COLUMN_WIDTHS[3])

        self.staged_result_label = QLabel("")
        self.staged_result_label.setObjectName("subtitleSmall")
        self.staged_result_label.setWordWrap(True)

        self.staged_select_all_button = QPushButton("全选")
        self.staged_select_all_button.clicked.connect(lambda: self._set_staged_checks(True))
        self.staged_select_none_button = QPushButton("全不选")
        self.staged_select_none_button.clicked.connect(lambda: self._set_staged_checks(False))
        self.staged_accept_button = QPushButton("接受所选")
        self.staged_accept_button.setObjectName("primaryButton")
        self.staged_accept_button.setToolTip(
            "只写入勾选的条目：一个条目写一条抽取；「新分类」会创建（或复用）分类并把这篇文章归进去；\n"
            "「正文补充」仍然走变更提案的审阅流程。"
        )
        self.staged_accept_button.clicked.connect(self.staged_accept_selected)
        self.staged_reject_button = QPushButton("拒绝所选")
        self.staged_reject_button.setToolTip("什么都不写；这些条目会被记住，下一次吸收不会再次提议。")
        self.staged_reject_button.clicked.connect(self.staged_reject_selected)
        reconsider = QPushButton("重新考虑已拒绝")
        reconsider.setToolTip("忘记所有拒绝记录；被拒绝过的条目可以再次被吸收提议。")
        reconsider.clicked.connect(self.staged_clear_rejections)
        refresh = QPushButton("刷新")
        refresh.clicked.connect(lambda: self.run_light("staged_changes", states=["pending"]))
        close = QPushButton("关闭")
        close.clicked.connect(dialog.close)

        actions = QHBoxLayout()
        for widget in (
            self.staged_select_all_button,
            self.staged_select_none_button,
            self.staged_accept_button,
            self.staged_reject_button,
            reconsider,
        ):
            actions.addWidget(widget)
        actions.addStretch()
        actions.addWidget(refresh)
        actions.addWidget(close)

        note = QLabel(
            "接受后才会写入；拒绝的不会再次出现。"
            "这里没有「自动接受」：智能体产出的每一条都经过你这一次决定。"
        )
        note.setObjectName("subtitle")
        note.setWordWrap(True)

        layout = QVBoxLayout(dialog)
        layout.addWidget(self.staged_header_label)
        layout.addWidget(self.staged_hint_label)
        layout.addWidget(self.staged_tree, 1)
        layout.addWidget(self.staged_result_label)
        layout.addWidget(note)
        layout.addLayout(actions)

        self.staged_dialog = dialog
        self._refresh_staged_buttons()

    def _render_staged(self, payload: dict) -> None:
        """Draw document → field → item from one ``staged_changes`` reply."""
        payload = payload if isinstance(payload, dict) else {}
        items = list(payload.get("items") or [])
        summary = payload.get("summary") or {}
        header = getattr(self, "staged_header_label", None)
        if header is not None:
            header.setText(self.staged_counts_text(summary))
        tree = getattr(self, "staged_tree", None)
        if tree is None:
            return

        tree.blockSignals(True)
        tree.clear()
        if not items:
            empty = QTreeWidgetItem([STAGED_EMPTY])
            empty.setData(0, ROLE_KIND, "empty")
            empty.setFlags(empty.flags() & ~Qt.ItemFlag.ItemIsSelectable)
            tree.addTopLevelItem(empty)
            tree.blockSignals(False)
            self._refresh_staged_buttons()
            return

        groups = payload.get("groups") or []
        if not groups:
            # Older/partial replies: group client-side with the same document → kind rule.
            groups = self._group_staged_items(items)
        for document in groups:
            document_item = QTreeWidgetItem(
                [
                    str(document.get("title") or document.get("rel_path") or "（无标题）"),
                    str(document.get("rel_path") or ""),
                    "",
                    "",
                ]
            )
            document_item.setData(0, ROLE_KIND, "document")
            document_item.setFlags(document_item.flags() & ~Qt.ItemFlag.ItemIsSelectable)
            document_item.setToolTip(1, str(document.get("rel_path") or ""))
            tree.addTopLevelItem(document_item)
            document_item.setExpanded(True)
            for field in document.get("fields") or []:
                field_items = list(field.get("items") or [])
                kind = str(field.get("kind") or "")
                kind_label = str(
                    field.get("kind_label") or KIND_LABELS.get(kind, kind)
                )
                field_item = QTreeWidgetItem(
                    [f"{kind_label}  ({len(field_items)})", "", "", ""]
                )
                field_item.setData(0, ROLE_KIND, "field")
                field_item.setFlags(field_item.flags() & ~Qt.ItemFlag.ItemIsSelectable)
                document_item.addChild(field_item)
                field_item.setExpanded(True)
                for entry in field_items:
                    item_row = self._staged_item_row(entry)
                    field_item.addChild(item_row)
                    # The 出处 chip is a widget, not a text column: it has to be clickable while
                    # the review is still open. The heading text stays in the item as a fallback
                    # (tooltips/searching), the widget covers the cell visually.
                    chip = getattr(item_row, "_source_chip", None)
                    if chip is not None:
                        tree.setItemWidget(item_row, 1, chip)
        tree.blockSignals(False)
        self._refresh_staged_buttons()

    def _staged_item_row(self, entry: dict) -> QTreeWidgetItem:
        kind = str(entry.get("kind") or "")
        value = str(entry.get("value") or "")
        display = self._staged_typed_text(entry)
        marker = str(entry.get("marker") or "+")
        state = str(entry.get("state") or "pending")
        score = float(entry.get("score") or 0.0)
        row = QTreeWidgetItem(
            [
                f"{marker} {display}",
                str(entry.get("heading_path") or entry.get("dimension") or ""),
                f"{score:.2f}",
                str(entry.get("state_label") or STATE_LABELS.get(state, state)),
            ]
        )
        row.setData(0, ROLE_KIND, "item")
        row.setData(0, ROLE_ID, int(entry.get("id") or 0))
        # ROLE_ID + 1 is the "selectable" flag: only a pending item may be decided, so only it
        # gets a checkbox (and it starts unchecked - the user has to look before accepting).
        row.setData(0, ROLE_ID + 1, bool(entry.get("selectable")))
        if entry.get("selectable"):
            row.setFlags(row.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            row.setCheckState(0, Qt.CheckState.Unchecked)
        else:
            row.setFlags(row.flags() & ~Qt.ItemFlag.ItemIsUserCheckable)
        if entry.get("before"):
            row.setToolTip(0, f"{value}\n原：{entry['before']}")
        elif kind == "new_label":
            row.setToolTip(0, f"新分类：{value}")
        elif kind == "suggestion":
            payload = entry.get("payload") or {}
            parts = [f"优化建议：{value}"]
            for label, key in (("说明", "detail"), ("依据", "evidence"), ("预期", "expected_effect")):
                text = str(payload.get(key) or "").strip()
                if text:
                    parts.append(f"{label}：{text}")
            row.setToolTip(0, "\n".join(parts))
        else:
            row.setToolTip(0, str(value))
        # 出处: clicking this opens the document at that chunk *without closing the review*: the
        # dialog is non-modal and the preview behind it is the surface that moves.
        chip = self._staged_source_chip(entry)
        if chip is not None:
            row._source_chip = chip          # type: ignore[attr-defined]
        row.setToolTip(1, str(entry.get("heading_path") or ""))
        return row

    @staticmethod
    def _staged_typed_text(entry: dict) -> str:
        """Render each kind as what it will become, not as a bare value.

        An entity is a *new entity* (「+ 实体 名称」), a label/new category is a *filing decision*
        (「+ 分类 名称」); a tag/topic/summary is the value itself, because the field group above it
        already names the kind and the row's score column carries its confidence. ``content`` keeps
        its diff-style 「提案 #N」 wording: it is a body rewrite, not a facet.
        """
        kind = str(entry.get("kind") or "")
        value = str(entry.get("value") or "")
        if kind == "content":
            return f"提案 #{value}" if value else value
        if kind == "entity":
            return f"实体 {value}" if value else "实体"
        if kind in ("label", "new_label"):
            return f"分类 {value}" if value else "分类"
        if kind == "suggestion":
            return f"优化建议 {value}" if value else "优化建议"
        return value

    def _staged_source_chip(self, entry: dict):
        """The 出处 chip for one staged row, or ``None`` when there is nothing to point at.

        ``state == "stale"`` is the server's own verdict that the target chunk is gone (the
        document was re-imported underneath the batch), so the chip is muted and disabled instead
        of offering a jump that can only fail.
        """
        maker = getattr(self, "_make_source_chip", None)
        if not callable(maker):
            return None
        document_id = int(entry.get("document_id") or 0)
        if document_id <= 0:
            return None
        stale = str(entry.get("state") or "") == "stale"
        heading_path = str(entry.get("heading_path") or "")
        return maker(
            chunk_id=int(entry.get("chunk_id") or 0),
            heading_path=heading_path,
            ordinal=None,
            stale=stale,
            tooltip=f"在预览中打开这篇文档的这一节：{heading_path}" if heading_path else "在预览中打开这篇文档。",
            document_id=document_id,
        )

    @staticmethod
    def _group_staged_items(items: list[dict]) -> list[dict]:
        """Client-side fallback grouping, identical in shape to the server's ``groups``."""
        documents: dict[int, dict] = {}
        for item in items:
            document = documents.setdefault(
                int(item.get("document_id") or 0),
                {
                    "document_id": int(item.get("document_id") or 0),
                    "title": str(item.get("document_title") or item.get("rel_path") or ""),
                    "rel_path": str(item.get("rel_path") or ""),
                    "fields": [],
                },
            )
            field = next(
                (entry for entry in document["fields"] if entry["kind"] == item.get("kind")),
                None,
            )
            if field is None:
                field = {
                    "kind": str(item.get("kind") or ""),
                    "kind_label": str(
                        item.get("kind_label")
                        or KIND_LABELS.get(str(item.get("kind")), str(item.get("kind")))
                    ),
                    "items": [],
                }
                document["fields"].append(field)
            field["items"].append(item)
        return list(documents.values())

    def _refresh_staged_buttons(self) -> None:
        """Accept/reject are meaningful only while some *pending* item is on screen."""
        tree = getattr(self, "staged_tree", None)
        selectable = 0

        def visit(item: QTreeWidgetItem) -> None:
            nonlocal selectable
            if str(item.data(0, ROLE_KIND) or "") == "item" and bool(item.data(0, ROLE_ID + 1)):
                selectable += 1
            for index in range(item.childCount()):
                visit(item.child(index))

        if tree is not None:
            for index in range(tree.topLevelItemCount()):
                visit(tree.topLevelItem(index))
        enabled = selectable > 0
        for name in (
            "staged_accept_button",
            "staged_reject_button",
            "staged_select_all_button",
            "staged_select_none_button",
        ):
            button = getattr(self, name, None)
            if button is not None:
                button.setEnabled(enabled)
