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
* ``window.help_jump`` - the jump ``QComboBox``, one entry per section. It stays alive and in step
  with the navigation tree, but is hidden: the tree (:class:`HelpNavigation`) is what the user
  browses, and the combo is only the verifier-facing shim (``count()``, ``itemText()``,
  ``setCurrentIndex()``).

The dialog's left panel is a real table of contents: one top-level item per section and one child
per ``##``/``###`` heading in that section's Markdown, filtered by a one-line search box.
"""

from __future__ import annotations

import re

from PySide6.QtCore import QEvent, QPoint, Qt, QTimer, Signal
from PySide6.QtGui import QFont, QFontMetrics, QTextCursor, QTextDocument
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QTextBrowser,
    QToolButton,
    QTreeWidget,
    QTreeWidgetItem,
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
#helpNav { background: #fbfaf8; }
#helpFilter {
    background: #ffffff; border: 1px solid #dfe3e8; border-radius: 6px;
    padding: 3px 8px; color: #24292f;
}
QTreeWidget#helpTree { background: transparent; border: none; }
QTreeWidget#helpTree::item { padding: 2px 0; }
QTreeWidget#helpTree::item:selected { background: #e7efff; color: #1f2328; }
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


#: A subheading line: up to three spaces, then ``##`` or ``###``, a space, then the title.
_HEADING_LINE = re.compile(r"^ {0,3}(#{2,3})[ \t]+(.+?)[ \t]*$")


def _heading_text(line: str) -> str:
    """The title of a ``##``/``###`` line, or ``""`` when the line is not a heading."""
    match = _HEADING_LINE.match(line)
    if match is None:
        return ""
    # A closing run of hashes (``## title ##``) is syntax, not part of the title. Requiring the
    # whitespace before it keeps a title that itself ends in ``#`` (``## C#``) intact.
    return re.sub(r"[ \t]+#+[ \t]*$", "", match.group(2)).strip()


def section_subheadings(body: str) -> list[str]:
    """The ``##``/``###`` headings in one section body.

    Fenced code is skipped by splitting the body with the same prose/code parser the content pane
    uses: a ``#`` line inside a shell or Markdown example is an example, not a heading.
    """
    headings: list[str] = []
    for part in help_content.section_parts(body):
        if part.kind != "prose":
            continue
        for line in part.text.splitlines():
            text = _heading_text(line)
            if text:
                headings.append(text)
    return headings


def _prose_chunks(text: str) -> list[tuple[str, str]]:
    """Split one prose run so that every subheading starts a new chunk.

    The first element of each pair is the heading that opens the chunk (``""`` for a chunk that
    starts with ordinary prose). Because the content pane renders one :class:`ProseView` per chunk,
    a heading is always at the top of its widget, which is what makes a subheading jump land on the
    heading rather than somewhere inside the preceding paragraph.
    """
    chunks: list[tuple[str, str]] = []
    current: list[str] = []
    heading = ""
    for line in text.splitlines():
        found = _heading_text(line)
        if found and current:
            chunks.append((heading, "\n".join(current)))
            current = []
            heading = found
        elif found:
            heading = found
        current.append(line)
    if current:
        chunks.append((heading, "\n".join(current)))
    return chunks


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
        #: (section index, heading) -> the prose widgets that start at that heading, in order.
        self._heading_anchors: dict[tuple[int, str], list[QWidget]] = {}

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
        self._full_markdown = help_content.full_markdown()
        self._mirror.setPlainText(self._full_markdown)
        self._mirror_cursor = QTextCursor(self._mirror)
        self._section_offsets = [
            max(0, self._full_markdown.find(f"## {index}. {title}"))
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
            if not text:
                return
            for heading, chunk in _prose_chunks(text):
                view = ProseView(markdown_to_html(chunk), section)
                layout.addWidget(view)
                if heading:
                    self._heading_anchors.setdefault((index, heading), []).append(view)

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
        self.jump_to_section(self._titles.index(name))

    def jump_to_section(self, index: int) -> None:
        """Scroll to the start of section ``index`` (0-based) and move the mirror cursor there."""
        if not 0 <= index < len(self._section_widgets):
            return
        self._mirror_cursor.setPosition(self._section_offsets[index])
        self._scroll_to_widget(self._section_widgets[index])

    def jump_to_heading(self, section_index: int, heading: str, occurrence: int = 0) -> bool:
        """Scroll to a subheading inside a section.

        Returns ``False`` when the heading cannot be located in the rendered page (for example a
        heading that belongs to a prose run the renderer merged differently); the section start is
        used in that case. The renderer normally does locate it because :meth:`_build_section`
        starts a new :class:`ProseView` at every heading.
        """
        if not 0 <= section_index < len(self._section_widgets):
            return False
        anchors = self._heading_anchors.get((section_index, str(heading))) or []
        if not anchors:
            self.jump_to_section(section_index)
            return False
        widget = anchors[min(max(0, int(occurrence)), len(anchors) - 1)]
        self._mirror_cursor.setPosition(self._heading_offset(section_index, str(heading)))
        self._scroll_to_widget(widget)
        return True

    def _heading_offset(self, section_index: int, heading: str) -> int:
        """The mirror-document offset of ``heading``, falling back to its section start."""
        start = self._section_offsets[section_index]
        pattern = re.compile(
            rf"^#{{2,3}}[ \t]+{re.escape(heading)}[ \t]*#*[ \t]*$", re.MULTILINE
        )
        match = pattern.search(self._full_markdown, start)
        return match.start() if match else start

    def _scroll_to_widget(self, widget: QWidget) -> None:
        holder = self.widget()
        if holder is None:
            return
        top = widget.mapTo(holder, QPoint(0, 0)).y()
        self.verticalScrollBar().setValue(max(0, top - 12))


class HelpNavigation(QWidget):
    """The help dialog's table of contents: a one-line filter over a two-level tree.

    Top-level items are sections; children are the ``##``/``###`` headings inside a section body.
    Selecting an item emits :attr:`target_selected` with the section index, the heading (``""`` for
    a section) and the occurrence of that heading within the section.

    The filter is case-insensitive and matches section titles and heading text. A section title
    match shows the whole section; a heading match shows only the matching headings. Nothing is
    highlighted: filtering only hides non-matching items.

    Keyboard: typing goes to the filter (so the tree keeps its place while the list narrows); Enter
    jumps to the current/first match and hands focus to the tree; Up/Down in the filter move into
    the tree, where the arrow keys then move the current item (and therefore the reading position)
    as usual. Enter in the tree jumps without leaving it.
    """

    #: (section index, heading text or "", occurrence) of the item the user chose.
    target_selected = Signal(int, str, int)

    def __init__(self, browser: HelpBrowser, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("helpNav")
        self._browser = browser

        self.filter = QLineEdit(self)
        self.filter.setObjectName("helpFilter")
        self.filter.setPlaceholderText("筛选章节")
        self.filter.setClearButtonEnabled(True)

        self.tree = QTreeWidget(self)
        self.tree.setObjectName("helpTree")
        self.tree.setHeaderHidden(True)
        self.tree.setColumnCount(1)
        self.tree.setRootIsDecorated(True)
        self.tree.setUniformRowHeights(True)
        self.tree.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tree.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.tree.setExpandsOnDoubleClick(False)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 8, 0)
        layout.setSpacing(6)
        layout.addWidget(self.filter)
        layout.addWidget(self.tree, 1)

        self._populate()
        self.filter.textChanged.connect(self.apply_filter)
        self.filter.returnPressed.connect(self.activate_current)
        self.filter.installEventFilter(self)
        self.tree.installEventFilter(self)
        self.tree.currentItemChanged.connect(self._on_current_changed)
        self.tree.itemActivated.connect(self._on_item_activated)

    # ------------------------------------------------------------------------- structure
    def _populate(self) -> None:
        seen: dict[tuple[int, str], int] = {}
        for index, (title, body) in enumerate(help_content.SECTIONS):
            item = QTreeWidgetItem([title])
            item.setData(0, Qt.ItemDataRole.UserRole, (index, "", 0))
            item.setToolTip(0, title)
            for heading in section_subheadings(body):
                occurrence = seen.get((index, heading), 0)
                seen[(index, heading)] = occurrence + 1
                child = QTreeWidgetItem([heading])
                child.setData(0, Qt.ItemDataRole.UserRole, (index, heading, occurrence))
                child.setToolTip(0, heading)
                item.addChild(child)
            self.tree.addTopLevelItem(item)
        # 21 sections and ~33 headings: expanding once makes the contents browsable at a glance.
        self.tree.expandAll()

    def target(self, item: QTreeWidgetItem | None) -> tuple[int, str, int] | None:
        """The ``(section, heading, occurrence)`` triple stored on ``item``."""
        if item is None:
            return None
        data = item.data(0, Qt.ItemDataRole.UserRole)
        if not data:
            return None
        index, heading, occurrence = data
        return int(index), str(heading), int(occurrence)

    # --------------------------------------------------------------------------- filter
    def apply_filter(self, text: str) -> None:
        """Show only sections/headings matching ``text`` (case-insensitively); empty restores all."""
        query = text.strip().casefold()
        self.tree.blockSignals(True)
        try:
            for index in range(self.tree.topLevelItemCount()):
                item = self.tree.topLevelItem(index)
                title_match = not query or query in item.text(0).casefold()
                any_child = False
                for child_index in range(item.childCount()):
                    child = item.child(child_index)
                    visible = not query or title_match or query in child.text(0).casefold()
                    child.setHidden(not visible)
                    any_child = any_child or visible
                item.setHidden(bool(query) and not (title_match or any_child))
                if not query:
                    item.setExpanded(True)
            if query:
                current = self.tree.currentItem()
                if current is None or not self._is_visible(current):
                    first = self._first_visible()
                    if first is not None:
                        self.tree.setCurrentItem(first)
        finally:
            self.tree.blockSignals(False)

    @staticmethod
    def _is_visible(item: QTreeWidgetItem) -> bool:
        parent = item.parent()
        return not item.isHidden() and (parent is None or not parent.isHidden())

    def _first_visible(self) -> QTreeWidgetItem | None:
        for index in range(self.tree.topLevelItemCount()):
            item = self.tree.topLevelItem(index)
            if not item.isHidden():
                return item
        return None

    def _last_visible(self) -> QTreeWidgetItem | None:
        for index in range(self.tree.topLevelItemCount() - 1, -1, -1):
            item = self.tree.topLevelItem(index)
            if not item.isHidden():
                return item
        return None

    # --------------------------------------------------------------------------- keyboard
    def eventFilter(self, watched, event) -> bool:  # noqa: N802 - Qt naming
        if event.type() == QEvent.Type.KeyPress:
            key = event.key()
            if watched is self.filter and key in (Qt.Key.Key_Down, Qt.Key.Key_Up):
                self._focus_tree(last=key == Qt.Key.Key_Up)
                return True
            if watched is self.tree and key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                self._emit_target(self.tree.currentItem())
                return True
        return super().eventFilter(watched, event)

    def _focus_tree(self, last: bool = False) -> None:
        item = self._last_visible() if last else self._first_visible()
        if item is None:
            return
        self.tree.setCurrentItem(item)
        self.tree.scrollToItem(item)
        self.tree.setFocus()

    def activate_current(self) -> None:
        """Jump to the selected item, or to the first visible one when nothing is selected."""
        item = self.tree.currentItem()
        if item is None or not self._is_visible(item):
            item = self._first_visible()
        self._select_silently(item)
        self._emit_target(item)
        # Filter, Enter, then arrow keys: leave the cursor in the tree it just navigated.
        self.tree.setFocus()

    # -------------------------------------------------------------------------- selection
    def select_section(self, index: int) -> None:
        """Select top-level section ``index`` without emitting :attr:`target_selected`."""
        if not 0 <= index < self.tree.topLevelItemCount():
            return
        self._select_silently(self.tree.topLevelItem(index))

    def _select_silently(self, item: QTreeWidgetItem | None) -> None:
        if item is None:
            return
        self.tree.blockSignals(True)
        try:
            self.tree.setCurrentItem(item)
            self.tree.scrollToItem(item)
        finally:
            self.tree.blockSignals(False)

    def _on_current_changed(self, current, _previous) -> None:
        self._emit_target(current)

    def _on_item_activated(self, item, _column: int) -> None:
        self._emit_target(item)

    def _emit_target(self, item: QTreeWidgetItem | None) -> None:
        target = self.target(item)
        if target is not None:
            self.target_selected.emit(*target)


class HelpMixin:
    """Opens the help dialog and connects its navigation tree to the content widget."""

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
        nav = HelpNavigation(browser, dialog)

        # Compatibility shim, not the navigator: headless verifiers still ask ``window.help_jump``
        # for ``count()``, ``itemText()`` and ``setCurrentIndex()``, so the QComboBox stays alive,
        # populated and in step with the tree - just never shown. The tree is what the user uses.
        jump = QComboBox(dialog)
        jump.setObjectName("outline")
        for title in help_content.outline():
            jump.addItem(title, title)
        jump.setVisible(False)

        hint = QLabel("F1 也可以打开本页")
        hint.setObjectName("subtitleSmall")
        close = QPushButton("关闭")
        # Enter inside the filter must jump, not close the dialog: a dialog button is auto-default
        # unless told otherwise, and Qt routes Return to it after the line edit has handled it.
        close.setAutoDefault(False)
        close.setDefault(False)
        close.clicked.connect(dialog.close)

        row = QHBoxLayout()
        row.addWidget(hint)
        row.addStretch()
        row.addWidget(close)

        splitter = QSplitter(Qt.Orientation.Horizontal, dialog)
        splitter.setObjectName("helpSplitter")
        splitter.addWidget(nav)
        splitter.addWidget(browser)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setCollapsible(0, False)
        splitter.setCollapsible(1, False)
        splitter.setSizes([200, 760])
        nav.setMinimumWidth(170)

        layout = QVBoxLayout(dialog)
        layout.addWidget(splitter, 1)
        layout.addLayout(row)

        self.help_dialog = dialog
        self.help_browser = browser  # the old attribute name now points at the card page
        self.help_jump = jump
        self.help_nav = nav
        self.help_tree = nav.tree
        self.help_filter = nav.filter
        self.help_splitter = splitter
        self._help_nav_syncing = False

        nav.target_selected.connect(self._navigate_help)
        jump.currentIndexChanged.connect(self._on_help_jump_changed)
        dialog.show()

    def _navigate_help(self, index: int, heading: str, occurrence: int = 0) -> None:
        """Scroll to a tree target and keep the compatibility combo on the same section."""
        browser = getattr(self, "help_browser", None)
        if browser is None:
            return
        if heading:
            browser.jump_to_heading(index, heading, occurrence)
        else:
            browser.jump_to_section(index)
        jump = getattr(self, "help_jump", None)
        if jump is not None and jump.currentIndex() != index:
            # The combo is hidden; move it silently so a verifier reading currentIndex() sees the
            # section the tree selected, without bouncing the page through a second jump.
            self._help_nav_syncing = True
            try:
                jump.setCurrentIndex(index)
            finally:
                self._help_nav_syncing = False

    def _on_help_jump_changed(self, index: int) -> None:
        """A verifier (or the hidden combo) selected a section: move the page and the tree."""
        if index < 0 or getattr(self, "_help_nav_syncing", False):
            return
        browser = getattr(self, "help_browser", None)
        if browser is None:
            return
        browser.jump_to_section(index)
        nav = getattr(self, "help_nav", None)
        if nav is not None:
            nav.select_section(index)

    def _jump_in_help(self, title: object) -> None:
        """Scroll the help to a section named ``title`` (kept for callers of the old jump list)."""
        if not title:
            return
        browser = getattr(self, "help_browser", None)
        if browser is None:
            return
        browser.jump_to(title)
