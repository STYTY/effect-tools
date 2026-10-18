"""The in-app help window.

The help text itself lives in :mod:`knowledge_base.help` as data; this module only presents it.
Surrounding prose is rendered with the same Markdown pipeline the document preview uses
(:func:`knowledge_base.render.markdown_to_html`), so the help reads like a document rather than a
wall of source text. Every fenced block becomes a :class:`SnippetCard` - a thin header row with the
language hint on the left and a ``QToolButton`` labelled 「复制」 at the far right - so a snippet can
be copied with one click, byte for byte, without dragging a selection through a code fence.

Compatibility
-------------
Headless verifiers (``_bootstrap/e2e-kb-review-flow.py``, ``e2e-kb-usability.py``) drive this
dialog, so the public surface is deliberately kept:

* ``window.help_dialog`` - the ``QDialog``;
* ``window.help_browser`` - the scrollable content widget. It exposes ``toPlainText()``,
  ``textCursor()`` and ``document()`` like the ``QTextBrowser`` it replaced, backed by a plain-text
  mirror of :func:`knowledge_base.help.full_markdown` (so the verifier still sees the whole help,
  including every section);
* ``window.help_jump`` - the jump ``QComboBox``, one entry per section.
"""

from __future__ import annotations

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QFont, QFontMetrics, QTextCursor, QTextDocument
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QTextBrowser,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from knowledge_base import help as help_content
from knowledge_base.render import NOTION_STYLESHEET, markdown_to_html
from knowledge_base.ui.constants import asset_icon

#: How long the copy button says 「已复制」 before returning to 「复制」.
COPY_FEEDBACK_MS = 1500

#: Cards never grow taller than this many lines; longer snippets scroll vertically inside the card.
MAX_CARD_LINES = 16

#: The dialog's own look. Object names are local to this module, so these rules cannot leak.
HELP_STYLESHEET = """
#helpBrowser { background: #ffffff; border: none; }
#helpContent { background: #ffffff; }
QTextBrowser#helpProse { background: #ffffff; border: none; }
#helpSnippetCard { background: #f8f7f4; border: 1px solid #e6e4df; border-radius: 10px; }
#helpSnippetHeader { background: transparent; }
#helpSnippetLanguage { color: #8a919e; font-size: 8.25pt; font-weight: 600; }
QToolButton#helpCopyButton {
    background: #ffffff; border: 1px solid #dfe3e8; border-radius: 6px;
    padding: 2px 10px; color: #2f6fed; font-size: 8.25pt;
}
QToolButton#helpCopyButton:hover { background: #eef3fd; border-color: #c9dbfb; }
QToolButton#helpCopyButton:pressed { background: #dde9fc; }
QPlainTextEdit#helpSnippetText {
    background: transparent; border: none; color: #24292f;
    selection-background-color: #cfe0ff;
}
"""


def _monospace_font() -> QFont:
    font = QFont("Consolas")
    font.setStyleHint(QFont.StyleHint.Monospace)
    font.setFixedPitch(True)
    font.setPointSizeF(9.0)
    return font


class ProseView(QTextBrowser):
    """One run of Markdown prose, sized to the height its wrapped text needs.

    A ``QTextBrowser`` scrolls by default, which would put a second scrollbar inside the help page
    and clip every paragraph to a fixed height. The vertical scrollbar is therefore off and the
    height is recomputed from the document layout whenever the pane's width changes.
    """

    def __init__(self, html: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("helpProse")
        self.setOpenExternalLinks(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        document = self.document()
        document.setDefaultStyleSheet(NOTION_STYLESHEET)
        document.setDocumentMargin(0)
        self.setHtml(html)
        self._last_height = -1

    def _sync_height(self) -> None:
        width = self.viewport().width()
        if width <= 1:
            width = max(self.width(), 2)
        document = self.document()
        document.setTextWidth(width)
        height = int(document.size().height()) + 2
        if height != self._last_height:
            self._last_height = height
            self.setFixedHeight(height)

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt naming
        super().resizeEvent(event)
        self._sync_height()


class SnippetCard(QFrame):
    """A fenced block rendered as a card with its own top-right copy button."""

    def __init__(
        self, language: str, code: str, parent: QWidget | None = None
    ) -> None:
        super().__init__(parent)
        self.setObjectName("helpSnippetCard")
        self._code = code  # the copy payload: exactly the fenced block, fences excluded

        header = QWidget(self)
        header.setObjectName("helpSnippetHeader")
        header_layout = QHBoxLayout(header)
        header_layout.setContentsMargins(12, 5, 7, 3)
        header_layout.setSpacing(6)

        hint = QLabel(language or "text", header)
        hint.setObjectName("helpSnippetLanguage")
        hint.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.language_label = hint

        self.copy_button = QToolButton(header)
        self.copy_button.setObjectName("helpCopyButton")
        self.copy_button.setText("复制")
        self.copy_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.copy_button.setToolTip("复制这段示例（不含代码围栏）。")
        self.copy_button.clicked.connect(self.copy_to_clipboard)

        header_layout.addWidget(hint, 0, Qt.AlignmentFlag.AlignVCenter)
        header_layout.addStretch(1)
        header_layout.addWidget(self.copy_button, 0, Qt.AlignmentFlag.AlignVCenter)

        self.text_view = QPlainTextEdit(self)
        self.text_view.setObjectName("helpSnippetText")
        self.text_view.setPlainText(code)
        self.text_view.setReadOnly(True)
        self.text_view.setFont(_monospace_font())
        self.text_view.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.text_view.setFrameShape(QFrame.Shape.NoFrame)
        self.text_view.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.text_view.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
            | Qt.TextInteractionFlag.TextSelectableByKeyboard
        )
        self.text_view.document().setDocumentMargin(6)
        self.text_view.setFixedHeight(self._height_for(code))

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(header)
        layout.addWidget(self.text_view)

        self._reset_timer = QTimer(self)
        self._reset_timer.setSingleShot(True)
        self._reset_timer.timeout.connect(self.restore_label)

    @staticmethod
    def _height_for(code: str) -> int:
        lines = max(1, code.count("\n") + 1)
        line_height = QFontMetrics(_monospace_font()).lineSpacing()
        # +14 leaves room for the horizontal scrollbar a long line introduces.
        return min(lines, MAX_CARD_LINES) * line_height + 2 * 6 + 16

    def code(self) -> str:
        """The exact text this card copies (no fences, no re-indentation)."""
        return self._code

    def copy_to_clipboard(self) -> None:
        QApplication.clipboard().setText(self._code)
        self.copy_button.setText("已复制")
        self.copy_button.setToolTip("已复制到剪贴板。")
        self._reset_timer.start(COPY_FEEDBACK_MS)

    def restore_label(self) -> None:
        """Return the button to 「复制」 (also used by the feedback timer)."""
        self.copy_button.setText("复制")
        self.copy_button.setToolTip("复制这段示例（不含代码围栏）。")


class HelpBrowser(QScrollArea):
    """The help page: Markdown prose plus one :class:`SnippetCard` per fenced block.

    It keeps a plain-text mirror of the full Markdown so the headless verifiers that used to read a
    ``QTextBrowser`` keep working: ``toPlainText()`` returns the whole help and ``textCursor()``
    points at the section most recently jumped to.
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("helpBrowser")
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        self._titles = help_content.section_titles()
        self._section_widgets: list[QWidget] = []
        self.snippet_cards: list[SnippetCard] = []

        holder = QWidget()
        holder.setObjectName("helpContent")
        layout = QVBoxLayout(holder)
        layout.setContentsMargins(30, 16, 30, 26)
        layout.setSpacing(6)

        for index, (title, body) in enumerate(help_content.SECTIONS):
            section = self._build_section(index, title, body, holder)
            self._section_widgets.append(section)
            layout.addWidget(section)
        layout.addStretch(1)
        self.setWidget(holder)

        self._mirror = QTextDocument(self)
        self._mirror.setPlainText(help_content.full_markdown())
        self._mirror_cursor = QTextCursor(self._mirror)
        full = help_content.full_markdown()
        self._section_offsets = [
            max(0, full.find(f"## {index}. {title}"))
            for index, title in enumerate(self._titles, start=1)
        ]

    def _build_section(
        self, index: int, title: str, body: str, parent: QWidget
    ) -> QWidget:
        section = QWidget(parent)
        section.setObjectName("helpSection")
        layout = QVBoxLayout(section)
        layout.setContentsMargins(0, 6, 0, 18)
        layout.setSpacing(8)

        # The heading is part of the prose so it renders with the document stylesheet. Prose runs
        # are merged across adjacent snippets boundaries only when nothing separates them.
        prose: list[str] = [f"## {index + 1}. {title}"]

        def flush_prose() -> None:
            text = "\n\n".join(prose).strip()
            prose.clear()
            if text:
                layout.addWidget(ProseView(markdown_to_html(text), section))

        for part in help_content.section_parts(body):
            if part.kind == "prose":
                prose.append(part.text)
                continue
            flush_prose()
            card = SnippetCard(part.language, part.text, section)
            self.snippet_cards.append(card)
            layout.addWidget(card)
        flush_prose()
        return section

    # ------------------------------------------------------------------ verifier interface
    def toPlainText(self) -> str:  # noqa: N802 - QTextBrowser-compatible name
        """The whole help as plain text, mirroring the old ``QTextBrowser``."""
        return self._mirror.toPlainText()

    def textCursor(self) -> QTextCursor:
        """A cursor on the plain-text mirror, moved by :meth:`jump_to`."""
        return QTextCursor(self._mirror_cursor)

    def document(self) -> QTextDocument:
        """The mirror document, kept for callers that used ``QTextBrowser.document()``."""
        return self._mirror

    def jump_to(self, title: object) -> None:
        """Scroll the page to the section named ``title`` and move the mirror cursor there."""
        name = str(title)
        if name not in self._titles:
            return
        index = self._titles.index(name)
        self._mirror_cursor.setPosition(self._section_offsets[index])
        widget = self._section_widgets[index]
        self.verticalScrollBar().setValue(max(0, widget.y() - 12))


class HelpMixin:
    """Opens the help dialog and keeps its jump list in step with the content widget."""

    def open_help(self) -> None:
        if self.help_dialog is not None and self.help_dialog.isVisible():
            self.help_dialog.raise_()
            return

        dialog = QDialog(self)
        dialog.setWindowTitle("使用帮助")
        dialog.setWindowIcon(asset_icon("knowledge-base"))
        dialog.resize(960, 760)
        dialog.setMinimumSize(720, 520)
        dialog.setStyleSheet(HELP_STYLESHEET)

        browser = HelpBrowser(dialog)

        jump = QComboBox()
        jump.setObjectName("outline")
        for title in help_content.outline():
            jump.addItem(title, title)
        jump.currentIndexChanged.connect(lambda _index: self._jump_in_help(jump.currentData()))
        hint = QLabel("F1 也可以打开本页")
        hint.setObjectName("subtitleSmall")
        close = QPushButton("关闭")
        close.clicked.connect(dialog.close)

        row = QHBoxLayout()
        row.addWidget(QLabel("跳转"))
        row.addWidget(jump, 1)
        row.addWidget(hint)
        row.addStretch()
        row.addWidget(close)

        layout = QVBoxLayout(dialog)
        layout.addWidget(browser, 1)
        layout.addLayout(row)

        self.help_dialog = dialog
        self.help_browser = browser  # the old attribute name now points at the card page
        self.help_jump = jump
        dialog.show()

    def _jump_in_help(self, title: object) -> None:
        """Scroll the help to a section selected in the jump list."""
        if not title:
            return
        browser = getattr(self, "help_browser", None)
        if browser is None:
            return
        browser.jump_to(title)
