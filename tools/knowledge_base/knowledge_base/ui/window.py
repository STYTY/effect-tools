"""The window shell: shared state, signal wiring and the request lifecycle.

The panels live in their own modules (``panels``, ``browse``, ``preview``, ``seeds``, ``analysis``,
``suggestions``, ``settings``, ``tasks``) and are composed here. The mixins carry no state:
``KnowledgeBaseWindow`` owns the client, the caches and the request-id guards, so a method can still
be read as "the window does X" wherever it was moved to.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Callable

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QApplication,
    QLabel,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from knowledge_base.client import BackendClient
from knowledge_base.store import default_db_path
from knowledge_base.ui.analysis import AnalysisMixin
from knowledge_base.ui.browse import BrowseMixin
from knowledge_base.ui.constants import HEADLESS, HEAVY_OPS, ROLE_ID, asset_icon
from knowledge_base.ui.help import HelpMixin
from knowledge_base.ui.optimization import OptimizationMixin
from knowledge_base.ui.panels import (
    RESULTS_COLUMN_MAX_PX,
    TREE_COLUMN_MAX_PX,
    PanelsMixin,
)
from knowledge_base.ui.preview import PreviewMixin
from knowledge_base.ui.queue import AgentQueueMixin
from knowledge_base.ui.review import ReviewMixin
from knowledge_base.ui.seeds import SeedsMixin
from knowledge_base.ui.settings import SettingsDialog, SettingsMixin
from knowledge_base.ui.staged import StagedReviewMixin
from knowledge_base.ui.suggestions import SuggestionsMixin
from knowledge_base.ui.tasks import TaskMixin
from knowledge_base.ui.theme import ThemeMixin
from knowledge_base.ui.treeview import KnowledgeTreeMixin
from knowledge_base.ui.export_dialog import ExportMixin

#: The narrowest and widest a window may open at. The floor is the documented minimum size; the
#: ceiling stops the initial window from being a wall on a very large canvas, because past ~2200 px
#: the extra width is reading-column margin anyway (``READING_MEASURE_PX`` caps the line at 760 px).
DEFAULT_WINDOW_MIN = (1240, 760)
DEFAULT_WINDOW_MAX = (2200, 1400)

#: How much of the available screen the window asks for on first show.
DEFAULT_WINDOW_FRACTION = 0.9

#: The periodic scan (定时扫描) runs through the backend, never on the GUI thread. These two are
#: only fallbacks: the real interval comes from ``watch_status``, because the settings dialog owns
#: the control. The floor exists so a damaged/absent value cannot turn the timer into a spin.
WATCH_DEFAULT_INTERVAL = 20.0
WATCH_MIN_INTERVAL = 5.0


class KnowledgeBaseWindow(
    ThemeMixin,
    TaskMixin,
    PanelsMixin,
    BrowseMixin,
    PreviewMixin,
    SeedsMixin,
    AnalysisMixin,
    SuggestionsMixin,
    AgentQueueMixin,
    StagedReviewMixin,
    OptimizationMixin,
    ReviewMixin,
    HelpMixin,
    SettingsMixin,
    KnowledgeTreeMixin,
    ExportMixin,
    QMainWindow,
):
    """The knowledge base window."""

    # ------------------------------------------------------------------- shell

    def __init__(self, db_path: Path | None = None, model_cache: str | None = None) -> None:
        super().__init__()
        self.db_path = Path(db_path) if db_path else default_db_path()
        self.model_cache: str | None = model_cache

        self.client = BackendClient({"db_path": str(self.db_path), "model_cache": model_cache})
        self._wire_client(self.client)

        self._purpose: dict[int, str] = {}
        self._heavy_rid: int | None = None
        self._cancel_requested = False
        self._cancel_deadline = 0.0
        self._search_rid: int | None = None
        self._browse_rid: int | None = None
        self._count_rid: int | None = None
        self._stats: dict = {}
        #: Documents in the whole scope of the last browse reply, and whether one ever arrived.
        #: Together with ``_stats`` these decide the first-run empty state.
        self._browse_total = 0
        self._browse_seen = False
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
        #: The navigation tree's document leaves. One light ``browse_documents`` reply per tree
        #: scope ("all", "collection:<id>"), cached until the next refresh. ``_tree_generation``
        #: is this family's rid guard: a reply that started before the last refresh is dropped
        #: even if its rid is still recorded, so a slow answer cannot repaint stale leaves.
        self._tree_documents: dict[str, list[dict]] = {}
        self._tree_documents_loaded: set[str] = set()
        self._tree_docs_pending: set[str] = set()
        self._tree_document_rids: dict[int, tuple[str, int]] = {}
        self._tree_generation = 0
        #: Document id -> full row, for previewing a leaf without going through the browse list.
        self._tree_document_index: dict[int, dict] = {}
        #: The nodes the previous render knew about, so a repaint can keep user-expanded branches
        #: open without re-expanding a branch the user deliberately folded.
        self._tree_known_keys: set[tuple] = set()
        self.suggestion_dialog = None
        self.suggestion_list = None
        #: Last pending-suggestion reply, so a reopened dialog can redraw before the new one lands.
        self._suggestions: list[dict] = []
        self.proposals_dialog = None
        self.proposals_list = None
        self._proposals: list[dict] = []
        self._proposal_by_id: dict[int, dict] = {}
        self._proposal_counts: dict = {}
        self.help_dialog = None
        self.help_browser = None
        self.help_jump = None
        #: 智能体队列 surface: the dialog, its tree and the last reply it rendered (so reopening is
        #: instant and a refresh can redraw before the new answer lands).
        self.agent_queue_dialog = None
        self.agent_queue_tree = None
        self._queue_payload: dict = {}
        self._queue_root = ""
        self._queue_refresh_scheduled = False
        #: 待审核变更 surface (the staged agent queue) and the last reply it rendered.
        self.staged_dialog = None
        self.staged_tree = None
        self._staged_payload: dict = {}
        self._staged_counts: dict = {}
        #: 优化建议 surface (the agent's suggestions about the tool itself) and the last reply.
        self.optimization_dialog = None
        self.optimization_tree = None
        self._optimization_payload: dict = {}
        self._optimization_items: list[dict] = []
        self._optimization_by_id: dict[str, dict] = {}
        self._optimization_counts: dict = {}
        self._lock_target_chunk_id: int | None = None
        self._lock_target_locked = False
        self.facets_ready = False
        #: 结构化 area state. Deliberately *not* persisted: the plan asks for "remembered for the
        #: session", and a collapsed panel that comes back open (or closed) on the next launch
        #: without the user asking would be a setting nobody can find.
        self._structured_expanded = False
        self._structured_show_all: set[str] = set()
        self._structured_facets: list[dict] = []
        #: Set when a 出处 chip in the staged-review dialog asks for a chunk of a document that is
        #: not the one on screen; applied by ``_finish_read_file`` once that document has rendered.
        self._pending_chunk_jump: dict | None = None
        self._pending_detail_jump: dict | None = None
        self._seed_counts: dict[int, int] = {}
        self._description_counts: dict[int, int] = {}
        self._descriptions: dict[int, str] = {}
        self._pending_description_edit: int | None = None
        self._seed_rows: dict[int, list] = {}
        self._current_document: dict | None = None
        self._model_status: dict = {}
        self.settings_dialog: SettingsDialog | None = None
        #: 定时扫描 state. The timer is created in ``_build_ui`` (it needs a parent widget), the
        #: interval and the enable flag arrive from the backend, and only one pass may be in flight.
        self._watch_scan_rid: int | None = None
        self._watch_last_scan_at: float | None = None
        self._watch_last_error = ""

        # Built once, here: the purpose -> handler table that _on_finished looks up. See
        # _build_finish_handlers for why this replaced the if/elif chain it used to be.
        self._finish_handlers: dict[str, Callable[[str, int, object], None]] = self._build_finish_handlers()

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
        # 定时扫描. Deferred like the model query above rather than submitted here: the worker is
        # still starting at this point and a reply that never comes would leave the timer stopped
        # for the whole session. ``_start_watch_timer`` reads the real interval from the reply.
        QTimer.singleShot(600, self._request_watch_status)

    def _build_ui(self) -> None:
        root = QWidget()
        layout = QVBoxLayout(root)
        layout.setContentsMargins(20, 18, 20, 14)
        layout.setSpacing(12)
        # One chrome block instead of a title panel + a 12 px gap + a toolbar: see
        # ``PanelsMixin._build_header`` for the row budget and the two measured deviations from the
        # wireframe (102 px instead of 84; the statistics string moved into a tooltip).
        self.top_bar = self._build_header()
        layout.addWidget(self.top_bar)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.addWidget(self._build_tree_panel())
        splitter.addWidget(self._build_results_panel())
        splitter.addWidget(self._build_preview_panel())
        # Column policy, not proportional stretching (P1-1 partially landed here because the caps
        # are what make a 2560 px canvas behave). Measured behaviour today: the request
        # ``setSizes([280, 440, 460])`` at 1600 px lands at ``[360, 560, 642]`` because the surplus
        # is distributed in proportion to the *requested* widths (``logs/splitter-probe.txt``), so a
        # request is not a size. The caps are: the tree is navigation and stops at 320 px, the
        # document list stops at 620 px, and everything left over goes to the reading column, whose
        # *text* is then capped separately by ``_apply_reading_measure``.
        self.tree_panel = splitter.widget(0)
        self.results_panel = splitter.widget(1)
        self.preview_panel = splitter.widget(2)
        self.tree_panel.setMaximumWidth(TREE_COLUMN_MAX_PX)
        self.results_panel.setMaximumWidth(RESULTS_COLUMN_MAX_PX)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 0)
        splitter.setStretchFactor(2, 1)
        splitter.setSizes(self._column_request(1600))
        self.splitter = splitter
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
        # 定时扫描 status. Empty and hidden until there is something to say, so the status bar of
        # an idle window is exactly what it was before this feature existed.
        self.watch_label = QLabel("")
        self.watch_label.setObjectName("watchStatus")
        self.watch_label.setVisible(False)
        self.statusBar().addPermanentWidget(self.watch_label)
        self.statusBar().showMessage("就绪")

        # The scanner itself lives in the worker (heavy op ``watch_scan``); this timer only asks for
        # a pass. It starts **stopped** and stays stopped until ``watch_status`` says the feature is
        # enabled - the settings dialog owns that switch.
        self.watch_timer = QTimer(self)
        self.watch_timer.setTimerType(Qt.TimerType.CoarseTimer)
        self.watch_timer.setInterval(int(WATCH_DEFAULT_INTERVAL * 1000))
        self.watch_timer.timeout.connect(self._watch_tick)

        # A cancel the worker never answers must not strand the window in "busy" forever.
        self._cancel_timer = QTimer(self)
        self._cancel_timer.setInterval(500)
        self._cancel_timer.timeout.connect(self._check_cancel_deadline)

    # ------------------------------------------------------- opening size & columns

    def _column_request(self, width: int) -> list[int]:
        """How much of ``width`` each column asks for, honouring the caps.

        The numbers are requests, not promises (Qt re-distributes the surplus in proportion to
        them), so the caps set in ``_build_ui`` are what actually bound the tree and the list.
        What this decides is the *flavour* of the opening layout: two narrow navigation columns and
        a reading column that takes everything else. Measured outcome at 1600 px:
        ``setSizes([280, 420, 860])`` -> ``[280, 420, 862]``.
        """
        available = max(width - 40, 600)          # the central layout's 20 px side margins
        # The floors are what the 1240x760 minimum needs, and they are measured, not chosen
        # (``_bootstrap/layout-verify.py``): requesting 280/420 there leaves the reading column at
        # 485 px, i.e. a 29.9-glyph line, below the readable band, and it also pushes the preview
        # header (480 px of controls) out of its 461 px panel. 240/320 gives the reading column
        # 640 px -> a 40.2-glyph line and a header that fits. At 1600 px and above the request is the
        # planned 280/420, which the splitter reproduces exactly ([280, 420, 862] measured).
        tree_floor = 240 + max(0, min(1.0, (available - 1200) / 360)) * 40
        results_floor = 320 + max(0, min(1.0, (available - 1200) / 360)) * 100
        tree = min(TREE_COLUMN_MAX_PX, max(int(tree_floor), available * 20 // 100))
        results = min(RESULTS_COLUMN_MAX_PX, max(int(results_floor), available * 26 // 100))
        return [tree, results, max(available - tree - results, 360)]

    def windowed_size(self) -> tuple[int, int]:
        """The size this window should take when it is *not* maximised.

        A fixed 1600x1000 wastes a 27" canvas and overflows a small laptop, so the size is derived
        from the screen: 90% of the *available* geometry (desktop minus taskbar), clamped to
        ``DEFAULT_WINDOW_MIN`` / ``DEFAULT_WINDOW_MAX``. ``availableGeometry`` is also the
        scale-independent number - Qt reports it in logical pixels, so a 3840x2160 panel at 150% and
        a 2560x1440 panel at 100% both present 2560x1440 here and get the same window.

        This is deliberately a *query*, not an action. The normal start is maximised, and the
        measurement harness constructs the window itself and then resizes it, so nothing in the
        widget may move or resize anything on its own - see ``apply_windowed_size``.
        """
        screen = self.screen() or QApplication.primaryScreen()
        if screen is None:
            return DEFAULT_WINDOW_MIN
        available = screen.availableGeometry()
        if available.width() <= 200 or available.height() <= 200:
            return DEFAULT_WINDOW_MIN
        return (
            max(DEFAULT_WINDOW_MIN[0],
                min(int(available.width() * DEFAULT_WINDOW_FRACTION), DEFAULT_WINDOW_MAX[0])),
            max(DEFAULT_WINDOW_MIN[1],
                min(int(available.height() * DEFAULT_WINDOW_FRACTION), DEFAULT_WINDOW_MAX[1])),
        )

    def apply_windowed_size(self) -> tuple[int, int]:
        """Size and centre the window on the current screen, and return the size used.

        Called only by the application entry point, and only when the user asked for a window rather
        than the maximised default (``--windowed``). The widget never calls it: the verification
        harness builds the window and resizes it, so a widget that sizes itself on show would silently
        change every screenshot and geometry assertion in the suite.
        """
        width, height = self.windowed_size()
        self.resize(width, height)
        screen = self.screen() or QApplication.primaryScreen()
        if screen is not None:
            frame = self.frameGeometry()
            frame.moveCenter(screen.availableGeometry().center())
            self.move(frame.topLeft())
        self.splitter.setSizes(self._column_request(width))
        return width, height

    # ------------------------------------------------------------- full screen

    def _toggle_fullscreen(self) -> None:
        """F11 toggles true fullscreen; Esc leaves it (see ``_clear_search``).

        Fullscreen is deliberately *not* the default: a desktop utility that hides its title bar and
        covers the taskbar is harder to switch away from, and the user's 全屏 is met by the
        maximised start. The window size is restored from ``_windowed_geometry`` on the way back.
        """
        if self.isFullScreen():
            self.showNormal()
            saved = getattr(self, "_windowed_geometry", None)
            if saved is not None and saved.isValid():
                self.setGeometry(saved)
            self.statusBar().showMessage("已退出全屏（F11 可再次进入）。", 5000)
            return
        self._windowed_geometry = self.geometry()
        self.showFullScreen()
        self.statusBar().showMessage("全屏（F11 或 Esc 退出）。", 5000)

    def _install_shortcuts(self) -> None:
        """Keyboard-first browsing: the library should be navigable without the mouse.

        ``F11`` is free among these (``F1`` opens help and ``F5`` refreshes); it toggles true
        fullscreen. ``Esc`` already clears the search box, and it leaves fullscreen first when the
        window is fullscreen - see ``BrowseMixin._clear_search``.
        """
        from PySide6.QtGui import QKeySequence, QShortcut

        for sequence, slot in (
            ("Ctrl+F", self._focus_search),
            ("Esc", self._clear_search),
            ("F5", self.refresh_all),
            ("F1", self.open_help),
            ("F11", self._toggle_fullscreen),
            ("Alt+Right", lambda: self._step_document(1)),
            ("Alt+Left", lambda: self._step_document(-1)),
            ("Ctrl+E", lambda: self.browse()),
        ):
            QShortcut(QKeySequence(sequence), self, activated=slot)

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt naming
        """Keep the reading measure centred and the title fitted as the window changes width."""
        super().resizeEvent(event)
        if hasattr(self, "preview") and hasattr(self, "preview_panel"):
            self._apply_reading_measure()
            self._elide_doc_title()
            if getattr(self, "scope_detail", None) is not None:
                self._render_scope_chip()

    def column_widths(self) -> dict:
        """The measured column geometry, for the layout harness and for a future persistence pass.

        Persisting these raw pixels would be the mistake the redesign warns about: a layout saved on
        a 1240 px window must not come back mangled on a 2560 px one. So the *fractions* travel with
        the pixels, and a restore path should clamp on the current screen's width rather than
        replaying the numbers.
        """
        sizes = self.splitter.sizes()
        total = sum(sizes) or 1
        return {
            "pixels": sizes,
            "fractions": [round(size / total, 4) for size in sizes],
            "window": [self.width(), self.height()],
        }

    def _install_shortcuts(self) -> None:
        """Keyboard-first browsing: the library should be navigable without the mouse."""
        from PySide6.QtGui import QKeySequence, QShortcut

        for sequence, slot in (
            ("Ctrl+F", self._focus_search),
            ("Esc", self._clear_search),
            ("F5", self.refresh_all),
            ("F1", self.open_help),
            ("Alt+Right", lambda: self._step_document(1)),
            ("Alt+Left", lambda: self._step_document(-1)),
            ("Ctrl+E", lambda: self.browse()),
        ):
            QShortcut(QKeySequence(sequence), self, activated=slot)

    def _wire_client(self, client: BackendClient, *, connect_log: bool = True) -> None:
        """Connect the window to a backend client.

        Used at start-up and again when the user switches database. ``connect_log`` is False for
        the second case because that is what :meth:`_change_database` did before this helper
        existed: after a database switch the status line no longer follows the new worker's log.
        Keeping the difference explicit is the point - it used to be an accident of having two
        copies of the same five connections.
        """
        client.ready.connect(self._on_backend_ready)
        client.progress.connect(self._on_progress)
        client.finished.connect(self._on_finished)
        client.failed.connect(self._on_failed)
        client.crashed.connect(self._on_crashed)
        if connect_log:
            client.log.connect(lambda message: self.statusBar().showMessage(message, 6000))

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
            if purpose != "watch_scan":
                # The periodic scan refreshes through its own handler below, which is the one that
                # knows not to call ``browse()`` while a search is in flight.
                self.refresh_all()
                # New or changed documents should appear in the browsing list straight away.
                self.browse()
                # A finished heavy op can change the model state (load, switch, reindex).
                if purpose in ("load_model", "set_model", "import", "reindex_vectors"):
                    self._submit("model_status", "model_status")
        handler = self._finish_handlers.get(purpose)
        if handler is not None:
            handler(purpose, rid, data)
        if self.settings_dialog is not None and self.settings_dialog.isVisible():
            self.settings_dialog.refresh(self._model_status, self._stats, self.client.is_alive(), self.client.pid)

    def _on_failed(self, rid: int, error: str) -> None:
        purpose = self._purpose.pop(rid, None)
        if purpose == "tree_documents":
            # A leaf list that never arrived is background work the user did not ask for: the
            # category keeps its count, the next refresh asks again, and this must not raise a
            # task report or a popup over whatever the user is doing.
            self._forget_tree_document_request(rid)
            return
        if purpose == "staged_jump":
            # The chip asked for a document outside the current list and resolving it failed;
            # there is no page coming, so the pending jump must not fire on the next read_file.
            self._pending_detail_jump = None
            self._pending_chunk_jump = None
        if purpose == "watch_scan":
            # A failed periodic pass is reported quietly: it is background work the user did not
            # ask for, so it must not raise a modal box or a task report over whatever they are
            # doing. ``watch_scan`` is heavy, so it has to be handled *before* the heavy branch
            # below would turn it into a "任务未完成" report.
            self._on_watch_failed(error)
            if rid == self._heavy_rid:
                self._finish_heavy(cancelled=False, message="扫描失败")
            return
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

    def refresh_all(self) -> None:
        self._submit("stats", "stats")
        self._submit("collections", "list_collections")
        self._submit("sources", "list_sources")
        self._submit("tags", "browse_tags")
        self._submit("recent", "recent_documents", limit=100)
        self._submit("suggestions", "list_suggestions", status="pending")
        # The 「变更提案 (N)」 counter: one query, refreshed here and after every accept/reject -
        # never polled, because the number only moves when this window or the gate changes it.
        self.run_light("proposal_counts")
        self.run_light("agent_queue")
        self.run_light("staged_counts")
        self.run_light("optimization_counts")
        self.run_light("seed_counts")
        # The navigation tree's leaves are part of "refresh everything": the category counts in
        # the tree are only honest if the document lists under them were fetched in the same pass.
        # Categories are asked for separately, when ``list_collections`` answers (they are not
        # known yet at this point on a cold start).
        self._refresh_tree_documents()

    # ------------------------------------------------------------- 定时扫描 (periodic watch)

    # Why this is safe to run automatically, without asking the user first:
    #
    # * The worker's scan does exactly two things. It **stages** whatever the agent has written into
    #   the queue - every item lands in 「待审核变更」 and the live tables are untouched until the
    #   user accepts it, so a pass cannot apply an agent's opinion by itself. It also digests the
    #   watch folder and runs the ordinary incremental import, which is content-hash addressed and
    #   idempotent: a no-change pass over 60 documents measured 0.02-0.05 s, so a tick that finds
    #   nothing costs less than a repaint. Files modified in the last few seconds are skipped by the
    #   scanner's own settle guard, so a half-written file is never imported.
    #
    # What the window must not do is *interfere*: a background pass may never steal the search box,
    # flip the results view away from an in-flight search, or start a second pass while one is
    # still running. The three guards below (``_search_rid``, ``_heavy_rid``, and this timer's own
    # rid) are what keep that promise - a previous bug where a background refresh wiped the search
    # box is exactly the failure mode being avoided.

    def _request_watch_status(self) -> None:
        """Ask for the scanner's interval/enable state; the settings dialog owns both."""
        from knowledge_base.ops.registry import OPS

        if "watch_status" not in OPS or not self.client.is_alive():
            # The scanner core may not be part of this build. Do not submit an unknown op: the
            # worker would answer "unknown operation" and put an error in the status bar on every
            # single start-up. The timer simply stays stopped.
            return
        self._submit("watch_status", "watch_status")

    def _yield_to_watch_scan(self) -> None:
        """Give the backend's single heavy slot back before the user's own heavy op is submitted.

        The worker runs **one** heavy operation at a time and answers a second one with
        「已有重任务在进行中」. ``_watch_tick`` already refuses to start a pass while ``_heavy_rid`` is
        set, so a scan can never stack on top of a user's job - but the reverse was open: an import
        started while a background pass happened to be running was *rejected* rather than run. The
        pass is usually sub-second, which is exactly why this was easy to miss.

        A pass is idempotent and cheap, so the cheap side gives way: the in-flight scan is asked to
        stop (the worker's cancel path answers a cancelled heavy job with a result, so nothing is
        stranded), the window stops waiting for its reply - the user's job is what the busy state and
        the progress bar must now describe - and the next tick simply runs the pass again. The reply
        to the forgotten scan is ignored: ``_finish_watch_scan`` only acts on the rid it is waiting
        for, and ``_on_finished`` only treats a job as "the" heavy job while ``_heavy_rid`` matches.
        """
        scan_rid = self._watch_scan_rid
        if scan_rid is None:
            return
        self._watch_scan_rid = None
        try:
            self.client.cancel(scan_rid)
        except Exception:  # noqa: BLE001 - a failed cancel must not stop the user's request
            pass
        if self.statusBar().currentMessage() == "任务已提交到后端进程…":
            # Rare, and only when a scan and a click land in the same instant: the message the
            # heavy path just wrote would otherwise still claim the scan is on its way.
            self.statusBar().showMessage("已让出后台扫描，继续当前任务…", 4000)

    def run_heavy(self, op: str, **args) -> None:
        """Submit a heavy operation, first giving the background scan's slot back.

        This override is one line of intent around the mixin's implementation: the worker runs one
        heavy operation at a time, so a user's job submitted while a periodic pass is in flight
        would be *refused* by the worker instead of running. The pass is idempotent and sub-second,
        so it is the side that yields (see :meth:`_yield_to_watch_scan`).
        """
        self._yield_to_watch_scan()
        super().run_heavy(op, **args)

    def _watch_tick(self) -> None:
        """One timer tick: ask for a scan, unless something is already using the backend."""
        if not self.client.is_alive():
            return
        # Do not stack passes: one scan at a time. ``_heavy_rid`` covers *every* heavy operation,
        # so an import or a model load in progress also suppresses this tick - the worker accepts
        # only one heavy job at a time and would reject the scan anyway.
        if self._heavy_rid is not None or self._watch_scan_rid is not None:
            return
        self._watch_scan_rid = self._submit("watch_scan", "watch_scan")

    def _on_watch_status(self, data: object) -> None:
        """Start, re-arm or stop the timer from the scanner's own report."""
        payload = data if isinstance(data, dict) else {}
        enabled = bool(payload.get("enabled", False))
        interval = self._watch_seconds(payload.get("interval"), WATCH_DEFAULT_INTERVAL)
        self.watch_timer.setInterval(int(max(interval, WATCH_MIN_INTERVAL) * 1000))
        if enabled:
            self.watch_timer.start()
        else:
            self.watch_timer.stop()
        if payload.get("last_error"):
            self._watch_report_error(str(payload["last_error"]))
        self._render_watch_status(payload)

    def _on_watch_finished(self, data: object) -> None:
        """A scan reply: show what it did, then refresh only what can have changed."""
        self._watch_scan_rid = None
        payload = data if isinstance(data, dict) else {}
        if payload.get("last_error"):
            self._watch_report_error(str(payload["last_error"]))
        # The reply carries the enable flag as well, so switching the feature off in the settings
        # dialog stops the timer on the very next pass - there is no second source of truth here.
        if "enabled" in payload:
            self.watch_timer.setInterval(
                int(max(self._watch_seconds(payload.get("interval"), WATCH_DEFAULT_INTERVAL), WATCH_MIN_INTERVAL) * 1000)
            )
            if payload.get("enabled"):
                self.watch_timer.start()
            else:
                self.watch_timer.stop()
        self._render_watch_status(payload)
        self._watch_refresh(payload)
        # A scan digests the watch folder, absorbs agent results and may have produced new task
        # packages. The queue surface is exactly the view that has to catch up, and only while it
        # is open - the refresh is coalesced and never touches the search box.
        self._refresh_agent_queue()

    def _on_watch_failed(self, error: str) -> None:
        self._watch_scan_rid = None
        self._watch_report_error(error)

    def _watch_refresh(self, payload: dict) -> None:
        """Refresh the views a scan can have changed, without disturbing a search.

        ``refresh_all`` is a set of read-only light queries and never touches the search box, so it
        is always safe. ``browse()`` is not: it puts the browsing view in front and relabels the
        hint, so calling it while a search is in flight would replace the results the user is
        looking at - the exact regression this guard exists for.
        """
        self.refresh_all()
        self._schedule_tree_render()
        changed = bool(
            payload.get("absorbed_documents")
            or payload.get("added")
            or payload.get("updated")
        )
        if not changed:
            return
        if self._search_rid is not None or self.search_input.text().strip():
            # The user is searching (or has a query typed): the refresh above is enough, and the
            # search stays exactly where it was.
            return
        self.browse()

    def _watch_report_error(self, error: str) -> None:
        """Show a scan error once, not on every tick."""
        if not error or error == self._watch_last_error:
            return
        self._watch_last_error = error
        self.statusBar().showMessage(f"定时扫描失败：{error}", 10000)

    def _render_watch_status(self, payload: dict) -> None:
        """The 上次扫描 … line: elapsed time plus what the pass actually did."""
        last = self._watch_at(payload.get("last_scan_at"))
        if last is None:
            # Nothing recorded itself as a scan *source* - a scan that found nothing leaves this
            # blank and, with it, the label hidden.
            self.watch_label.clear()
            self.watch_label.setVisible(False)
            return
        self._watch_last_scan_at = last
        seconds = max(0, int(time.time() - last))
        parts = [f"上次扫描 {seconds} 秒前"]
        absorbed = int(payload.get("absorbed_documents") or 0)
        added = int(payload.get("added") or 0)
        updated = int(payload.get("updated") or 0)
        if absorbed:
            parts.append(f"吸收 {absorbed} 篇")
        if added:
            parts.append(f"新增 {added} 篇")
        if updated:
            parts.append(f"更新 {updated} 篇")
        text = " · ".join(parts)
        self.watch_label.setText(text)
        self.watch_label.setToolTip(f"定时扫描：每 {self.watch_timer.interval() // 1000} 秒检查一次")
        self.watch_label.setVisible(True)

    @staticmethod
    def _watch_seconds(value: object, fallback: float) -> float:
        """A positive interval from the reply, or the fallback."""
        try:
            number = float(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return fallback
        return number if number > 0 else fallback

    @staticmethod
    def _watch_at(value: object) -> float | None:
        """``last_scan_at`` as a local monotonic-ish epoch, accepting float or ISO text."""
        if isinstance(value, bool) or value is None:
            return None
        if isinstance(value, (int, float)):
            return float(value)
        text = str(value).strip()
        if not text:
            return None
        try:
            return float(text)
        except ValueError:
            pass
        from datetime import datetime

        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed.timestamp()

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
        # The statistics and the database path used to occupy the most prominent line of the window
        # (81 characters, ~500 px). They are still here - still refreshed, still readable by the
        # harness - but as the app name's tooltip instead of as a row that competed with the search
        # field for width. See ``PanelsMixin._build_header``.
        self.app_title.setToolTip(f"{text}\n数据库：{self.db_path}")
        self.backend_label.setToolTip(f"{self.db_path}\n{text}")

    def run_light(self, op: str, **args) -> None:
        """A quick operation that does not need the busy state."""
        self._submit(op, op, **args)

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt naming
        # ``shutdown`` is idempotent and this is no longer the only caller: ``main._terminate``
        # calls it again on the way out, because Qt does not always deliver ``closeEvent`` and
        # ``os._exit`` used to skip the shutdown entirely, orphaning the worker process.
        try:
            self.client.shutdown()
        except Exception:  # noqa: BLE001
            pass
        super().closeEvent(event)

    # ----------------------------------------------------- finished-request routing

    def _build_finish_handlers(self) -> dict[str, Callable[[str, int, object], None]]:
        """Build the purpose -> handler table once.

        ``_on_finished`` used to be a ~150-line ``if/elif`` chain on the purpose string. Two
        properties of that chain are load-bearing and are kept here: a reply only counts when it
        belongs to the request the window is still waiting for (each handler keeps its own ``rid``
        guard), and a purpose with no handler is ignored silently - exactly as an unmatched
        ``elif`` did.

        The heavy operations share one generic handler, derived from the module-level set, so a new
        heavy op cannot forget its "task finished" report.
        """
        handlers: dict[str, Callable[[str, int, object], None]] = {
            "search": self._finish_search,
            "stats": self._finish_stats,
            "collections": self._finish_collections,
            "tags": self._finish_tags,
            "browse": self._finish_browse,
            "recent": self._finish_recent,
            # The navigation tree's leaf lists: the same light query as "browse", a different
            # purpose, so a tree refresh can never be mistaken for (or overwrite) the middle list.
            "tree_documents": self._finish_tree_documents,
            "view": self._finish_view,
            "sources": self._finish_sources,
            "model_status": self._finish_model_status,
            "read_file": self._finish_read_file,
            "list_locks": self._finish_document_locks,
            "lock_at": self._finish_lock_at,
            "analyze": self._finish_analyze,
            "suggestions": self._finish_suggestions,
            "list_suggestions": self._finish_suggestions,
            "apply_suggestions": self._finish_apply_suggestions,
            "list_proposals": self._finish_proposals,
            "knowledge_tree": self._finish_knowledge_tree,
            # The Markdown export reports its own file; the handler turns the counts into a report
            # with an openable path rather than a bare number.
            "kb_export": self._finish_kb_export,
            # The watch folder's own settings and its manual digest. Every reply carries the full
            # scanner status, so one handler fills both the settings panel and the status line.
            "set_watch_folder": self._finish_watch_folder,
            "watch_ingest": self._finish_watch_folder,
            "proposal_counts": self._finish_proposal_counts,
            "accept_proposals": self._finish_accept_proposals,
            "reject_proposals": self._finish_reject_proposals,
            "lock_chunk": self._finish_chunk_lock,
            "unlock_chunk": self._finish_chunk_lock,
            "export_agent_tasks": self._finish_export_agent_tasks,
            "collect_agent_results": self._finish_collect_agent_results,
            "archive_agent_task": self._finish_archive_agent_task,
            "staged_changes": self._finish_staged_changes,
            "staged_counts": self._finish_staged_counts,
            "accept_staged_changes": self._finish_accept_staged,
            "reject_staged_changes": self._finish_reject_staged,
            "clear_staged_rejections": self._finish_clear_staged_rejections,
            # 优化建议: its own queue with its own lifecycle (pending → accepted → implemented).
            "optimization_suggestions": self._finish_optimization_suggestions,
            "optimization_counts": self._finish_optimization_counts,
            "optimization_accept": self._finish_optimization_write,
            "optimization_reject": self._finish_optimization_write,
            "optimization_implement": self._finish_optimization_write,
            "set_auto_analyze": self._finish_set_auto_analyze,
            "agent_queue": self._finish_agent_queue,
            "set_agent_queue": self._finish_agent_queue,
            "set_agent": self._finish_agent_queue,
            "seed_counts": self._finish_seed_counts,
            "list_seeds": self._finish_list_seeds,
            "remove_seed": self._finish_remove_seed,
            "list_facets": self._finish_list_facets,
            "document_facets": self._finish_document_facets,
            # A 出处 chip in the staged-review dialog may name a document outside the browse list;
            # this resolves its path (the ordinary light op) and then loads it behind the dialog.
            "staged_jump": self._finish_staged_document_detail,
            "collection_write": self._finish_collection_write,
            # 定时扫描: the light status query arms the timer, the scan reply decides what to
            # redraw. ``watch_scan`` is overridden here *before* the heavy fallback is filled in
            # below, so it never goes through the generic "task finished" report.
            "watch_status": self._finish_watch_status,
            "watch_scan": self._finish_watch_scan,
        }
        for heavy_op in HEAVY_OPS:
            handlers.setdefault(heavy_op, self._finish_heavy_result)
        return handlers

    def _finish_search(self, _purpose: str, rid: int, data: object) -> None:
        if rid == self._search_rid:
            self._render_hits(data if isinstance(data, dict) else {})

    def _finish_watch_status(self, _purpose: str, _rid: int, data: object) -> None:
        self._on_watch_status(data)

    def _finish_watch_scan(self, _purpose: str, rid: int, data: object) -> None:
        # ``_watch_scan_rid`` is the guard that stops a later tick from stacking a second pass; a
        # reply that is not the one we are waiting for must not clear it.
        if self._watch_scan_rid is None or rid == self._watch_scan_rid:
            self._on_watch_finished(data)

    def _finish_stats(self, _purpose: str, _rid: int, data: object) -> None:
        self._stats = data if isinstance(data, dict) else {}
        self._render_stats()
        # The document count is the one signal that decides the first-run empty state, and it
        # arrives here - so this is where the panel is switched, with no extra request in
        # refresh_all. It disappears the moment the count is non-zero and returns if it drops
        # back to zero (a purged or switched database).
        self._render_empty_state()

    def _finish_collections(self, _purpose: str, _rid: int, data: object) -> None:
        self._collections = data if isinstance(data, list) else []
        # Categories only become known here, so this is where their document leaves are asked for.
        self._request_tree_collection_documents()
        self._schedule_tree_render()

    def _finish_tags(self, _purpose: str, _rid: int, data: object) -> None:
        self._tags = data if isinstance(data, list) else []
        self._schedule_tree_render()

    def _finish_browse(self, _purpose: str, rid: int, data: object) -> None:
        if rid == self._browse_rid:
            self._render_browse(data if isinstance(data, dict) else {})

    def _finish_recent(self, _purpose: str, rid: int, data: object) -> None:
        self._recent = (data or {}).get("documents", []) if isinstance(data, dict) else []
        # Only fill the browsing view when the user is actually looking at "recently viewed";
        # otherwise this background refresh would replace whichever list is on screen (it used to
        # clobber "all documents" a moment after every page view).
        if rid == self._browse_rid and self._scope_kind == "recent":
            self._render_browse({"documents": self._recent, "total": len(self._recent)})
        self._schedule_tree_render()

    def _finish_view(self, _purpose: str, _rid: int, _data: object) -> None:
        # Recently-viewed changed; refresh that pseudo collection in the background.
        self._submit("recent", "recent_documents", limit=100)

    def _finish_sources(self, _purpose: str, _rid: int, data: object) -> None:
        self._sources = data if isinstance(data, list) else []

    def _finish_model_status(self, _purpose: str, _rid: int, data: object) -> None:
        self._model_status = data if isinstance(data, dict) else {}
        self._render_model()

    def _finish_read_file(self, _purpose: str, _rid: int, data: object) -> None:
        # A new document means the previous document's structured rows are no longer true. Blank
        # them before the new facets reply lands, so an old 出处 chip can never point at the new
        # page's text.
        self._clear_structured_area()
        self._render_preview(data if isinstance(data, dict) else {})
        # A staged-review 出处 chip that named another document is applied here: the page is now
        # rendered, so the heading/body anchor can actually be found and centred.
        self._apply_pending_chunk_jump()
        # Ask which chunks of the document just opened are review-locked. One query per document
        # the user actually looks at, never a poll.
        document = self._current_document or {}
        if document.get("id"):
            self._submit("list_locks", "list_locks", document_id=int(document["id"]))
            # Also (re)load the facets, so the 章节主题 / 建议分类 lines belong to the document on
            # screen - including one opened from a search hit, which does not go through browse.
            self._submit("document_facets", "document_facets", document_id=int(document["id"]))

    def _finish_document_locks(self, _purpose: str, _rid: int, data: object) -> None:
        payload = data if isinstance(data, dict) else {}
        count = int(payload.get("count") or 0)
        details = payload.get("details") or []
        if count:
            self.lock_label.setText(f"🔒 已锁定 · 已检阅 {count} 处")
            # The label is what tells the reader which parts are approved; without the detail it
            # is only a number, which is exactly what made the feature feel invisible.
            self.lock_label.setToolTip(self._lock_details_tooltip(details))
        else:
            self.lock_label.setToolTip("")
        self.lock_label.setVisible(bool(count))
        # State for the preview pane's lock button: which chunk it acts on, and which way.
        self._lock_target_chunk_id = payload.get("target_chunk_id")
        self._lock_target_locked = bool(payload.get("target_locked"))
        self.lock_button.setEnabled(bool(self._lock_target_chunk_id))
        self.lock_button.setText("取消锁定" if self._lock_target_locked else "锁定检阅")

    @staticmethod
    def _lock_details_tooltip(details: list) -> str:
        """The reviewed chunks, one line each: heading, excerpt and when it was approved.

        A tooltip rather than a new panel because it answers a question the reader asks *while*
        reading ("is this paragraph already approved?"), which is exactly where the pointer is.
        """
        if not details:
            return ""
        lines = ["已检阅的内容（按正文顺序）："]
        for entry in details[:20]:
            heading = str(entry.get("heading_path") or "").strip()
            excerpt = str(entry.get("excerpt") or "").strip()
            when = str(entry.get("locked_at") or "").replace("T", " ")[:16]
            who = str(entry.get("source_label") or "")
            prefix = f"· {heading}： " if heading else "· "
            suffix = f"（{when} {who}）" if when or who else ""
            lines.append(f"{prefix}{excerpt}{suffix}")
        if len(details) > 20:
            lines.append(f"…还有 {len(details) - 20} 处")
        return "\n".join(lines)

    def _finish_analyze(self, _purpose: str, _rid: int, data: object) -> None:
        payload = data if isinstance(data, dict) else {}
        # The wording (including why a run can legitimately produce zero suggestions) lives in the
        # analysis module, next to the method names it quotes.
        self._show_task_report("智能梳理完成", self.analyze_report(payload))
        self._submit("suggestions", "list_suggestions", status="pending")
        # The 建议分类 line in the document view comes from this pass: refresh it in place.
        document = self._current_document or {}
        if document.get("id"):
            self._submit("document_facets", "document_facets", document_id=int(document["id"]))

    def _finish_suggestions(self, _purpose: str, _rid: int, data: object) -> None:
        self._render_suggestions(data if isinstance(data, dict) else {})

    def _finish_apply_suggestions(self, _purpose: str, _rid: int, data: object) -> None:
        self._show_task_report(
            "归档完成",
            f"接受 {data.get('accepted')} 条建议，新增 {data.get('assignments')} 次归类。",
        )
        self.refresh_all()

    # ------------------------------------------------------- change proposals

    def _finish_proposals(self, _purpose: str, _rid: int, data: object) -> None:
        self._render_proposals(data if isinstance(data, dict) else {})

    def _finish_proposal_counts(self, _purpose: str, _rid: int, data: object) -> None:
        self._render_proposal_count((data or {}).get("counts") if isinstance(data, dict) else {})

    def _finish_accept_proposals(self, _purpose: str, _rid: int, data: object) -> None:
        payload = data if isinstance(data, dict) else {}
        failures = payload.get("failures") or []
        self._render_proposals(payload)
        self._show_task_report(
            "变更提案已处理",
            f"应用 {payload.get('applied', 0)} 条（其中新建文本块 {payload.get('created_chunks', 0)} 个）。"
            + (f"\n未处理：{'；'.join(str(item) for item in failures)}" if failures else ""),
        )
        # Accepted content is new content: the browsing view, the counters and the open preview
        # all have to catch up, which is exactly what refresh_all plus browse do after a heavy op.
        self.refresh_all()

    def _finish_reject_proposals(self, _purpose: str, _rid: int, data: object) -> None:
        payload = data if isinstance(data, dict) else {}
        self._render_proposals(payload)
        self.statusBar().showMessage(f"已拒绝 {payload.get('rejected', 0)} 条提案，内容保持不变。", 8000)

    def _finish_chunk_lock(self, _purpose: str, _rid: int, data: object) -> None:
        payload = data if isinstance(data, dict) else {}
        if payload.get("ok") is False:
            self.statusBar().showMessage(str(payload.get("reason") or "操作失败"), 8000)
            return
        self.statusBar().showMessage("已更新检阅锁定状态。", 5000)
        document = self._current_document or {}
        document_id = payload.get("document_id") or document.get("id")
        if document_id:
            # Redraw the lock label and the button in place: the reading pane is what the user is
            # looking at, and it must show the new state immediately.
            self._submit("list_locks", "list_locks", document_id=int(document_id))

    def _finish_export_agent_tasks(self, _purpose: str, _rid: int, data: object) -> None:
        self._show_task_report(
            "任务包已导出",
            f"共 {len(data.get('tasks') or [])} 个任务、{data.get('documents')} 篇文档\n"
            f"目录：{data.get('queue')}\n"
            "用 OpenCode（或任何工具）打开任务目录，按里面的 README 把结果写到 out/result.json，"
            "再点「吸收智能体结果」。",
        )
        self.open_agent_queue()

    def _finish_collect_agent_results(self, _purpose: str, _rid: int, data: object) -> None:
        staged = int(data.get("staged") or 0)
        already = int(data.get("already_present") or 0)
        remembered = int(data.get("remembered") or 0)
        content = int(data.get("proposals") or 0)
        self._show_task_report(
            "已暂存智能体结果，等待你确认",
            f"暂存 {staged} 项，涉及 {data.get('documents')} 篇文档；归档 {data.get('tasks')} 个任务。\n"
            + (f"其中章节主题 {int(data.get('sections') or 0)} 项，正文补充提案 {content} 项。\n" if content else "")
            + (f"已存在（不会重复写入）{already} 项。\n" if already else "")
            + (f"你之前拒绝过的 {remembered} 项未再出现。\n" if remembered else "")
            + "没有写入任何正文或抽取结果：在「待审核变更」里逐条接受后才会生效。"
            + (f"\n跳过：{'；'.join(data.get('skipped') or [])}" if data.get("skipped") else ""),
        )
        # Absorption only staged items: open the review surface so the user sees what to decide.
        self.open_staged_changes()
        self.run_light("agent_queue")
        self.run_light("proposal_counts")
        self._refresh_agent_queue()

    def _finish_archive_agent_task(self, _purpose: str, _rid: int, data: object) -> None:
        self.statusBar().showMessage(
            f"已归档任务 {data.get('task', '')}（未暂存，结果留在 processed/）。", 8000
        )
        self.run_light("agent_queue")
        self._refresh_agent_queue()

    def _finish_set_auto_analyze(self, _purpose: str, _rid: int, data: object) -> None:
        enabled = bool((data or {}).get("auto_analyze"))
        self._stats["auto_analyze"] = enabled
        self.statusBar().showMessage(
            "已开启：导入后自动梳理。" if enabled else "已关闭：导入后不再自动梳理（仍可点「智能梳理」）。",
            8000,
        )

    def _finish_agent_queue(self, _purpose: str, _rid: int, data: object) -> None:
        if data.get("pending_count") is not None:
            self._render_queue(data)
            # The queue dialog and the settings label are two views of one reply.
            self._render_agent_queue(data)
        elif self.settings_dialog is not None:
            self.settings_dialog.refresh(data, {}, self.client.is_alive(), self.client.pid)
        if getattr(self, "agent_command", None) is not None and data.get("command") is not None:
            self.agent_command.setText(str(data.get("command") or ""))

    def _finish_watch_folder(self, _purpose: str, _rid: int, data: object) -> None:
        """A watch-folder reply: report what the pass did, then refresh the panel."""
        payload = data if isinstance(data, dict) else {}
        self._render_watch_folder(payload)
        ingested = int(payload.get("ingested") or 0)
        archived = int(payload.get("ingest_archived") or 0)
        errors = int(payload.get("ingest_errors") or 0)
        if ingested:
            message = f"已消化 {ingested} 个文件"
            if archived:
                message += f"，归档 {archived} 个"
            if errors:
                message += f"，{errors} 个失败"
            self.statusBar().showMessage(message, 8000)
            self.refresh_all()
        elif errors:
            self.statusBar().showMessage("投递文件夹处理失败，详情见设置。", 8000)
        else:
            self.statusBar().showMessage("投递文件夹没有待消化的文件。", 6000)

    def _finish_seed_counts(self, _purpose: str, _rid: int, data: object) -> None:
        self._render_seed_counts(data if isinstance(data, dict) else {})

    def _finish_list_seeds(self, _purpose: str, _rid: int, data: object) -> None:
        self._render_seeds(data if isinstance(data, dict) else {})

    def _finish_remove_seed(self, _purpose: str, _rid: int, _data: object) -> None:
        self.run_light("seed_counts")

    def _finish_list_facets(self, _purpose: str, _rid: int, _data: object) -> None:
        self.facets_ready = True

    def _finish_document_facets(self, _purpose: str, _rid: int, data: object) -> None:
        payload = data if isinstance(data, dict) else {}
        # ``_render_facets`` keeps the 章节主题 line and decides the 建议分类 verdict; the structured
        # area then replaces the old single 抽取维度 line with the badge summary + groups.
        self._render_facets(payload)
        self._render_structured_area(payload)

    # ---------------------------------------------------- jumping to a chunk (出处 chips)

    def open_document_at_chunk(
        self,
        document_id: int,
        *,
        chunk_id: int = 0,
        heading_path: str = "",
        ordinal: object = None,
    ) -> None:
        """Open ``document_id`` and centre the preview on one of its chunks, without a dialog.

        Used by the 出处 chip in the staged-review dialog. The review dialog is non-modal and stays
        open: the preview behind it changes and the dialog keeps its place, so the user can look at
        what a staged item refers to and still accept/reject it afterwards. No synchronous query:
        a document already in the browse list is opened through the ordinary read_file path, and a
        document outside the current list is resolved with the existing ``document_detail`` op.
        """
        document_id = int(document_id or 0)
        if document_id <= 0:
            self.statusBar().showMessage("这条变更没有可打开的文档。", 6000)
            return
        jump = {
            "chunk_id": int(chunk_id or 0),
            "heading_path": str(heading_path or ""),
            "ordinal": ordinal,
        }
        target = self._browse_item_for_document(document_id)
        if target is not None:
            self._pending_chunk_jump = jump
            if self.browse_view.currentItem() is target:
                self._show_browsed_document(target)
            else:
                self.browse_view.setCurrentItem(target)
            return
        # The document is not in the current list, so its path must be resolved first. Keep the
        # jump aside: if ``document_detail`` fails there is nothing to apply later.
        self._pending_detail_jump = jump
        self._submit("staged_jump", "document_detail", document_id=document_id)

    def _browse_item_for_document(self, document_id: int):
        """The browse row for ``document_id``, if that document is in the current list."""
        view = getattr(self, "browse_view", None)
        if view is None:
            return None
        for index in range(view.topLevelItemCount()):
            item = view.topLevelItem(index)
            if item is not None and item.data(0, ROLE_ID) == document_id:
                return item
        return None

    def _finish_staged_document_detail(self, _purpose: str, _rid: int, data: object) -> None:
        """A ``document_detail`` reply that came from a 出处 chip: load that document's file."""
        payload = data if isinstance(data, dict) else {}
        path = str(payload.get("abs_path") or "")
        if not path:
            self.statusBar().showMessage("找不到这篇文档的源文件，无法定位出处。", 7000)
            self._pending_chunk_jump = None
            self._pending_detail_jump = None
            return
        self._pending_chunk_jump = getattr(self, "_pending_detail_jump", None)
        self._pending_detail_jump = None
        self._current_document = {
            "id": int(payload.get("id") or 0),
            "abs_path": path,
            "rel_path": str(payload.get("rel_path") or ""),
            "title": str(payload.get("title") or ""),
            "tags": payload.get("tags") or [],
        }
        self._active_source = "browse"
        self._submit("read_file", "read_file", path=path)

    def _apply_pending_chunk_jump(self) -> None:
        jump = getattr(self, "_pending_chunk_jump", None)
        if not isinstance(jump, dict):
            return
        self._pending_chunk_jump = None
        self._jump_to_chunk(
            chunk_id=int(jump.get("chunk_id") or 0),
            heading_path=str(jump.get("heading_path") or ""),
            ordinal=jump.get("ordinal"),
        )

    def _finish_collection_write(self, _purpose: str, _rid: int, _data: object) -> None:
        self.refresh_all()

    # ------------------------------------------------- watch folder / agent queue paths

    def _render_watch_folder(self, payload: dict) -> None:
        """Fill the settings panel's watch-folder controls from a scanner reply.

        Called for every ``watch_status``/``set_watch``/``watch_ingest`` reply, so the panel shows
        the *effective* state - including a pass that just digested something.
        """
        dialog = self.settings_dialog
        if dialog is None:
            return
        dialog.apply_watch_folder(payload if isinstance(payload, dict) else {})

    def configure_watch_folder(self, **changes) -> None:
        """Persist watch-folder settings.

        Goes to ``set_watch_folder``, not ``set_watch``: there a blank folder means "stop watching",
        which is how the 清除 button works, whereas ``set_watch`` treats a missing value as "leave it
        alone".
        """
        payload = {"ingest_folder": None, "ingest_extensions": None, "ingest_archive": None}
        payload.update({key: value for key, value in changes.items() if key in payload})
        self.run_light("set_watch_folder", **payload)

    def choose_watch_folder(self) -> None:
        """Ask for a directory and store it. The three subfolders are created on the first pass."""
        from PySide6.QtWidgets import QFileDialog

        dialog = self.settings_dialog
        current = ""
        if dialog is not None:
            current = dialog.watch_folder_value()
        chosen = QFileDialog.getExistingDirectory(
            self, "选择投递文件夹（inbox / documents / processed 会在其中自动创建）", current
        )
        if chosen:
            self.configure_watch_folder(ingest_folder=chosen)

    def clear_watch_folder(self) -> None:
        self.configure_watch_folder(ingest_folder="")

    def open_watch_folder(self, which: str = "inbox") -> None:
        """Open the watch folder (or its inbox) in the OS file manager.

        The folder exists to have things dropped into it, so "show me where" is a required action,
        not a nicety.
        """
        from PySide6.QtGui import QDesktopServices
        from PySide6.QtCore import QUrl

        dialog = self.settings_dialog
        folder = dialog.watch_folder_value() if dialog is not None else ""
        if not folder:
            self.statusBar().showMessage("还没有设置投递文件夹。", 6000)
            return
        from pathlib import Path

        target = Path(folder)
        if which == "inbox":
            target = target / "inbox"
        try:
            target.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self.statusBar().showMessage(f"无法创建目录：{exc}", 8000)
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))

    def open_agent_queue_folder(self) -> None:
        """Open the task queue (the file inbox agents read and write)."""
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices

        dialog = self.settings_dialog
        folder = dialog.queue_value_text() if dialog is not None else ""
        if not folder:
            self.statusBar().showMessage("后端还没有报告任务队列位置。", 6000)
            return
        from pathlib import Path

        target = Path(folder)
        try:
            target.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self.statusBar().showMessage(f"无法创建目录：{exc}", 8000)
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))

    def choose_agent_queue(self) -> None:
        """Pick where task packages live. Empty means "use the default again"."""
        from PySide6.QtWidgets import QFileDialog

        dialog = self.settings_dialog
        current = dialog.queue_value_text() if dialog is not None else ""
        chosen = QFileDialog.getExistingDirectory(self, "选择智能体任务队列目录", current)
        if chosen:
            self.run_light("set_agent_queue", path=chosen)

    def reset_agent_queue(self) -> None:
        """Clear the stored path so the environment/default wins again."""
        self.run_light("set_agent_queue", path="")

    def _finish_heavy_result(self, purpose: str, _rid: int, data: object) -> None:
        self._announce_heavy_result(purpose, data)
