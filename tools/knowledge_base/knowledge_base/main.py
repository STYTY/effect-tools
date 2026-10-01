"""PySide6 front end.

The window is a pure view: it never opens the database, never loads a model and never reads
a document file. Every one of those operations is submitted to the backend process through
:class:`~knowledge_base.client.BackendClient` and the answer arrives as a Qt signal, so the
GUI thread only ever does rendering and input handling.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, QUrl, Signal
from PySide6.QtGui import (
    QColor,
    QDesktopServices,
    QFont,
    QIcon,
    QPalette,
    QTextCharFormat,
    QTextCursor,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSplitter,
    QStackedWidget,
    QTextBrowser,
    QTextEdit,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from knowledge_base.client import BackendClient
from knowledge_base.embed import DEFAULT_MODEL, MODEL_CATALOG
from knowledge_base.render import NOTION_STYLESHEET, markdown_to_html, plain_text_outline
from knowledge_base.store import default_db_path
from knowledge_base.textutil import search_terms

SEARCH_MODES = (("融合检索", "hybrid"), ("全文检索", "fts"), ("语义检索", "vector"))

#: What each search mode actually does, shown as a tooltip so the UI explains itself.
MODE_HELP = {
    "hybrid": (
        "融合检索（推荐）\n"
        "同时跑全文与语义两路，再用 RRF 融合排名。\n"
        "既能命中精确词，也能命中换了说法的同义表达。"
    ),
    "fts": (
        "全文检索\n"
        "SQLite FTS5 关键词匹配（bm25 排序），中文按双字切分。\n"
        "适合找确切的名字、路径、报错文本；不做同义扩展。"
    ),
    "vector": (
        "语义检索\n"
        "本地 ONNX 模型把查询与文本块编码成向量后做近邻检索。\n"
        "适合“意思相近但用词不同”的提问；需要先加载模型。"
    ),
}

SORT_MODES = (
    ("最近修改", "mtime"),
    ("最早修改", "mtime_asc"),
    ("标题", "title"),
    ("路径", "path"),
    ("体积", "size"),
    ("文本块数", "chunks"),
)

ROLE_KIND = Qt.ItemDataRole.UserRole       # 'all' | 'collection' | 'recent' | 'tag' | ...
ROLE_ID = Qt.ItemDataRole.UserRole + 1     # collection id or document id
ROLE_TAG = Qt.ItemDataRole.UserRole + 2    # tag name for tag nodes
ROLE_INDEX = Qt.ItemDataRole.UserRole + 3  # index into the current hit/document list

HEAVY_OPS = {"load_model", "import", "rebuild_fts", "purge", "vacuum", "reindex_vectors"}

# A modal dialog needs a human. When the window runs offscreen (automated verification) a
# modal box blocks the event loop until something is clicked that never will be, so error
# boxes are suppressed there and everything goes to the status bar instead.
HEADLESS = os.environ.get("QT_QPA_PLATFORM", "").lower() in {"offscreen", "minimal", "vnc"}

#: How long a cancel may stay unanswered before the backend is restarted to force it.
CANCEL_GRACE_SECONDS = 20


def _format_mtime(mtime_ns: int) -> str:
    """Relative time for the browsing table, Notion style."""
    if not mtime_ns:
        return "-"
    import datetime as _datetime

    stamp = _datetime.datetime.fromtimestamp(mtime_ns / 1_000_000_000)
    delta = _datetime.datetime.now() - stamp
    seconds = delta.total_seconds()
    if seconds < 90:
        return "刚刚"
    if seconds < 3600:
        return f"{int(seconds // 60)} 分钟前"
    if seconds < 86400:
        return f"{int(seconds // 3600)} 小时前"
    if delta.days < 30:
        return f"{delta.days} 天前"
    return stamp.strftime("%Y-%m-%d")


def asset_icon(name: str) -> QIcon:
    """Load a bundled icon, tolerating a missing asset directory."""
    for candidate in (
        Path(__file__).resolve().parents[3] / "assets" / "icons" / f"{name}.ico",
        Path(getattr(sys, "_MEIPASS", "")) / "assets" / "icons" / f"{name}.ico",
        Path(__file__).resolve().parent / "assets" / f"{name}.ico",
    ):
        if candidate.exists():
            return QIcon(str(candidate))
    return QIcon()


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


class SettingsDialog(QDialog):
    """Model, backend and maintenance settings. All actions go through the backend."""

    def __init__(self, window: "KnowledgeBaseWindow") -> None:
        super().__init__(window)
        self.window = window
        self.setWindowTitle("设置")
        self.setMinimumWidth(560)
        layout = QVBoxLayout(self)

        # ---- model ------------------------------------------------------
        model_box = QFrame()
        model_box.setObjectName("panel")
        form = QFormLayout(model_box)
        form.setContentsMargins(14, 12, 14, 12)

        self.model_combo = QComboBox()
        for spec in MODEL_CATALOG:
            self.model_combo.addItem(f"{spec.label} · {spec.license} · {spec.size_gb:.2f} GB", spec.model_id)
        self.status_value = QLabel("查询中…")
        self.cache_value = QLabel("-")
        self.cache_value.setWordWrap(True)
        self.dir_value = QLabel("-")
        self.dir_value.setWordWrap(True)
        self.source_value = QLabel("-")
        self.source_value.setWordWrap(True)
        self.preset_value = QLabel("-")

        form.addRow("当前模型", self.status_value)
        form.addRow("选择模型", self.model_combo)
        form.addRow("模型缓存", self.cache_value)
        form.addRow("模型目录", self.dir_value)
        form.addRow("下载源（按顺序）", self.source_value)
        form.addRow("预置模型", self.preset_value)

        buttons = QHBoxLayout()
        self.load_button = QPushButton("一键加载模型")
        self.load_button.setObjectName("primaryButton")
        self.load_button.clicked.connect(self._load_model)
        self.offline_button = QPushButton("导入离线模型包…")
        self.offline_button.clicked.connect(self._import_offline)
        self.export_button = QPushButton("导出离线模型包…")
        self.export_button.clicked.connect(self._export_offline)
        self.dir_button = QPushButton("更改模型目录…")
        self.dir_button.clicked.connect(self._choose_dir)
        for widget in (self.load_button, self.offline_button, self.export_button, self.dir_button):
            buttons.addWidget(widget)
        buttons.addStretch()
        form.addRow("", self._wrap(buttons))
        layout.addWidget(model_box)

        # ---- backend ----------------------------------------------------
        backend_box = QFrame()
        backend_box.setObjectName("panel")
        backend_form = QFormLayout(backend_box)
        backend_form.setContentsMargins(14, 12, 14, 12)
        self.backend_value = QLabel("查询中…")
        self.db_value = QLabel(str(window.db_path))
        self.db_value.setWordWrap(True)
        restart = QPushButton("重启后端进程")
        restart.clicked.connect(self._restart_backend)
        backend_form.addRow("后端进程", self.backend_value)
        backend_form.addRow("数据库", self.db_value)
        backend_form.addRow("", restart)
        layout.addWidget(backend_box)

        # ---- agent bridge ----------------------------------------------
        agent_box = QFrame()
        agent_box.setObjectName("panel")
        agent_form = QFormLayout(agent_box)
        agent_form.setContentsMargins(16, 14, 16, 14)
        self.agent_command = QLineEdit()
        self.agent_command.setPlaceholderText("留空＝只用本地规则；例如 opencode -p {prompt} -f json -q")
        save_agent = QPushButton("保存命令")
        save_agent.clicked.connect(
            lambda: self.window.run_light("set_agent", command=self.agent_command.text().strip())
        )
        command_row = QWidget()
        command_row.setLayout(QHBoxLayout())
        command_row.layout().setContentsMargins(0, 0, 0, 0)
        command_row.layout().addWidget(self.agent_command, 1)
        command_row.layout().addWidget(save_agent)

        self.queue_value = QLabel("-")
        self.queue_value.setWordWrap(True)
        export_button = QPushButton("导出任务包")
        export_button.clicked.connect(
            lambda: self.window.run_heavy("export_agent_tasks", collection_id=self.window._scope_id)
        )
        collect_button = QPushButton("吸收智能体结果")
        collect_button.clicked.connect(lambda: self.window.run_heavy("collect_agent_results"))
        queue_row = QWidget()
        queue_row.setLayout(QHBoxLayout())
        queue_row.layout().setContentsMargins(0, 0, 0, 0)
        queue_row.layout().addWidget(export_button)
        queue_row.layout().addWidget(collect_button)
        queue_row.layout().addStretch()

        agent_form.addRow("智能体命令", command_row)
        agent_form.addRow("任务队列", self.queue_value)
        agent_form.addRow("", queue_row)
        layout.addWidget(agent_box)

        # ---- maintenance ------------------------------------------------
        maintenance = QFrame()
        maintenance.setObjectName("panel")
        row = QHBoxLayout(maintenance)
        row.setContentsMargins(14, 12, 14, 12)
        for label, op in (
            ("重建全文索引", "rebuild_fts"),
            ("重建向量索引", "reindex_vectors"),
            ("清理已删除", "purge"),
            ("压缩数据库", "vacuum"),
        ):
            button = QPushButton(label)
            button.clicked.connect(lambda _checked=False, operation=op: self._run_maintenance(operation))
            row.addWidget(button)
        row.addStretch()
        layout.addWidget(maintenance)

        close = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        close.rejected.connect(self.reject)
        close.accepted.connect(self.accept)
        layout.addWidget(close)

    @staticmethod
    def _wrap(inner) -> QWidget:
        holder = QWidget()
        holder.setLayout(inner)
        return holder

    def refresh(self, status: dict, stats: dict, backend_alive: bool, pid: int | None) -> None:
        loaded = bool(status.get("loaded"))
        available = bool(status.get("available"))
        state = "已加载到内存" if loaded else ("未加载" if available or status.get("cached") else "未加载（未下载）")
        self.status_value.setText(
            f"{status.get('model_id')}  ·  {status.get('license')}  ·  {status.get('dim')} 维  ·  {state}"
        )
        self.cache_value.setText(
            f"{'已缓存' if status.get('cached') else '未缓存'}  ·  {status.get('model_folder')}"
        )
        self.dir_value.setText(str(status.get("cache_dir")))
        reason = status.get("reason")
        if reason:
            self.status_value.setText(self.status_value.text() + f"\n{reason}")
        sources = status.get("sources") or []
        if sources:
            self.source_value.setText(
                " → ".join(f"{item['name']}" for item in sources) + f"\n{status.get('repo', '')}"
            )
        self.preset_value.setText(
            "已随安装包提供（无需联网）" if status.get("preset") else "未随安装包提供（首次使用时下载）"
        )
        self.backend_value.setText(
            f"{'运行中' if backend_alive else '已停止'}  pid={pid}  数据库 {stats.get('documents', 0)} 篇 / "
            f"{stats.get('chunks', 0)} 块 / {stats.get('embeddings', 0)} 向量"
        )
        index = self.model_combo.findData(status.get("model_id"))
        if index >= 0:
            self.model_combo.setCurrentIndex(index)

    def _load_model(self) -> None:
        model_id = self.model_combo.currentData()
        self.window.apply_model_and_load(model_id, cache_dir=str(self.window.model_cache) if self.window.model_cache else None)

    def _import_offline(self) -> None:
        chosen, _filter = QFileDialog.getOpenFileName(self, "选择离线模型包", "", "模型包 (*.zip)")
        if chosen:
            self.window.load_model(offline_pack=chosen)

    def _choose_dir(self) -> None:
        chosen = QFileDialog.getExistingDirectory(self, "选择模型目录", str(self.window.model_cache or Path.home()))
        if chosen:
            self.window.set_model_cache(chosen)

    def _export_offline(self) -> None:
        """Zip the cached model so another machine can be set up with no internet."""
        chosen, _filter = QFileDialog.getSaveFileName(
            self, "导出离线模型包", "bge-small-zh-v1.5.zip", "模型包 (*.zip)"
        )
        if chosen:
            self.window.run_heavy("export_model_pack", archive=chosen)

    def _restart_backend(self) -> None:
        self.window.restart_backend()

    def _run_maintenance(self, op: str) -> None:
        self.window.run_heavy(op)


class KnowledgeBaseWindow(QMainWindow):
    def __init__(self, db_path: Path | None = None, model_cache: str | None = None) -> None:
        super().__init__()
        self.db_path = Path(db_path) if db_path else default_db_path()
        self.model_cache: str | None = model_cache

        self.client = BackendClient({"db_path": str(self.db_path), "model_cache": model_cache})
        self.client.ready.connect(self._on_backend_ready)
        self.client.progress.connect(self._on_progress)
        self.client.finished.connect(self._on_finished)
        self.client.failed.connect(self._on_failed)
        self.client.crashed.connect(self._on_crashed)
        self.client.log.connect(lambda message: self.statusBar().showMessage(message, 6000))

        self._purpose: dict[int, str] = {}
        self._heavy_rid: int | None = None
        self._cancel_requested = False
        self._cancel_deadline = 0.0
        self._search_rid: int | None = None
        self._browse_rid: int | None = None
        self._count_rid: int | None = None
        self._stats: dict = {}
        self._collections: list[dict] = []
        self._tags: list[dict] = []
        self._recent: list[dict] = []
        self._hits: list[dict] = []
        self._documents: list[dict] = []
        self._scope_id: int | None = None
        self._scope_kind: str = "all"
        self._scope_tag: str | None = None
        self._scope_name = "全部文档"
        self._active_index = 0
        self._active_source = "browse"
        self._tree_dirty = False
        self.suggestion_dialog = None
        self.suggestion_list = None
        self.facets_ready = False
        self._current_document: dict | None = None
        self._model_status: dict = {}
        self.settings_dialog: SettingsDialog | None = None

        self.setWindowTitle("Knowledge Base")
        self.setWindowIcon(asset_icon("knowledge-base"))
        self.setMinimumSize(1240, 760)
        self._build_ui()
        self._apply_theme()
        self._install_shortcuts()
        self._set_busy(False)

        # First round of queries; everything is asynchronous.
        self.refresh_all()
        QTimer.singleShot(400, lambda: self._submit("model_status", "model_status"))

    # ------------------------------------------------------------------ build

    def _build_ui(self) -> None:
        root = QWidget()
        layout = QVBoxLayout(root)
        layout.setContentsMargins(20, 18, 20, 14)
        layout.setSpacing(12)
        layout.addWidget(self._build_header())
        layout.addWidget(self._build_toolbar())

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.addWidget(self._build_tree_panel())
        splitter.addWidget(self._build_results_panel())
        splitter.addWidget(self._build_preview_panel())
        splitter.setSizes([280, 440, 460])
        layout.addWidget(splitter, 1)
        self.setCentralWidget(root)

        self.progress = QProgressBar()
        self.progress.setObjectName("taskProgress")
        self.progress.setMaximumWidth(240)
        self.progress.setTextVisible(False)
        self.progress.setVisible(False)
        self.statusBar().addPermanentWidget(self.progress)
        self.cancel_button = QPushButton("取消")
        self.cancel_button.setObjectName("dangerButton")
        self.cancel_button.setVisible(False)
        self.cancel_button.clicked.connect(self._cancel_heavy)
        self.statusBar().addPermanentWidget(self.cancel_button)
        self.task_button = QPushButton("任务详情")
        self.task_button.setObjectName("ghostButton")
        self.task_button.setVisible(False)
        self.task_button.clicked.connect(self._open_task_report)
        self.statusBar().addPermanentWidget(self.task_button)
        self.backend_label = QLabel("● 后端启动中")
        self.backend_label.setObjectName("pillIdle")
        self.statusBar().addPermanentWidget(self.backend_label)
        self.statusBar().showMessage("就绪")

        # A cancel the worker never answers must not strand the window in "busy" forever.
        self._cancel_timer = QTimer(self)
        self._cancel_timer.setInterval(500)
        self._cancel_timer.timeout.connect(self._check_cancel_deadline)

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
        settings = QPushButton("设置")
        settings.clicked.connect(self.open_settings)
        db_button = QPushButton("更换数据库…")
        db_button.clicked.connect(self._change_database)

        row = QHBoxLayout(header)
        row.setContentsMargins(18, 14, 18, 14)
        row.addLayout(group, 1)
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
        self.facets_label = QLabel("")
        self.facets_label.setObjectName("subtitleSmall")
        self.facets_label.setWordWrap(True)

        previous = QPushButton("上一篇")
        previous.clicked.connect(lambda: self._step_document(-1))
        following = QPushButton("下一篇")
        following.clicked.connect(lambda: self._step_document(1))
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
        buttons.addWidget(self.view_toggle)
        buttons.addWidget(open_button)
        buttons.addStretch()

        layout = QVBoxLayout(panel)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)
        layout.addLayout(header)
        layout.addWidget(self.preview, 1)
        layout.addWidget(self.preview_info)
        layout.addWidget(self.facets_label)
        layout.addLayout(buttons)
        return panel

    def _install_shortcuts(self) -> None:
        """Keyboard-first browsing: the library should be navigable without the mouse."""
        from PySide6.QtGui import QKeySequence, QShortcut

        for sequence, slot in (
            ("Ctrl+F", self._focus_search),
            ("Esc", self._clear_search),
            ("F5", self.refresh_all),
            ("Alt+Right", lambda: self._step_document(1)),
            ("Alt+Left", lambda: self._step_document(-1)),
            ("Ctrl+E", lambda: self.browse()),
        ):
            QShortcut(QKeySequence(sequence), self, activated=slot)

    def _apply_theme(self) -> None:
        """A modern flat theme: soft surfaces, one accent, status pills, no heavy borders."""
        palette = self.palette()
        palette.setColor(QPalette.ColorRole.Window, QColor("#f4f5f7"))
        palette.setColor(QPalette.ColorRole.WindowText, QColor("#1f2328"))
        palette.setColor(QPalette.ColorRole.Highlight, QColor("#dbe7ff"))
        palette.setColor(QPalette.ColorRole.HighlightedText, QColor("#12233f"))
        self.setPalette(palette)
        QApplication.instance().setFont(QFont("Microsoft YaHei UI", 10))
        self.setStyleSheet(
            """
            QWidget { color: #1f2328; }
            #title { font-size: 21px; font-weight: 700; letter-spacing: 0.2px; }
            #subtitle, #subtitleSmall { color: #6b7280; font-size: 12px; }
            #sectionLabel { color: #8a919e; font-size: 11px; font-weight: 700; letter-spacing: 0.6px; }
            #panel {
                background: #ffffff; border: 1px solid #e8eaed; border-radius: 12px;
            }
            #card { background: #ffffff; border: 1px solid #e8eaed; border-radius: 12px; }

            /* ------------------------------------------------ inputs & navigation */
            QLineEdit {
                background: #f7f8fa; border: 1px solid #e3e6ea; border-radius: 9px;
                padding: 8px 11px; selection-background-color: #cfe0ff;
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
                border-radius: 9px; padding: 7px 14px; font-weight: 600;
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
                color: #8a919e; font-size: 11px; font-weight: 700; padding: 7px 8px;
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
                background: #e7f7ee; color: #0f7a43; border-radius: 9px; padding: 3px 10px; font-size: 11px;
            }
            QLabel#pillIdle {
                background: #f1f3f6; color: #6b7280; border-radius: 9px; padding: 3px 10px; font-size: 11px;
            }
            QLabel#pillError {
                background: #fdecec; color: #c02b2b; border-radius: 9px; padding: 3px 10px; font-size: 11px;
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
        )

    # ------------------------------------------------------------------- ipc

    def _submit(self, purpose: str, op: str, **args) -> int:
        rid = self.client.submit(op, **args)
        self._purpose[rid] = purpose
        return rid

    def _on_backend_ready(self, payload: dict) -> None:
        # The ready message carries the worker's own report; take the pid out of it rather than
        # dumping the raw dict into the status bar (which is what used to show up).
        identifier = payload.get("pid") if isinstance(payload, dict) else None
        if not isinstance(identifier, int):
            worker = payload.get("worker") if isinstance(payload, dict) else None
            identifier = worker.get("pid") if isinstance(worker, dict) else None
        self.backend_label.setText(f"● 后端 {identifier}" if identifier else "● 后端已就绪")
        self.backend_label.setObjectName("pillOk")
        self._restyle(self.backend_label)
        self.statusBar().showMessage("后端就绪", 4000)
        self.refresh_all()
        self._submit("model_status", "model_status")

    def _restyle(self, widget) -> None:
        """Re-apply the stylesheet after an objectName change (Qt caches the old rule)."""
        widget.style().unpolish(widget)
        widget.style().polish(widget)

    def _on_crashed(self, message: str) -> None:
        # The worker died: whatever it was doing is over, so never keep the busy state.
        if self._heavy_rid is not None:
            self._finish_heavy(cancelled=self._cancel_requested, message="后端已停止")
        self.backend_label.setText("● 后端已停止")
        self.backend_label.setObjectName("pillError")
        self._restyle(self.backend_label)
        self.backend_label.setText("后端已停止")
        QMessageBox.critical(
            self,
            "后端进程异常",
            f"{message}\n\n可以在「设置」中点击「重启后端进程」恢复。",
        )

    def _on_progress(self, rid: int, done: int, total: int, text: str) -> None:
        if self._heavy_rid is not None and rid != self._heavy_rid:
            return
        if total <= 0:
            self.progress.setRange(0, 0)
        else:
            self.progress.setRange(0, total)
            self.progress.setValue(min(done, total))
        self.statusBar().showMessage(f"{done}/{total}  {text}")

    def _on_finished(self, rid: int, data: object) -> None:
        purpose = self._purpose.pop(rid, None)
        if rid == self._heavy_rid:
            payload = data if isinstance(data, dict) else {}
            cancelled = bool(payload.get("cancelled")) or self._cancel_requested
            self._finish_heavy(cancelled=cancelled)
            self.refresh_all()
            # New or changed documents should appear in the browsing list straight away.
            self.browse()
            # A finished heavy op can change the model state (load, switch, reindex).
            if purpose in ("load_model", "set_model", "import", "reindex_vectors"):
                self._submit("model_status", "model_status")
        if purpose == "search" and rid == self._search_rid:
            self._render_hits(data if isinstance(data, dict) else {})
        elif purpose == "stats":
            self._stats = data if isinstance(data, dict) else {}
            self._render_stats()
        elif purpose == "collections":
            self._collections = data if isinstance(data, list) else []
            self._schedule_tree_render()
        elif purpose == "tags":
            self._tags = data if isinstance(data, list) else []
            self._schedule_tree_render()
        elif purpose == "browse":
            if rid == self._browse_rid:
                self._render_browse(data if isinstance(data, dict) else {})
        elif purpose == "recent":
            self._recent = (data or {}).get("documents", []) if isinstance(data, dict) else []
            # Only fill the browsing view when the user is actually looking at "recently
            # viewed"; otherwise this background refresh would replace whichever list is on
            # screen (it used to clobber "all documents" a moment after every page view).
            if rid == self._browse_rid and self._scope_kind == "recent":
                self._render_browse({"documents": self._recent, "total": len(self._recent)})
            self._schedule_tree_render()
        elif purpose == "view":
            # Recently-viewed changed; refresh that pseudo collection in the background.
            self._submit("recent", "recent_documents", limit=100)
        elif purpose == "sources":
            self._sources = data if isinstance(data, list) else []
        elif purpose == "model_status":
            self._model_status = data if isinstance(data, dict) else {}
            self._render_model()
        elif purpose == "read_file":
            self._render_preview(data if isinstance(data, dict) else {})
        elif purpose == "analyze":
            self._show_task_report(
                "智能梳理完成",
                f"扫描 {data.get('scanned_documents')} 篇 · 处理 {data.get('chunks')} 个文本块"
                f"（跳过 {data.get('skipped_chunks')} 个未变化）\n"
                f"抽取 {data.get('facets')} 条（关键词 {data.get('keywords')}）\n"
                f"归档建议 {data.get('suggestions')} 条（方法 {data.get('method')}）\n"
                + (f"{data.get('agent')}\n" if data.get("agent") else "")
                + f"耗时 {data.get('seconds')}s",
            )
            self._submit("suggestions", "list_suggestions", status="pending")
        elif purpose == "suggestions":
            self._render_suggestions(data if isinstance(data, dict) else {})
        elif purpose == "list_suggestions":
            self._render_suggestions(data if isinstance(data, dict) else {})
        elif purpose == "apply_suggestions":
            self._show_task_report(
                "归档完成",
                f"接受 {data.get('accepted')} 条建议，新增 {data.get('assignments')} 次归类。",
            )
            self.refresh_all()
        elif purpose in ("export_agent_tasks",):
            self._show_task_report(
                "任务包已导出",
                f"共 {len(data.get('tasks') or [])} 个任务、{data.get('documents')} 篇文档\n"
                f"目录：{data.get('queue')}\n"
                "用 OpenCode（或任何工具）打开任务目录，按里面的 README 把结果写到 out/result.json，"
                "再点「吸收智能体结果」。",
            )
            self.run_light("agent_queue")
        elif purpose == "collect_agent_results":
            self._show_task_report(
                "已吸收智能体结果",
                f"合并 {data.get('documents')} 篇 / {data.get('facets')} 条抽取，归档 {data.get('tasks')} 个任务。\n"
                + (f"跳过：{'；'.join(data.get('skipped') or [])}" if data.get("skipped") else ""),
            )
            self.run_light("agent_queue")
            self._submit("list_facets", "list_facets")
        elif purpose in ("agent_queue", "set_agent_queue", "set_agent"):
            if data.get("pending_count") is not None:
                self._render_queue(data)
            elif self.settings_dialog is not None:
                self.settings_dialog.refresh(data, {}, self.client.is_alive(), self.client.pid)
            if getattr(self, "agent_command", None) is not None and data.get("command") is not None:
                self.agent_command.setText(str(data.get("command") or ""))
        elif purpose == "list_facets":
            self.facets_ready = True
        elif purpose == "document_facets":
            self._render_facets(data if isinstance(data, dict) else {})
        elif purpose == "collection_write":
            self.refresh_all()
        elif purpose in HEAVY_OPS:
            self._announce_heavy_result(purpose, data)
        if self.settings_dialog is not None and self.settings_dialog.isVisible():
            self.settings_dialog.refresh(self._model_status, self._stats, self.client.is_alive(), self.client.pid)

    def _on_failed(self, rid: int, error: str) -> None:
        purpose = self._purpose.pop(rid, None)
        if rid == self._heavy_rid:
            was_cancelling = self._cancel_requested
            self._finish_heavy(cancelled=was_cancelling, message="已取消" if was_cancelling else "任务失败")
            if was_cancelling:
                # A cancel that surfaces as an error is still a successful cancel.
                return
        if purpose == "search" and rid == self._search_rid:
            self.result_hint.setText(f"检索失败：{error}")
            return
        if purpose in HEAVY_OPS:
            self._show_task_report("任务未完成", error)
            if not HEADLESS:
                QMessageBox.warning(self, "操作未完成", error)
            return
        self.statusBar().showMessage(error, 8000)

    def _announce_heavy_result(self, purpose: str, data: object) -> None:
        """Report completion without stealing the window.

        Completion is informational, so it goes to the status bar plus a details button.
        A modal box here would both interrupt the user and, in a headless run, block the Qt
        event loop forever waiting for a click that can never come - which is exactly how a
        finished import looked like a hang during development.
        """
        if not isinstance(data, dict):
            return
        if purpose == "import":
            lines = list(data.get("summary") or [])
            if data.get("cancelled"):
                lines.append("（已取消）")
            report = "\n".join(lines) or "没有需要处理的内容"
            self._show_task_report("增量同步完成", report)
        elif purpose == "load_model":
            self._show_task_report(
                "模型已就绪",
                f"{data.get('model_id')}（{data.get('license')}，{data.get('dim')} 维）\n"
                f"来源：{data.get('source')}\n缓存目录：{data.get('cache_dir')}",
            )
        elif purpose == "export_model_pack":
            self._show_task_report(
                "离线模型包已导出",
                f"{data.get('archive')}\n大小：{data.get('bytes', 0) / 1048576:.1f} MB\n"
                "在目标机器上用「导入离线模型包」即可，无需联网。",
            )
        elif purpose == "rebuild_fts":
            self._show_task_report("重建全文索引完成", f"已重建 {data.get('chunks', 0)} 个文本块。")
        elif purpose == "purge":
            self._show_task_report("清理完成", f"已清理 {data.get('removed', 0)} 条记录。")
        elif purpose == "reindex_vectors":
            self._show_task_report("向量重建完成", f"已重新生成 {data.get('embedded', 0)} 个向量。")
        elif purpose == "vacuum":
            self._show_task_report("数据库压缩完成", "空间已回收。")

    def _show_task_report(self, title: str, report: str) -> None:
        self._last_report = f"{title}\n{'-' * 30}\n{report}"
        self.statusBar().showMessage(f"{title} · {report}".replace("\n", "  "), 20000)
        if hasattr(self, "task_button"):
            self.task_button.setVisible(True)

    def _open_task_report(self) -> None:
        dialog = QDialog(self)
        dialog.setWindowTitle("最近一次任务")
        dialog.setMinimumSize(560, 320)
        view = QPlainTextEdit(getattr(self, "_last_report", "暂无记录"))
        view.setReadOnly(True)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(dialog.reject)
        layout = QVBoxLayout(dialog)
        layout.addWidget(view)
        layout.addWidget(buttons)
        dialog.show()  # non-modal on purpose

    # -------------------------------------------------------------- refresh

    def refresh_all(self) -> None:
        self._submit("stats", "stats")
        self._submit("collections", "list_collections")
        self._submit("sources", "list_sources")
        self._submit("tags", "browse_tags")
        self._submit("recent", "recent_documents", limit=100)
        self._submit("suggestions", "list_suggestions", status="pending")
        self.run_light("agent_queue")

    def _render_stats(self) -> None:
        stats = self._stats
        text = (
            f"{stats.get('documents', 0)} 篇文档 / {stats.get('chunks', 0)} 个文本块 / "
            f"{stats.get('embeddings', 0)} 个向量"
        )
        if stats.get("deleted_documents"):
            text += f" / 已删除 {stats['deleted_documents']}"
        text += "  ·  向量索引：" + ("已启用" if stats.get("vectors") else "未启用")
        self.stats_label.setText(text)

    def _render_model(self) -> None:
        """Show the model as a status pill: colour, state, and one obvious action."""
        status = self._model_status
        if not status:
            self.model_chip.setText("● 模型：查询中…")
            self.model_chip.setObjectName("modelChipUnknown")
        elif status.get("loaded"):
            self.model_chip.setText(f"● 已加载 {status.get('dim')} 维 · {status.get('license')}")
            self.model_chip.setObjectName("modelChipReady")
        elif status.get("cached"):
            self.model_chip.setText("● 已就绪，点击加载")
            self.model_chip.setObjectName("modelChipIdle")
        else:
            self.model_chip.setText("● 未下载，点击一键加载")
            self.model_chip.setObjectName("modelChipIdle")
        # Re-apply the stylesheet: Qt does not restyle an object whose name changed.
        self.model_chip.style().unpolish(self.model_chip)
        self.model_chip.style().polish(self.model_chip)
        source = "安装包内预置" if status.get("preset") else "在线下载"
        self.model_chip.setToolTip(
            f"模型：{status.get('model_id')}\n"
            f"仓库：{status.get('repo')}\n"
            f"许可：{status.get('license')}（可商用）\n"
            f"缓存：{'已缓存' if status.get('cached') else '未缓存'} · {status.get('cache_dir')}\n"
            f"来源：{source}\n"
            f"下载顺序：" + " → ".join(item["name"] for item in status.get("sources") or [])
            + (f"\n状态：{status.get('reason')}" if status.get("reason") else "")
            + "\n点击打开设置。"
        )

    def _schedule_tree_render(self) -> None:
        """Rebuild the tree at most once per event-loop turn.

        One refresh submits several requests, and collections/tags/recent replies each used to
        rebuild the whole tree (with per-item stylesheet work) in a single turn, which showed up
        as a ~200 ms hiccup in the heartbeat measurement.
        """
        if self._tree_dirty:
            return
        self._tree_dirty = True
        QTimer.singleShot(0, self._flush_tree_render)

    def _flush_tree_render(self) -> None:
        self._tree_dirty = False
        self._render_tree()

    def _render_tree(self) -> None:
        previous = self._scope_id
        previous_kind = getattr(self, "_scope_kind", "all")
        self.tree.blockSignals(True)
        self.tree.clear()

        all_item = QTreeWidgetItem(["全部文档"])
        all_item.setData(0, ROLE_KIND, "all")
        all_item.setData(0, ROLE_ID, None)
        self.tree.addTopLevelItem(all_item)
        all_item.setExpanded(True)

        # Automatic views first: they are the fastest way into a library you have not read yet.
        recent = QTreeWidgetItem([f"🕘 最近查看  ({len(getattr(self, '_recent', []))})"])
        recent.setData(0, ROLE_KIND, "recent")
        recent.setData(0, ROLE_ID, None)
        self.tree.addTopLevelItem(recent)

        tags = getattr(self, "_tags", [])
        if tags:
            tag_root = QTreeWidgetItem([f"🏷 标签  ({len(tags)})"])
            tag_root.setData(0, ROLE_KIND, "tag_root")
            tag_root.setData(0, ROLE_ID, None)
            self.tree.addTopLevelItem(tag_root)
            for entry in tags:
                node = QTreeWidgetItem([f"#{entry['tag']}  ({entry['count']})"])
                node.setData(0, ROLE_KIND, "tag")
                node.setData(0, ROLE_TAG, entry["tag"])
                tag_root.addChild(node)

        by_parent: dict[int | None, list[dict]] = {}
        for row in self._collections:
            by_parent.setdefault(row.get("parent_id"), []).append(row)

        def add_children(parent_item: QTreeWidgetItem, parent_id: int | None) -> None:
            for row in sorted(by_parent.get(parent_id, []), key=lambda item: (item["sort_order"], item["name"])):
                label = f"{row['name']}  ({row['doc_count']})"
                if row["kind"] == "source":
                    label = f"📂 {label}"
                node = QTreeWidgetItem([label])
                node.setData(0, ROLE_KIND, "collection")
                node.setData(0, ROLE_ID, row["id"])
                parent_item.addChild(node)
                add_children(node, row["id"])

        add_children(all_item, None)
        self.tree.expandAll()

        # Re-selecting must not disturb the user: a background refresh (import finished, a
        # document viewed) re-renders this tree, and an unconditional scope change here used
        # to wipe the search box and jump back to browsing mid-query.
        changed = self._select_scope(previous, previous_kind)
        if changed:
            self._apply_scope_from_tree()
        self.tree.blockSignals(False)

    def _select_scope(self, collection_id: int | None, kind: str = "all") -> bool:
        """Point the tree at a node. Signals stay blocked; returns True when it moved."""
        self.tree.blockSignals(True)
        moved = False
        candidates: list[QTreeWidgetItem] = []
        for index in range(self.tree.topLevelItemCount()):
            item = self.tree.topLevelItem(index)
            candidates.append(item)
            candidates.extend(item.child(i) for i in range(item.childCount()))
        for item in candidates:
            if item.data(0, ROLE_KIND) != kind:
                continue
            if kind == "collection" and item.data(0, ROLE_ID) != collection_id:
                continue
            if self.tree.currentItem() is not item:
                moved = True
            self.tree.setCurrentItem(item)
            return moved
        if self.tree.topLevelItemCount():
            first = self.tree.topLevelItem(0)
            moved = self.tree.currentItem() is not first
            self.tree.setCurrentItem(first)
        return moved

    def _on_scope_changed(self) -> None:
        """The user picked a node: switch scope, and go back to browsing."""
        self._apply_scope_from_tree(browse=True)

    def _apply_scope_from_tree(self, *, browse: bool = False) -> None:
        item = self.tree.currentItem()
        if item is None:
            return
        kind = str(item.data(0, ROLE_KIND) or "all")
        if kind == "tag_root":
            return  # a container node, not a scope of its own
        new_id = item.data(0, ROLE_ID) if kind == "collection" else None
        new_tag = item.data(0, ROLE_TAG) if kind == "tag" else None
        changed = (kind, new_id, new_tag) != (self._scope_kind, self._scope_id, self._scope_tag)
        self._scope_kind, self._scope_id, self._scope_tag = kind, new_id, new_tag
        self._scope_name = item.text(0).split("  (")[0]
        self.scope_label.setText(f"当前范围：{self._scope_name}")

        if not changed and not browse:
            return
        if changed:
            # A new scope means a new browsing session: drop any previous query.
            if self.search_input.text().strip():
                self.search_input.blockSignals(True)
                self.search_input.clear()
                self.search_input.blockSignals(False)
        self.browse()

    def _clear_scope(self) -> None:
        self._scope_kind = "all"
        self._scope_id = None
        self._scope_tag = None
        self._scope_name = "全部文档"
        self.scope_label.setText("当前范围：全部文档")
        self._select_scope(None, "all")
        self.browse()

    # ------------------------------------------------------------- analysis

    def run_analyze(self) -> None:
        """Extract facets for new/changed chunks and refresh the filing suggestions."""
        self.run_heavy("analyze", collection_id=self._scope_id, use_agent=True)

    def run_light(self, op: str, **args) -> None:
        """A quick operation that does not need the busy state."""
        self._submit(op, op, **args)

    def open_suggestions(self) -> None:
        self._submit("suggestions", "list_suggestions", status="pending")
        if self.suggestion_dialog is not None and self.suggestion_dialog.isVisible():
            self.suggestion_dialog.raise_()
            return
        self.suggestion_dialog = QDialog(self)
        self.suggestion_dialog.setWindowTitle("归档建议")
        self.suggestion_dialog.resize(760, 520)
        self.suggestion_list = QTreeWidget()
        self.suggestion_list.setHeaderLabels(["接受", "文档", "建议分类", "分数", "依据"])
        self.suggestion_list.setRootIsDecorated(False)
        self.suggestion_list.setColumnWidth(0, 52)
        self.suggestion_list.setColumnWidth(1, 260)
        accept_all = QPushButton("全部接受")
        accept_all.setObjectName("primaryButton")
        accept_all.clicked.connect(lambda: self._apply_suggestions(all_of=True))
        accept_checked = QPushButton("接受所选")
        accept_checked.clicked.connect(lambda: self._apply_suggestions(all_of=False))
        close = QPushButton("关闭")
        close.clicked.connect(self.suggestion_dialog.close)
        hint = QLabel("建议来自种子示例与你的确认记录；接受后文档会被归入对应分类。")
        hint.setObjectName("subtitle")
        hint.setWordWrap(True)
        buttons = QHBoxLayout()
        buttons.addWidget(accept_all)
        buttons.addWidget(accept_checked)
        buttons.addStretch()
        buttons.addWidget(close)
        layout = QVBoxLayout(self.suggestion_dialog)
        layout.addWidget(hint)
        layout.addWidget(self.suggestion_list, 1)
        layout.addLayout(buttons)
        self.suggestion_dialog.show()

    def _apply_suggestions(self, *, all_of: bool) -> None:
        ids = []
        if not all_of:
            for index in range(self.suggestion_list.topLevelItemCount()):
                item = self.suggestion_list.topLevelItem(index)
                if item.checkState(0) == Qt.CheckState.Checked:
                    ids.append(item.data(0, ROLE_ID))
        if not all_of and not ids:
            self.statusBar().showMessage("没有勾选任何建议。", 5000)
            return
        self.run_heavy("apply_suggestions", ids=ids)

    def _render_suggestions(self, payload: dict) -> None:
        suggestions = (payload or {}).get("suggestions") or []
        self.suggestion_button.setText(f"归档建议 ({len(suggestions)})" if suggestions else "归档建议")
        if getattr(self, "suggestion_list", None) is None:
            return
        self.suggestion_list.clear()
        for entry in suggestions:
            item = QTreeWidgetItem(["", entry["title"], entry["collection_name"], f"{entry['score']:.3f}", entry["method"]])
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(0, Qt.CheckState.Checked)
            item.setData(0, ROLE_ID, entry["id"])
            item.setToolTip(1, entry["rel_path"])
            self.suggestion_list.addTopLevelItem(item)

    def _render_queue(self, payload: dict) -> None:
        """Show the agent task queue in the settings dialog."""
        if getattr(self, "queue_value", None) is None:
            return
        pending = int(payload.get("pending_count") or 0)
        ready = int(payload.get("ready_count") or 0)
        self.queue_value.setText(
            f"{payload.get('root')}\n待处理 {pending} 个任务，其中 {ready} 个已写好结果"
            + ("" if ready else "（把结果写到任务的 out/result.json 后点「吸收智能体结果」）")
        )

    def _render_facets(self, payload: dict) -> None:
        """Show the selected document's extracted facets under the preview."""
        grouped: dict[str, list[str]] = {}
        for facet in (payload or {}).get("facets") or []:
            grouped.setdefault(facet["dimension"], []).append(facet["value"])
        if not grouped:
            self.facets_label.setText("")
            return
        parts = []
        for dimension in sorted(grouped, key=lambda name: (-len(grouped[name]), name))[:6]:
            values = "、".join(grouped[dimension][:4])
            parts.append(f"{dimension}: {values}")
        self.facets_label.setText("抽取维度 · " + "   |   ".join(parts))

    # -------------------------------------------------------------- browsing

    def browse(self) -> None:
        """Fill the browsing view for the current scope. No query involved.

        The request id is remembered so a slower, older reply cannot overwrite a newer list -
        switching scopes quickly used to show the previous scope's documents under the new
        scope's heading.
        """
        self.view_stack.setCurrentWidget(self.browse_view)
        self.result_hint.setText("浏览中…")
        if self._scope_kind == "recent":
            self._browse_rid = self._submit("recent", "recent_documents", limit=100)
            return
        self._browse_rid = self._submit(
            "browse",
            "browse_documents",
            collection_id=self._scope_id,
            tag=self._scope_tag,
            sort=self.sort_box.currentData(),
            limit=1000,
        )

    def _render_browse(self, payload: dict) -> None:
        self._documents = payload.get("documents") or []
        self.browse_view.clear()
        for index, document in enumerate(self._documents):
            item = QTreeWidgetItem(
                [
                    document.get("title") or Path(document["rel_path"]).stem,
                    str(document.get("chunk_count", 0)),
                    _format_mtime(document.get("mtime_ns", 0)),
                ]
            )
            item.setToolTip(0, document["rel_path"])
            if document.get("tags"):
                item.setToolTip(1, "标签：" + "、".join(document["tags"]))
            item.setData(0, ROLE_ID, document["id"])
            item.setData(0, ROLE_INDEX, index)
            self.browse_view.addTopLevelItem(item)
        total = payload.get("total", len(self._documents))
        self.result_hint.setText(
            f"{self._scope_name} · 显示 {len(self._documents)} / 共 {total} 篇 · 双击标题可打开，拖到左侧分类可归类"
        )
        if self._documents:
            self.browse_view.setCurrentItem(self.browse_view.topLevelItem(0))

    def _show_browsed_document(self, current: QTreeWidgetItem | None, _previous=None) -> None:
        if current is None:
            return
        index = current.data(0, ROLE_INDEX)
        if not isinstance(index, int) or not (0 <= index < len(self._documents)):
            return
        self._current_document = self._documents[index]
        self._active_index = index
        self._active_source = "browse"
        self._submit("view", "mark_viewed", document_id=self._current_document["id"])
        self._submit("read_file", "read_file", path=self._current_document["abs_path"])
        self._submit("document_facets", "document_facets", document_id=self._current_document["id"])

    def _step_document(self, delta: int) -> None:
        """Move to the previous/next document in whichever list is in front."""
        if self.view_stack.currentWidget() is self.browse_view:
            count = self.browse_view.topLevelItemCount()
            if not count:
                return
            target = min(max(self._active_index + delta, 0), count - 1)
            self.browse_view.setCurrentItem(self.browse_view.topLevelItem(target))
        else:
            count = self.result_list.count()
            if not count:
                return
            target = min(max(self.result_list.currentRow() + delta, 0), count - 1)
            self.result_list.setCurrentRow(target)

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

    # -------------------------------------------------------------- searching

    def _on_search_text_changed(self, text: str) -> None:
        """Clearing the box returns to browsing, which is the behaviour people expect."""
        if not text.strip() and self.view_stack.currentWidget() is self.result_list:
            self.browse()

    def _on_search_options_changed(self, _index: int) -> None:
        # Keep the segmented control in step when the mode is changed programmatically.
        current = self.mode_box.currentData()
        for button, (label, value) in zip(getattr(self, "mode_buttons", []), SEARCH_MODES):
            button.setChecked(value == current)
        if self.search_input.text().strip():
            self.run_search()

    def run_search(self) -> None:
        query = self.search_input.text().strip()
        if not query:
            self.browse()
            return
        self.view_stack.setCurrentWidget(self.result_list)
        self.result_hint.setText("检索中…")
        self._search_rid = self._submit(
            "search",
            "search",
            query=query,
            mode=self.mode_box.currentData(),
            limit=50,
            collection_id=self._scope_id,
        )

    def _focus_search(self) -> None:
        self.search_input.setFocus()
        self.search_input.selectAll()

    def _clear_search(self) -> None:
        if self.search_input.text():
            self.search_input.clear()
        else:
            self.browse()

    def _render_hits(self, payload: dict) -> None:
        self._hits = payload.get("hits") or []
        self.result_list.clear()
        for hit in self._hits:
            title = hit.get("title") or Path(hit["rel_path"]).stem
            heading = hit.get("heading_path") or ""
            # Titles and heading paths usually repeat each other with different separators
            # ("文档 051 - 索引结构" vs "文档 051: 索引结构"), so compare them normalised.
            def _plain(value: str) -> str:
                return "".join(character for character in value if character.isalnum())

            heading_part = ""
            if heading and _plain(heading) != _plain(title) and _plain(heading) not in _plain(title):
                heading_part = f"  ·  {heading}"
            item = QListWidgetItem(
                f"{title}{heading_part}\n"
                f"{hit['rel_path']}:{hit['start_line']}\n{hit.get('snippet', '')}"
            )
            item.setData(ROLE_ID, hit["doc_id"])
            self.result_list.addItem(item)
        note = f"{len(self._hits)} 条命中 · {payload.get('elapsed_ms', 0)} ms"
        if payload.get("errors"):
            note += f"（{'；'.join(payload['errors'])}）"
        self.result_hint.setText(note)
        if self._hits:
            self.result_list.setCurrentRow(0)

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

    # ----------------------------------------------------------- collections

    def _create_collection(self) -> None:
        from PySide6.QtWidgets import QInputDialog

        parent_item = self.tree.currentItem()
        parent_id = parent_item.data(0, ROLE_ID) if parent_item is not None and parent_item.data(0, ROLE_KIND) == "collection" else None
        name, ok = QInputDialog.getText(self, "新建分类", "分类名称：")
        if ok and name.strip():
            self._submit("collection_write", "create_collection", name=name.strip(), parent_id=parent_id)

    def _rename_collection(self, item: QTreeWidgetItem | None) -> None:
        from PySide6.QtWidgets import QInputDialog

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

    # ---------------------------------------------------------------- import

    def _selected_source_paths(self) -> list[str]:
        """All imported source paths; the incremental sync button refreshes every one."""
        return [row["path"] for row in getattr(self, "_sources", [])]

    def _add_folder(self) -> None:
        chosen = QFileDialog.getExistingDirectory(self, "选择包含 Markdown 的文件夹")
        if chosen:
            self._start_import([chosen])

    def _add_files(self) -> None:
        chosen, _filter = QFileDialog.getOpenFileNames(self, "选择 Markdown 文件", "", "Markdown (*.md *.markdown)")
        if chosen:
            self._start_import(chosen)

    def _start_import(self, roots: list[str]) -> None:
        if not roots:
            self.statusBar().showMessage("请先用「添加文件夹」选择要导入的目录。", 8000)
            return
        self.run_heavy("import", roots=roots)

    def run_heavy(self, op: str, **args) -> None:
        if self._heavy_rid is not None:
            self.statusBar().showMessage("已有重任务在进行，可点击状态栏的「取消」中止。", 8000)
            return
        self._cancel_requested = False
        self._cancel_deadline = 0.0
        self._heavy_rid = self._submit(op, op, **args)
        self._set_busy(True)
        self.progress.setVisible(True)
        self.progress.setRange(0, 0)  # indeterminate until the first progress message
        self.statusBar().showMessage("任务已提交到后端进程…")

    def _cancel_heavy(self) -> None:
        """Ask the worker to stop, and keep asking until it does.

        A cancelled job used to leave the window in "busy" with a spinner and then report
        "完成" when the worker finally answered. Now the state is explicit: the button becomes
        "取消中…", the status line says so, and if the worker does not respond within
        CANCEL_GRACE_SECONDS the backend is restarted to force the issue.
        """
        if self._heavy_rid is None or self._cancel_requested:
            return
        self._cancel_requested = True
        self._cancel_deadline = time.monotonic() + CANCEL_GRACE_SECONDS
        self.cancel_button.setEnabled(False)
        self.cancel_button.setText(f"取消中…（{CANCEL_GRACE_SECONDS}s）")
        self.progress.setRange(0, 0)
        self.statusBar().showMessage("正在取消，等待后端确认…")
        self.client.cancel(self._heavy_rid)
        self._cancel_timer.start(500)

    def _check_cancel_deadline(self) -> None:
        """Escalate a cancel that the worker is not honouring."""
        if self._heavy_rid is None or not self._cancel_requested:
            self._cancel_timer.stop()
            return
        remaining = int(self._cancel_deadline - time.monotonic())
        if remaining > 0:
            self.cancel_button.setText(f"取消中…（{remaining}s）")
            return
        self._cancel_timer.stop()
        self.cancel_button.setText("正在强制停止…")
        self.statusBar().showMessage("取消超时，正在重启后端进程…")
        self._finish_heavy(cancelled=True, message="已强制停止")
        self.client.restart()

    def _finish_heavy(self, *, cancelled: bool, message: str = "") -> None:
        """Single place that leaves the busy state, so no path can strand the window."""
        self._cancel_timer.stop()
        self._cancel_requested = False
        self._heavy_rid = None
        self._set_busy(False)
        self.progress.setVisible(False)
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.cancel_button.setEnabled(True)
        self.cancel_button.setText("取消")
        self.statusBar().showMessage(message or ("已取消" if cancelled else "完成"), 6000)

    def _set_busy(self, busy: bool) -> None:
        for button in getattr(self, "buttons", []):
            button.setEnabled(not busy)
        self.cancel_button.setVisible(busy)
        if not busy:
            self.cancel_button.setEnabled(True)
            self.cancel_button.setText("取消")

    # ----------------------------------------------------------------- model

    def load_model(self, offline_pack: str | None = None) -> None:
        args = {"offline_pack": offline_pack} if offline_pack else {}
        self.run_heavy("load_model", **args)

    def apply_model_and_load(self, model_id: str, cache_dir: str | None = None) -> None:
        self._submit("model_switch", "set_model", model_id=model_id, cache_dir=cache_dir)
        self.load_model()

    def set_model_cache(self, path: str) -> None:
        self.model_cache = path
        self._submit("model_switch", "set_model", cache_dir=path)
        self._submit("model_status", "model_status")
        self.statusBar().showMessage(f"模型目录已设为 {path}", 6000)

    def _on_model_chip(self) -> None:
        """Clicking the pill loads the model, or opens settings once it is loaded."""
        if self._model_status.get("loaded"):
            self.open_settings()
        else:
            self.load_model()

    def _refresh_model_status(self) -> None:
        self._submit("model_status", "model_status")

    # -------------------------------------------------------------- settings

    def open_settings(self) -> None:
        if self.settings_dialog is None:
            self.settings_dialog = SettingsDialog(self)
        self.settings_dialog.refresh(self._model_status, self._stats, self.client.is_alive(), self.client.pid)
        self.settings_dialog.show()

    def restart_backend(self) -> None:
        self.statusBar().showMessage("正在重启后端进程…")
        self.client.restart()
        self.backend_label.setText("后端重启中…")
        self.refresh_all()

    def _change_database(self) -> None:
        chosen, _filter = QFileDialog.getSaveFileName(
            self, "选择或新建知识库数据库", str(self.db_path), "SQLite 数据库 (*.db)"
        )
        if not chosen:
            return
        self.db_path = Path(chosen)
        self.client.shutdown()
        self.client = BackendClient({"db_path": str(self.db_path), "model_cache": self.model_cache})
        self.client.ready.connect(self._on_backend_ready)
        self.client.progress.connect(self._on_progress)
        self.client.finished.connect(self._on_finished)
        self.client.failed.connect(self._on_failed)
        self.client.crashed.connect(self._on_crashed)
        self.backend_label.setText("后端启动中…")
        self.refresh_all()

    # ----------------------------------------------------------------- close

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt naming
        try:
            self.client.shutdown()
        except Exception:  # noqa: BLE001
            pass
        super().closeEvent(event)


def _parse_launch_args(argv: list[str]) -> tuple[Path | None, str | None, Path | None, Path | None]:
    """Accept ``--db``, ``--model-cache``, ``--selftest`` and ``--corpus``."""
    import argparse

    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--db", default=None)
    parser.add_argument("--model-cache", default=None)
    parser.add_argument("--selftest", default=None)
    parser.add_argument("--corpus", default=None)
    known, _remaining = parser.parse_known_args(argv[1:])
    return (
        Path(known.db) if known.db else None,
        known.model_cache,
        Path(known.selftest) if known.selftest else None,
        Path(known.corpus) if known.corpus else None,
    )


def _terminate(code: int) -> int:
    """Exit without waiting for onnxruntime's non-daemon threads.

    ``sys.stdout``/``sys.stderr`` are None in a PyInstaller ``--windowed`` build, and an
    unhandled exception there would make the bootloader show an invisible modal error box
    that keeps the process alive forever, so flushing is guarded.
    """
    import os

    for stream in (sys.stdout, sys.stderr):
        try:
            if stream is not None:
                stream.flush()
        except Exception:  # noqa: BLE001
            pass
    os._exit(code)
    return code  # unreachable


def main() -> int:
    # Must run first: in a frozen build the worker is a re-execution of this executable with
    # a --multiprocessing-fork argument, and freeze_support() dispatches it to the worker
    # instead of opening a second window (and spawning another worker, forever).
    import multiprocessing as mp

    mp.freeze_support()

    db_path, model_cache, selftest_report, corpus = _parse_launch_args(sys.argv)

    if selftest_report is not None:
        from knowledge_base.cli import selftest

        return _terminate(
            selftest(db_path=db_path, corpus=corpus, model_cache=model_cache, report_path=selftest_report)
        )

    app = QApplication(sys.argv)
    app.setOrganizationName("STYTY")
    app.setApplicationName("effect-tools-knowledge-base")
    app.setWindowIcon(asset_icon("knowledge-base"))
    window = KnowledgeBaseWindow(db_path=db_path, model_cache=model_cache)
    window.show()
    return _terminate(app.exec())


if __name__ == "__main__":
    raise SystemExit(main())
