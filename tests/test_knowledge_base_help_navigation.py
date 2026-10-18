"""Tests for the help dialog's navigation tree.

The flat jump combo box was replaced by a two-level table of contents: one top-level item per
section and one child per ``##``/``###`` heading in that section's Markdown. These tests pin the
parts that can silently drift:

* the tree's shape against the help data, with the headings parsed independently of the widget;
* selection scrolling the content pane (a section start and a subheading);
* the filter box narrowing the tree and clearing restoring it;
* the hidden ``help_jump`` compatibility shim still exposing a ``QComboBox``-shaped API;
* the snippet cards and byte-exact copy payloads surviving the layout change.

Qt runs offscreen (``tests/conftest.py`` sets ``QT_QPA_PLATFORM``); no model is loaded.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "knowledge_base"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from knowledge_base import help as help_module  # noqa: E402

pytest.importorskip("PySide6")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication, QWidget  # noqa: E402

from knowledge_base.ui.help import HelpMixin  # noqa: E402

#: ``##`` or ``###`` at the start of a line, up to three spaces of indentation.
_HEADING = re.compile(r"^ {0,3}(#{2,3})[ \t]+(.+?)[ \t]*$")


def _subheadings(body: str) -> list[str]:
    """The ``##``/``###`` headings in one section body, ignoring fenced code.

    Written independently of the widget's own parser (which goes through
    :func:`knowledge_base.help.section_parts`): a test that imported the UI helper could agree
    with a wrong widget. This is the plain Markdown reading of the source.
    """
    headings: list[str] = []
    fence: str | None = None
    for line in body.splitlines():
        stripped = line.lstrip()
        if fence is None:
            if stripped.startswith("```") or stripped.startswith("~~~"):
                fence = stripped[:3]
                continue
            match = _HEADING.match(line)
            if match is not None:
                # Closing hashes are syntax only when whitespace separates them from the title.
                headings.append(re.sub(r"[ \t]+#+[ \t]*$", "", match.group(2)).strip())
        elif stripped.startswith(fence):
            fence = None
    return headings


def _fenced_blocks(markdown: str) -> list[tuple[str, str]]:
    """``(language, code)`` for every fenced block, read without the UI's parser."""
    blocks: list[tuple[str, str]] = []
    lines = markdown.splitlines()
    index = 0
    while index < len(lines):
        stripped = lines[index].lstrip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            marker = stripped[:3]
            info = stripped[3:].strip()
            code: list[str] = []
            cursor = index + 1
            while cursor < len(lines) and not lines[cursor].lstrip().startswith(marker):
                code.append(lines[cursor])
                cursor += 1
            blocks.append((info.split()[0] if info else "text", "\n".join(code)))
            index = cursor + 1
        else:
            index += 1
    return blocks


def _visible_top(tree) -> list:
    return [
        tree.topLevelItem(index)
        for index in range(tree.topLevelItemCount())
        if not tree.topLevelItem(index).isHidden()
    ]


def _visible_children(item) -> list:
    return [item.child(index) for index in range(item.childCount()) if not item.child(index).isHidden()]


class _Host(QWidget, HelpMixin):
    """The minimal window :meth:`HelpMixin.open_help` needs, without the worker process."""

    def __init__(self) -> None:
        super().__init__()
        self.help_dialog = None
        self.help_browser = None
        self.help_jump = None


@pytest.fixture(scope="module")
def host() -> _Host:
    app = QApplication.instance() or QApplication([])
    window = _Host()
    window.open_help()
    app.processEvents()
    yield window
    window.help_dialog.close()
    window.close()
    app.processEvents()


def test_tree_has_one_top_level_item_per_section(host: _Host) -> None:
    tree = host.help_tree
    titles = help_module.section_titles()
    assert tree.topLevelItemCount() == len(titles), (
        f"{tree.topLevelItemCount()} top-level items for {len(titles)} sections"
    )
    assert [tree.topLevelItem(index).text(0) for index in range(tree.topLevelItemCount())] == titles
    # A table of contents, not another dropdown: one hidden-header column, split off the content.
    assert tree.columnCount() == 1
    assert tree.isHeaderHidden()
    assert host.help_splitter.indexOf(host.help_nav) == 0
    assert host.help_splitter.indexOf(host.help_browser) == 1


def test_children_match_each_sections_subheadings(host: _Host) -> None:
    tree = host.help_tree
    expected = [_subheadings(body) for _title, body in help_module.SECTIONS]
    actual = [
        [
            tree.topLevelItem(index).child(child).text(0)
            for child in range(tree.topLevelItem(index).childCount())
        ]
        for index in range(tree.topLevelItemCount())
    ]
    assert actual == expected
    assert sum(len(headings) for headings in expected) > 0, "the help must have subheadings to test"


def test_selecting_a_section_moves_the_content_pane(host: _Host) -> None:
    app = QApplication.instance()
    tree, browser = host.help_tree, host.help_browser
    host.help_filter.clear()
    app.processEvents()

    tree.setCurrentItem(tree.topLevelItem(0))
    app.processEvents()
    start = browser.verticalScrollBar().value()

    last = tree.topLevelItemCount() - 1
    tree.setCurrentItem(tree.topLevelItem(last))
    app.processEvents()
    assert browser.verticalScrollBar().value() > start, "selecting a section did not scroll the page"
    # Selecting through the tree also moves the mirror cursor the verifiers read.
    assert browser.textCursor().position() > 0


def test_selecting_a_subheading_scrolls_within_its_section(host: _Host) -> None:
    app = QApplication.instance()
    tree, browser = host.help_tree, host.help_browser
    host.help_filter.clear()
    app.processEvents()

    section = tree.topLevelItem(0)
    assert section.childCount() >= 2, "the first section should have subheadings to navigate"
    tree.setCurrentItem(section)
    app.processEvents()
    section_cursor = browser.textCursor().position()
    section_scroll = browser.verticalScrollBar().value()

    tree.setCurrentItem(section.child(1))
    app.processEvents()
    assert browser.textCursor().position() > section_cursor, "the cursor stayed at the section start"
    assert browser.verticalScrollBar().value() > section_scroll, "the page did not scroll to the heading"


def test_filter_narrows_by_heading_and_section_and_clearing_restores(host: _Host) -> None:
    app = QApplication.instance()
    tree, filter_box = host.help_tree, host.help_filter
    assert filter_box.placeholderText() == "筛选章节"

    filter_box.clear()
    app.processEvents()
    all_sections = tree.topLevelItemCount()
    all_headings = sum(tree.topLevelItem(index).childCount() for index in range(all_sections))

    # A heading-only match shows exactly its section and exactly the matching heading.
    filter_box.setText("安装后自查三件事")
    app.processEvents()
    top = _visible_top(tree)
    assert len(top) == 1, [item.text(0) for item in top]
    assert top[0].text(0).startswith("安装、提权")
    assert [child.text(0) for child in _visible_children(top[0])] == ["安装后自查三件事"]

    # Matching is case-insensitive and also covers section titles.
    filter_box.setText("opencode")
    app.processEvents()
    top = _visible_top(tree)
    assert len(top) == 1, [item.text(0) for item in top]
    assert "OpenCode" in top[0].text(0)

    # Clearing restores every section and every child.
    filter_box.clear()
    app.processEvents()
    assert [item.text(0) for item in _visible_top(tree)] == [
        tree.topLevelItem(index).text(0) for index in range(all_sections)
    ]
    visible_headings = sum(
        len(_visible_children(tree.topLevelItem(index))) for index in range(all_sections)
    )
    assert visible_headings == all_headings


def test_keyboard_filter_enter_and_arrows(host: _Host) -> None:
    app = QApplication.instance()
    tree, filter_box, browser = host.help_tree, host.help_filter, host.help_browser

    filter_box.clear()
    filter_box.setText("安装、提权与")  # a section title: shows the section and all its headings
    app.processEvents()
    filter_box.setFocus()
    app.processEvents()

    QTest.keyClick(filter_box, Qt.Key.Key_Return)
    app.processEvents()
    assert tree.hasFocus(), "Enter in the filter should hand focus to the tree"
    current = tree.currentItem()
    assert current is not None and current.text(0).startswith("安装、提权")
    section_cursor = browser.textCursor().position()

    # Down in the tree moves to the first heading and scrolls there.
    QTest.keyClick(tree, Qt.Key.Key_Down)
    app.processEvents()
    current = tree.currentItem()
    assert current is not None and current.parent() is not None, "Down did not select a child"
    assert browser.textCursor().position() > section_cursor

    # Up walks back to the section.
    QTest.keyClick(tree, Qt.Key.Key_Up)
    app.processEvents()
    current = tree.currentItem()
    assert current is not None and current.parent() is None
    assert current.text(0).startswith("安装、提权")

    filter_box.clear()
    app.processEvents()


def test_hidden_jump_combo_still_selects_the_same_section_as_the_tree(host: _Host) -> None:
    """The verifier-facing ``help_jump`` API survives the tree: count and index selection."""
    app = QApplication.instance()
    tree, jump, browser = host.help_tree, host.help_jump, host.help_browser
    titles = help_module.section_titles()
    assert jump.count() == len(titles)
    assert [jump.itemText(index) for index in range(jump.count())] == titles

    host.help_filter.clear()
    app.processEvents()
    index = 9
    tree.setCurrentItem(tree.topLevelItem(index))
    app.processEvents()
    from_tree_cursor = browser.textCursor().position()
    from_tree_scroll = browser.verticalScrollBar().value()

    # Bounce through another section, then select the same one through the combo.
    jump.setCurrentIndex(0)
    app.processEvents()
    jump.setCurrentIndex(index)
    app.processEvents()

    assert jump.currentIndex() == index
    assert browser.textCursor().position() == from_tree_cursor
    assert browser.verticalScrollBar().value() == from_tree_scroll
    # And the tree follows the combo, so both navigators agree.
    current = tree.currentItem()
    assert current is not None and current.parent() is None
    assert tree.indexOfTopLevelItem(current) == index


def test_snippet_cards_and_copy_still_match_the_fenced_blocks(host: _Host) -> None:
    app = QApplication.instance()
    expected = _fenced_blocks(help_module.full_markdown())
    cards = host.help_browser.snippet_cards
    assert len(cards) == len(expected), f"{len(cards)} cards for {len(expected)} fenced blocks"
    for card, (_language, code) in zip(cards, expected):
        assert card.code() == code

    _language, code = expected[2]
    cards[2].copy_button.click()
    app.processEvents()
    assert QApplication.clipboard().text() == code


if __name__ == "__main__":
    # ``run-verified.ps1 -Script <this file>`` runs the file directly with Python. Make that execute
    # this module's tests serially (no xdist workers, so the wrapper's leftover sweep stays empty)
    # instead of defining the tests and exiting 0 without running one.
    raise SystemExit(pytest.main([__file__, "-q", "--no-header", "-n0"]))
