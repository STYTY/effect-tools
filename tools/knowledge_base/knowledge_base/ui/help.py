"""The in-app help window.

The help text itself lives in :mod:`knowledge_base.help` as data; this module only presents it.
It renders through ``help.to_html()``, which is the same Markdown pipeline the document preview
uses, so the help looks like a rendered document rather than a wall of source text.

Jumping to a section searches the *rendered* document for the heading text. That is deliberate:
``QTextBrowser`` has no ``centerCursor`` (that belongs to ``QPlainTextEdit``), and calling it here
would raise - the same mistake that once silently broke jump-to-hit in the preview pane. The
positioning therefore goes through :meth:`HelpMixin._centre_help_on`, which computes the scroll
offset by hand.
"""

from __future__ import annotations

from PySide6.QtGui import QTextCursor
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QTextBrowser,
    QTextEdit,
    QVBoxLayout,
)

from knowledge_base import help as help_content
from knowledge_base.render import NOTION_STYLESHEET
from knowledge_base.ui.constants import asset_icon


class HelpMixin:
    """Opens the help dialog and keeps its jump list in step with the browser."""

    def open_help(self) -> None:
        if self.help_dialog is not None and self.help_dialog.isVisible():
            self.help_dialog.raise_()
            return

        dialog = QDialog(self)
        dialog.setWindowTitle("使用帮助")
        dialog.setWindowIcon(asset_icon("knowledge-base"))
        dialog.resize(900, 700)
        dialog.setMinimumSize(640, 480)

        browser = QTextBrowser()
        browser.setOpenExternalLinks(True)
        browser.setLineWrapMode(QTextEdit.LineWrapMode.WidgetWidth)
        document = browser.document()
        document.setDefaultStyleSheet(NOTION_STYLESHEET)
        document.setDocumentMargin(34)  # the same reading column as the preview pane
        browser.setHtml(help_content.to_html())
        browser.moveCursor(QTextCursor.MoveOperation.Start)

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
        self.help_browser = browser
        self.help_jump = jump
        dialog.show()

    def _jump_in_help(self, title: object) -> None:
        """Scroll the help to a section, located by its rendered heading text."""
        if not title:
            return
        browser = getattr(self, "help_browser", None)
        if browser is None:
            return
        cursor = browser.document().find(str(title), QTextCursor(browser.document()))
        self._centre_help_on(cursor)

    def _centre_help_on(self, cursor: QTextCursor) -> None:
        """Put ``cursor`` in the middle of the help pane.

        Written out rather than delegated to ``centerCursor``, which a ``QTextBrowser`` does not
        have; the scroll position is computed from the cursor rectangle.
        """
        if cursor.isNull():
            return
        browser = self.help_browser
        browser.setTextCursor(cursor)
        browser.ensureCursorVisible()
        rectangle = browser.cursorRect(cursor)
        bar = browser.verticalScrollBar()
        bar.setValue(bar.value() + rectangle.top() - browser.viewport().height() // 3)
