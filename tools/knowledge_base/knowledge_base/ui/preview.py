"""The reading pane: typesetting a document, its outline, moving around inside it, and copying a
code block out of it.

Everything here is cosmetic, which is why the risky parts are guarded: a hidden or not-yet-laid-out
view can refuse a cursor move, and that must never take a signal handler down with it.

The code-block detection at the top of the module is the one part that is *not* cosmetic: it is what
the 「复制代码」 control and the right-click 「复制此代码块」 action believe. It is kept out of the
widget so that a test can hand it a document and read the answer, instead of driving the GUI.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QPoint, QUrl
from PySide6.QtGui import (
    QColor,
    QDesktopServices,
    QFont,
    QTextBlock,
    QTextCharFormat,
    QTextCursor,
    QTextDocument,
)
from PySide6.QtWidgets import QApplication, QMenu, QTextEdit

from knowledge_base.render import markdown_to_html, plain_text_outline
from knowledge_base.textutil import search_terms

#: The families ``NOTION_STYLESHEET`` gives ``pre`` - and gives nothing else. The detection rule
#: below reads the block's *explicit* font-family list, so this tuple and the ``pre`` rule in
#: ``render.py`` must agree; ``tests/test_knowledge_base_code_copy.py`` pins that they do.
CODE_FONT_FAMILIES: tuple[str, ...] = ("consolas", "cascadia mono", "monospace")

#: Longest first line shown in the block selector; the code itself is never truncated.
_LABEL_HEAD = 48

#: How long the status-bar confirmation stays. Long enough to read, short enough that the next
#: backend log line is not lost behind it.
_COPY_MESSAGE_MS = 6000


@dataclass(frozen=True)
class CodeBlock:
    """One rendered code block, as the reading pane shows it.

    ``index`` is 1-based: it is the number the user sees in the selector and in the status-bar
    confirmation ("已复制第 2 个代码块").  ``start_block`` is the ``QTextBlock`` number the block
    begins at inside the preview's document, which is what scrolling reuses.
    """

    index: int
    language_hint: str
    first_line: str
    text: str
    start_block: int

    @property
    def line_count(self) -> int:
        return len(self.text.split("\n")) if self.text else 0

    @property
    def end_block(self) -> int:
        """Exclusive: the first block number that is no longer part of this code block."""
        return self.start_block + self.line_count

    def contains(self, block_number: int) -> bool:
        return self.start_block <= block_number < self.end_block

    def label(self) -> str:
        """The selector entry, e.g. ``2. python · def handler(payload):``."""
        head = self.first_line
        if len(head) > _LABEL_HEAD:
            head = head[:_LABEL_HEAD] + "…"
        return f"{self.index}. {self.language_hint} · {head}" if self.language_hint else f"{self.index}. {head}"


# --------------------------------------------------------------------------- detection

def _is_code_block(block: QTextBlock) -> bool:
    """True when this block was rendered from a ``pre`` element.

    Why this works: Qt applies the stylesheet's ``pre { font-family: Consolas, "Cascadia Mono",
    monospace }`` to the block's character format as an *explicit* family list
    (``QTextCharFormat.fontFamilies()``), and the body/paragraph rules never set that property - so
    the list is present on code and absent everywhere else. Deliberately *not* used here:

    * the resolved font (``font().family()``), which is also "monospace" when the whole widget is
      given a monospace font - that is exactly what source mode does, where every line would look
      like code;
    * the HTML attributes, which Qt drops: the ``class="language-python"`` markdown-it emits does
      not survive into the document (the language hint therefore comes from the Markdown source,
      see :func:`_language_hints`).

    What would break it: renaming or removing the code font in :data:`CODE_FONT_FAMILIES` /
    ``NOTION_STYLESHEET``, or moving that font-family onto ``body``/``p`` - then nothing (or
    everything) reads as code. A stylesheet that drops ``pre``'s top *and* bottom margins also
    breaks the fence boundary in :func:`code_blocks`.
    """
    families = [str(name).strip().lower() for name in (block.charFormat().fontFamilies() or [])]
    return any(name in CODE_FONT_FAMILIES for name in families)


def _block_text(block: QTextBlock, *, is_document_end: bool) -> str:
    """The block's visible text, without the trailing-space artefact of the last block.

    ``markdown_to_html`` always ends with a newline, and Qt's HTML importer turns that final newline
    into one space appended to the last block of the document. Without this correction the last
    code block of every document would copy with a stray trailing space.
    """
    text = block.text()
    if is_document_end and text.endswith(" "):
        return text[:-1]
    return text


def code_blocks(document: QTextDocument, source: str = "") -> list[CodeBlock]:
    """Every code block in ``document``, in reading order.

    Grouping: consecutive blocks that :func:`_is_code_block` accepts belong to the same ``pre``, so
    a multi-line snippet arrives as one entry. Two fences written back to back are *consecutive*
    code blocks with nothing between them, and are split apart by the one signal Qt leaves on the
    block format: the stylesheet's ``margin-top`` lands on the first line of each ``pre`` and its
    ``margin-bottom`` on the last, so a non-zero top margin (or a non-zero bottom margin on the
    previous code line) starts a new block.

    ``source`` is optional and is used *only* to label a block with its fence language; detection
    never looks at the Markdown. Whitespace-only blocks are skipped, and nothing is truncated.

    Deliberately not ``QPlainTextEdit.centerCursor``-aware: this function knows nothing about
    scrolling, which is :meth:`PreviewMixin._centre_on`'s job.
    """
    last_number = document.lastBlock().blockNumber()
    groups: list[tuple[int, list[str]]] = []
    lines: list[str] = []
    start = 0
    previous_was_code = False
    previous_bottom = 0.0

    block = document.begin()
    while block.isValid():
        is_code = _is_code_block(block)
        if is_code:
            block_format = block.blockFormat()
            boundary = not previous_was_code or block_format.topMargin() > 0 or previous_bottom > 0
            if boundary and lines:
                groups.append((start, lines))
                lines = []
            if not lines:
                start = block.blockNumber()
            lines.append(_block_text(block, is_document_end=block.blockNumber() == last_number))
            previous_bottom = block_format.bottomMargin()
        else:
            if lines:
                groups.append((start, lines))
                lines = []
            previous_bottom = 0.0
        previous_was_code = is_code
        block = block.next()
    if lines:
        groups.append((start, lines))

    bodies = ["\n".join(group_lines) for _start, group_lines in groups]
    kept = [(start, body) for (start, _lines), body in zip(groups, bodies) if body.strip()]
    hints = _language_hints([body for _start, body in kept], _source_fences(source))

    return [
        CodeBlock(
            index=position,
            language_hint=hint,
            first_line=_first_line(body),
            text=body,
            start_block=start,
        )
        for position, ((start, body), hint) in enumerate(zip(kept, hints), start=1)
    ]


def _first_line(text: str) -> str:
    """The first line with visible content, stripped (``""`` for a whitespace-only block)."""
    for line in text.split("\n"):
        if line.strip():
            return line.strip()
    return ""


# --------------------------------------------------------------------------- Markdown fences

_FENCE_OPEN_RE = re.compile(r"^[ \t]{0,3}(?P<fence>`{3,}|~{3,})[ \t]*(?P<info>[^\n]*)$")


def _source_fences(text: str) -> list[tuple[str, str]]:
    """``(language, body)`` for every fenced block in the raw Markdown.

    Only used to name a detected block, because Qt discards the ``language-*`` class markdown-it
    puts on ``<code>``. A fence with no info string (or an indented code block, which has no fence
    at all) simply yields no hint.
    """
    fences: list[tuple[str, str]] = []
    lines = (text or "").replace("\r\n", "\n").split("\n")
    index = 0
    while index < len(lines):
        match = _FENCE_OPEN_RE.match(lines[index])
        if match is None:
            index += 1
            continue
        marker = match.group("fence")
        info = match.group("info").strip()
        body: list[str] = []
        index += 1
        while index < len(lines):
            stripped = lines[index].strip()
            if stripped and set(stripped) == {marker[0]} and len(stripped) >= len(marker):
                break
            body.append(lines[index])
            index += 1
        fences.append((info.split()[0].lower() if info else "", "\n".join(body)))
        index += 1
    return fences


def _normalise_code(text: str) -> str:
    """Compare-ready code text: no surrounding blank lines.

    Pygments strips the newlines around a snippet before highlighting it and ``markdown_to_html``
    adds a trailing one, so the rendered text and the fence body differ in exactly that way.
    """
    lines = text.replace("\r\n", "\n").split("\n")
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    return "\n".join(lines)


def _language_hints(texts: list[str], fences: list[tuple[str, str]]) -> list[str]:
    """Match rendered blocks to fences, by body first and by position only as a fallback.

    Matching by body rather than by order matters because a fence can vanish: an empty ``` fence
    produces no blocks in Qt, so "the second fence" and "the second rendered block" are not the
    same thing. A wrong hint would only mislabel the selector, but the fallback is still guarded -
    it is used only when every block is unlabelled and the counts agree.
    """
    hints = ["" for _ in texts]
    if not fences:
        return hints
    used: set[int] = set()
    for position, text in enumerate(texts):
        key = _normalise_code(text)
        for index, (language, body) in enumerate(fences):
            if index in used:
                continue
            if _normalise_code(body) == key:
                hints[position] = language
                used.add(index)
                break
    if len(fences) == len(texts) and not any(hints):
        hints = [language for language, _body in fences]
    return hints


class PreviewMixin:
    """Renders the selected document and keeps the reading position useful."""

    # -------------------------------------------------------------- reading

    def _centre_on(self, cursor: QTextCursor) -> None:
        """Put ``cursor`` in the middle of the reading pane.

        ``QTextBrowser`` has no ``centerCursor`` - that belongs to ``QPlainTextEdit`` - so the
        scroll position is computed here. Calling the wrong method silently disabled every
        jump-to-hit and jump-to-heading action, which is why this is now one shared helper.
        """
        if cursor.isNull():
            return
        self.preview.setTextCursor(cursor)
        self.preview.ensureCursorVisible()
        rectangle = self.preview.cursorRect(cursor)
        bar = self.preview.verticalScrollBar()
        bar.setValue(bar.value() + rectangle.top() - self.preview.viewport().height() // 3)

    def _jump_to_outline(self, _index: int) -> None:
        """Scroll to the heading picked in the outline box."""
        anchor = self.outline_box.currentData()
        if not anchor:
            return
        cursor = self.preview.document().find(str(anchor))
        self._centre_on(cursor)

    def _refresh_outline(self, text: str) -> None:
        outline = plain_text_outline(text)
        self.outline_box.blockSignals(True)
        self.outline_box.clear()
        if not outline:
            self.outline_box.addItem("（无标题层级）", None)
        else:
            for level, title in outline:
                self.outline_box.addItem("　" * (level - 1) + title, title)
        self.outline_box.blockSignals(False)

    # --------------------------------------------------------- code blocks

    def _refresh_code_controls(self) -> None:
        """Rebuild the block selector from what is on screen, or hide both controls.

        Hidden, not disabled: a greyed-out 「复制代码」 still promises a document has code blocks.
        Source mode keeps both controls hidden on purpose - there the whole page is the raw
        Markdown drawn in a monospace font, so there is no rendered structure to point at, and a
        list of "code blocks" would be a list of every line. Selecting from the raw text is what
        「复制选中文字」/「复制全文」 are for, and both stay available there.
        """
        if getattr(self, "_rendered_view", True):
            self._code_blocks = code_blocks(self.preview.document(), getattr(self, "_preview_source", ""))
        else:
            self._code_blocks = []

        box = self.code_box
        box.blockSignals(True)
        box.clear()
        for block in self._code_blocks:
            box.addItem(block.label(), block.index)
        if self._code_blocks:
            box.setCurrentIndex(0)
        box.blockSignals(False)

        visible = bool(self._code_blocks)
        box.setVisible(visible)
        self.code_copy_button.setVisible(visible)

    def _selected_code_block(self) -> CodeBlock | None:
        blocks = getattr(self, "_code_blocks", [])
        position = self.code_box.currentIndex()
        if 0 <= position < len(blocks):
            return blocks[position]
        return None

    def _code_block_at(self, block_number: int) -> CodeBlock | None:
        for block in getattr(self, "_code_blocks", []):
            if block.contains(block_number):
                return block
        return None

    def _on_code_block_selected(self, _index: int) -> None:
        """Scroll to the block picked in the selector, using the shared centring helper."""
        block = self._selected_code_block()
        if block is None:
            return
        self._centre_on(self._cursor_at_block(block.start_block))

    def _cursor_at_block(self, block_number: int) -> QTextCursor:
        found = self.preview.document().findBlockByNumber(block_number)
        return QTextCursor(found) if found.isValid() else QTextCursor()

    def _copy_selected_code_block(self) -> None:
        block = self._selected_code_block()
        if block is not None:
            self._copy_code_block(block)

    def _copy_code_block(self, block: CodeBlock) -> None:
        """Put the snippet on the clipboard as plain text.

        ``QTextBlock.text()`` is already the visible text: Pygments' colours live in character
        formats, not in the text, and Qt decoded the ``&amp;``/``&lt;`` of the HTML while parsing -
        so nothing here has to strip markup or entities. There is no length cap: a copy is exactly
        the block, however big it is.
        """
        QApplication.clipboard().setText(block.text)
        self.statusBar().showMessage(
            f"已复制第 {block.index} 个代码块（{block.line_count} 行）", _COPY_MESSAGE_MS
        )

    # --------------------------------------------------------- context menu

    def _preview_context_menu(self, position: QPoint) -> None:
        """The reading pane's right-click menu. Blocking (it opens the menu), so the menu itself is
        built by :meth:`_build_preview_menu` where a headless verification can reach it."""
        menu = self._build_preview_menu(position)
        menu.exec(self.preview.mapToGlobal(position))

    def _build_preview_menu(self, position: QPoint) -> QMenu:
        """Build the right-click menu for the block under ``position``.

        ``cursorForPosition`` is used to hit-test only: the text cursor (and therefore the user's
        selection) is left where it is, so right-clicking inside a selection keeps it. The menu
        carries the three actions the pane promises and nothing else - the stock Qt menu would put
        an untranslated "Copy"/"Select All" next to them.
        """
        cursor = self.preview.cursorForPosition(position)
        block = self._code_block_at(cursor.blockNumber()) if getattr(self, "_rendered_view", True) else None

        menu = QMenu(self.preview)
        menu.setToolTipsVisible(True)
        copy_block = menu.addAction("复制此代码块")
        copy_block.setEnabled(block is not None)
        if block is not None:
            copy_block.setToolTip(f"复制第 {block.index} 个代码块（{block.line_count} 行），纯文本、不含颜色。")
            copy_block.triggered.connect(lambda _checked=False, target=block: self._copy_code_block(target))
        else:
            copy_block.setToolTip(
                "源码模式下没有渲染的代码块：选中要复制的文字后用「复制选中文字」。"
                if not getattr(self, "_rendered_view", True)
                else "这一行不在代码块内。"
            )

        selection = self.preview.textCursor().selectedText()
        copy_selection = menu.addAction("复制选中文字")
        copy_selection.setEnabled(bool(selection))
        copy_selection.triggered.connect(lambda _checked=False: self._copy_preview_selection())
        copy_all = menu.addAction("复制全文")
        copy_all.setEnabled(bool(self.preview.toPlainText()))
        copy_all.triggered.connect(lambda _checked=False: self._copy_preview_text())

        # Kept reachable so the headless verification can inspect the actions it just built.
        self._preview_menu = menu
        return menu

    def _copy_preview_selection(self) -> None:
        """Copy the selected text. Qt separates blocks with U+2029 in ``selectedText``; a user
        copying into an editor wants a newline there."""
        text = self.preview.textCursor().selectedText().replace("\u2029", "\n")
        if not text:
            return
        QApplication.clipboard().setText(text)
        self.statusBar().showMessage(f"已复制选中文字（{self._line_count(text)} 行）", _COPY_MESSAGE_MS)

    def _copy_preview_text(self) -> None:
        """Copy what the pane is showing (the rendered text, or the Markdown in source mode)."""
        text = self.preview.toPlainText()
        if not text:
            return
        QApplication.clipboard().setText(text)
        self.statusBar().showMessage(f"已复制全文（{self._line_count(text)} 行）", _COPY_MESSAGE_MS)

    @staticmethod
    def _line_count(text: str) -> int:
        return len(text.split("\n")) if text else 0

    # -------------------------------------------------------------- rendering

    def _render_preview(self, payload: dict) -> None:
        """Show the document, Notion style: typeset by default, raw Markdown on request."""
        text = payload.get("text", "")
        self._preview_source = text
        document = self._current_document or {}
        title = document.get("title") or Path(document.get("rel_path", "")).stem or "预览"
        self._doc_title_full = f"{title}"
        self.doc_title.setText(self._doc_title_full)
        self.doc_title.setToolTip(f"{title}\n{document.get('rel_path', '')}".strip())

        if self._rendered_view:
            self.preview.setHtml(markdown_to_html(text))
        else:
            self.preview.setPlainText(text)

        self._refresh_outline(text)
        # After the document is in place: the selector is built from the rendered blocks, and the
        # title above it has already moved to the new document.
        self._refresh_code_controls()
        # A new document means a new page: recompute the margin that centres the reading measure.
        self._apply_reading_measure()
        self._elide_doc_title()

        searching = self._active_source == "search"
        self._highlight_terms(search_terms(self.search_input.text().strip()) if searching else [])
        if searching and getattr(self, "_pending_hit", None) is not None:
            self._scroll_to_hit(self._pending_hit)
        else:
            # Browsing: start at the top of the note, like opening a page.
            self.preview.moveCursor(QTextCursor.MoveOperation.Start)

        info = f"{payload.get('bytes', 0) / 1024:.1f} KiB · 编码 {payload.get('encoding')}"
        if document.get("rel_path"):
            info = f"{document['rel_path']} · {info}"
        if document.get("tags"):
            info += " · 标签 " + "、".join(document["tags"])
        if payload.get("truncated"):
            info += " · 已截断显示"
        self.preview_info.setText(info)

    def _show_result(self, row: int) -> None:
        if not (0 <= row < len(self._hits)):
            return
        hit = self._hits[row]
        self._pending_hit = hit
        self._active_source = "search"
        self._active_index = row
        self._current_document = {
            "id": hit["doc_id"],
            "abs_path": hit["abs_path"],
            "rel_path": hit["rel_path"],
            "title": hit.get("title") or "",
            "tags": [],
        }
        self._submit("view", "mark_viewed", document_id=hit["doc_id"])
        self._submit("read_file", "read_file", path=hit["abs_path"])

    def _toggle_preview_mode(self) -> None:
        self._rendered_view = not self._rendered_view
        label = "显示源码" if self._rendered_view else "显示渲染视图"
        # The button is an icon button: ``text()`` stays the label because the harness compares it,
        # so the glyph is swapped through the helper rather than by setText.
        self._repaint_action_button(self.view_toggle, label)
        font = QFont("Consolas", 10) if not self._rendered_view else QFont("Microsoft YaHei UI", 10)
        self.preview.setFont(font)
        if getattr(self, "_preview_source", ""):
            if self._rendered_view:
                self.preview.setHtml(markdown_to_html(self._preview_source))
            else:
                self.preview.setPlainText(self._preview_source)
            self._highlight_terms(search_terms(self.search_input.text().strip()))
            hit = getattr(self, "_pending_hit", None)
            if hit is not None:
                self._scroll_to_hit(hit)
        # Source mode has no rendered code blocks at all, so this is what hides the two controls.
        self._refresh_code_controls()

    def _highlight_terms(self, terms: list[str]) -> None:
        """Highlight the query terms inside whatever is currently displayed."""
        if not terms:
            self.preview.setExtraSelections([])
            return
        document = self.preview.document()
        selections: list[QTextEdit.ExtraSelection] = []
        for term in terms:
            cursor = QTextCursor(document)
            while len(selections) < 300:
                cursor = document.find(term, cursor)
                if cursor.isNull():
                    break
                selection = QTextEdit.ExtraSelection()
                selection.cursor = cursor
                fmt = QTextCharFormat()
                fmt.setBackground(QColor("#fde68a"))  # Notion's soft marker yellow
                fmt.setForeground(QColor("#37352f"))
                selection.format = fmt
                selections.append(selection)
        self.preview.setExtraSelections(selections)

    def _scroll_to_hit(self, hit: dict) -> None:
        """Scroll to the hit.

        A rendered document has no line numbers, so the anchor is the first line of the chunk
        that matched; when even that cannot be found the first highlight is used instead.
        Cursor movement is guarded: a hidden or not-yet-laid-out view can reject it, and that
        must never take a signal handler down with it.
        """
        try:
            document = self.preview.document()
            if not self._rendered_view:
                block = document.findBlockByNumber(max(int(hit.get("start_line", 1)) - 1, 0))
                if block.isValid():
                    self._centre_on(QTextCursor(block))
                return

            anchor = ""
            for line in (hit.get("body") or "").split("\n"):
                candidate = line.strip().lstrip("#").strip()
                if len(candidate) >= 8:
                    anchor = candidate[:40]
                    break
            cursor = QTextCursor(document)
            if anchor:
                cursor = document.find(anchor, cursor)
            if cursor.isNull():
                for term in search_terms(self.search_input.text().strip()):
                    cursor = document.find(term, QTextCursor(document))
                    if not cursor.isNull():
                        break
            self._centre_on(cursor)
        except Exception as exc:  # noqa: BLE001 - positioning is cosmetic
            self.statusBar().showMessage(f"定位失败：{exc}", 4000)

    def _open_in_editor(self) -> None:
        row = self.result_list.currentRow()
        if 0 <= row < len(self._hits):
            QDesktopServices.openUrl(QUrl.fromLocalFile(self._hits[row]["abs_path"]))
