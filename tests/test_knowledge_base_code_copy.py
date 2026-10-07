"""Tests for reading a code block out of the document preview.

The detection rule is font-based (see ``preview._is_code_block``), so every test here hands a real
``QTextDocument`` - built by the real stylesheet and the real Markdown pipeline - to
``code_blocks`` and reads the answer back. That answer is what the 「复制代码」 control, the
status-bar confirmation and the right-click 「复制此代码块」 action all quote, so it is the part
that must not drift. A few tests drive the panel itself, because "the controls are hidden when
there is nothing to copy" is a promise about the widgets, not about the helper.

The CJK in the fixtures is deliberate: a real document is Chinese, and boxes-for-glyphs in the
offscreen environment must not change what is detected or copied.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "knowledge_base"))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from knowledge_base.render import NOTION_STYLESHEET, markdown_to_html  # noqa: E402
from knowledge_base.ui.panels import PanelsMixin  # noqa: E402
from knowledge_base.ui.preview import (  # noqa: E402
    CODE_FONT_FAMILIES,
    CodeBlock,
    PreviewMixin,
    code_blocks,
)
from PySide6.QtGui import QFont, QTextCursor, QTextDocument  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QApplication,
    QLineEdit,
    QStatusBar,
    QVBoxLayout,
    QWidget,
)

TWO_BLOCKS = """# 代码示例

第一段说明文字。

```python
def handler(payload):
    value = payload["a"] & 1
    return value
```

中间一段说明文字。

```js
const x = 1;
```
"""

PYTHON_BODY = 'def handler(payload):\n    value = payload["a"] & 1\n    return value'


def _qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _document(markdown: str) -> QTextDocument:
    """Render exactly the way the reading pane does, so the fonts under test are the real ones."""
    _qapp()
    document = QTextDocument()
    document.setDefaultStyleSheet(NOTION_STYLESHEET)
    document.setDocumentMargin(34)
    document.setHtml(markdown_to_html(markdown))
    return document


# ------------------------------------------------------------------ the detection rule


def test_two_blocks_separated_by_prose_are_found_with_their_text() -> None:
    blocks = code_blocks(_document(TWO_BLOCKS))
    assert [block.index for block in blocks] == [1, 2]
    assert blocks[0].text == PYTHON_BODY
    assert blocks[1].text == "const x = 1;"
    assert blocks[0].first_line == "def handler(payload):"
    assert blocks[0].line_count == 3
    assert blocks[1].start_block > blocks[0].end_block, "blocks must not overlap"
    assert "<span" not in blocks[0].text and "color:" not in blocks[0].text, "no HTML markup"


def test_language_hint_comes_from_the_fence_not_the_html() -> None:
    # Qt drops the class="language-python" markdown-it emits, so the hint is recovered from the
    # Markdown source by matching the fence body.
    blocks = code_blocks(_document(TWO_BLOCKS), TWO_BLOCKS)
    assert [block.language_hint for block in blocks] == ["python", "js"]
    assert blocks[0].label() == "1. python · def handler(payload):"


def test_detection_does_not_need_the_markdown_source() -> None:
    blocks = code_blocks(_document("```\nplain text\n```\n"))
    assert len(blocks) == 1
    assert blocks[0].text == "plain text"
    assert blocks[0].language_hint == ""


def test_document_without_code_blocks_yields_nothing() -> None:
    markdown = "# 只有标题\n\n正文段落，带 `行内代码`，但它不是代码块。\n"
    assert code_blocks(_document(markdown)) == []


def test_consecutive_fences_do_not_merge() -> None:
    markdown = "```python\nfirst()\n```\n```js\nsecond();\n```\n"
    blocks = code_blocks(_document(markdown), markdown)
    assert [block.text for block in blocks] == ["first()", "second();"]
    assert [block.index for block in blocks] == [1, 2]
    assert blocks[0].end_block == blocks[1].start_block, "the two fences are adjacent"


def test_entities_and_a_trailing_newline_round_trip() -> None:
    markdown = '```python\nif a & b:\n    return a < b\n```\n'
    blocks = code_blocks(_document(markdown), markdown)
    assert len(blocks) == 1
    assert blocks[0].text == "if a & b:\n    return a < b"
    assert "&amp;" not in blocks[0].text
    assert "&lt;" not in blocks[0].text
    assert not blocks[0].text.endswith("\n"), "the copied text is the visible code, not the fence"


def test_last_block_of_the_document_has_no_trailing_space_artefact() -> None:
    # markdown_to_html ends with a newline and Qt's HTML importer turns that final newline into one
    # space on the last block -- which is a code block here.
    blocks = code_blocks(_document("正文说明。\n\n```python\nvalue = 1\n```\n"))
    assert [block.text for block in blocks] == ["value = 1"]


def test_whitespace_only_blocks_are_skipped_and_the_rest_renumbered() -> None:
    markdown = "```python\n\n\n```\n\n```js\nreal();\n```\n"
    blocks = code_blocks(_document(markdown), markdown)
    assert [block.text for block in blocks] == ["real();"]
    assert [block.index for block in blocks] == [1]


def test_a_monospace_widget_font_is_not_mistaken_for_code() -> None:
    # Source mode draws the whole document in the code font. The rule reads the *explicit*
    # font-family list, which a widget font never sets, so source mode has no code blocks.
    document = QTextDocument()
    document.setDefaultFont(QFont("Consolas", 10))
    document.setPlainText("# 标题\n\n```python\ncode = 1\n```\n")
    assert code_blocks(document) == []


def test_code_families_match_the_stylesheet() -> None:
    # The rule and the stylesheet are one decision split across two files: if render.py renames the
    # code font, this test fails instead of the selector silently going empty.
    rule = re.search(r"pre\s*\{[^}]*font-family:([^;]+);", NOTION_STYLESHEET, re.DOTALL)
    assert rule is not None, "NOTION_STYLESHEET must style pre"
    families = [part.strip().strip('"').lower() for part in rule.group(1).split(",")]
    assert families == list(CODE_FONT_FAMILIES)


def test_code_block_holds_its_own_range() -> None:
    block = CodeBlock(index=2, language_hint="python", first_line="a", text="a\nb", start_block=7)
    assert block.line_count == 2
    assert block.contains(7) and block.contains(8)
    assert not block.contains(6) and not block.contains(9)
    assert block.label() == "2. python · a"


# ------------------------------------------------------------------ the panel controls


class _PreviewHost(QWidget, PanelsMixin, PreviewMixin):
    """The preview panel on its own, with only the window surface it actually touches.

    ``KnowledgeBaseWindow`` would spawn a worker process for a widget test; this is the same
    mixin + widget composition (``panels`` builds, ``preview`` fills) without the backend.
    """

    def __init__(self, parent=None) -> None:
        QWidget.__init__(self, parent)
        self._status: QStatusBar | None = None
        self._current_document: dict | None = None
        self._preview_source = ""
        self._active_source = "browse"
        self._pending_hit = None
        self.search_input = QLineEdit()
        layout = QVBoxLayout(self)
        layout.addWidget(self._build_preview_panel())

    def statusBar(self):  # noqa: N802 - mirrors QMainWindow
        if self._status is None:
            self._status = QStatusBar(self)
        return self._status

    # Stubs for the buttons the panel wires but these tests never press.
    def _step_document(self, _delta: int) -> None:
        return

    def _toggle_chunk_lock(self) -> None:
        return

    def _open_in_editor(self) -> None:
        return


def _render(host: _PreviewHost, markdown: str) -> None:
    host._render_preview({"text": markdown, "bytes": len(markdown.encode("utf-8")), "encoding": "utf-8"})
    QApplication.processEvents()


def _host(markdown: str) -> _PreviewHost:
    app = _qapp()
    host = _PreviewHost()
    host.show()
    app.processEvents()
    _render(host, markdown)
    return host


def test_panel_shows_the_selector_with_one_entry_per_block() -> None:
    host = _host(TWO_BLOCKS)
    assert host.code_box.count() == 2
    assert [host.code_box.itemText(row) for row in range(2)] == [
        "1. python · def handler(payload):",
        "2. js · const x = 1;",
    ]
    assert host.code_box.isVisible() and host.code_copy_button.isVisible()
    assert host.code_box.currentIndex() == 0


def test_panel_hides_both_controls_when_there_is_nothing_to_copy() -> None:
    host = _host("# 只有标题\n\n正文段落。\n")
    assert host.code_box.count() == 0
    assert not host.code_box.isVisible(), "a disabled control would still promise code blocks"
    assert not host.code_copy_button.isVisible()


def test_source_mode_hides_both_controls_and_rendered_mode_brings_them_back() -> None:
    host = _host(TWO_BLOCKS)
    host._toggle_preview_mode()
    assert not host.code_box.isVisible() and not host.code_copy_button.isVisible()
    assert host.code_box.count() == 0
    host._toggle_preview_mode()
    assert host.code_box.count() == 2
    assert host.code_box.isVisible() and host.code_copy_button.isVisible()


def test_copy_button_copies_the_selected_block_as_plain_text() -> None:
    host = _host(TWO_BLOCKS)
    host.code_box.setCurrentIndex(1)
    host.code_copy_button.click()
    assert QApplication.clipboard().text() == "const x = 1;"
    message = host.statusBar().currentMessage()
    assert "已复制第 2 个代码块" in message and "1 行" in message, message


def test_selecting_a_block_scrolls_the_preview_to_it() -> None:
    host = _host(TWO_BLOCKS)
    # A short pane, so the code block is certainly below the fold and "did it scroll?" is a real
    # question rather than an artefact of a window that happens to fit the whole document.
    host.resize(640, 200)
    QApplication.processEvents()
    host.preview.verticalScrollBar().setValue(0)
    host.code_box.setCurrentIndex(1)
    QApplication.processEvents()
    blocks = code_blocks(host.preview.document(), TWO_BLOCKS)
    assert host.preview.textCursor().blockNumber() == blocks[1].start_block
    assert host.preview.verticalScrollBar().value() > 0, "the block must be brought into view"


def test_context_menu_offers_copying_the_block_under_the_cursor() -> None:
    host = _host(TWO_BLOCKS)
    document = host.preview.document()
    found = code_blocks(document, TWO_BLOCKS)

    inside = host.preview.cursorRect(QTextCursor(document.findBlockByNumber(found[0].start_block)))
    menu = host._build_preview_menu(inside.center())
    action = next(item for item in menu.actions() if item.text() == "复制此代码块")
    assert action.isEnabled()
    action.trigger()
    assert QApplication.clipboard().text() == PYTHON_BODY

    prose = document.begin()
    menu = host._build_preview_menu(host.preview.cursorRect(QTextCursor(prose)).center())
    labels = [item.text() for item in menu.actions()]
    assert labels == ["复制此代码块", "复制选中文字", "复制全文"]
    assert not menu.actions()[0].isEnabled()
    assert not menu.actions()[1].isEnabled(), "nothing selected yet"
    assert menu.actions()[2].isEnabled()
