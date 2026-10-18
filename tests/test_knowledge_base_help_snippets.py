"""Tests for the help dialog's per-snippet copy cards.

The help dialog no longer renders fenced blocks inside one ``QTextBrowser``: each block is a card
with its own button in the top-right corner. Two things can silently drift, so they are pinned
here:

* the number of rendered cards versus the fenced blocks in ``help.full_markdown()``;
* the clipboard payload versus the source block - byte for byte, including ``&``, ``<`` and quotes.

The jump list and the "every section carries an example" rule are kept from the earlier help tests
because the same dialog still has to serve the headless verifiers.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "knowledge_base"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from knowledge_base import help as help_module  # noqa: E402

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication, QWidget  # noqa: E402

from knowledge_base.ui.help import HelpMixin  # noqa: E402


def _fenced_blocks(markdown: str) -> list[tuple[str, str]]:
    """Extract ``(language, code)`` for every fenced block in ``markdown``.

    Deliberately written independently of :func:`knowledge_base.help.section_parts`: the UI uses
    that parser, so a test that imported it could agree with the UI while both were wrong. The scan
    below is the plain Markdown reading of the source.
    """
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


class _Host(QWidget, HelpMixin):
    """The minimal window :class:`HelpMixin.open_help` needs, without the worker process."""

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


def test_one_card_per_fenced_block(host: _Host) -> None:
    expected = _fenced_blocks(help_module.full_markdown())
    cards = host.help_browser.snippet_cards
    assert len(cards) == len(expected), (
        f"{len(cards)} cards for {len(expected)} fenced blocks in full_markdown()"
    )
    for card, (_language, code) in zip(cards, expected):
        assert card.code() == code
        assert card.copy_button is not None
        assert not card.code().lstrip().startswith("```"), "the fence must not be copied"


def test_each_copy_button_copies_its_block_byte_exactly(host: _Host) -> None:
    app = QApplication.instance()
    expected = _fenced_blocks(help_module.full_markdown())
    for card, (_language, code) in zip(host.help_browser.snippet_cards, expected):
        card.copy_button.click()
        app.processEvents()
        assert QApplication.clipboard().text() == code


def test_snippets_exercise_ampersand_angle_brackets_and_quotes() -> None:
    joined = "\n".join(code for _language, code in _fenced_blocks(help_module.full_markdown()))
    assert "&" in joined, "at least one snippet must carry an ampersand (a URL query)"
    assert "<" in joined, "at least one snippet must carry an angle bracket (a token placeholder)"
    assert '"' in joined, "at least one snippet must carry double quotes (shell quoting)"
    assert "?q=回滚&mode=hybrid" in joined
    assert "Bearer <token>" in joined


def test_third_snippet_copy_and_feedback(host: _Host) -> None:
    app = QApplication.instance()
    third = host.help_browser.snippet_cards[2]
    expected = _fenced_blocks(help_module.full_markdown())[2][1]
    third.copy_button.click()
    app.processEvents()
    assert QApplication.clipboard().text() == expected
    assert third.copy_button.text() == "已复制"
    third.restore_label()
    assert third.copy_button.text() == "复制"


def test_jump_list_has_one_entry_per_section(host: _Host) -> None:
    titles = help_module.section_titles()
    jump = host.help_jump
    assert jump.count() == len(titles), f"{jump.count()} entries for {len(titles)} sections"
    assert [jump.itemText(index) for index in range(jump.count())] == titles
    jump.setCurrentIndex(9)
    QApplication.instance().processEvents()
    assert host.help_browser.textCursor().position() > 0


def test_every_section_still_carries_an_example() -> None:
    without = [
        title
        for title, body in help_module.SECTIONS
        if "```" not in body and body.count("`") < 4
    ]
    assert without == [], f"sections with no example at all: {without}"


def test_api_section_teaches_the_known_surface() -> None:
    text = help_module.full_markdown()
    for needle in (
        "api.json",
        "/v1/whoami",
        "/v1/contract",
        "agent_brief",
        "/v1/search",
        "/v1/documents",
        "/v1/facets",
        "Authorization: Bearer",
        "KB_API_TOKEN",
        "result.json",
        "待审核变更",
        "501",
        "智能体访问",
        "1 小时",
        "永不过期",
    ):
        assert needle in text, f"the help never mentions {needle!r}"
