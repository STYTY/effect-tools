"""The window's look: palette, font and the one stylesheet the whole UI shares.

The stylesheet is a module-level constant rather than a literal buried in a method call, so it reads
as what it is (data) and ``_apply_theme`` stays four lines of Qt calls.
"""

from __future__ import annotations

from PySide6.QtGui import QColor, QFont, QPalette
from PySide6.QtWidgets import QApplication


# Every font size below is in ``pt``, not ``px``, and that is a deliberate, measured choice
# (``_bootstrap/layout-dpi-probe.py``, ``_bootstrap/logs/dpi-probe.txt``). Qt 6 renders both units
# identically at the same declared size - ``15px`` and ``11.25pt`` produce the same 19.0 px line and
# the same 15.00 px CJK advance at dpr 1, 1.5 and 2 - because a point is defined against the
# *logical* DPI, which Qt's high-DPI mode pins at 96 while the device pixel ratio carries the
# scaling. The difference is what each unit answers to: ``px`` is a hard logical size, while ``pt``
# follows the user's own font/DPI preference, which is what a 27" panel at 150-200% expects. The
# conversions keep the logical sizes this theme already had: 21px = 15.75pt, 16px = 12pt,
# 12px = 9pt, 11px = 8.25pt, 9pt = 9pt.
STYLESHEET = """
            QWidget { color: #1f2328; }
            #title { font-size: 15.75pt; font-weight: 700; letter-spacing: 0.2px; }
            #subtitle, #subtitleSmall { color: #6b7280; font-size: 9pt; }
            #emptyTitle { font-size: 12pt; font-weight: 700; color: #1f2328; }
            #sectionLabel { color: #8a919e; font-size: 8.25pt; font-weight: 700; letter-spacing: 0.6px; }
            #panel {
                background: #ffffff; border: 1px solid #e8eaed; border-radius: 12px;
            }
            #card { background: #ffffff; border: 1px solid #e8eaed; border-radius: 12px; }
            /* the first-run panel: one centred card, same surface language as a document panel */
            #emptyCard { background: #ffffff; border: 1px solid #e8eaed; border-radius: 14px; }

            /* ------------------------------------------- the merged top bar (P0-2) */
            #topBar { background: #ffffff; border: 1px solid #e8eaed; border-radius: 12px; }
            /* the clickable scope breadcrumb: a button that reads like a path, not like a button */
            QPushButton#scopeBreadcrumb {
                background: transparent; border: 1px solid transparent; border-radius: 8px;
                padding: 3px 8px; font-weight: 600; color: #2f6fed; text-align: left;
            }
            QPushButton#scopeBreadcrumb:hover { background: #eef3fd; border-color: #dbe6fb; }
            /* the tree column's scope chip: a status surface with one × inside it */
            QWidget#scopeChip { background: #eef2f9; border: 1px solid #dfe6f2; border-radius: 10px; }
            QPushButton#scopeChipText {
                background: transparent; border: none; border-radius: 6px;
                color: #12233f; font-weight: 600; font-size: 9pt;
                padding: 1px 2px; text-align: left;
            }
            QPushButton#scopeChipText:hover { background: #dde5f4; }
            QPushButton#scopeChipClear {
                background: transparent; border: none; border-radius: 8px;
                color: #6b7280; font-weight: 700; font-size: 11pt; padding: 0px;
            }
            QPushButton#scopeChipClear:hover { background: #dbe4f4; color: #1f2328; }
            /* Icon-only buttons carry their label in a tooltip and their glyph in a QIcon.
               Deliberately NO ``color: transparent`` here: Qt tints a QIcon with the rule's colour
               when the stylesheet sets one, and "transparent" made the whole glyph invisible (form A
               in ``_bootstrap/layout-icon-form.py``: 0 dark pixels versus 4 without it). The buttons
               that have to keep a readable ``text()`` while showing only an icon therefore hide their
               text per widget, in ``PanelsMixin._icon_button_style``. */
            QPushButton#iconButton {
                background: #f7f8fa; border: 1px solid #e3e6ea; border-radius: 9px;
                padding: 0px; font-size: 9pt;
            }
            QPushButton#iconButton:hover { background: #eef1f5; border-color: #cfd6de; }
            QPushButton#iconButton:pressed { background: #e4e9f0; }
            QPushButton#iconButton:checked { background: #e7f0ff; border-color: #b9d2ff; color: #12233f; }

            /* ------------------------------------------------ inputs & navigation */
            QLineEdit {
                background: #f7f8fa; border: 1px solid #e3e6ea; border-radius: 9px;
                padding: 6px 11px; selection-background-color: #cfe0ff;
            }
            QLineEdit:focus { background: #ffffff; border: 1px solid #4c8dff; }
            QComboBox {
                background: #f7f8fa; border: 1px solid #e3e6ea; border-radius: 9px;
                padding: 7px 10px; min-width: 96px;
            }
            QComboBox:hover { background: #eef1f5; }
            QComboBox::drop-down { border: none; width: 20px; }
            QComboBox QAbstractItemView {
                background: #ffffff; border: 1px solid #e3e6ea; border-radius: 9px;
                padding: 4px; selection-background-color: #eaf1ff;
            }

            /* ------------------------------------------------------------ buttons */
            QPushButton {
                border-radius: 9px; padding: 5px 12px; font-weight: 600;
                background: #ffffff; color: #1f2328; border: 1px solid #dfe3e8;
            }
            QPushButton:hover { background: #f2f5f9; border-color: #cfd6de; }
            QPushButton:pressed { background: #e8edf4; }
            QPushButton:disabled { color: #a7adb6; background: #f4f5f7; border-color: #e8eaed; }
            QPushButton#primaryButton {
                background: #2f6fed; color: #ffffff; border: 1px solid #2f6fed;
            }
            QPushButton#primaryButton:hover { background: #2a63d4; }
            QPushButton#ghostButton { background: transparent; border-color: transparent; color: #4b5563; }
            QPushButton#ghostButton:hover { background: #eceff3; }
            QPushButton#dangerButton {
                background: #fdecec; color: #c02b2b; border: 1px solid #f6d3d3; padding: 5px 12px;
            }
            QPushButton#dangerButton:hover { background: #fbdcdc; }

            /* model pill: colour carries the state, so the text can stay short */
            QPushButton#modelChipReady {
                background: #e7f7ee; color: #0f7a43; border: 1px solid #c3ecd7;
            }
            QPushButton#modelChipIdle {
                background: #fff4e0; color: #96590c; border: 1px solid #f6e0b8;
            }
            QPushButton#modelChipUnknown {
                background: #f1f3f6; color: #6b7280; border: 1px solid #e3e6ea;
            }
            QPushButton#modelChipReady:hover, QPushButton#modelChipIdle:hover,
            QPushButton#modelChipUnknown:hover { background: #e9eef7; color: #1f2328; }

            /* ------------------------------------------------------- segmented UI */
            QWidget#segment { background: #eef0f4; border-radius: 10px; }
            QPushButton#segmentItem {
                background: transparent; border: none; border-radius: 8px;
                padding: 6px 12px; font-weight: 600; color: #5b6472;
            }
            QPushButton#segmentItem:hover { background: #e3e7ee; }
            QPushButton#segmentItem:checked { background: #ffffff; color: #1f2328; }
            QPushButton#segmentItem:checked:hover { background: #ffffff; }

            /* ----------------------------------------------------------- listings */
            QListWidget, QTreeWidget {
                background: #ffffff; border: none; outline: 0;
                alternate-background-color: #fafbfc;
            }
            QListWidget#list::item, QTreeWidget#tree::item {
                padding: 7px 9px; border-radius: 8px; margin: 1px 3px;
            }
            QListWidget#list::item:hover, QTreeWidget#tree::item:hover { background: #f2f5f9; }
            QListWidget#list::item:selected, QTreeWidget#tree::item:selected {
                background: #e7f0ff; color: #12233f;
            }
            QTreeWidget#tree::branch { background: transparent; }
            QHeaderView::section {
                background: #ffffff; border: none; border-bottom: 1px solid #eceef1;
                color: #8a919e; font-size: 8.25pt; font-weight: 700; padding: 7px 8px;
            }
            QTreeWidget::item:selected:active, QTreeWidget::item:selected:!active {
                background: #e7f0ff; color: #12233f;
            }

            /* ------------------------------------------------------------ reading */
            QTextBrowser#preview {
                background: #ffffff; border: 1px solid #ececeb; border-radius: 10px;
            }

            /* --------------------------------------------------------- status bar */
            QStatusBar {
                background: #ffffff; border-top: 1px solid #e8eaed; color: #6b7280;
            }
            QStatusBar::item { border: none; }
            QProgressBar#taskProgress {
                background: #eef0f4; border: none; border-radius: 4px; height: 8px;
            }
            QProgressBar#taskProgress::chunk { background: #2f6fed; border-radius: 4px; }
            QLabel#pillOk {
                background: #e7f7ee; color: #0f7a43; border-radius: 9px; padding: 3px 10px; font-size: 8.25pt;
            }
            QLabel#pillIdle {
                background: #f1f3f6; color: #6b7280; border-radius: 9px; padding: 3px 10px; font-size: 8.25pt;
            }
            QLabel#pillError {
                background: #fdecec; color: #c02b2b; border-radius: 9px; padding: 3px 10px; font-size: 8.25pt;
            }

            /* ------------------------------------------------------------ chrome */
            QSplitter::handle { background: transparent; width: 8px; }
            QSplitter::handle:hover { background: #e3e7ee; border-radius: 4px; }
            QScrollBar:vertical { background: transparent; width: 10px; margin: 2px; }
            QScrollBar::handle:vertical { background: #d8dce2; border-radius: 5px; min-height: 28px; }
            QScrollBar::handle:vertical:hover { background: #c3c9d2; }
            QScrollBar::add-line, QScrollBar::sub-line { height: 0; width: 0; }
            QScrollBar:horizontal { background: transparent; height: 10px; margin: 2px; }
            QScrollBar::handle:horizontal { background: #d8dce2; border-radius: 5px; min-width: 28px; }
            QTabWidget::pane { border: 1px solid #e8eaed; border-radius: 10px; background: #ffffff; }
            QTabBar::tab {
                background: transparent; color: #6b7280; padding: 7px 14px; margin-right: 4px;
                border-radius: 8px;
            }
            QTabBar::tab:selected { background: #eef2f9; color: #1f2328; font-weight: 600; }
            QToolTip {
                background: #1f2328; color: #f7f8fa; border: none; border-radius: 6px; padding: 6px 8px;
            }
            """


class ThemeMixin:
    """Applies the palette, the font and the shared stylesheet."""

    # ------------------------------------------------------------------- theme

    def _apply_theme(self) -> None:
        """A modern flat theme: soft surfaces, one accent, status pills, no heavy borders."""
        palette = self.palette()
        palette.setColor(QPalette.ColorRole.Window, QColor("#f4f5f7"))
        palette.setColor(QPalette.ColorRole.WindowText, QColor("#1f2328"))
        palette.setColor(QPalette.ColorRole.Highlight, QColor("#dbe7ff"))
        palette.setColor(QPalette.ColorRole.HighlightedText, QColor("#12233f"))
        self.setPalette(palette)
        QApplication.instance().setFont(QFont("Microsoft YaHei UI", 10))
        self.setStyleSheet(STYLESHEET)
