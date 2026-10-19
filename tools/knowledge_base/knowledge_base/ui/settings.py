"""Settings: the model, the backend process, the agent command, agent access and maintenance.

The dialog owns no state of its own: every control calls a method on the window, which submits an
operation and lets the reply travel back through the normal signal path. That is what keeps the
dialog honest - what it shows is what the backend reported.

The single cache is the 定时扫描 report, kept so the panel can be redrawn as its "N 秒前" line ages
while the dialog sits open. It is still only ever a copy of a ``watch_status`` reply, never a second
source of truth for whether the scanner is on: the switch and the interval both round-trip through
``set_watch``.

「智能体访问」 follows the same rule, with one deliberate exception: the created token's plaintext is
shown from the *create reply* and nowhere else. It is cleared when the dialog is hidden, never
logged, and never re-fetched (the database only stores its digest).
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import QSize, Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from knowledge_base.client import BackendClient
from knowledge_base.embed import MODEL_CATALOG
from knowledge_base.tokens import SCOPES, SCOPE_LABELS, VALIDITIES
from knowledge_base.watch import (
    DEFAULT_INTERVAL_SECONDS,
    MIN_INTERVAL_SECONDS,
    SETTLE_SECONDS,
    STATUS_KEYS as WATCH_STATUS_KEYS,
    clamp_interval,
    parse_timestamp,
)

if TYPE_CHECKING:  # pragma: no cover - the cycle exists for the annotation only
    from knowledge_base.ui.window import KnowledgeBaseWindow

#: The slowest the spin box can be set to. An hour is the point past which "定时" no longer describes
#: what the user gets; the scanner itself has no upper bound.
WATCH_INTERVAL_MAX_SECONDS = 3600

#: The switch. Worded as what it does, not as what it is, because it runs without asking.
WATCH_LABEL = "定时扫描（自动吸收与增量同步）"

#: The agent-access switch.  Same rule: say what it does.
API_LABEL = "启用本机 HTTP API（只监听 127.0.0.1）"


def _api_time(value: object) -> datetime | None:
    """Parse an ISO timestamp from an API reply, tolerating ``Z`` and naive values."""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def _api_expiry_view(value: object) -> tuple[str, str]:
    """``(到期文字, 状态)`` for one token row.

    Remaining time is computed from the wall clock, not stored: the row is a snapshot of a fixed
    instant, while "剩 23 小时" is only true now.  A never-expiring token says so explicitly rather
    than showing an empty cell, because an empty cell reads as "unknown".
    """
    if value in (None, ""):
        return ("永不过期", "有效")
    expiry = _api_time(value)
    if expiry is None:
        return (str(value), "未知")
    remaining = (expiry - datetime.now(timezone.utc)).total_seconds()
    if remaining <= 0:
        return ("已过期", "已过期")
    if remaining < 3600:
        return (f"剩余 {max(1, int(remaining // 60))} 分钟", "有效")
    if remaining < 86400:
        return (f"剩余 {int(remaining // 3600)} 小时", "有效")
    return (f"剩余 {int(remaining // 86400)} 天", "有效")


def _api_last_used_view(value: object) -> str:
    """「从未使用 / 3 分钟前 / 2026-10-18」 for the token table."""
    used = _api_time(value)
    if used is None:
        return "从未使用"
    seconds = max(0.0, (datetime.now(timezone.utc) - used).total_seconds())
    if seconds < 90:
        return "刚刚"
    if seconds < 3600:
        return f"{int(seconds // 60)} 分钟前"
    if seconds < 86400:
        return f"{int(seconds // 3600)} 小时前"
    if seconds < 30 * 86400:
        return f"{int(seconds // 86400)} 天前"
    return used.astimezone().strftime("%Y-%m-%d")


def _api_audit_view(rows: object) -> str:
    """The 最近访问 label: at most the last few lines, newest first."""
    if not isinstance(rows, list):
        return "尚无访问记录。"
    lines: list[str] = []
    for row in rows[:5]:
        if not isinstance(row, dict):
            continue
        at = _api_time(row.get("at"))
        stamp = at.astimezone().strftime("%m-%d %H:%M:%S") if at else str(row.get("at") or "?")
        lines.append(
            f"{stamp}  {row.get('method') or ''} {row.get('endpoint') or ''} → "
            f"{row.get('status') if row.get('status') is not None else '?'}"
        )
    return "\n".join(lines) if lines else "尚无访问记录。"


class SettingsDialog(QDialog):
    """Model, backend, agent, agent-access and 定时扫描 settings. All actions go through the backend."""

    def __init__(self, window: "KnowledgeBaseWindow") -> None:
        super().__init__(window)
        self.window = window
        self.setWindowTitle("设置")
        # The dialog used to be one tall column of panels with no scroll area: six sections stacked
        # past ~1700 px, so on a 1080p screen 投递文件夹 / 维护 / 关闭 sat below the bottom edge and
        # could not be reached at all. Left navigation plus a scrollable page per section keeps every
        # control reachable down to the 720x480 floor.
        self.setMinimumSize(800, 480)
        self.resize(self._preferred_size())
        self._page_titles: list[str] = []
        shell = QHBoxLayout(self)
        shell.setContentsMargins(12, 12, 12, 12)
        shell.setSpacing(12)
        self.nav = QListWidget()
        self.nav.setObjectName("settingsNav")
        self.nav.setFixedWidth(156)
        self.nav.setToolTip("设置分区；也可以用 ↑/↓ 键切换。")
        self.nav.currentRowChanged.connect(self._on_nav_changed)
        shell.addWidget(self.nav)
        right = QVBoxLayout()
        right.setSpacing(8)
        shell.addLayout(right, 1)
        self.pages = QStackedWidget()
        right.addWidget(self.pages, 1)

        # ---- model ------------------------------------------------------
        model_box = QFrame()
        model_box.setObjectName("panel")
        form = QFormLayout(model_box)
        form.setContentsMargins(14, 12, 14, 12)

        self.model_combo = QComboBox()
        # The item labels carry the model id, licence and size, which is ~600 px of text. The
        # combo's default minimum is the widest item, so it alone made the model page 774 px wide;
        # the list still shows the full labels, the closed box may elide.
        self.model_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.model_combo.setMinimumContentsLength(12)
        for spec in MODEL_CATALOG:
            self.model_combo.addItem(f"{spec.label} · {spec.license} · {spec.size_gb:.2f} GB", spec.model_id)
        self.status_value = QLabel("查询中…")
        self.status_value.setWordWrap(True)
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

        self.load_button = QPushButton("一键加载模型")
        self.load_button.setObjectName("primaryButton")
        self.load_button.clicked.connect(self._load_model)
        self.offline_button = QPushButton("导入离线模型包…")
        self.offline_button.clicked.connect(self._import_offline)
        self.export_button = QPushButton("导出离线模型包…")
        self.export_button.clicked.connect(self._export_offline)
        self.dir_button = QPushButton("更改模型目录…")
        self.dir_button.clicked.connect(self._choose_dir)

        # Two rows of two: four buttons in one row made this page 774 px wide, which is wider
        # than the dialog's minimum and showed up as a clipped right edge in the pane.
        buttons = QGridLayout()
        buttons.setContentsMargins(0, 0, 0, 0)
        for index, widget in enumerate(
            (self.load_button, self.offline_button, self.export_button, self.dir_button)
        ):
            buttons.addWidget(widget, index // 2, index % 2)
        form.addRow("", self._wrap(buttons))
        self._add_page("模型", model_box)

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
        # ``_change_database`` belongs to the window (it swaps the client), not to this dialog. It
        # was wired as ``self._change_database``, which the dialog does not have - so *constructing*
        # SettingsDialog raised AttributeError and the settings could not be opened at all.
        change_db.clicked.connect(self.window._change_database)
        db_actions = QHBoxLayout()
        db_actions.setContentsMargins(0, 0, 0, 0)
        db_actions.addWidget(restart)
        db_actions.addWidget(change_db)
        db_actions.addStretch()
        backend_form.addRow("后端进程", self.backend_value)
        backend_form.addRow("数据库", self.db_value)
        backend_form.addRow("", self._wrap(db_actions))
        self._add_page("后端", backend_box)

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
        #: The path the backend is actually using, so 「打开」 knows what to open and 「恢复默认」
        #: can tell the user when a stored path is overriding the environment.
        self._queue_path = ""
        export_button = QPushButton("导出任务包")
        export_button.setToolTip(
            "把当前范围内的文档写成任务包，交给智能体处理。\n"
            "每批 8 篇，写出 pending/<任务号>/documents/ 与一份说明用的 README.md。"
        )
        export_button.clicked.connect(
            lambda: self.window.run_heavy("export_agent_tasks", collection_id=self.window._scope_id)
        )
        collect_button = QPushButton("吸收智能体结果")
        collect_button.setToolTip(
            "读取各任务 out/ 下智能体写出的 result.json，合并标签/摘要/实体，\n"
            "enrich 内容变成「变更提案」等审阅；处理完的任务移到 processed/。\n"
            "定时扫描开启时，每轮扫描也会自动做这件事。"
        )
        collect_button.clicked.connect(lambda: self.window.run_heavy("collect_agent_results"))
        queue_choose = QPushButton("选择目录…")
        queue_choose.setToolTip("改变任务包存放位置。留空即恢复默认。")
        queue_choose.clicked.connect(self.window.choose_agent_queue)
        queue_default = QPushButton("恢复默认")
        queue_default.setToolTip(
            "清除已保存的路径，让环境变量 KB_AGENT_QUEUE 或默认位置重新生效。"
        )
        queue_default.clicked.connect(self.window.reset_agent_queue)
        queue_open = QPushButton("打开文件夹")
        queue_open.setToolTip("用资源管理器打开任务队列，方便把结果放进去或查看已处理的任务。")
        queue_open.clicked.connect(self.window.open_agent_queue_folder)
        queue_surface = QPushButton("智能体队列…")
        queue_surface.setToolTip(
            "打开队列界面：发件箱（等结果）、收件箱（可吸收，含将暂存条数）、已处理。\n"
            "在那里可以复制提示词、逐条或全部吸收、归档任务。"
        )
        queue_surface.clicked.connect(self.window.open_agent_queue)
        # Importing now analyses automatically; the switch exists for very large imports where the
        # extra pass is a wait the user would rather pay once, later, on purpose.
        self.auto_analyze_check = QCheckBox("导入后自动梳理（抽取 + 归档建议）")
        self.auto_analyze_check.setToolTip(
            "开启（默认）：每次导入后自动跑一遍增量梳理，库不会停在「导入了但什么都没分析」的状态。\n"
            "实测 1826 个新文本块约 1.4 秒；只处理新增/变化的块，重复导入几乎不花时间。\n"
            "关闭后仍可随时点工具栏「智能梳理」。"
        )
        self.auto_analyze_check.toggled.connect(self._on_auto_analyze_changed)
        queue_row = QWidget()
        queue_row.setLayout(QHBoxLayout())
        queue_row.layout().setContentsMargins(0, 0, 0, 0)
        queue_row.layout().addWidget(export_button)
        queue_row.layout().addWidget(collect_button)
        queue_row.layout().addWidget(queue_surface)
        queue_row.layout().addWidget(queue_open)
        queue_row.layout().addStretch()

        queue_path_row = QWidget()
        queue_path_row.setLayout(QHBoxLayout())
        queue_path_row.layout().setContentsMargins(0, 0, 0, 0)
        queue_path_row.layout().addWidget(queue_choose)
        queue_path_row.layout().addWidget(queue_default)
        queue_path_row.layout().addStretch()

        agent_form.addRow("智能体命令", command_row)
        agent_form.addRow("任务队列", self.queue_value)
        agent_form.addRow("", queue_path_row)
        agent_form.addRow("", queue_row)
        agent_form.addRow("导入之后", self.auto_analyze_check)
        self._add_page("智能体", agent_box)

        # ---- agent access (智能体访问) ----------------------------------
        # The whole point of the API: hand an external agent a credential and let it read the
        # *live* database instead of a task-package snapshot.  Every control here round-trips
        # through an operation (``api_status``/``api_token_*``/``api_set_enabled``); the dialog
        # itself owns no credential and never persists a plaintext token.
        api_box = QFrame()
        api_box.setObjectName("panel")
        api_form = QFormLayout(api_box)
        api_form.setContentsMargins(16, 14, 16, 14)

        #: Guards the switch while a status reply is being rendered, so a refresh is not a user
        #: edit and cannot bounce an api_set_enabled back to the backend.
        self._filling_api = False
        self._api: dict = {}
        self._api_tokens: list[dict] = []
        self._api_client: BackendClient | None = None

        self.api_check = QCheckBox(API_LABEL)
        self.api_check.setToolTip(
            "开启后，外部智能体可以用你创建的令牌读取当前数据库，而不是拿一份导出快照。\n"
            "服务只绑定本机回环地址，每个请求都必须带 Bearer 令牌。\n"
            "关闭会立即停止监听；已经创建并交给别人的令牌仍然留在数据库里，"
            "重新开启后可以继续使用。"
        )
        self.api_check.toggled.connect(self._on_api_toggled)

        self.api_url_value = QLabel("查询中…")
        self.api_url_value.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
            | Qt.TextInteractionFlag.TextSelectableByKeyboard
        )
        self.api_url_value.setWordWrap(True)
        self.api_copy_button = QPushButton("复制地址")
        self.api_copy_button.setToolTip("复制 API 根地址，例如 http://127.0.0.1:53194。")
        self.api_copy_button.setEnabled(False)
        self.api_copy_button.clicked.connect(self._copy_api_url)
        url_row = QWidget()
        url_row.setLayout(QHBoxLayout())
        url_row.layout().setContentsMargins(0, 0, 0, 0)
        url_row.layout().addWidget(self.api_url_value, 1)
        url_row.layout().addWidget(self.api_copy_button)

        self.api_discovery_value = QLabel("-")
        self.api_discovery_value.setWordWrap(True)
        self.api_discovery_value.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )

        self.api_name = QLineEdit()
        self.api_name.setPlaceholderText("例如：外部智能体")
        self.api_name.setToolTip("给这个令牌起个名字，以后在表格里靠它分辨是给谁用的。")
        self.api_scope = QComboBox()
        for option in SCOPES:
            self.api_scope.addItem(f"{option.label}（{option.key}）", option.key)
        self.api_scope.setToolTip(
            "只读：只能查询。\n"
            "批注：可以提交批注（下一阶段的写入接口开放后生效）。\n"
            "内容提案：可以提议修改正文，但仍需你在审阅界面逐条接受，不会直接改库。"
        )
        self.api_validity = QComboBox()
        for option in VALIDITIES:
            self.api_validity.addItem(option.label, option.key)
        default_validity = self.api_validity.findData("24h")
        if default_validity >= 0:
            self.api_validity.setCurrentIndex(default_validity)
        self.api_validity.setToolTip(
            "令牌到期后自动失效，不需要手动吊销。永不过期适合长期运行的智能体，"
            "但一旦泄露就永远可用，请谨慎选择。"
        )
        self.api_create_button = QPushButton("创建令牌")
        self.api_create_button.setObjectName("primaryButton")
        self.api_create_button.setToolTip("生成一个新令牌。令牌明文只在创建后显示一次。")
        self.api_create_button.clicked.connect(self._create_api_token)
        create_row = QWidget()
        create_row.setLayout(QHBoxLayout())
        create_row.layout().setContentsMargins(0, 0, 0, 0)
        create_row.layout().addWidget(self.api_create_button)
        create_row.layout().addStretch()

        # The one-time plaintext.  Hidden until a create reply arrives; ``hideEvent`` clears it so
        # reopening the dialog never shows an old credential again (the server only kept its hash).
        self.api_plaintext_box = QWidget()
        plain_layout = QVBoxLayout(self.api_plaintext_box)
        plain_layout.setContentsMargins(0, 0, 0, 0)
        plain_title = QLabel("新令牌（只显示这一次）")
        self.api_plaintext = QLineEdit()
        self.api_plaintext.setReadOnly(True)
        self.api_plaintext.setObjectName("apiPlaintext")
        self.api_plaintext_copy = QPushButton("复制令牌")
        self.api_plaintext_copy.setEnabled(False)
        self.api_plaintext_copy.clicked.connect(self._copy_api_plaintext)
        self.api_bundle_copy = QPushButton("复制接入包")
        self.api_bundle_copy.setToolTip(
            "一次复制地址、令牌、提示词和三条可直接运行的命令，粘给智能体即可对接。\n"
            "令牌明文只存在于刚创建的这一屏；关闭设置后无法再复制。"
        )
        self.api_bundle_copy.setEnabled(False)
        self.api_bundle_copy.clicked.connect(self._copy_api_bundle)
        plain_row = QWidget()
        plain_row.setLayout(QHBoxLayout())
        plain_row.layout().setContentsMargins(0, 0, 0, 0)
        plain_row.layout().addWidget(self.api_plaintext, 1)
        plain_row.layout().addWidget(self.api_plaintext_copy)
        plain_row.layout().addWidget(self.api_bundle_copy)
        self.api_plaintext_warning = QLabel(
            "令牌只显示这一次，请立即复制保存；关闭本窗口后将无法再次查看。"
            "数据库里只保存它的 SHA-256 摘要。"
        )
        self.api_plaintext_warning.setWordWrap(True)
        plain_layout.addWidget(plain_title)
        plain_layout.addWidget(plain_row)
        plain_layout.addWidget(self.api_plaintext_warning)
        self.api_plaintext_box.setVisible(False)

        self.api_table = QTableWidget(0, 7)
        self.api_table.setHorizontalHeaderLabels(
            ["前缀", "权限", "到期", "状态", "上次使用", "次数", "操作"]
        )
        header = self.api_table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        header.setStretchLastSection(True)
        self.api_table.verticalHeader().setVisible(False)
        self.api_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.api_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.api_table.setAlternatingRowColors(True)
        self.api_table.setMinimumHeight(110)
        self.api_table.setToolTip("吊销会立即生效：同一令牌的下一个请求就会收到 401。")

        self.api_audit_value = QLabel("尚无访问记录。")
        self.api_audit_value.setWordWrap(True)
        self.api_audit_value.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )

        api_form.addRow(self.api_check)
        api_form.addRow("地址", url_row)
        api_form.addRow("状态", self.api_discovery_value)
        api_form.addRow("名称", self.api_name)
        api_form.addRow("权限", self.api_scope)
        api_form.addRow("有效期", self.api_validity)
        api_form.addRow("", create_row)
        api_form.addRow(self.api_plaintext_box)
        api_form.addRow("已创建令牌", self.api_table)
        api_form.addRow("最近访问", self.api_audit_value)
        self._add_page("接口访问", api_box)

        # ---- periodic scan (定时扫描) -----------------------------------
        # Nothing here starts a timer: the scanner runs in the worker and the window owns the timer
        # that asks for a pass. This panel only owns the switch, the interval and the report, all
        # three of which come from the backend's ``watch_status``/``set_watch`` reply.
        watch_box = QFrame()
        watch_box.setObjectName("panel")
        watch_form = QFormLayout(watch_box)
        watch_form.setContentsMargins(16, 14, 16, 14)

        self.watch_check = QCheckBox(WATCH_LABEL)
        self.watch_check.setToolTip(
            "开启后每隔一段时间自动做两件事，不用再点任何按钮：\n"
            "1. 吸收智能体写回的结果（与「吸收智能体结果」是同一条路径）；\n"
            "2. 重新扫描已导入的源目录，只同步变化的文件。\n"
            "扫描不会直接改写正文：智能体提议的补充内容仍会变成「变更提案」，由你逐条审阅。"
        )
        self.watch_interval = QSpinBox()
        self.watch_interval.setRange(MIN_INTERVAL_SECONDS, WATCH_INTERVAL_MAX_SECONDS)
        self.watch_interval.setSuffix(" 秒")
        self.watch_interval.setToolTip(
            "两次自动扫描之间的间隔。\n"
            "实测：整库没有变化时扫一遍约 0.02–0.05 秒（60 篇文档），所以"
            f" {DEFAULT_INTERVAL_SECONDS} 秒一次几乎不占资源；\n"
            "增量同步按「大小 + 修改时间」短路，没变化的文件连数据库都不会写。\n"
            f"最小 {MIN_INTERVAL_SECONDS} 秒；刚保存不到 {SETTLE_SECONDS:g} 秒的文件这一轮先跳过，"
            "等它写完，下一轮再导入。"
        )
        self.watch_value = QLabel("查询中…")
        self.watch_value.setWordWrap(True)
        scan_now = QPushButton("立即扫描")
        scan_now.setToolTip("马上跑一遍，不必等下一次定时扫描。")
        scan_now.clicked.connect(lambda: self.window.run_heavy("watch_scan"))
        watch_row = QWidget()
        watch_row.setLayout(QHBoxLayout())
        watch_row.layout().setContentsMargins(0, 0, 0, 0)
        watch_row.layout().addWidget(scan_now)
        watch_row.layout().addStretch()

        watch_form.addRow(self.watch_check)
        watch_form.addRow("扫描间隔", self.watch_interval)
        watch_form.addRow("上次扫描", self.watch_value)

        # ---- watch folder (投递文件夹) -----------------------------------
        # Lives inside 定时扫描 because it *is* the first half of a pass: the same timer digests it,
        # and the same 立即扫描 button covers it. A separate section would read as a second feature.
        self.watch_folder = QLineEdit()
        self.watch_folder.setPlaceholderText("留空＝不启用；例如 D:\\watch")
        self.watch_folder.setToolTip(
            "指定一个目录后，往里丢文件就会被自动索引进库：\n"
            "  inbox\\      ← 你把 .md / .txt / .json 丢这里\n"
            "  documents\\  ← 程序生成的 Markdown（被索引的就是它）\n"
            "  processed\\  ← 处理完的原文件搬到这里，避免重复处理\n"
            "文件一放进去，定时扫描就会消化；也可以点「立即消化」。"
        )
        choose_folder = QPushButton("选择…")
        choose_folder.clicked.connect(self.window.choose_watch_folder)
        clear_folder = QPushButton("清除")
        clear_folder.setToolTip("停用投递文件夹（已入库的文档不受影响）。")
        clear_folder.clicked.connect(self.window.clear_watch_folder)
        open_folder = QPushButton("打开")
        open_folder.setToolTip("在资源管理器里打开 inbox 目录，方便往里丢文件。")
        open_folder.clicked.connect(lambda: self.window.open_watch_folder("inbox"))
        folder_row = QWidget()
        folder_row.setLayout(QHBoxLayout())
        folder_row.layout().setContentsMargins(0, 0, 0, 0)
        folder_row.layout().addWidget(self.watch_folder, 1)
        folder_row.layout().addWidget(choose_folder)
        folder_row.layout().addWidget(open_folder)
        folder_row.layout().addWidget(clear_folder)

        self.watch_extensions = QLineEdit()
        self.watch_extensions.setPlaceholderText(".md .markdown .txt .json")
        self.watch_extensions.setToolTip(
            "允许被消化的扩展名，空格或逗号分隔。\n"
            "Markdown 原样入库；.txt 与 .json 会被包成 Markdown 文档"
            "（JSON 套代码围栏，避免花括号被当成结构）。"
        )
        self.watch_archive = QCheckBox("处理后保留原文件到 processed/")
        self.watch_archive.setToolTip(
            "勾选：原文件移到 processed/ 留档。\n"
            "不勾选：原文件在入库后删除。\n"
            "两种情况原文件都会离开 inbox/ —— 那个移动就是「已处理」的标记。"
        )
        self.watch_ingest_value = QLabel("查询中…")
        self.watch_ingest_value.setWordWrap(True)
        ingest_now = QPushButton("立即消化")
        ingest_now.setToolTip("马上处理 inbox 里的文件，不必等下一次定时扫描。")
        ingest_now.clicked.connect(lambda: self.window.run_heavy("watch_ingest"))
        ingest_row = QWidget()
        ingest_row.setLayout(QHBoxLayout())
        ingest_row.layout().setContentsMargins(0, 0, 0, 0)
        ingest_row.layout().addWidget(ingest_now)
        ingest_row.layout().addStretch()

        watch_form.addRow("投递文件夹", folder_row)
        watch_form.addRow("支持的扩展名", self.watch_extensions)
        watch_form.addRow("", self.watch_archive)
        watch_form.addRow("投递状态", self.watch_ingest_value)
        watch_form.addRow("", ingest_row)
        # Applying on editingFinished rather than on every keystroke: a half-typed path must not be
        # written to the database, and a pass must not start against a directory that is not there.
        self.watch_folder.editingFinished.connect(self._on_watch_folder_changed)
        self.watch_extensions.editingFinished.connect(self._on_watch_extensions_changed)
        self.watch_archive.toggled.connect(self._on_watch_archive_changed)
        #: Guards the three handlers above while the panel is being filled from a reply, so a
        #: refresh cannot look like a user edit and bounce a write back to the backend.
        self._filling_watch = False

        watch_form.addRow("", watch_row)
        self._add_page("定时扫描", watch_box)

        #: Last ``watch_status`` reply. The panel follows every scanner reply the window receives -
        #: its own requests and the timer's passes alike - because the reply carries the numbers this
        #: panel shows and nothing else does.
        self._watch: dict = {}
        self._watch_client: BackendClient | None = None
        self.watch_check.toggled.connect(self._on_watch_toggled)
        self.watch_interval.valueChanged.connect(self._on_watch_interval_changed)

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
        self._add_page("维护", maintenance)

        close = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        close.rejected.connect(self.reject)
        close.accepted.connect(self.accept)
        right.addWidget(close)

    @staticmethod
    def _wrap(inner) -> QWidget:
        holder = QWidget()
        holder.setLayout(inner)
        return holder

    def _preferred_size(self) -> QSize:
        """A size derived from the screen, not a fixed one that overflows a small panel."""
        screen = self.screen() or QApplication.primaryScreen()
        if screen is None:
            return QSize(900, 640)
        available = screen.availableGeometry()
        width = min(900, max(800, int(available.width() * 0.85)))
        height = min(700, max(480, int(available.height() * 0.85)))
        return QSize(width, height)

    def _add_page(self, title: str, widget: QWidget) -> None:
        """Add one scrollable page and its navigation entry, in call order.

        Each section keeps its panel styling, but lives in its own scroll area: a page taller than
        the dialog scrolls instead of pushing the close button off the screen.
        """
        heading = QLabel(title)
        heading.setObjectName("sectionLabel")
        body = QWidget()
        body_layout = QVBoxLayout(body)
        body_layout.setContentsMargins(0, 0, 10, 0)
        body_layout.setSpacing(10)
        body_layout.addWidget(heading)
        body_layout.addWidget(widget)
        body_layout.addStretch(1)
        page = QScrollArea()
        page.setObjectName("settingsPage")
        page.setWidgetResizable(True)
        page.setFrameShape(QFrame.Shape.NoFrame)
        page.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        page.setWidget(body)
        self.pages.addWidget(page)
        self.nav.addItem(QListWidgetItem(title))
        self._page_titles.append(title)

    def _on_nav_changed(self, index: int) -> None:
        if 0 <= index < self.pages.count():
            self.pages.setCurrentIndex(index)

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
        # The import-time analysis switch, from the same stats reply that carries the counts. The
        # signal is blocked while filling: a state update is not a user edit and must not write back.
        if "auto_analyze" in stats:
            self.auto_analyze_check.blockSignals(True)
            self.auto_analyze_check.setChecked(bool(stats.get("auto_analyze")))
            self.auto_analyze_check.blockSignals(False)
        # The scanner's line ages ("3 秒前"), and the window already calls this after every finished
        # request - so redrawing here keeps it honest without this dialog owning a timer.
        self._render_watch()

    # ------------------------------------------------------------- 定时扫描

    def showEvent(self, event) -> None:  # noqa: N802 - Qt naming
        """Ask for the scanner's state every time the dialog appears.

        Opening the dialog is the moment the user wants to see the switch's real position, and it is
        a light request that costs two ``meta`` reads. It also re-arms the window's timer from the
        current setting, which is what recovers a timer that was left stopped by a failed start-up.
        """
        super().showEvent(event)
        self._request_watch()
        self._request_api()

    def hideEvent(self, event) -> None:  # noqa: N802 - Qt naming
        """Forget the one-time plaintext when the dialog is hidden.

        The create reply is the only moment a token is ever shown.  Keeping the text in a widget
        across a close/reopen would quietly turn "shown once" into "shown every time the settings
        are opened", and the token would sit in a UI object long after the user believes it is
        gone.  Clearing here also means a second dialog surface starts empty, which is what the
        warning promised.
        """
        self._clear_api_plaintext()
        super().hideEvent(event)

    def _request_watch(self, op: str = "watch_status", **args) -> None:
        """Submit a scanner request. The reply is rendered by :meth:`_on_client_finished`.

        ``set_watch`` is submitted under the ``watch_status`` purpose on purpose: the reply is the
        same status dict, and that purpose is the handler that starts, stops and re-arms the window's
        timer (``KnowledgeBaseWindow._on_watch_status``). Submitting it under its own name would
        persist the setting but leave the timer stopped until the next tick - and there is no next
        tick to switch the feature back on.
        """
        self._follow_watch_replies()
        self.window._submit("watch_status", op, **args)

    def _follow_watch_replies(self) -> None:
        """Listen to the current client for scanner replies, once per client.

        Switching database builds a fresh client (``SettingsMixin._change_database``), so the
        connection is re-made instead of assumed.
        """
        client = self.window.client
        if client is self._watch_client:
            return
        client.finished.connect(self._on_client_finished)
        self._watch_client = client

    def _on_client_finished(self, _rid: int, data: object) -> None:
        """Render any scanner reply, including the passes the window's own timer asks for.

        The reply's shape is the identification: a status dict carries every name in
        :data:`knowledge_base.watch.STATUS_KEYS`, and no other operation answers with that set. Using
        the shape rather than the request id is what lets this panel follow a background scan it did
        not itself submit - and it costs no extra query, because the window already receives that
        reply and only routes it to its own timer and status bar.
        """
        if isinstance(data, dict) and all(key in data for key in WATCH_STATUS_KEYS):
            self.set_watch_status(dict(data))

    def set_watch_status(self, status: dict) -> None:
        """Render a ``watch_status`` reply.

        Public because it is the one hook the window needs if it wants to push the scanner's report
        straight into an open dialog instead of letting it arrive over the client signal.

        This is the single entry point for scanner replies: the window's ``set_watch_folder`` /
        ``watch_ingest`` handlers and the client signal both end up here, so the folder controls are
        filled exactly once per reply.
        """
        self._watch = dict(status or {})
        self.apply_watch_folder(self._watch)

    def _on_watch_toggled(self, checked: bool) -> None:
        """Persist the switch. The spin box keeps its value, so turning it back on is not a reset."""
        self._request_watch("set_watch", enabled=bool(checked), interval=self.watch_interval.value())

    def _on_watch_interval_changed(self, seconds: int) -> None:
        self._request_watch("set_watch", interval=int(seconds))

    # ------------------------------------------------------- watch folder (投递文件夹)

    def _on_watch_folder_changed(self) -> None:
        if self._filling_watch:
            return
        self.window.configure_watch_folder(ingest_folder=self.watch_folder.text().strip())

    def _on_watch_extensions_changed(self) -> None:
        if self._filling_watch:
            return
        self.window.configure_watch_folder(
            ingest_extensions=self.watch_extensions.text().strip()
        )

    def _on_watch_archive_changed(self, checked: bool) -> None:
        if self._filling_watch:
            return
        self.window.configure_watch_folder(ingest_archive=bool(checked))

    def _on_auto_analyze_changed(self, checked: bool) -> None:
        """Persist the import-time analysis switch (one light request, no restart)."""
        self.window.run_light("set_auto_analyze", enabled=bool(checked))

    # ------------------------------------------------------- agent access (智能体访问)

    def _request_api(self) -> None:
        """Ask for the API's state and the token list; replies render through ``_on_api_reply``."""
        self._follow_api_replies()
        self.window._submit("api_status", "api_status")
        self.window._submit("api_token_list", "api_token_list")

    def _follow_api_replies(self) -> None:
        """Listen to the current client's replies, once per client (a database switch replaces it)."""
        client = self.window.client
        if client is self._api_client:
            return
        client.finished.connect(self._on_api_reply)
        self._api_client = client

    def _on_api_reply(self, _rid: int, data: object) -> None:
        """Render any API reply, identified by its shape rather than by the request id.

        The shapes are disjoint on purpose: only a create reply carries ``plaintext``; only a
        revoke reply carries ``revoked``; a list reply carries ``tokens``; a status reply carries
        the running/url/count set.  This is what lets the panel update after a token is created or
        revoked without a second round trip, and it means a background reply can never be mistaken
        for a create (which is the one reply allowed to touch the plaintext field).
        """
        if not isinstance(data, dict):
            return
        if "plaintext" in data and isinstance(data.get("token"), dict):
            self._show_api_plaintext(str(data.get("plaintext") or ""))
            self._render_api_tokens(data.get("tokens") or [])
            self._render_api_status(data.get("status") or {})
            return
        if "revoked" in data and "token_id" in data:
            self._render_api_tokens(data.get("tokens") or [])
            self._render_api_status(data.get("status") or {})
            message = (
                "令牌已吊销，立即失效。" if data.get("revoked") else "该令牌已经是吊销状态。"
            )
            self.window.statusBar().showMessage(message, 6000)
            return
        if "tokens" in data:
            self._render_api_tokens(data.get("tokens") or [])
            self._render_api_status(data.get("status") or {})
            return
        if {"running", "enabled", "url", "token_count", "audit_count"} <= set(data):
            self._render_api_status(data)

    def _show_api_plaintext(self, plaintext: str) -> None:
        """Show a freshly created token - the only code path allowed to fill this field.

        Never logged, never sent anywhere else.  The name field is cleared so a second click cannot
        silently create two tokens with the same name while the first is still on screen.
        """
        if not plaintext:
            return
        self.api_plaintext.setText(plaintext)
        self.api_plaintext_box.setVisible(True)
        self.api_plaintext_copy.setEnabled(True)
        self.api_bundle_copy.setEnabled(True)
        self.api_name.clear()
        self.api_plaintext.setFocus()
        self.api_plaintext.selectAll()
        self.window.statusBar().showMessage(
            "令牌已创建：只显示这一次，请立即复制保存。", 10000
        )

    def _clear_api_plaintext(self) -> None:
        self.api_plaintext.setText("")
        self.api_plaintext_box.setVisible(False)
        self.api_plaintext_copy.setEnabled(False)
        self.api_bundle_copy.setEnabled(False)

    def _render_api_status(self, status: dict) -> None:
        """Fill the switch, the URL and the counters from an ``api_status`` reply."""
        if not status:
            return
        self._api = dict(status)
        enabled = bool(status.get("enabled"))
        self._filling_api = True
        try:
            blocked = self.api_check.blockSignals(True)
            self.api_check.setChecked(enabled)
            self.api_check.blockSignals(blocked)
        finally:
            self._filling_api = False

        running = bool(status.get("running"))
        url = str(status.get("url") or "")
        if running and url:
            self.api_url_value.setText(url)
        elif enabled:
            self.api_url_value.setText(
                "未运行（启动失败，原因见下方）" if status.get("error") else "未运行"
            )
        else:
            self.api_url_value.setText("已关闭：外部智能体无法连接")
        self.api_copy_button.setEnabled(bool(running and url))

        lines = [str(status.get("discovery_path") or "-")]
        lines.append(
            f"令牌 {int(status.get('token_count') or 0)} 个 · "
            f"已记录 {int(status.get('audit_count') or 0)} 次访问"
        )
        error = str(status.get("error") or "")
        if error:
            lines.append(f"错误：{error}")
        self.api_discovery_value.setText("\n".join(lines))
        self.api_audit_value.setText(_api_audit_view(status.get("last_audit")))

    def _render_api_tokens(self, tokens: object) -> None:
        """Redraw the token table.  The plaintext is not part of this data and is left untouched."""
        entries = (
            [dict(item) for item in tokens if isinstance(item, dict)]
            if isinstance(tokens, list)
            else []
        )
        self._api_tokens = entries
        self.api_table.setRowCount(len(entries))
        for index, token in enumerate(entries):
            revoked = bool(token.get("revoked_at"))
            expiry, state = _api_expiry_view(token.get("expires_at"))
            if revoked:
                state = "已吊销"
            scope = SCOPE_LABELS.get(
                str(token.get("scope") or ""), str(token.get("scope") or "")
            )
            cells = (
                str(token.get("prefix") or ""),
                scope,
                expiry,
                state,
                _api_last_used_view(token.get("last_used_at")),
                str(int(token.get("use_count") or 0)),
            )
            for column, text in enumerate(cells):
                item = QTableWidgetItem(text)
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                self.api_table.setItem(index, column, item)
            button = QPushButton("吊销")
            button.setEnabled(not revoked)
            button.setToolTip("立即吊销；该令牌的下一个请求会收到 401。")
            token_id = str(token.get("id") or "")
            button.clicked.connect(
                lambda _checked=False, wanted=token_id: self._revoke_api_token(wanted)
            )
            holder = QWidget()
            holder.setLayout(QHBoxLayout())
            holder.layout().setContentsMargins(0, 0, 0, 0)
            holder.layout().addWidget(button)
            holder.layout().addStretch()
            self.api_table.setCellWidget(index, 6, holder)

    def _create_api_token(self) -> None:
        """Submit one light create request.  The reply is the only place the plaintext appears."""
        name = self.api_name.text().strip()
        if not name:
            self.window.statusBar().showMessage("请先给令牌起个名字，方便以后分辨。", 6000)
            self.api_name.setFocus()
            return
        self.window.run_light(
            "api_token_create",
            name=name,
            scope=self.api_scope.currentData(),
            validity=self.api_validity.currentData(),
        )

    def _on_api_toggled(self, checked: bool) -> None:
        """Persist the switch and start/stop the listener now."""
        if self._filling_api:
            return
        # Heavy on purpose: the operation owns the socket's lifecycle.  The pane's checkbox stays
        # where the user put it until the status reply reconciles it.
        self.window.run_heavy("api_set_enabled", enabled=bool(checked))

    def _revoke_api_token(self, token_id: str) -> None:
        if not token_id:
            return
        self.window.run_light("api_token_revoke", token_id=token_id)

    def _copy_api_url(self) -> None:
        text = self.api_url_value.text().strip()
        if not text.startswith("http"):
            return
        QApplication.clipboard().setText(text)
        self.window.statusBar().showMessage("API 地址已复制到剪贴板。", 5000)

    def _copy_api_plaintext(self) -> None:
        text = self.api_plaintext.text()
        if not text:
            return
        QApplication.clipboard().setText(text)
        self.window.statusBar().showMessage("令牌已复制到剪贴板；请妥善保管。", 8000)

    def _copy_api_bundle(self) -> None:
        """One paste for the agent: URL, token, a prompt line and three ready-to-run commands.

        Deliberately short - the long-form contract stays at ``/v1/contract`` and its one-page
        ``agent_brief``.  This bundle only removes the four manual steps: read ``api.json``, copy
        the address, copy the token, write the first request.
        """
        token = self.api_plaintext.text().strip()
        url = self.api_url_value.text().strip()
        if not token or not url.startswith("http"):
            self.window.statusBar().showMessage("先创建令牌并确认 API 地址，再复制接入包。", 8000)
            return
        text = "\n".join(
            (
                "你在使用本机「效应工具」知识库 HTTP API（只读范围即可查资料）。",
                f"地址：{url}",
                f"令牌：{token}",
                f"请求头：Authorization: Bearer {token}",
                "",
                "# 1) 读契约（可读版）：端点、限制和 agent_brief 都在这里",
                f'curl -s -H "Authorization: Bearer {token}" "{url}/v1/contract?format=markdown"',
                "",
                "# 2) 查资料：一次拿到最佳命中、摘录和出处 id",
                f'curl -s -H "Authorization: Bearer {token}" "{url}/v1/answer?q=回滚&limit=3"',
                "",
                "# 3) 机器可读的接口描述（OpenAPI 3.1，function calling / MCP 可直接用）",
                f"{url}/v1/openapi.json",
                "",
                "引用时带上 document_id 与 chunk_id；写入只能提交建议，先进暂存区由用户审阅。",
            )
        )
        QApplication.clipboard().setText(text)
        self.window.statusBar().showMessage("接入包已复制：地址 + 令牌 + 三条命令。", 10000)

    def watch_folder_value(self) -> str:
        return self.watch_folder.text().strip()

    def queue_value_text(self) -> str:
        return self._queue_path

    def apply_watch_folder(self, status: dict) -> None:
        """Fill the watch-folder controls from a scanner reply.

        Called for every scanner reply the window sees - including the timer's own passes and a
        manual digest - so the counters below stay live rather than frozen at whatever they were
        when the dialog opened.
        """
        if not status:
            return
        self._filling_watch = True
        try:
            folder = str(status.get("ingest_folder") or "")
            if self.watch_folder.text().strip() != folder:
                self.watch_folder.setText(folder)
            extensions = status.get("ingest_extensions") or []
            text = " ".join(str(item) for item in extensions)
            if self.watch_extensions.text().strip() != text:
                self.watch_extensions.setText(text)
            archive = bool(status.get("ingest_archive", True))
            blocked = self.watch_archive.blockSignals(True)
            self.watch_archive.setChecked(archive)
            self.watch_archive.blockSignals(blocked)
        finally:
            self._filling_watch = False

        if not folder:
            self.watch_ingest_value.setText(
                "未启用。指定一个文件夹后，往里丢文件就会被自动索引进库。"
            )
            self._render_watch()
            return

        ingested = int(status.get("ingested") or 0)
        archived = int(status.get("ingest_archived") or 0)
        errors = int(status.get("ingest_errors") or 0)
        collection = status.get("ingest_collection")
        if ingested or archived or errors:
            line = f"上次消化 {ingested} 个文件"
            if archived:
                line += f"，归档 {archived} 个"
            if collection:
                line += f"，归入分类 #{collection}"
            if errors:
                line += f"，失败 {errors} 个"
        else:
            line = "已启用，还没有文件被消化"
        self.watch_ingest_value.setText(f"{line}\n目录：{folder}")
        self._render_watch()

    def _render_watch(self) -> None:
        """Draw the switch, the interval and the report from the last reply (or say we have none)."""
        status = self._watch
        if not status:
            self.watch_value.setText("查询中…")
            return
        enabled = bool(status.get("enabled", False))
        interval = clamp_interval(status.get("interval"))

        # Set the controls from the backend's answer without re-submitting what it just told us.
        blocked = self.watch_check.blockSignals(True)
        self.watch_check.setChecked(enabled)
        self.watch_check.blockSignals(blocked)
        blocked = self.watch_interval.blockSignals(True)
        self.watch_interval.setValue(interval)
        self.watch_interval.blockSignals(blocked)

        if not enabled:
            self.watch_value.setText("已关闭：不会自动吸收或同步")
            return
        text = self._watch_summary(status)
        error = str(status.get("last_error") or "")
        self.watch_value.setText(f"{text}\n上次出错：{error}" if error else text)

    @staticmethod
    def _watch_summary(status: dict) -> str:
        """「上次扫描 3 秒前 · 吸收 2 篇 · 更新 1 篇」, from the scanner's own counters."""
        last = parse_timestamp(status.get("last_scan_at"))
        if last is None:
            return "尚未扫描（开启后会自动开始）"
        parts = [f"上次扫描 {max(0, int(time.time() - last))} 秒前"]
        absorbed = int(status.get("absorbed_documents") or 0)
        added = int(status.get("added") or 0)
        updated = int(status.get("updated") or 0)
        if absorbed:
            parts.append(f"吸收 {absorbed} 篇")
        if added:
            parts.append(f"新增 {added} 篇")
        if updated:
            parts.append(f"更新 {updated} 篇")
        if len(parts) == 1:
            parts.append("没有变化")
        skipped = int(status.get("skipped_recent") or 0)
        if skipped:
            parts.append(f"跳过刚保存的 {skipped} 个文件")
        return " · ".join(parts)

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
