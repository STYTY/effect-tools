"""The three columns, and the category edits the tree offers.

"Panels" means structure: building the widgets, wiring their signals, and handling the one thing
the tree does by itself (dropping documents onto a category, reparenting one category under
another). What those panels *display* is rendered by the module that owns that data - browsing in
``browse``, reading in ``preview``.

Two things here exist because the *human* side of the tool was weak, not because the machine side
was: the first-run empty state (a fresh database used to be a blank window with an unexplained
toolbar) and the rotating hint line under the category tree (the three things a new user cannot
discover by looking: drag-to-file, right-click-for-seeds, and the keyboard). Both are pure
presentation, which is why they live with the widget builders rather than with any data module.
"""

from __future__ import annotations

from PySide6.QtCore import QRect, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QMenu,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QTextBrowser,
    QTextEdit,
    QTreeWidget,
    QVBoxLayout,
    QWidget,
)

from knowledge_base.render import NOTION_STYLESHEET
from knowledge_base.ui.constants import (
    MODE_HELP,
    ROLE_ID,
    ROLE_KIND,
    SEARCH_MODES,
    SORT_MODES,
)
from knowledge_base.ui.treeview import MODE_LABELS as TREE_MODE_LABELS

#: A filing suggestion at or above this score is pre-checked in the review dialog. Measured on the
#: 60-document corpus: prototype similarity puts a clearly-matching document at >=0.93 and a
#: borderline one at 0.55-0.8, so 0.9 is the band where "accept without reading" is defensible.
#: Everything below it stays available but starts unchecked - accepting a whole low-confidence list
#: by reflex was the single riskiest default in the program.
SUGGESTION_AUTOCHECK = 0.9

#: Above this many rows, accepting asks first: the operation files documents and the user sees no
#: per-row confirmation, so one click used to be able to file a hundred of them.
SUGGESTION_CONFIRM_ABOVE = 20

#: The hint line under the category tree, rotated instead of stacked: three undiscoverable actions
#: do not fit in one line, and a second panel would cost more attention than the hints are worth.
TREE_HINTS: tuple[str, ...] = (
    "提示：把检索结果拖到分类上即可归类；双击分类可重命名",
    "提示：右键分类 →「添加种子文本…」，归档建议才会按你的分类给出结果",
    "提示：Ctrl+F 检索 · Esc 回到浏览 · F5 刷新 · Alt+←/→ 上一篇/下一篇",
)

#: The reading measure: the widest a line of body text is allowed to get, in px.
#:
#: Chosen from the font metric, not from taste. The preview's body font advances 13.00 px per CJK
#: glyph (``logs/text-metrics.txt``), so 760 px is 58.5 glyphs - inside the 40-75 glyph band a
#: readable measure lives in, and close to the 550 px (42 glyphs) the window has today. Anything
#: wider than this stops being width and becomes margin: ``PreviewMixin._apply_reading_measure``
#: centres the text inside whatever the reading column got.
READING_MEASURE_PX = 760

#: Breathing room kept beside the reading measure when the column is only just wide enough for it.
READING_MARGIN_MIN_PX = 34

#: Cap on the document list so the reading column - not the list - absorbs a wide canvas.
RESULTS_COLUMN_MAX_PX = 620

#: Bounds on the category tree column. The floor is the measured drag floor (``splitter-probe.txt``
#: reports the pane refusing to go below 240 px); the ceiling stops a wide canvas from widening a
#: navigation column that only has twelve rows of content in it.
TREE_COLUMN_MIN_PX = 240
TREE_COLUMN_MAX_PX = 320


def suggestion_tooltip(count: int) -> str:
    """Explain 「归档建议 (N)」 - including, above all, why N can legitimately be 0.

    A zero with no explanation reads as a broken feature, so the two real causes and the fix for
    each are spelled out here rather than left to be discovered.
    """
    if count:
        return f"当前有 {count} 条待审阅的归档建议。点击逐条确认；建议不会自动生效。"
    return (
        "当前没有归档建议。两种可能：\n"
        "1) 还没有给任何分类写「种子文本」——右键分类 →「添加种子文本…」，"
        "归档建议就是拿文档与这些示例做相似度比较得出的；\n"
        "2) 还没跑过「智能梳理」——建议是在梳理时算出来的，点一下即可。\n"
        "（两个分类以上、各写 2–5 条种子，效果最好。）"
    )


#: The glyph each preview action button shows, keyed by the label it keeps for the harness and the
#: tooltip. Icon + tooltip rather than text: the wireframe's whole point for this row is that the
#: five labels were competing with the title, and six controls cannot share 616 px.
#:
#: Deliberately plain symbols rather than emoji: ``🔒`` advances 18 px at 10pt, which is most of a
#: 28 px button, and Windows renders it as a colour glyph that a monochrome icon pixmap cannot show
#: faithfully. Every glyph here is a single monochrome character (measured with
#: ``_bootstrap/layout-icon-probe.py``).
ACTION_ICONS: dict[str, str] = {
    "上一篇": "↑",
    "下一篇": "↓",
    "锁定检阅": "⊘",
    "取消锁定": "⊙",
    "显示源码": "{ }",
    "显示渲染视图": "¶",
    "用系统默认程序打开": "↗",
}

#: Width of an icon button. 28 px keeps the seven controls of the preview header plus a title
#: inside the reading column at its narrowest, with 4 px between them.
ACTION_ICON_SIZE = QSize(28, 28)

#: Point size the glyph itself is drawn at inside a 28 px button. A symbol reads smaller than a CJK
#: label at the same size, so it is drawn a little larger than the button's own 9 pt font.
_ACTION_GLYPH_POINT = 10.0


def action_icon(glyph: str, size: QSize | None = None, colour: str = "#1f2328") -> QIcon:
    """Render ``glyph`` into an ``QIcon`` at ``size``.

    Why an icon and not text: two constraints pull in opposite directions. ``text()`` has to keep the
    full Chinese label because ``verify-browse-agile`` / ``e2e-kb-code-copy`` compare
    ``view_toggle.text()`` after a mode switch, and a 78 px text button does not fit beside a title.
    An icon answers both.

    Why not "paint the glyph in an eventFilter": that is what this first did, and it looked correct
    in the window while ``QWidget.grab()`` - which is how every screenshot in this project is taken,
    and how the redesign itself was evidenced - rendered **blank buttons**, because grab() renders
    the widget without dispatching a normal ``Paint`` event that an event filter sees. A control that
    is invisible to the project's own evidence tooling is not verified, so the glyph is a real icon
    drawn through ``QPushButton``'s own paint path. It is drawn into a box exactly ``size`` logical
    pixels big and at the device pixel ratio, so Qt shows it unscaled; rendering into a larger box
    and letting ``QIcon::pixmap`` scale it down is what turned the first attempt into a smudge.
    """
    size = size if size is not None else ACTION_ICON_SIZE
    ratio = 2  # render at 2x so the glyph stays crisp on a 200% display
    pixmap = QPixmap(size * ratio)
    pixmap.fill(Qt.GlobalColor.transparent)
    pixmap.setDevicePixelRatio(float(ratio))
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
    font = QFont(QApplication.font().family())
    font.setPointSizeF(_ACTION_GLYPH_POINT)
    painter.setFont(font)
    painter.setPen(QColor(colour))
    painter.drawText(
        QRect(0, 0, size.width(), size.height()),
        int(Qt.AlignmentFlag.AlignCenter), glyph,
    )
    painter.end()
    return QIcon(pixmap)


def _row_widget(layout) -> QWidget:
    """Wrap a layout in a plain widget that keeps exactly the height its content needs.

    Two reasons to wrap rather than nest the layout in the top bar's box layout:

    * a nested layout has no geometry of its own, so the harness cannot measure a row, and "the top
      bar is 109 px" is not actionable without "of which 28 is the title row" beside it;
    * a ``QWidget`` added to a box layout *expands* to fill it, so all three rows of the top bar
      were being stretched to a third of the bar each (45/50/50 px of a 175 px bar). A ``Fixed``
      vertical policy pins each row to its own size hint.
    """
    holder = QWidget()
    # Qt gives a layout a platform default margin (9 px here) unless it is told otherwise, which is
    # what turned a 27 px label into a 45 px "row". The top bar's own margin/spacing is the only
    # spacing in this card.
    layout.setContentsMargins(0, 0, 0, 0)
    holder.setLayout(layout)
    policy = holder.sizePolicy()
    policy.setVerticalPolicy(QSizePolicy.Policy.Fixed)
    policy.setHorizontalPolicy(QSizePolicy.Policy.Preferred)
    holder.setSizePolicy(policy)
    return holder


class _ReadingPane(QTextBrowser):
    """The reading surface, which re-centres its measure whenever it is resized.

    The measure has to follow the *pane*, not the window: the pane is what a splitter drag, a column
    cap change and a window resize all end up moving, and a measure computed from a stale viewport
    width is worse than no cap at all (measured: at 2560 px the margin stayed at the 1242 px value,
    so a line came out 1400 px - 107 CJK glyphs - wide). Doing it in the pane's own ``resizeEvent``
    means there is no ordering to get wrong.
    """

    def __init__(self, owner) -> None:
        super().__init__()
        self._owner = owner

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt naming
        super().resizeEvent(event)
        self._owner._apply_reading_measure()
        self._owner._elide_doc_title()


class _IconButton(QPushButton):
    """A fixed-size button that paints its icon and *not* its text.

    Three constraints have to hold at once, and each obvious way of meeting one breaks another:

    * the visible control must be a 28 px glyph (six Chinese labels cannot share a 616 px row);
    * ``text()`` must still read the full Chinese label, because ``verify-browse-agile`` and
      ``e2e-kb-code-copy`` compare ``view_toggle.text()`` and because a tooltip-less icon is not
      accessible;
    * ``QWidget.grab()`` - how every screenshot in this project is taken - must show the glyph.

    Measured, not guessed (``_bootstrap/layout-icon-form.py``):

    * ``color: transparent`` on the shared button rule renders **0 dark pixels**: Qt tints the QIcon
      with that colour, so the icon disappears along with the text. Per-widget it is the same.
    * Clearing ``text()`` works but throws away the harness contract.
    * Painting the glyph in an ``eventFilter`` looks right in the window and renders blank under
      ``grab()``, which does not dispatch the ``Paint`` event an event filter sees. That is the trap
      this class exists to avoid: a control invisible to the project's own evidence tooling is not
      verified.

    So: keep the label in ``text()``, and override ``paintEvent`` to draw the style's button frame
    plus the icon, never the text.
    """

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt naming
        return QSize(ACTION_ICON_SIZE)

    def minimumSizeHint(self) -> QSize:  # noqa: N802 - Qt naming
        return QSize(ACTION_ICON_SIZE)

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt naming
        from PySide6.QtWidgets import QStyle, QStyleOptionButton

        option = QStyleOptionButton()
        self.initStyleOption(option)
        option.text = ""
        option.icon = QIcon()
        painter = QPainter(self)
        # The frame first, then the icon: the text is deliberately never drawn.
        self.style().drawControl(QStyle.ControlElement.CE_PushButton, option, painter, self)
        icon = self.icon()
        if not icon.isNull():
            size = self.iconSize()
            icon.paint(
                painter, QRect((self.width() - size.width()) // 2,
                               (self.height() - size.height()) // 2,
                               size.width(), size.height()),
            )
        painter.end()


def _font_resolver(widget: QWidget) -> QFont:
    """The font ``widget`` will render with, including the size its stylesheet gives it.

    ``QWidget.font()`` is not that font: this theme sets its sizes in the stylesheet, and Qt only
    folds a stylesheet font into the widget's font once the widget is polished - which happens
    during layout, not at construction. Measuring with ``widget.font()`` therefore reports the
    inherited 10pt application font and every computed minimum height comes out too small, which is
    exactly the bug that used to clip a three-line label to two (P0-1). Resolving the declared size
    here gives the size the text will actually be drawn at, without depending on polish order.
    """
    import re

    font = QFont(widget.font())
    declared = re.search(r"font-size:\s*([0-9.]+)\s*(pt|px)", widget.styleSheet() or "")
    if declared is not None:
        value = float(declared.group(1))
        # QSS ``px`` and ``pt`` are the same request at a 96 dpi logical DPI (see theme.py), so a
        # px declaration converts the same way Qt's own font engine does it.
        font.setPointSizeF(value * 0.75 if declared.group(2) == "px" else value)
    return font


class _WrappingLabel(QLabel):
    """A word-wrapped label that reports the height it needs *at its allocated width*.

    The defect this fixes (found in the layout plan, ``_bootstrap/logs/layout-firstrun-geometry.txt``):
    a ``QLabel`` with ``setWordWrap(True)`` still answers ``sizeHint()`` with its single-line width,
    so a layout can hand it a height that fits one line and Qt then wraps the text and cuts the rest
    off. ``QSizePolicy.heightForWidth`` alone does not help - Qt only re-asks for the height when the
    label's *own* size policy has a vertical ``setHeightForWidth(True)``, which no amount of layout
    configuration on the parent can substitute for.

    So the height is computed here, from the real font, the real text and the real width. That makes
    the reported minimum agree with what Qt will paint.
    """

    def __init__(self, text: str = "", parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self.setWordWrap(True)
        self._natural_height = 0
        policy = self.sizePolicy()
        policy.setHeightForWidth(True)
        self.setSizePolicy(policy)

    def setText(self, text: str) -> None:  # noqa: N802 - Qt naming
        super().setText(text)
        self._measure()
        self.updateGeometry()

    def _measure(self) -> None:
        font = _font_resolver(self)
        metrics = QFontMetrics(font)
        width = max(self.width(), 1)
        # Wrapping only helps when there is a width to wrap into; before the first layout pass the
        # widget is 100 px wide (the Qt default), which would under-report the height.
        if not self.text() or width <= 1:
            self._natural_height = 0
            return
        bounds = metrics.boundingRect(0, 0, width, 10_000, int(Qt.TextFlag.TextWordWrap), self.text())
        self._natural_height = bounds.height()

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt naming
        self._measure()
        width = super().sizeHint().width()
        return QSize(width, max(self._natural_height, 1))

    def minimumSizeHint(self) -> QSize:  # noqa: N802 - Qt naming
        return self.sizeHint()

    def heightForWidth(self, width: int) -> int:  # noqa: N802 - Qt naming
        font = _font_resolver(self)
        if not self.text() or width <= 1:
            return max(QFontMetrics(font).height(), 1)
        bounds = QFontMetrics(font).boundingRect(
            0, 0, width, 10_000, int(Qt.TextFlag.TextWordWrap), self.text()
        )
        return bounds.height()

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt naming
        super().resizeEvent(event)
        self._measure()
        self.updateGeometry()


class CollectionTree(QTreeWidget):
    """Tree that accepts document drops from the result list and internal moves.

    Dropping *documents* assigns them to the target category; dropping a *category* onto
    another reparents it. Both are sent to the backend and the tree is rebuilt from its
    answer, so a rejected move (for example one that would create a cycle) self-corrects.
    """

    document_dropped = Signal(int, list)   # collection id, document ids
    collection_moved = Signal(int, object)  # collection id, new parent id or None

    def dropEvent(self, event) -> None:  # noqa: N802 - Qt naming
        source = event.source()
        target = self.itemAt(event.position().toPoint())
        target_id = target.data(0, ROLE_ID) if target is not None and target.data(0, ROLE_KIND) == "collection" else None

        if source is not None and source is not self:
            document_ids = [
                int(item.data(ROLE_ID))
                for item in source.selectedItems()
                if item.data(ROLE_ID) is not None
            ]
            if target_id is not None and document_ids:
                self.document_dropped.emit(int(target_id), document_ids)
            event.acceptProposedAction()
            return

        dragged = self.currentItem()
        if dragged is not None and dragged.data(0, ROLE_KIND) == "collection":
            self.collection_moved.emit(int(dragged.data(0, ROLE_ID)), target_id)
        event.acceptProposedAction()


class PanelsMixin:
    """Builds the header, toolbar, tree, results and preview panels."""

    # ------------------------------------------------------------------- build

    def _build_header(self) -> QWidget:
        """The one top bar: identity, scope, the search field, the model pill, the actions.

        This replaces a 95 px title panel plus a 54 px toolbar (161 px including the 12 px gap, 16%
        of a 1000 px window) with a single card. Three rows, and the row budget is the whole design:

        * 28 px - the app name, and the one control a first-time user should press (the model pill);
        * 34 px - the command line: scope breadcrumb, a 580 px search field, then the three icon
          buttons. The search box is the widest single control in the window on purpose; before this
          it was 300 px, narrower than the two secondary controls beside it;
        * 32 px - the action buttons, with 添加文件夹 as the only filled one.

        Deviations from the wireframe, both measured rather than preferred:

        1. The wireframe asks for 84 px total. Three rows cannot fit in 84 px: a 21 px title label
           alone reports a 26 px minimum height, and the 32 px button row plus a 34 px input row plus
           3 x 8 px of padding already exceed it. The bar lands at **102 px**, which still returns
           59 px (7.4% of the splitter) to the content.
        2. The wireframe also asks for 应用名/统计 on one row. The statistics string is 81 characters
           (~500 px at 9pt) and would have taken that width straight off the search field, so the
           stats moved into the app name's **tooltip** (plus ``帮助``, which the plan already
           suggests). ``stats_label`` itself stays alive and updated for the harness and for
           ``smoke-kb-window-ops.py``; it is simply no longer painted.
        """
        bar = QFrame()
        bar.setObjectName("topBar")

        # --- identity. ``stats_label`` is kept as a live, refreshed label (the harness reads it)
        # but is not laid out: its text lives in the tooltip instead of spending 500 px of row 1.
        self.app_title = QLabel("Knowledge Base")
        self.app_title.setObjectName("title")
        self.stats_label = QLabel("")
        self.stats_label.setObjectName("subtitle")
        self.stats_label.setVisible(False)
        self.subtitle_label = QLabel(f"本地知识库 · 数据库 {self.db_path}")
        self.subtitle_label.setObjectName("subtitle")
        self.subtitle_label.setVisible(False)

        self.model_chip = QPushButton("模型：查询中…")
        self.model_chip.setObjectName("modelChipUnknown")
        self.model_chip.setFixedHeight(32)
        self.model_chip.clicked.connect(self._on_model_chip)

        self.help_button = _IconButton("?")
        self.help_button.setObjectName("iconButton")
        self.help_button.setFixedSize(ACTION_ICON_SIZE)
        self.help_button.setIconSize(ACTION_ICON_SIZE - QSize(6, 6))
        self.help_button.setIcon(action_icon("?"))
        self.help_button.setToolTip("使用帮助（F1）\n窗口：启动即最大化；F11 切换全屏，Esc 退出全屏。")
        self.help_button.setStatusTip("使用帮助（F1）；F11 切换全屏，Esc 退出全屏")
        self.help_button.clicked.connect(self.open_help)
        self.settings_button = _IconButton("⚙")
        self.settings_button.setObjectName("iconButton")
        self.settings_button.setFixedSize(ACTION_ICON_SIZE)
        self.settings_button.setIconSize(ACTION_ICON_SIZE - QSize(6, 6))
        self.settings_button.setIcon(action_icon("⚙"))
        self.settings_button.setToolTip("设置：模型、后端进程、数据库与维护（含「更换数据库…」）")
        self.settings_button.clicked.connect(self.open_settings)

        # --- the command line: scope breadcrumb + search + pill + the two icon buttons.
        self.scope_breadcrumb = QPushButton("全部文档  ▾")
        self.scope_breadcrumb.setObjectName("scopeBreadcrumb")
        self.scope_breadcrumb.setToolTip("当前范围。点开可切换到某个分类、标签或最近查看。")
        self.scope_breadcrumb.setMinimumWidth(96)
        self.scope_breadcrumb.setMaximumWidth(320)
        self.scope_breadcrumb.clicked.connect(self._open_scope_menu)

        # The search box is built here, not in the results column: the search field is the primary
        # control of the whole window and it used to be 300 px - *narrower* than the two secondary
        # controls next to it in the middle column. Owned by the top bar it gets the row's stretch,
        # and ``self.search_input`` is still the same widget the browse mixin reads.
        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText("检索全文与语义（Ctrl+F）· 清空即回到浏览")
        self.search_input.setClearButtonEnabled(True)
        self.search_input.setMinimumWidth(240)
        self.search_input.setMaximumWidth(580)
        self.search_input.setFixedHeight(32)
        self.search_input.returnPressed.connect(self.run_search)
        self.search_input.textChanged.connect(self._on_search_text_changed)

        command_row = QHBoxLayout()
        command_row.setSpacing(8)
        command_row.addWidget(self.scope_breadcrumb, 0)
        command_row.addWidget(self.search_input, 1)
        # After the field's 580 px ceiling the model pill and the two icon buttons follow the
        # *right* edge rather than the search box's, so a wide canvas widens the gap instead of the
        # input. At 1240 px the field still gets ~450 px, which is what "primary control" means.
        command_row.addStretch(0)
        command_row.addWidget(self.model_chip, 0)
        command_row.addWidget(self.help_button, 0)
        command_row.addWidget(self.settings_button, 0)

        title_row = QHBoxLayout()
        title_row.setSpacing(8)
        title_row.addWidget(self.app_title, 0)
        title_row.addWidget(self.stats_label, 0)
        title_row.addWidget(self.subtitle_label, 0)
        title_row.addStretch(1)

        action_row = self._build_action_row()

        # Each row in its own widget: a nested layout has no geometry, and every number this change
        # is judged by is a per-row height.
        self.title_row = _row_widget(title_row)
        self.command_row = _row_widget(command_row)
        self.action_row = _row_widget(action_row)

        layout = QVBoxLayout(bar)
        layout.setContentsMargins(14, 8, 14, 8)
        layout.setSpacing(6)
        layout.addWidget(self.title_row)
        layout.addWidget(self.command_row)
        layout.addWidget(self.action_row)
        return bar

    def _build_action_row(self) -> QHBoxLayout:
        """The seven action buttons, on the top bar's third row.

        ``self.buttons`` keeps its historic order and meaning - ``_set_busy`` disables exactly this
        list, ``test_knowledge_base_usability`` pins ``buttons[1..3]``'s tooltips and the e2e reads
        ``buttons[3]``'s tooltip - so the row is built by appending in the same order as before.
        """
        row = QHBoxLayout()
        row.setSpacing(8)

        self.buttons: list[QPushButton] = []

        def add(label: str, slot, primary: bool = False) -> None:
            button = QPushButton(label)
            if primary:
                button.setObjectName("primaryButton")
            button.clicked.connect(slot)
            row.addWidget(button)
            self.buttons.append(button)

        add("添加文件夹", self._add_folder, primary=True)
        add("添加文件", self._add_files)
        add("增量同步", lambda: self._start_import(self._selected_source_paths()))
        add("智能梳理", self.run_analyze)
        # Every jargon button explains itself on hover: the names alone ("智能梳理", "归档建议",
        # "变更提案") do not say what the thing does, let alone why it might show nothing.
        self.buttons[0].setToolTip("选择一个包含 Markdown 的目录加进来，整棵目录树会一次性导入。")
        self.buttons[1].setToolTip("只导入选中的 Markdown 文件。")
        self.buttons[2].setToolTip(
            "重新扫描导入过的源目录：只处理内容发生变化的文件，未变的直接跳过。"
        )
        self.buttons[3].setToolTip(
            "智能梳理：扫描新增/变化的文本块，做多维度抽取（关键词、路径、日期……），"
            "并按各分类的种子文本算出归档建议。"
        )
        self.suggestion_button = QPushButton("归档建议")
        self.suggestion_button.clicked.connect(self.open_suggestions)
        self.suggestion_button.setToolTip(suggestion_tooltip(0))
        row.addWidget(self.suggestion_button)
        self.buttons.append(self.suggestion_button)
        # A borderless, inline label rather than a second panel: when the count is 0 it says so
        # where the eye already is (next to 智能梳理, the button that produces suggestions), and it
        # vanishes as soon as there are suggestions to review.
        self.suggestion_hint = QLabel("")
        self.suggestion_hint.setObjectName("subtitle")
        self.suggestion_hint.setWordWrap(True)
        self.suggestion_hint.setVisible(False)
        row.addWidget(self.suggestion_hint)
        # Count comes from the backend (proposal_counts); refresh_all keeps it current.
        self.proposal_button = QPushButton("变更提案")
        self.proposal_button.clicked.connect(self.open_proposals)
        # The count is refreshed by refresh_all, so set the explanation once here - unlike the
        # suggestion hint, this text does not change with the count.
        self.proposal_button.setToolTip(
            "变更提案：「已检阅」的内容被源文件或智能体改动时不会直接覆盖，而是生成一条提案，"
            "接受后才写入并重新锁定。"
        )
        row.addWidget(self.proposal_button)
        self.buttons.append(self.proposal_button)
        # 知识树: a menu, not a cycle button. Five shapes cannot be walked by clicking and reading
        # the label each time, and the menu lets the two library-wide views sit in their own group -
        # which is the distinction that was missing.
        self.tree_button = QPushButton(f"知识树：{TREE_MODE_LABELS[0][1]}")
        self.tree_button.clicked.connect(self._show_tree_menu)
        self.tree_button.setToolTip(
            "把知识显示成树，两种粒度：\n"
            "· 全库视角：按知识主题（同一主题横跨多篇时只出现一次）、按归档分类\n"
            "· 单篇视角：按标题层级、按目录结构、按梳理结果\n"
            "点按钮选择视图。"
        )
        row.addWidget(self.tree_button)
        self.buttons.append(self.tree_button)
        # 导出: one organised Markdown file. Sits beside 知识树 because the two answer the same
        # question - "what is in this library?" - one on screen and one as a document to hand over.
        self.export_button = QPushButton("导出整理稿")
        self.export_button.clicked.connect(self.open_export_dialog)
        self.export_button.setToolTip(
            "把知识库导出成一个**分层级的 Markdown 文档**：\n"
            "目录 + 整库知识汇总 + 每篇文档按选定方式归到章节下。\n"
            "文档自身的标题会自动降级，保证层级不冲突。"
        )
        row.addWidget(self.export_button)
        self.buttons.append(self.export_button)
        add("刷新", self.refresh_all)
        self.refresh_button = self.buttons[-1]
        self.refresh_button.setToolTip("重新读取文档统计、分类、标签、建议数与提案数（F5）。")
        row.addStretch(1)
        # One reversible action on the far right, as the wireframe has it: a scope is easy to lose
        # sight of, so clearing it stays one click away - but ``_set_busy`` must not disable it
        # (a running import is no reason to be unable to drop a filter), so it is not in the list.
        self.clear_scope_button = QPushButton("清除范围")
        self.clear_scope_button.setObjectName("ghostButton")
        self.clear_scope_button.setToolTip("把范围恢复成「全部文档」，等同于点范围 chip 上的 ×。")
        self.clear_scope_button.clicked.connect(self._clear_scope)
        self.clear_scope_button.setVisible(False)
        row.addWidget(self.clear_scope_button)
        return row

    def _build_tree_panel(self) -> QWidget:
        """The category column, whose header now owns the scope (P0-3).

        The scope used to be printed at the far right end of the toolbar - ``scope_label`` measured
        108x32 @(1369,136), i.e. **1304 px away** from the tree it scopes. It is a property of the
        tree, so it belongs to the tree's header: a chip reading ``全部文档 ×`` with the count of
        documents it applies to underneath.

        Two controls, one state. ``scope_label`` is the legacy name the verification scripts read,
        and it is still the label that carries ``当前范围：…`` (that text format is part of the
        harness contract, see ``_scope_display_text``); the ``×`` beside it and the breadcrumb in
        the top bar both call the same ``_clear_scope`` / tree selection, so ``_scope_kind`` /
        ``_scope_id`` / ``_scope_tag`` stay the single source of truth.
        """
        panel = QFrame()
        panel.setObjectName("panel")
        self.tree = CollectionTree()
        self.tree.setObjectName("tree")
        self.tree.setHeaderHidden(True)
        self.tree.setDragDropMode(QAbstractItemView.DragDropMode.DragDrop)
        self.tree.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.tree.itemSelectionChanged.connect(self._on_scope_changed)
        # Right-click offers the A layer's only input: seed examples for a category.
        self.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._tree_context_menu)
        self.tree.itemDoubleClicked.connect(self._rename_collection)
        self.tree.document_dropped.connect(self._drop_documents)
        self.tree.collection_moved.connect(self._move_collection)

        section = QLabel("分类结构")
        section.setObjectName("sectionLabel")

        self.scope_label = QPushButton("当前范围：全部文档")
        self.scope_label.setObjectName("scopeChipText")
        self.scope_label.setToolTip("当前范围：分类树选中的节点。点开可切换范围。")
        self.scope_label.clicked.connect(self._open_scope_menu)
        self.scope_clear_button = QPushButton("×")
        self.scope_clear_button.setObjectName("scopeChipClear")
        self.scope_clear_button.setFixedSize(22, 22)
        self.scope_clear_button.setToolTip("清除范围，回到「全部文档」。")
        self.scope_clear_button.clicked.connect(self._clear_scope)
        self.scope_detail = QLabel("")
        self.scope_detail.setObjectName("subtitleSmall")
        self.scope_detail.setToolTip("这个范围里有多少篇文档（随浏览结果更新）。")

        chip_layout = QHBoxLayout()
        chip_layout.setContentsMargins(8, 4, 5, 4)
        chip_layout.setSpacing(4)
        chip_layout.addWidget(self.scope_label, 1)
        chip_layout.addWidget(self.scope_clear_button)
        chip_inner = QVBoxLayout()
        chip_inner.setContentsMargins(0, 0, 0, 0)
        chip_inner.setSpacing(1)
        chip_inner.addLayout(chip_layout)
        chip_inner.addWidget(self.scope_detail)
        self.scope_chip = QWidget()
        self.scope_chip.setObjectName("scopeChip")
        self.scope_chip.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self.scope_chip.setLayout(chip_inner)

        self.collapse_tree_button = _IconButton("❮")
        self.collapse_tree_button.setObjectName("iconButton")
        self.collapse_tree_button.setFixedSize(ACTION_ICON_SIZE)
        self.collapse_tree_button.setIconSize(ACTION_ICON_SIZE - QSize(6, 6))
        self.collapse_tree_button.setIcon(action_icon("❮"))
        self.collapse_tree_button.setToolTip("折叠分类栏（阅读模式，Ctrl+\\）。")
        self.collapse_tree_button.clicked.connect(self._toggle_reading_mode)

        head = QHBoxLayout()
        head.setSpacing(8)
        head.addWidget(section, 0)
        head.addStretch(1)
        head.addWidget(self.collapse_tree_button, 0)
        head.setContentsMargins(0, 0, 0, 0)

        buttons = QHBoxLayout()
        for label, slot in (
            ("新建分类", self._create_collection),
            ("重命名", lambda: self._rename_collection(self.tree.currentItem())),
            ("删除", self._delete_collection),
        ):
            button = QPushButton(label)
            button.clicked.connect(slot)
            buttons.addWidget(button)

        hint = QLabel(TREE_HINTS[0])
        hint.setObjectName("subtitle")
        hint.setWordWrap(True)
        # Rotated, not stacked: the three undiscoverable actions share one compact line. The index
        # lives in a one-element list so the closure can advance it; a plain local would need a
        # ``nonlocal`` inside a lambda and read worse than it saves.
        self.tree_hint = hint
        self._tree_hint_index = [0]
        self._tree_hint_timer = QTimer(self)
        self._tree_hint_timer.setInterval(7000)
        self._tree_hint_timer.timeout.connect(self._advance_tree_hint)
        self._tree_hint_timer.start()

        head_row = _row_widget(head)
        self.tree_head_row = head_row
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)
        layout.addWidget(head_row)
        layout.addWidget(self.scope_chip)
        layout.addWidget(self.tree, 1)
        layout.addWidget(hint)
        layout.addLayout(buttons)
        return panel

    def _scope_display_text(self, name: str) -> str:
        """The one place the scope's label format is decided.

        ``当前范围：全部文档`` is what ``verify-ui-browse.py`` / ``probe-tag-scope.py`` and the
        usability run expect to find in ``window.scope_label.text()``, so the moving of the control
        must not change the string. The chip's ``×`` and the toolbar's 清除范围 are separate
        widgets; only this text is shared.
        """
        return f"当前范围：{name}"

    def _render_scope_chip(self) -> None:
        """Repaint the chip, the breadcrumb and the count from the one scope state."""
        name = getattr(self, "_scope_name", "全部文档") or "全部文档"
        text = self._scope_display_text(name)
        if getattr(self, "scope_label", None) is not None and self.scope_label.text() != text:
            self.scope_label.setText(text)
        self.scope_label.setToolTip(f"当前范围：{name}\n分类树选中的节点决定了浏览与检索覆盖哪些文档。")
        if getattr(self, "scope_breadcrumb", None) is not None:
            self.scope_breadcrumb.setText(f"{name}  ▾")
            self.scope_breadcrumb.setToolTip(
                f"当前范围：{name}\n点开可切换范围（分类 / 标签 / 最近查看）；✕ 在左侧分类栏的 chip 上。"
            )
        # The clear affordances only exist when there is something to clear: a × that can never do
        # anything is noise, and the plan's chip is a status surface first.
        active = not (self._scope_kind == "all" and self._scope_id is None and self._scope_tag is None)
        for widget in (getattr(self, "scope_clear_button", None),
                       getattr(self, "clear_scope_button", None)):
            if widget is not None:
                widget.setVisible(active)
        if getattr(self, "scope_detail", None) is not None:
            total = getattr(self, "_browse_total", 0)
            self.scope_detail.setText(
                f"作用于 {total} 篇文档" if total else "下面选中一项即可限定范围"
            )

    def _open_scope_menu(self) -> None:
        """The breadcrumb's menu: the same scopes the tree offers, one click away.

        Every entry selects the *tree item* rather than setting ``_scope_*`` itself, so the tree
        stays the single source of truth and the two displays cannot disagree. This is also what
        makes the breadcrumb more than decoration in reading mode, where the tree is collapsed.
        """
        menu = QMenu(self)
        menu.setToolTipsVisible(True)
        entries: list[tuple[str, QTreeWidgetItem | None, str]] = []

        def walk(item: QTreeWidgetItem, depth: int) -> None:
            if item.data(0, ROLE_KIND) != "tag_root":
                entries.append(("　" * depth + item.text(0).split("  (")[0], item, item.toolTip(0)))
            for index in range(item.childCount()):
                walk(item.child(index), depth + 1)

        for index in range(self.tree.topLevelItemCount()):
            walk(self.tree.topLevelItem(index), 0)

        menu.addAction("全部文档").triggered.connect(self._clear_scope)
        if entries:
            menu.addSeparator()
        for label, item, tip in entries:
            action = menu.addAction(label)
            if tip:
                action.setToolTip(tip)
            if item is not None:
                action.triggered.connect(
                    lambda _checked=False, target=item: self._select_scope_item(target)
                )
        self._scope_menu = menu
        menu.exec(self.scope_breadcrumb.mapToGlobal(self.scope_breadcrumb.rect().bottomLeft()))

    def _select_scope_item(self, item: QTreeWidgetItem) -> None:
        """Point the tree at ``item``; the tree's own signal does the rest."""
        self.tree.setCurrentItem(item)
        self.tree.scrollToItem(item)

    def _toggle_reading_mode(self) -> None:
        """Reading mode is P1; the button is here because the header's shape is P0.

        Saying so out loud beats a control that silently does nothing: the tooltip and the click
        both state what is available today.
        """
        self.statusBar().showMessage("阅读模式（折叠分类栏）在下一轮实现：P1-2。", 6000)


    def _advance_tree_hint(self) -> None:
        """Show the next hint. Cheap (one setText), and it stops when the widget is gone."""
        self._tree_hint_index[0] = (self._tree_hint_index[0] + 1) % len(TREE_HINTS)
        hint = getattr(self, "tree_hint", None)
        if hint is not None:
            hint.setText(TREE_HINTS[self._tree_hint_index[0]])

    def _build_results_panel(self) -> QWidget:
        """The middle column: browse the library, or search it. Never search-only.

        The column is a two-page stack: the normal search/browse content, and the first-run empty
        state. The stack is on purpose - a fresh database used to be a blank window with an
        unexplained toolbar, and the replacement has to cover exactly the same area (not sit beside
        it) so the empty list underneath cannot be mistaken for "everything is fine, it is just
        short".
        """
        panel = QFrame()
        panel.setObjectName("panel")

        self.results_content = self._build_results_content()
        self.empty_state = self._build_empty_state()
        self.results_stack = QStackedWidget()
        self.results_stack.addWidget(self.results_content)
        self.results_stack.addWidget(self.empty_state)
        # Start on the empty state: at construction nobody has answered yet, and the panel is the
        # honest thing to show while the first stats/browse replies are in flight. _render_empty_state
        # switches to the content page as soon as a reply says there are documents.
        self.results_stack.setCurrentWidget(self.empty_state)

        layout = QVBoxLayout(panel)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.results_stack, 1)
        return panel

    def _build_results_content(self) -> QWidget:
        """The search *mode* row, the sort row, the list stack and the result hint line.

        The search box itself now lives in the top bar (P0-2) and is handed to it by
        ``_build_scope_and_search_controls``; this page keeps the mode segmented control, which is
        what the box means rather than where it is. Keeping the segment here is also what keeps
        ``mode_box`` / ``mode_segment`` / ``mode_buttons`` in the same place the harness expects.
        """
        content = QWidget()
        search_row = self._build_scope_and_search_controls()

        browse_row = QHBoxLayout()
        self.browse_hint = QLabel("浏览")
        self.browse_hint.setObjectName("subtitle")
        self.sort_box = QComboBox()
        for label, value in SORT_MODES:
            self.sort_box.addItem(label, value)
        # The theme's 96 px combo minimum plus the 浏览/排序 labels is what pinned the middle column's
        # floor at 344 px, which at the 1240x760 minimum is width the reading column needs.
        self.sort_box.setMinimumWidth(110)
        self.sort_box.currentIndexChanged.connect(lambda _index: self.browse())
        browse_row.addWidget(self.browse_hint, 1)
        browse_row.addWidget(QLabel("排序"))
        browse_row.addWidget(self.sort_box)

        # Two views on purpose: the search list shows snippets and hit positions, the browse
        # view shows a dense table you can scan. Mixing them into one widget made both worse.
        self.browse_view = QTreeWidget()
        self.browse_view.setObjectName("tree")
        self.browse_view.setRootIsDecorated(False)
        self.browse_view.setAlternatingRowColors(False)
        self.browse_view.setUniformRowHeights(True)
        self.browse_view.setDragEnabled(True)
        self.browse_view.setHeaderLabels(["标题", "文本块", "修改时间"])
        self.browse_view.setColumnWidth(0, 240)
        self.browse_view.currentItemChanged.connect(self._show_browsed_document)

        self.result_list = QListWidget()
        self.result_list.setObjectName("list")
        self.result_list.setDragEnabled(True)
        self.result_list.currentRowChanged.connect(self._show_result)

        self.view_stack = QStackedWidget()
        self.view_stack.addWidget(self.browse_view)
        self.view_stack.addWidget(self.result_list)

        self.result_hint = QLabel("导入 Markdown 后即可浏览。")
        self.result_hint.setObjectName("subtitle")
        self.result_hint.setWordWrap(True)

        layout = QVBoxLayout(content)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)
        layout.addLayout(search_row)
        layout.addLayout(browse_row)
        layout.addWidget(self.result_hint)
        layout.addWidget(self.view_stack, 1)
        return content

    def _build_scope_and_search_controls(self) -> QHBoxLayout:
        """The search-mode pair, which is all the results column still owns of that row.

        The mode selector was 226 px and the search box 300 px; the box has moved to the top bar
        and the selector has shrunk to its three labels, so the row costs one 32 px line instead of
        a 35 px line plus a whole "浏览 / 检索" caption row above it.
        """
        # Search modes as a segmented control, each explained by a tooltip; the hidden combo
        # stays as the single source of truth so nothing else has to change.
        self.mode_box = QComboBox()
        self.mode_box.setVisible(False)
        for label, value in SEARCH_MODES:
            self.mode_box.addItem(label, value)
        self.mode_box.currentIndexChanged.connect(self._on_search_options_changed)

        self.mode_segment = QWidget()
        self.mode_segment.setObjectName("segment")
        segment_layout = QHBoxLayout(self.mode_segment)
        segment_layout.setContentsMargins(3, 3, 3, 3)
        segment_layout.setSpacing(2)
        self.mode_buttons: list[QPushButton] = []
        for label, value in SEARCH_MODES:
            button = QPushButton(label)
            button.setObjectName("segmentItem")
            button.setCheckable(True)
            button.setToolTip(MODE_HELP[value])
            button.clicked.connect(
                lambda _checked=False, value=value: self.mode_box.setCurrentIndex(
                    [item[1] for item in SEARCH_MODES].index(value)
                )
            )
            segment_layout.addWidget(button)
            self.mode_buttons.append(button)
        self.mode_buttons[0].setChecked(True)

        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(self.mode_box)
        row.addWidget(self.mode_segment, 0, Qt.AlignmentFlag.AlignLeft)
        row.addStretch(1)
        return row


    def _build_empty_state(self) -> QWidget:
        """The first-run panel: what this is, and the one button that makes it useful.

        A QStackedWidget page rather than a floating overlay, so "no documents" and "here are the
        documents" are mutually exclusive by construction. Both buttons call the *existing* window
        actions (``_add_folder``, ``open_help``) - the empty state adds an explanation, not a second
        code path into the import.

        Sizing is the fix for the measured defect (P0-1). Two things were wrong:

        * the card was pinned to the *centre* of a 558 px column with ``AlignHCenter`` while its
          wrapped-width hint (294 px) was honoured as if it were a request, so it never reached its
          own 460 px ceiling and the three-step explanation had only 240 px of text width;
        * the labels were plain wrapping ``QLabel``s, whose ``sizeHint()`` is a single line
          (238x96 was reported correctly, but the layout handed the label 32 px, i.e. two lines).

        Now the card fills its column up to 460 px and every text label is a ``_WrappingLabel``
        that reports the height for the width it actually got, so Qt's own layout can no longer
        under-allocate. ``emptyCard`` and ``emptyTitle`` keep their object names.
        """
        page = QWidget()
        card = QFrame()
        card.setObjectName("emptyCard")
        card.setMaximumWidth(460)

        title = _WrappingLabel("把你的 Markdown 目录加进来")
        title.setObjectName("emptyTitle")
        title.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        body = _WrappingLabel(
            "所有内容都只在本机处理：文档不离开这台电脑，数据库里只存索引与抽取结果。"
        )
        body.setObjectName("subtitle")
        body.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        steps = _WrappingLabel(
            "1. 点「添加文件夹」选择含 .md 的目录，导入后左侧会出现 📂 来源分类\n"
            "2. 中间栏可直接浏览与检索，右侧按 Notion 风格渲染整篇文档\n"
            "3. 想自动归类：右键分类添加「种子文本」，再点「智能梳理」"
        )
        steps.setObjectName("subtitleSmall")
        steps.setAlignment(Qt.AlignmentFlag.AlignLeft)

        add_folder = QPushButton("添加文件夹")
        add_folder.setObjectName("primaryButton")
        add_folder.clicked.connect(self._add_folder)
        add_folder.setToolTip("选择一个包含 Markdown 的目录加进来，整棵目录树会一次性导入。")
        open_help = QPushButton("查看帮助")
        open_help.setObjectName("ghostButton")
        open_help.clicked.connect(self.open_help)
        open_help.setToolTip("打开使用帮助（F1）。")
        buttons = QHBoxLayout()
        buttons.addStretch()
        buttons.addWidget(add_folder)
        buttons.addWidget(open_help)
        buttons.addStretch()

        inner = QVBoxLayout(card)
        inner.setContentsMargins(26, 24, 26, 24)
        inner.setSpacing(10)
        inner.addWidget(title)
        inner.addWidget(body)
        inner.addSpacing(4)
        inner.addWidget(steps)
        inner.addSpacing(6)
        inner.addLayout(buttons)

        outer = QVBoxLayout(page)
        outer.setContentsMargins(24, 24, 24, 24)
        outer.addStretch(1)
        # No AlignHCenter: the card is meant to take the column's width up to its own 460 px
        # ceiling, and centred at its hint width it could not. Both stretches keep it optically
        # centred vertically.
        outer.addWidget(card, 0)
        outer.addStretch(1)
        return page

    def _render_empty_state(self) -> None:
        """Show the first-run panel exactly when the database holds no documents.

        Driven by the ``stats`` reply (``documents``), with the last browse reply as the tiebreak
        while stats is still unknown - so it appears on a fresh database, disappears the moment an
        import lands, and comes back if the database is emptied again, without a request of its own.
        It is deliberately *not* driven by "the current scope has no rows": an empty category in a
        full library is a different situation and must keep showing the normal (empty) list.
        """
        total = self._stats.get("documents") if isinstance(getattr(self, "_stats", None), dict) else None
        if total is None:
            # No stats reply yet (start-up, or a database switch): the browse reply is the only
            # evidence available, and only when it actually arrived.
            if not getattr(self, "_browse_seen", False):
                return
            total = getattr(self, "_browse_total", 0)
        if int(total or 0) > 0:
            self.results_stack.setCurrentWidget(self.results_content)
            return
        self.results_stack.setCurrentWidget(self.empty_state)

    def _build_preview_panel(self) -> QWidget:
        """The reading column: a two-row header, then the page.

        P0-4. The old header put four controls in one row inside 616 px, and every one of them paid
        for it (``logs/layout-geometry.txt`` over a 642 px column): ``doc_title`` 196 px,
        ``outline_box`` 118 px, ``code_box`` 200 px, ``code_copy_button`` 78 px. Both combos were
        elided on screen - the plan's own annotated screenshot shows ``文档 000: 增）`` and
        ``1. python · def handler(payl`` - and the document's own title had less room than the code
        selector.

        The header is now two rows:

        * row 1 - the document title at its natural width. It is a label, it is the one thing that
          should not be truncated if there is room, and at 1600 px there is;
        * row 2 - ``大纲``, the code-block selector and 复制代码, i.e. "where inside this document do
          I want to be".

        Sizes are set so that the *measured* text fits, not so that the widgets look tidy. At the
        1240 px minimum the reading column is ~460 px wide, and 240 + 140 + 46 + 12 = 438 px of
        control fits inside it; at 1600 px the title gets the extra instead. ``_elide_doc_title``
        only elides when the label truly ran out of room and always keeps the full text in the
        tooltip (and in ``_doc_title_full``, which is what ``e2e-kb-code-copy`` compares).
        """
        panel = QFrame()
        panel.setObjectName("panel")
        self.preview = _ReadingPane(self)
        self.preview.setObjectName("preview")
        self.preview.setOpenExternalLinks(True)
        self.preview.setLineWrapMode(QTextEdit.LineWrapMode.WidgetWidth)
        document = self.preview.document()
        document.setDefaultStyleSheet(NOTION_STYLESHEET)
        # Replaced by _apply_reading_measure() as soon as the pane has a width: the margin is what
        # centres the 760 px reading measure inside a wider column.
        document.setDocumentMargin(READING_MARGIN_MIN_PX)
        # The reading pane has its own menu now: the stock one offers no way to lift a snippet out
        # of the page, which is the single most common thing a reader wants from a code block.
        self.preview.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.preview.customContextMenuRequested.connect(self._preview_context_menu)
        self._rendered_view = True
        self._reading_measure = READING_MEASURE_PX

        # Section outline for jumping around a long note without searching it.
        self.outline_box = QComboBox()
        self.outline_box.setObjectName("outline")
        self.outline_box.setToolTip("按标题层级跳转（跳转后标题会停在阅读区中部）。")
        self.outline_box.addItem("（无标题层级）", None)
        self.outline_box.setMinimumWidth(150)
        self.outline_box.setMaximumWidth(220)
        self.outline_box.currentIndexChanged.connect(self._jump_to_outline)

        # Copying a snippet should not require selecting it by hand. The two controls sit next to
        # the outline jump rather than in the bottom row: both answer "where in this document do I
        # want to be", and the bottom row's buttons act on the document as a whole. Both are hidden
        # (not disabled) whenever the document has no rendered code blocks - see
        # ``PreviewMixin._refresh_code_controls``.
        self.code_box = QComboBox()
        self.code_box.setObjectName("codeBlocks")
        self.code_box.setToolTip(
            "本文档的代码块：选中一个，预览会滚动到该块，再点「复制代码」即可复制为纯文本。"
        )
        self.code_box.setVisible(False)
        self.code_box.setMinimumWidth(180)
        self.code_box.setMaximumWidth(240)
        self.code_box.currentIndexChanged.connect(self._on_code_block_selected)
        self.code_copy_button = QPushButton("复制代码")
        self.code_copy_button.setObjectName("iconButton")
        self.code_copy_button.setFixedSize(46, 28)
        self.code_copy_button.setToolTip("把选中的代码块复制到剪贴板（纯文本，不含颜色与转义符）。")
        self.code_copy_button.setVisible(False)
        self.code_copy_button.clicked.connect(self._copy_selected_code_block)

        self.doc_title = QLabel("未选择文档")
        self.doc_title.setObjectName("title")
        self.doc_title.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.preview_info = QLabel("-")
        self.preview_info.setObjectName("subtitle")
        # How much of this document is review-locked. Without it, a sync that refuses to write an
        # approved chunk looks like a sync that silently did nothing.
        self.lock_label = QLabel("")
        self.lock_label.setObjectName("subtitleSmall")
        self.lock_label.setVisible(False)
        self.facets_label = QLabel("")
        self.facets_label.setObjectName("subtitleSmall")
        self.facets_label.setWordWrap(True)

        # The action row is icons + tooltips: six text buttons at 78 px each do not fit beside a
        # title in this column, which is exactly how the old row ended up squeezing the title to
        # 196 px. The tooltips keep every promise the labels made, and ``text()`` is left as the
        # full label because the harness reads the names, not the glyphs.
        previous = self._action_button("上一篇", lambda: self._step_document(-1))
        following = self._action_button("下一篇", lambda: self._step_document(1))
        # Reviewing a chunk is what protects it from being overwritten by the next sync, so the
        # action lives next to the reading controls: you lock what you have just read. Repeated
        # clicks walk through the document, one chunk at a time.
        self.lock_button = self._action_button("锁定检阅", self._toggle_chunk_lock)
        self.lock_button.setToolTip(
            "逐个文本块标记「已检阅」：已检阅的内容不会被增量同步静默覆盖，改动会变成「变更提案」。"
            "全部标记完之后，这个按钮会变成「取消锁定」。"
        )
        self.view_toggle = self._action_button("显示源码", self._toggle_preview_mode)
        self.view_toggle.setToolTip("在 Notion 渲染视图与原始 Markdown 之间切换。")
        self.open_button = self._action_button("用系统默认程序打开", self._open_in_editor)
        self.open_button.setToolTip("用系统默认程序打开这篇文档的源文件。")

        controls = QHBoxLayout()
        controls.setSpacing(6)
        controls.addWidget(QLabel("大纲"))
        controls.addWidget(self.outline_box, 0)
        controls.addWidget(self.code_box, 1)
        controls.addWidget(self.code_copy_button, 0)
        controls.addStretch(1)

        header = QHBoxLayout()
        header.setSpacing(6)
        header.addWidget(self.doc_title, 1)

        buttons = QHBoxLayout()
        buttons.setSpacing(4)
        for button in (previous, following, self.lock_button, self.view_toggle, self.open_button):
            buttons.addWidget(button)
        buttons.addStretch(1)

        layout = QVBoxLayout(panel)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)
        layout.addLayout(header)
        layout.addLayout(controls)
        layout.addWidget(self.preview, 1)
        layout.addWidget(self.preview_info)
        layout.addWidget(self.lock_label)
        layout.addWidget(self.facets_label)
        layout.addLayout(buttons)
        return panel

    def _action_button(self, label: str, slot) -> QPushButton:
        """A 28x28 icon button whose accessible name is still the Chinese label.

        ``text()`` keeps the label - the harness compares ``view_toggle.text()`` after a mode switch -
        while :class:`_IconButton` paints only the icon.
        """
        button = _IconButton(label)
        button.setObjectName("iconButton")
        button.setFixedSize(ACTION_ICON_SIZE)
        button.setIconSize(ACTION_ICON_SIZE - QSize(6, 6))
        button.setIcon(action_icon(ACTION_ICONS.get(label, label[:1])))
        button.setToolTip(label)
        button.clicked.connect(slot)
        button._glyph = ACTION_ICONS.get(label, label[:1])       # type: ignore[attr-defined]
        button._full_label = label                                # type: ignore[attr-defined]
        return button

    def _repaint_action_button(self, button: QPushButton, label: str) -> None:
        """Change which glyph an action button shows, keeping ``text()`` as the full label."""
        button._full_label = label                                # type: ignore[attr-defined]
        button._glyph = ACTION_ICONS.get(label, label[:1])        # type: ignore[attr-defined]
        button.setIcon(action_icon(button._glyph))                # type: ignore[attr-defined]
        button.setText(label)
        button.setToolTip(label)

    def _apply_reading_measure(self) -> None:
        """Centre the reading measure inside the reading column (27" canvas requirement).

        The column is allowed to grow with the window because that is where a wide canvas should
        go, but the *text* is not. At 1600 px the column is 642 px and the margin keeps its historic
        34 px; at 2560 px it is ~1500 px and the margin becomes ~370 px a side, so the line stays
        760 px (58 CJK glyphs) with symmetric whitespace instead of a 1500 px line.

        It is a document margin rather than a fixed-width child because the preview *is* the
        reading surface: widening the whitespace of the widget would paint a white-on-white border
        and change nothing about the line length. The margin is what QTextDocument folds into the
        line width.
        """
        width = self.preview.viewport().width() if hasattr(self, "preview") else 0
        if width <= 0:
            width = self.preview.width()
        # ``margin`` solves ``width - 2 * margin <= READING_MEASURE_PX``, so the measure is a real
        # ceiling rather than a target the layout can round past.
        margin = max(READING_MARGIN_MIN_PX, -(-(width - READING_MEASURE_PX) // 2))
        if margin != self._reading_measure:
            self._reading_measure = margin
            self.preview.document().setDocumentMargin(margin)

    def _line_measure_width(self) -> int:
        """The width one line of body text actually gets, for the measurement harness."""
        width = self.preview.viewport().width() if hasattr(self, "preview") else self.preview.width()
        return max(width - 2 * self._reading_measure, 1)

    def _elide_doc_title(self) -> None:
        """Fit the document title into its label, full text in the tooltip.

        Only elides when it must: at 1600 px the whole title fits, and the point of giving the title
        its own row was to stop the *code selector* from truncating it.
        """
        full = getattr(self, "_doc_title_full", "") or self.doc_title.text()
        if not full:
            return
        self._doc_title_full = full
        available = max(self.doc_title.width() - 4, 40)
        metrics = self.doc_title.fontMetrics()
        shown = full if metrics.horizontalAdvance(full) <= available else metrics.elidedText(
            full, Qt.TextElideMode.ElideRight, available
        )
        if self.doc_title.text() != shown:
            self.doc_title.setText(shown)
        self.doc_title.setToolTip(full if shown != full else "")

    def _create_collection(self) -> None:
        parent_item = self.tree.currentItem()
        parent_id = parent_item.data(0, ROLE_ID) if parent_item is not None and parent_item.data(0, ROLE_KIND) == "collection" else None
        name, ok = QInputDialog.getText(self, "新建分类", "分类名称：")
        if ok and name.strip():
            self._submit("collection_write", "create_collection", name=name.strip(), parent_id=parent_id)

    def _rename_collection(self, item: QTreeWidgetItem | None) -> None:
        if item is None or item.data(0, ROLE_KIND) != "collection":
            return
        current = item.text(0).split("  (")[0]
        name, ok = QInputDialog.getText(self, "重命名分类", "新的名称：", text=current)
        if ok and name.strip():
            self._submit("collection_write", "rename_collection", id=item.data(0, ROLE_ID), name=name.strip())

    def _delete_collection(self) -> None:
        item = self.tree.currentItem()
        if item is None or item.data(0, ROLE_KIND) != "collection":
            return
        confirmed = QMessageBox.question(
            self, "删除分类", "删除该分类及其子分类？\n\n文档与索引不会被删除，但文档在这些分类下的归类会被一并移除，且无法撤销。"
        )
        if confirmed == QMessageBox.StandardButton.Yes:
            self._submit("collection_write", "delete_collection", id=item.data(0, ROLE_ID))

    def _drop_documents(self, collection_id: int, document_ids: list[int]) -> None:
        if document_ids:
            self.statusBar().showMessage(f"正在归类 {len(document_ids)} 篇文档…")
            self._submit("collection_write", "assign_documents", collection_id=collection_id, document_ids=document_ids)

    def _move_collection(self, collection_id: int, parent_id: object) -> None:
        self._submit("collection_write", "move_collection", id=collection_id, parent_id=parent_id)
