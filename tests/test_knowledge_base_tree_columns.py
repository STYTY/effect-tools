"""The navigation tree must spend its width on the title, not on an empty annotation column.

A 1344 px window showed ``S7-1500 冗余…`` because column 0 was pinned at 150 px while the
annotation column stretched. These tests pin what fixed it: the title column takes the leftover
width, and the annotation column is sized from the notes that actually exist - hidden when there
are none - with a 112 px cap.
"""

from __future__ import annotations

import os
import pathlib
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "knowledge_base"))

from PySide6.QtGui import QFont  # noqa: E402
from PySide6.QtWidgets import QApplication, QTreeWidget, QTreeWidgetItem  # noqa: E402

from knowledge_base.ui.panels import (  # noqa: E402
    TREE_ANNOTATION_COLUMN_PX,
    configure_tree_columns,
    fit_annotation_column,
)

_APP: QApplication | None = None
#: A title from the screenshot that was elided to ``S7-1500…``: 15 glyphs, ~150 px at 10 pt.
TITLE = "S7-1500 冗余电源配置"


def _app() -> QApplication:
    global _APP
    if _APP is None:
        _APP = QApplication.instance() or QApplication([])
    return _APP


def _tree(width: int) -> QTreeWidget:
    _app()
    tree = QTreeWidget()
    tree.setHeaderHidden(True)
    tree.setColumnCount(2)
    configure_tree_columns(tree)
    tree.resize(width, 320)
    return tree


def _note_item(title: str, note: str) -> QTreeWidgetItem:
    item = QTreeWidgetItem([title, note])
    if note:
        font = QFont()
        font.setPointSizeF(8.0)
        item.setFont(1, font)
    return item


def test_the_title_column_takes_the_panel_width_instead_of_150_px() -> None:
    tree = _tree(320)
    item = _note_item(TITLE, "")
    tree.addTopLevelItem(item)
    fit_annotation_column(tree)
    tree.show()
    _app().processEvents()
    try:
        assert tree.isColumnHidden(1), "an empty annotation column must not reserve width"
        assert tree.columnWidth(0) + tree.columnWidth(1) >= tree.viewport().width() - 2
        # At the 320 px panel the title gets the whole viewport: 200+ px, the number the old
        # 150 px cap made impossible. (No font metrics here: a headless runner may lack a CJK
        # fallback, and the width policy is what this test is about.)
        assert tree.columnWidth(0) >= 200
    finally:
        tree.close()


def test_the_annotation_column_is_sized_from_the_notes_and_capped() -> None:
    tree = _tree(320)
    tree.addTopLevelItem(_note_item(TITLE, "也属于 运维"))
    fit_annotation_column(tree)
    tree.show()
    _app().processEvents()
    try:
        assert not tree.isColumnHidden(1)
        assert 0 < tree.columnWidth(1) <= TREE_ANNOTATION_COLUMN_PX
        assert tree.columnWidth(0) >= 200
    finally:
        tree.close()


def test_a_long_path_note_is_capped_at_the_budget() -> None:
    tree = _tree(320)
    item = _note_item(TITLE, "也属于 运维 / 故障恢复、数据库 / 备份与恢复")
    tree.addTopLevelItem(item)
    width = fit_annotation_column(tree)
    assert width == TREE_ANNOTATION_COLUMN_PX
    # The model keeps the whole note even when the column elides it on screen.
    assert item.text(1) == "也属于 运维 / 故障恢复、数据库 / 备份与恢复"
