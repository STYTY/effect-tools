"""The reading pane: typesetting a document, its outline, and moving around inside it.

Everything here is cosmetic, which is why the risky parts are guarded: a hidden or not-yet-laid-out
view can refuse a cursor move, and that must never take a signal handler down with it.
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QUrl
from PySide6.QtGui import QColor, QDesktopServices, QFont, QTextCharFormat, QTextCursor
from PySide6.QtWidgets import QTextEdit

from knowledge_base.render import markdown_to_html, plain_text_outline
from knowledge_base.textutil import search_terms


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

    def _render_preview(self, payload: dict) -> None:
        """Show the document, Notion style: typeset by default, raw Markdown on request."""
        text = payload.get("text", "")
        self._preview_source = text
        document = self._current_document or {}
        title = document.get("title") or Path(document.get("rel_path", "")).stem or "预览"
        self.doc_title.setText(f"{title}")

        if self._rendered_view:
            self.preview.setHtml(markdown_to_html(text))
        else:
            self.preview.setPlainText(text)

        self._refresh_outline(text)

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
        self.view_toggle.setText("显示源码" if self._rendered_view else "显示渲染视图")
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
