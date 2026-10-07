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
            menu.addAction("管理种子…", lambda: self._manage_seeds(collection_id)).setToolTip(
                "查看与删除这个分类已有的种子文本（删除后下次「智能梳理」会用剩下的重新打分）。"
            )
            menu.addSeparator()
        menu.addAction(
            "只梳理此范围",
            lambda: self.run_heavy("analyze", collection_id=collection_id, use_agent=True),
        ).setToolTip("只对当前分类（含子分类）里的文档做抽取与归档建议。")
        menu.exec(self.tree.viewport().mapToGlobal(point))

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
            item = QListWidgetItem(row["text"])
            item.setData(ROLE_ID, row["id"])
            listing.addItem(item)
        hint = QLabel("删除后下次「智能梳理」会用剩下的种子重新打分。")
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
        self._seed_counts = {int(key): int(value) for key, value in (payload or {}).get("seeds", {}).items()}
        self._schedule_tree_render()

    def _render_seeds(self, payload: dict) -> None:
        rows = (payload or {}).get("seeds") or []
        self._seed_rows[int(payload.get("collection_id") or 0)] = rows
