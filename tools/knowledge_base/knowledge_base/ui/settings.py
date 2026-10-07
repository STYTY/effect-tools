"""Settings: the model, the backend process, the agent command and maintenance.

The dialog owns no state: every control calls a method on the window, which submits an operation and
lets the reply travel back through the normal signal path. That is what keeps the dialog honest -
what it shows is what the backend reported.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from knowledge_base.client import BackendClient
from knowledge_base.embed import MODEL_CATALOG

if TYPE_CHECKING:  # pragma: no cover - the cycle exists for the annotation only
    from knowledge_base.ui.window import KnowledgeBaseWindow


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
        # 「更换数据库…」 used to sit in the top bar next to 帮助/设置. Now that the top bar carries
        # the search field instead, the action lives where its consequence is explained - next to the
        # database path it replaces. Same slot, so nothing about switching changed.
        change_db = QPushButton("更换数据库…")
        change_db.setToolTip("选择或新建一个 SQLite 数据库文件，后端会重启并连到它。")
        change_db.clicked.connect(self._change_database)
        db_actions = QHBoxLayout()
        db_actions.setContentsMargins(0, 0, 0, 0)
        db_actions.addWidget(restart)
        db_actions.addWidget(change_db)
        db_actions.addStretch()
        backend_form.addRow("后端进程", self.backend_value)
        backend_form.addRow("数据库", self.db_value)
        backend_form.addRow("", self._wrap(db_actions))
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


class SettingsMixin:
    """Model and backend lifecycle, and the settings dialog that drives it."""

    # ----------------------------------------------------------------- model & settings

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
        self._wire_client(self.client, connect_log=False)
        self.backend_label.setText("后端启动中…")
        self.refresh_all()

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
