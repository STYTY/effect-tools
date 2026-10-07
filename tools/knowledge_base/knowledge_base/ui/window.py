"""The window shell: shared state, signal wiring and the request lifecycle.

The panels live in their own modules (``panels``, ``browse``, ``preview``, ``seeds``, ``analysis``,
``suggestions``, ``settings``, ``tasks``) and are composed here. The mixins carry no state:
``KnowledgeBaseWindow`` owns the client, the caches and the request-id guards, so a method can still
be read as "the window does X" wherever it was moved to.
"""

from __future__ import annotations

from pathlib import Path
from typing import Callable

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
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
from knowledge_base.ui.constants import HEADLESS, HEAVY_OPS, asset_icon
from knowledge_base.ui.help import HelpMixin
from knowledge_base.ui.panels import PanelsMixin
from knowledge_base.ui.preview import PreviewMixin
from knowledge_base.ui.review import ReviewMixin
from knowledge_base.ui.seeds import SeedsMixin
from knowledge_base.ui.settings import SettingsDialog, SettingsMixin
from knowledge_base.ui.suggestions import SuggestionsMixin
from knowledge_base.ui.tasks import TaskMixin
from knowledge_base.ui.theme import ThemeMixin


class KnowledgeBaseWindow(
    ThemeMixin,
    TaskMixin,
    PanelsMixin,
    BrowseMixin,
    PreviewMixin,
    SeedsMixin,
    AnalysisMixin,
    SuggestionsMixin,
    ReviewMixin,
    HelpMixin,
    SettingsMixin,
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
        self.proposals_dialog = None
        self.proposals_list = None
        self._proposals: list[dict] = []
        self._proposal_by_id: dict[int, dict] = {}
        self._proposal_counts: dict = {}
        self.help_dialog = None
        self.help_browser = None
        self.help_jump = None
        self._lock_target_chunk_id: int | None = None
        self._lock_target_locked = False
        self.facets_ready = False
        self._seed_counts: dict[int, int] = {}
        self._seed_rows: dict[int, list] = {}
        self._current_document: dict | None = None
        self._model_status: dict = {}
        self.settings_dialog: SettingsDialog | None = None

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
        self.run_light("seed_counts")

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

    def run_light(self, op: str, **args) -> None:
        """A quick operation that does not need the busy state."""
        self._submit(op, op, **args)

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt naming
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
            "view": self._finish_view,
            "sources": self._finish_sources,
            "model_status": self._finish_model_status,
            "read_file": self._finish_read_file,
            "list_locks": self._finish_document_locks,
            "analyze": self._finish_analyze,
            "suggestions": self._finish_suggestions,
            "list_suggestions": self._finish_suggestions,
            "apply_suggestions": self._finish_apply_suggestions,
            "list_proposals": self._finish_proposals,
            "proposal_counts": self._finish_proposal_counts,
            "accept_proposals": self._finish_accept_proposals,
            "reject_proposals": self._finish_reject_proposals,
            "lock_chunk": self._finish_chunk_lock,
            "unlock_chunk": self._finish_chunk_lock,
            "export_agent_tasks": self._finish_export_agent_tasks,
            "collect_agent_results": self._finish_collect_agent_results,
            "agent_queue": self._finish_agent_queue,
            "set_agent_queue": self._finish_agent_queue,
            "set_agent": self._finish_agent_queue,
            "seed_counts": self._finish_seed_counts,
            "list_seeds": self._finish_list_seeds,
            "remove_seed": self._finish_remove_seed,
            "list_facets": self._finish_list_facets,
            "document_facets": self._finish_document_facets,
            "collection_write": self._finish_collection_write,
        }
        for heavy_op in HEAVY_OPS:
            handlers.setdefault(heavy_op, self._finish_heavy_result)
        return handlers

    def _finish_search(self, _purpose: str, rid: int, data: object) -> None:
        if rid == self._search_rid:
            self._render_hits(data if isinstance(data, dict) else {})

    def _finish_stats(self, _purpose: str, _rid: int, data: object) -> None:
        self._stats = data if isinstance(data, dict) else {}
        self._render_stats()

    def _finish_collections(self, _purpose: str, _rid: int, data: object) -> None:
        self._collections = data if isinstance(data, list) else []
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
        self._render_preview(data if isinstance(data, dict) else {})
        # Ask which chunks of the document just opened are review-locked. One query per document
        # the user actually looks at, never a poll.
        document = self._current_document or {}
        if document.get("id"):
            self._submit("list_locks", "list_locks", document_id=int(document["id"]))

    def _finish_document_locks(self, _purpose: str, _rid: int, data: object) -> None:
        payload = data if isinstance(data, dict) else {}
        count = int(payload.get("count") or 0)
        if count:
            self.lock_label.setText(f"🔒 已锁定 · 已检阅 {count} 处")
        self.lock_label.setVisible(bool(count))
        # State for the preview pane's lock button: which chunk it acts on, and which way.
        self._lock_target_chunk_id = payload.get("target_chunk_id")
        self._lock_target_locked = bool(payload.get("target_locked"))
        self.lock_button.setEnabled(bool(self._lock_target_chunk_id))
        self.lock_button.setText("取消锁定" if self._lock_target_locked else "锁定检阅")

    def _finish_analyze(self, _purpose: str, _rid: int, data: object) -> None:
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
        self.run_light("agent_queue")

    def _finish_collect_agent_results(self, _purpose: str, _rid: int, data: object) -> None:
        queued = int(data.get("proposals") or 0)
        self._show_task_report(
            "已吸收智能体结果",
            f"合并 {data.get('documents')} 篇 / {data.get('facets')} 条抽取，归档 {data.get('tasks')} 个任务。\n"
            + (f"新增待审阅提案 {queued} 条（在「变更提案」里审阅，不会直接改写正文）\n" if queued else "")
            + (f"跳过：{'；'.join(data.get('skipped') or [])}" if data.get("skipped") else ""),
        )
        self.run_light("agent_queue")
        self.run_light("proposal_counts")
        self._submit("list_facets", "list_facets")

    def _finish_agent_queue(self, _purpose: str, _rid: int, data: object) -> None:
        if data.get("pending_count") is not None:
            self._render_queue(data)
        elif self.settings_dialog is not None:
            self.settings_dialog.refresh(data, {}, self.client.is_alive(), self.client.pid)
        if getattr(self, "agent_command", None) is not None and data.get("command") is not None:
            self.agent_command.setText(str(data.get("command") or ""))

    def _finish_seed_counts(self, _purpose: str, _rid: int, data: object) -> None:
        self._render_seed_counts(data if isinstance(data, dict) else {})

    def _finish_list_seeds(self, _purpose: str, _rid: int, data: object) -> None:
        self._render_seeds(data if isinstance(data, dict) else {})

    def _finish_remove_seed(self, _purpose: str, _rid: int, _data: object) -> None:
        self.run_light("seed_counts")

    def _finish_list_facets(self, _purpose: str, _rid: int, _data: object) -> None:
        self.facets_ready = True

    def _finish_document_facets(self, _purpose: str, _rid: int, data: object) -> None:
        self._render_facets(data if isinstance(data, dict) else {})

    def _finish_collection_write(self, _purpose: str, _rid: int, _data: object) -> None:
        self.refresh_all()

    def _finish_heavy_result(self, purpose: str, _rid: int, data: object) -> None:
        self._announce_heavy_result(purpose, data)
