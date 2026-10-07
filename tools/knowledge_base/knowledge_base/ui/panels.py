"""The three columns, and the category edits the tree offers.

"Panels" means structure: building the widgets, wiring their signals, and handling the one thing
the tree does by itself (dropping documents onto a category, reparenting one category under
another). What those panels *display* is rendered by the module that owns that data - browsing in
``browse``, reading in ``preview``.
"""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QMessageBox,
    QPushButton,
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
        header = QFrame()
        header.setObjectName("panel")
        title = QLabel("Knowledge Base")
        title.setObjectName("title")
        subtitle = QLabel(f"本地知识库 · 数据库 {self.db_path}")
        subtitle.setObjectName("subtitle")
        self.stats_label = QLabel("")
        self.stats_label.setObjectName("subtitle")

        group = QVBoxLayout()
        group.setSpacing(3)
        group.addWidget(title)
        group.addWidget(subtitle)
        group.addWidget(self.stats_label)

        self.model_chip = QPushButton("模型：查询中…")
        self.model_chip.setObjectName("primaryButton")
        self.model_chip.clicked.connect(self._on_model_chip)
        # Help sits next to the other dialogs; ghostButton keeps it visually secondary to the
        # model chip, which is the one control a first-time user should press.
        help_button = QPushButton("帮助")
        help_button.setObjectName("ghostButton")
        help_button.setToolTip("使用帮助（F1）")
        help_button.clicked.connect(self.open_help)
        settings = QPushButton("设置")
        settings.clicked.connect(self.open_settings)
        db_button = QPushButton("更换数据库…")
        db_button.clicked.connect(self._change_database)

        row = QHBoxLayout(header)
        row.setContentsMargins(18, 14, 18, 14)
        row.addLayout(group, 1)
        row.addWidget(help_button)
        row.addWidget(self.model_chip)
        row.addWidget(settings)
        row.addWidget(db_button)
        return header

    def _build_toolbar(self) -> QWidget:
        bar = QFrame()
        bar.setObjectName("panel")
        row = QHBoxLayout(bar)
        row.setContentsMargins(14, 10, 14, 10)
        row.setSpacing(10)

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
        self.suggestion_button = QPushButton("归档建议")
        self.suggestion_button.clicked.connect(self.open_suggestions)
        row.addWidget(self.suggestion_button)
        self.buttons.append(self.suggestion_button)
        # Count comes from the backend (proposal_counts); refresh_all keeps it current.
        self.proposal_button = QPushButton("变更提案")
        self.proposal_button.clicked.connect(self.open_proposals)
        row.addWidget(self.proposal_button)
        self.buttons.append(self.proposal_button)
        add("刷新", self.refresh_all)
        row.addStretch()
        self.scope_label = QLabel("检索范围：全部文档")
        self.scope_label.setObjectName("subtitle")
        clear_scope = QPushButton("清除范围")
        clear_scope.clicked.connect(self._clear_scope)
        self.buttons.append(clear_scope)
        row.addWidget(self.scope_label)
        row.addWidget(clear_scope)
        return bar

    def _build_tree_panel(self) -> QWidget:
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

        buttons = QHBoxLayout()
        for label, slot in (
            ("新建分类", self._create_collection),
            ("重命名", lambda: self._rename_collection(self.tree.currentItem())),
            ("删除", self._delete_collection),
        ):
            button = QPushButton(label)
            button.clicked.connect(slot)
            buttons.addWidget(button)

        hint = QLabel("提示：把检索结果拖到分类上即可归类")
        hint.setObjectName("subtitle")
        hint.setWordWrap(True)

        layout = QVBoxLayout(panel)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)
        layout.addWidget(QLabel("分类结构"))
        layout.addWidget(self.tree, 1)
        layout.addWidget(hint)
        layout.addLayout(buttons)
        return panel

    def _build_results_panel(self) -> QWidget:
        """The middle column: browse the library, or search it. Never search-only."""
        panel = QFrame()
        panel.setObjectName("panel")

        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText("检索全文与语义（Ctrl+F）· 清空即回到浏览")
        self.search_input.setClearButtonEnabled(True)
        self.search_input.returnPressed.connect(self.run_search)
        self.search_input.textChanged.connect(self._on_search_text_changed)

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

        search_row = QHBoxLayout()
        search_row.addWidget(self.search_input, 1)
        search_row.addWidget(self.mode_box)
        search_row.addWidget(self.mode_segment)

        browse_row = QHBoxLayout()
        self.browse_hint = QLabel("浏览")
        self.browse_hint.setObjectName("subtitle")
        self.sort_box = QComboBox()
        for label, value in SORT_MODES:
            self.sort_box.addItem(label, value)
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

        layout = QVBoxLayout(panel)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)
        layout.addWidget(QLabel("浏览 / 检索"))
        layout.addLayout(search_row)
        layout.addLayout(browse_row)
        layout.addWidget(self.result_hint)
        layout.addWidget(self.view_stack, 1)
        return panel

    def _build_preview_panel(self) -> QWidget:
        panel = QFrame()
        panel.setObjectName("panel")
        self.preview = QTextBrowser()
        self.preview.setObjectName("preview")
        self.preview.setOpenExternalLinks(True)
        self.preview.setLineWrapMode(QTextEdit.LineWrapMode.WidgetWidth)
        document = self.preview.document()
        document.setDefaultStyleSheet(NOTION_STYLESHEET)
        document.setDocumentMargin(34)  # the reading column's breathing room
        self._rendered_view = True

        # Section outline for jumping around a long note without searching it.
        self.outline_box = QComboBox()
        self.outline_box.setObjectName("outline")
        self.outline_box.addItem("（无标题层级）", None)
        self.outline_box.currentIndexChanged.connect(self._jump_to_outline)

        self.doc_title = QLabel("未选择文档")
        self.doc_title.setObjectName("title")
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

        previous = QPushButton("上一篇")
        previous.clicked.connect(lambda: self._step_document(-1))
        following = QPushButton("下一篇")
        following.clicked.connect(lambda: self._step_document(1))
        # Reviewing a chunk is what protects it from being overwritten by the next sync, so the
        # action lives next to the reading controls: you lock what you have just read. Repeated
        # clicks walk through the document, one chunk at a time.
        self.lock_button = QPushButton("锁定检阅")
        self.lock_button.setToolTip(
            "逐个文本块标记「已检阅」：已检阅的内容不会被增量同步静默覆盖，改动会变成「变更提案」。"
            "全部标记完之后，这个按钮会变成「取消锁定」。"
        )
        self.lock_button.clicked.connect(self._toggle_chunk_lock)
        self.view_toggle = QPushButton("显示源码")
        self.view_toggle.clicked.connect(self._toggle_preview_mode)
        open_button = QPushButton("用系统默认程序打开")
        open_button.clicked.connect(self._open_in_editor)

        header = QHBoxLayout()
        header.addWidget(self.doc_title, 1)
        header.addWidget(self.outline_box)
        buttons = QHBoxLayout()
        buttons.addWidget(previous)
        buttons.addWidget(following)
        buttons.addWidget(self.lock_button)
        buttons.addWidget(self.view_toggle)
        buttons.addWidget(open_button)
        buttons.addStretch()

        layout = QVBoxLayout(panel)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)
        layout.addLayout(header)
        layout.addWidget(self.preview, 1)
        layout.addWidget(self.preview_info)
        layout.addWidget(self.lock_label)
        layout.addWidget(self.facets_label)
        layout.addLayout(buttons)
        return panel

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
            self, "删除分类", "删除该分类及其子分类？（文档与索引不会被删除）"
        )
        if confirmed == QMessageBox.StandardButton.Yes:
            self._submit("collection_write", "delete_collection", id=item.data(0, ROLE_ID))

    def _drop_documents(self, collection_id: int, document_ids: list[int]) -> None:
        if document_ids:
            self.statusBar().showMessage(f"正在归类 {len(document_ids)} 篇文档…")
            self._submit("collection_write", "assign_documents", collection_id=collection_id, document_ids=document_ids)

    def _move_collection(self, collection_id: int, parent_id: object) -> None:
        self._submit("collection_write", "move_collection", id=collection_id, parent_id=parent_id)
