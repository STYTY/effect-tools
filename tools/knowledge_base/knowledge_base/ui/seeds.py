"""Seed examples for a category.

Seeds are the A layer's only input: filing suggestions are a similarity comparison between a
document and the examples the user wrote for each category, so this is the one place where the user
teaches the classifier anything.
"""

from __future__ import annotations

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QPushButton,
    QVBoxLayout,
)

from knowledge_base.ui.constants import ROLE_ID, ROLE_KIND


class SeedsMixin:
    """Right-click actions on a category: add, manage and count seed examples."""

    # ------------------------------------------------------------------ seeds

    def _tree_context_menu(self, point) -> None:
        """Per-category actions: seed examples, manage them, or analyse just this subtree."""
        item = self.tree.itemAt(point)
        if item is None:
            return
        kind = str(item.data(0, ROLE_KIND) or "all")
        if kind not in ("collection", "tag"):
            return
        self.tree.setCurrentItem(item)
        collection_id = item.data(0, ROLE_ID)
        menu = QMenu(self)
        # Qt hides menu tooltips unless asked; without this the hover text below never renders.
        menu.setToolTipsVisible(True)
        # Hover text on the menu entries, not just the buttons: 「种子」 is jargon, and this menu is
        # the only place it appears - the explanation has to be attached to the thing being named.
        seed_term = "种子：这个分类的示例文本。归档建议就是文档与这些示例的相似度比较结果。"
        if kind == "collection":
            menu.addAction("添加种子文本…", lambda: self._add_seed(collection_id)).setToolTip(
                seed_term + "\n一行一条，每类 2–5 条即可，写得越像你库里的说法效果越好。"
            )
            description_action = menu.addAction("分类说明…", lambda: self._edit_description(collection_id))
            description_action.setToolTip(
                "写一句话说明这个分类收什么，例如「本类收：部署步骤、回滚流程、值班手册」。\n"
                "它和种子一样参与归档建议的打分——所以**一个新分类、还没有种子时**，"
                "光写说明也能立刻得到像样的建议。"
            )
            menu.addAction("管理种子…", lambda: self._manage_seeds(collection_id)).setToolTip(
                "查看与删除这个分类已有的种子文本和分类说明"
                "（删除后下次「智能梳理」会用剩下的重新打分）。"
            )
            menu.addSeparator()
        menu.addAction(
            "只梳理此范围",
            lambda: self.run_heavy("analyze", collection_id=collection_id, use_agent=True),
        ).setToolTip("只对当前分类（含子分类）里的文档做抽取与归档建议。")
        menu.exec(self.tree.viewport().mapToGlobal(point))

    def _edit_description(self, collection_id) -> None:
        """Open the description editor once the current text is known.

        The current text lives in the backend, so the request goes first and the dialog opens from
        :meth:`_render_seeds` when the reply arrives - otherwise the box would always start blank
        and an existing description would look like it never existed.
        """
        self._pending_description_edit = int(collection_id)
        self._submit("list_seeds", "list_seeds", collection_id=int(collection_id))

    def _open_description_dialog(self, collection_id, current: str) -> None:
        text, accepted = QInputDialog.getMultiLineText(
            self,
            "分类说明",
            "一句话说明这个分类收什么（不是举例，是「本类收：…」）：\n"
            "它和种子文本一样参与归档建议的打分。新分类还没有种子时，光写说明也能得到建议。",
            current or "",
        )
        if not accepted:
            return
        self.run_light(
            "set_collection_description", collection_id=int(collection_id), text=text.strip()
        )
        self.statusBar().showMessage(
            "分类说明已保存；点「智能梳理」后会用它重新打分。", 8000
        )
        QTimer.singleShot(300, lambda: self.run_light("seed_counts"))

    def _add_seed(self, collection_id) -> None:
        text, accepted = QInputDialog.getMultiLineText(
            self,
            "添加种子文本",
            "给这个分类几条示例（每行一条）。分类建议就是用它们与文档做相似度比较得出的：\n"
            "写得越像你库里文档的说法，效果越好。",
            "",
        )
        if not accepted or not text.strip():
            return
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        for line in lines:
            self.run_light("add_seed", collection_id=int(collection_id), text=line)
        self.statusBar().showMessage(f"已添加 {len(lines)} 条种子", 6000)
        QTimer.singleShot(300, lambda: self.run_light("seed_counts"))

    def _manage_seeds(self, collection_id) -> None:
        dialog = QDialog(self)
        dialog.setWindowTitle("管理种子")
        dialog.resize(620, 420)
        listing = QListWidget()
        self._submit("list_seeds", "list_seeds", collection_id=int(collection_id))
        for row in self._seed_rows.get(int(collection_id), []):
            if str(row.get("kind") or "") == "description":
                item = QListWidgetItem("【分类说明】" + row["text"])
                item.setToolTip("分类说明：这一句会作为原型文本参与归档建议的打分。")
            else:
                item = QListWidgetItem(row["text"])
            item.setData(ROLE_ID, row["id"])
            listing.addItem(item)
        hint = QLabel("删除后下次「智能梳理」会用剩下的种子与说明重新打分。")
        hint.setObjectName("subtitle")
        remove = QPushButton("删除所选")
        close = QPushButton("关闭")
        close.clicked.connect(dialog.close)

        def delete_selected() -> None:
            for item in listing.selectedItems():
                self.run_light("remove_seed", seed_id=int(item.data(ROLE_ID)))
            listing.clearSelection()
            QTimer.singleShot(300, lambda: (self.run_light("seed_counts"), dialog.close()))

        remove.clicked.connect(delete_selected)
        buttons = QHBoxLayout()
        buttons.addWidget(remove)
        buttons.addStretch()
        buttons.addWidget(close)
        layout = QVBoxLayout(dialog)
        layout.addWidget(hint)
        layout.addWidget(listing, 1)
        layout.addLayout(buttons)
        dialog.show()

    def _render_seed_counts(self, payload: dict) -> None:
        descriptions = {
            int(key): int(value) for key, value in (payload or {}).get("descriptions", {}).items()
        }
        totals = {int(key): int(value) for key, value in (payload or {}).get("seeds", {}).items()}
        # A description is one row in the same table; the tree labels samples and descriptions
        # separately, so subtract it rather than showing "种子1" for a category with no samples.
        self._seed_counts = {
            identity: max(total - descriptions.get(identity, 0), 0)
            for identity, total in totals.items()
        }
        self._description_counts = descriptions
        self._schedule_tree_render()

    def _render_seeds(self, payload: dict) -> None:
        rows = (payload or {}).get("seeds") or []
        collection_id = int(payload.get("collection_id") or 0)
        self._seed_rows[collection_id] = rows
        self._descriptions[collection_id] = next(
            (str(row["text"]) for row in rows if str(row.get("kind") or "") == "description"), ""
        )
        pending = getattr(self, "_pending_description_edit", None)
        if pending is not None and int(pending) == collection_id:
            self._pending_description_edit = None
            self._open_description_dialog(collection_id, self._descriptions[collection_id])
