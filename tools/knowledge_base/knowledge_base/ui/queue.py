"""「智能体队列」: the file inbox and outbox, visible instead of only on disk.

The agent protocol is a folder tree, and a folder tree nobody can see is not usable: the user asked
for "the place where things are sent and received" to be a surface in the app. This dialog is that
surface, and it is deliberately read-mostly:

* **发件箱** - task packages waiting for an agent. Per-row actions: open the folder, copy the
  prompt, absorb (when a result exists) or archive without absorbing.
* **收件箱** - tasks whose ``out/result.json`` exists but has not been absorbed. The row shows a
  preview computed with the *same* rules the absorb path uses ("将暂存：章节主题 12 · 分类建议 7 ·
  变更提案 1"), so the review gate is trustworthy *before* the write rather than after it.
* **已处理** - what was absorbed and when, the audit trail.

Everything here is a view over the ``agent_queue`` operation (light: it reads the small JSON files
the agent wrote, nothing else) and the existing ``collect_agent_results`` / ``archive_agent_task``
operations. No new state is kept in the UI, and a refresh is one coalesced request - so absorbing or
a watch scan can update the list without reopening the dialog or disturbing an in-flight search.
"""

from __future__ import annotations

from PySide6.QtCore import QTimer, Qt
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
)

from knowledge_base.ui.constants import ROLE_ID, ROLE_KIND

#: Group titles. Kept as constants because the usage instructions the user is given must match what
#: is actually on screen, word for word.
QUEUE_OUTBOX_TITLE = "发件箱（等待智能体处理）"
QUEUE_INBOX_TITLE = "收件箱（结果已就绪，待吸收）"
QUEUE_HISTORY_TITLE = "已处理（吸收记录）"

#: Empty states. Every one names the next action; a blank box is what "nothing happened" looks like.
QUEUE_OUTBOX_EMPTY = "还没有任务包：导入文档或点「AI 整理」后会出现。"
QUEUE_INBOX_EMPTY = "收件箱是空的：智能体把结果写到任务的 out/result.json 后，这里会出现可吸收的任务。"
QUEUE_HISTORY_EMPTY = "还没有吸收记录：吸收过的任务会留在这里，方便追溯改了什么。"
QUEUE_NO_ROOT = "任务队列目录还不存在：导入文档或点「AI 整理」后会自动创建。"

STATE_LABELS = {
    "pending": "等待结果",
    "ready": "已有结果待吸收",
    "failed": "结果无法解析",
    "processed": "已吸收",
}


class AgentQueueMixin:
    """Opens, renders and refreshes the 智能体队列 surface."""

    # ------------------------------------------------------------------ actions

    def open_agent_queue(self) -> None:
        """Show the queue, redrawing from the last reply while the fresh one is in flight."""
        self.run_light("agent_queue")
        dialog = getattr(self, "agent_queue_dialog", None)
        if dialog is not None and dialog.isVisible():
            dialog.raise_()
            return
        self._build_agent_queue_dialog()
        self._render_agent_queue(getattr(self, "_queue_payload", {}) or {})
        self.agent_queue_dialog.show()

    def queue_current_document(self) -> None:
        """「AI 整理」: write a task package for the open document and say what was queued."""
        document = getattr(self, "_current_document", None) or {}
        document_id = document.get("id")
        if not document_id:
            self.statusBar().showMessage("先打开一篇文档，再点「AI 整理」。", 6000)
            return
        self.run_light("export_agent_tasks", document_ids=[int(document_id)])
        if hasattr(self, "ai_button") and self.ai_button is not None:
            self.statusBar().showMessage(f"正在为「{document.get('title') or '当前文档'}」生成任务包…", 8000)

    def _selected_queue_task(self) -> dict | None:
        tree = getattr(self, "agent_queue_tree", None)
        if tree is None:
            return None
        item = tree.currentItem()
        while item is not None and str(item.data(0, ROLE_KIND) or "") != "task":
            item = item.parent()
        if item is None:
            return None
        task_id = str(item.data(0, ROLE_ID) or "")
        for task in (getattr(self, "_queue_payload", {}) or {}).get("tasks") or []:
            if task.get("id") == task_id:
                return task
        for task in (getattr(self, "_queue_payload", {}) or {}).get("processed") or []:
            if task.get("id") == task_id:
                return task
        return None

    def queue_open_folder(self) -> None:
        task = self._selected_queue_task()
        if task is None:
            self._queue_status("先在上面选中一个任务。")
            return
        self._open_local_folder(task.get("path") or "")

    def queue_copy_prompt(self) -> None:
        task = self._selected_queue_task()
        if task is None:
            self._queue_status("先在上面选中一个任务。")
            return
        QApplication.clipboard().setText(str(task.get("prompt") or ""))
        self._queue_status(f"已复制任务 {task.get('id')} 的提示词。")

    def queue_absorb_selected(self) -> None:
        task = self._selected_queue_task()
        if task is None:
            self._queue_status("先在上面选中一个任务。")
            return
        if task.get("state") == "processed":
            self._queue_status("这个任务已经吸收过了。")
            return
        if task.get("state") != "ready":
            self._queue_status("这个任务还没有可吸收的结果文件。")
            return
        self.run_heavy("collect_agent_results", tasks=[task["id"]])

    def queue_absorb_all(self) -> None:
        inbox = (getattr(self, "_queue_payload", {}) or {}).get("inbox") or []
        if not inbox:
            self._queue_status("收件箱是空的，没有可吸收的结果。")
            return
        self.run_heavy("collect_agent_results")

    def queue_archive_selected(self) -> None:
        task = self._selected_queue_task()
        if task is None:
            self._queue_status("先在上面选中一个任务。")
            return
        if task.get("state") == "processed":
            self._queue_status("这个任务已经在「已处理」里。")
            return
        self.run_light("archive_agent_task", task=task["id"])

    def queue_scan_now(self) -> None:
        """立即扫描: the same pass the timer runs, on the heavy thread."""
        self.run_heavy("watch_scan")

    # ------------------------------------------------------------------ refresh

    def _refresh_agent_queue(self) -> None:
        """Coalesced refresh: one request per event-loop turn, and only while the dialog is open.

        Both the absorb reply and a watch scan call this. Coalescing matters because one scan can
        finish while an absorb's reply is still queued, and two ``agent_queue`` requests in a
        turn would render the older reply last. It does not touch the search box or the browsing
        list, so an in-flight query is unaffected.
        """
        dialog = getattr(self, "agent_queue_dialog", None)
        if dialog is None or not dialog.isVisible():
            return
        if getattr(self, "_queue_refresh_scheduled", False):
            return
        self._queue_refresh_scheduled = True
        QTimer.singleShot(150, self._flush_agent_queue_refresh)

    def _flush_agent_queue_refresh(self) -> None:
        self._queue_refresh_scheduled = False
        dialog = getattr(self, "agent_queue_dialog", None)
        if dialog is not None and dialog.isVisible():
            self.run_light("agent_queue")

    # ------------------------------------------------------------------ dialog

    def _build_agent_queue_dialog(self) -> None:
        dialog = QDialog(self)
        dialog.setWindowTitle("智能体队列")
        dialog.resize(980, 620)
        dialog.setObjectName("agentQueueDialog")

        self.queue_root_label = QLabel("查询中…")
        self.queue_root_label.setObjectName("subtitle")
        self.queue_root_label.setWordWrap(True)
        self.queue_agent_label = QLabel("")
        self.queue_agent_label.setObjectName("subtitleSmall")
        self.queue_agent_label.setWordWrap(True)

        open_root = QPushButton("打开目录")
        open_root.setToolTip("用资源管理器打开任务队列根目录。")
        open_root.clicked.connect(lambda: self._open_local_folder(getattr(self, "_queue_root", "")))
        copy_root = QPushButton("复制路径")
        copy_root.setToolTip("把队列根目录复制到剪贴板。")
        copy_root.clicked.connect(self._copy_queue_root)
        scan = QPushButton("立即扫描")
        scan.setToolTip("马上跑一遍定时扫描（消化投递文件夹、吸收结果、增量同步）。")
        scan.clicked.connect(self.queue_scan_now)
        refresh = QPushButton("刷新")
        refresh.clicked.connect(lambda: self.run_light("agent_queue"))
        # 待审核变更: absorbing only stages, so the queue surface needs a direct way into the
        # review list - otherwise the only entry point is the few seconds after an absorption.
        self.staged_button = QPushButton("待审核变更")
        self.staged_button.setToolTip(
            "打开待审核变更：智能体产出的标签 / 主题 / 分类 / 新分类 / 正文补充都先放在这里，\n"
            "逐条或勾选后接受才会写进知识库；拒绝的条目不会再被提议。"
        )
        self.staged_button.clicked.connect(self.open_staged_changes)

        header_buttons = QHBoxLayout()
        for widget in (open_root, copy_root, self.staged_button, scan, refresh):
            header_buttons.addWidget(widget)
        header_buttons.addStretch()

        self.agent_queue_tree = QTreeWidget()
        self.agent_queue_tree.setObjectName("agentQueue")
        self.agent_queue_tree.setHeaderLabels(["任务", "创建 / 吸收时间", "文档", "状态", "将暂存"])
        self.agent_queue_tree.setRootIsDecorated(True)
        self.agent_queue_tree.setColumnWidth(0, 330)
        self.agent_queue_tree.setColumnWidth(1, 150)
        self.agent_queue_tree.setColumnWidth(2, 56)
        self.agent_queue_tree.setColumnWidth(3, 120)
        self.agent_queue_tree.itemSelectionChanged.connect(self._refresh_queue_buttons)

        self.queue_status_label = QLabel("")
        self.queue_status_label.setObjectName("subtitleSmall")

        self.queue_open_button = QPushButton("打开文件夹")
        self.queue_open_button.clicked.connect(self.queue_open_folder)
        self.queue_copy_button = QPushButton("复制提示词")
        self.queue_copy_button.setToolTip("复制一句可以直接粘给智能体的话，里面写明任务目录和输出路径。")
        self.queue_copy_button.clicked.connect(self.queue_copy_prompt)
        self.queue_absorb_button = QPushButton("吸收结果")
        self.queue_absorb_button.setObjectName("primaryButton")
        self.queue_absorb_button.clicked.connect(self.queue_absorb_selected)
        self.queue_archive_button = QPushButton("归档")
        self.queue_archive_button.setToolTip("把选中的任务移到 processed/，但**不吸收**它的结果。")
        self.queue_archive_button.clicked.connect(self.queue_archive_selected)
        absorb_all = QPushButton("全部吸收")
        absorb_all.setObjectName("primaryButton")
        absorb_all.setToolTip("吸收收件箱里的全部任务；吸收前每一行都已经显示将暂存多少条。")
        absorb_all.clicked.connect(self.queue_absorb_all)
        close = QPushButton("关闭")
        close.clicked.connect(dialog.close)

        actions = QHBoxLayout()
        for widget in (
            self.queue_open_button,
            self.queue_copy_button,
            self.queue_absorb_button,
            self.queue_archive_button,
        ):
            actions.addWidget(widget)
        actions.addStretch()
        actions.addWidget(absorb_all)
        actions.addWidget(close)

        hint = QLabel(
            "任务包就是文件夹：智能体读 documents/，把结果写到 out/result.json。"
            "吸收只把条目放进「待审核变更」，接受后才写入；enrich 另走「变更提案」，不会直接改正文。"
        )
        hint.setObjectName("subtitle")
        hint.setWordWrap(True)

        layout = QVBoxLayout(dialog)
        layout.addWidget(self.queue_root_label)
        layout.addWidget(self.queue_agent_label)
        layout.addLayout(header_buttons)
        layout.addWidget(self.agent_queue_tree, 1)
        layout.addWidget(self.queue_status_label)
        layout.addWidget(hint)
        layout.addLayout(actions)

        self.agent_queue_dialog = dialog
        self._refresh_queue_buttons()
        render_staged = getattr(self, "_render_staged_button", None)
        if callable(render_staged):
            render_staged(getattr(self, "_staged_counts", {}) or {})

    def _copy_queue_root(self) -> None:
        root = getattr(self, "_queue_root", "")
        if not root:
            self._queue_status("后端还没有报告任务队列位置。")
            return
        QApplication.clipboard().setText(root)
        self._queue_status("已复制队列路径。")

    def _queue_status(self, message: str) -> None:
        label = getattr(self, "queue_status_label", None)
        if label is not None:
            label.setText(message)
        self.statusBar().showMessage(message, 6000)

    def _open_local_folder(self, path: str) -> None:
        from pathlib import Path

        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices

        if not path:
            self._queue_status("还没有可打开的目录。")
            return
        target = Path(path)
        try:
            target.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self._queue_status(f"无法创建目录：{exc}")
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))

    # ------------------------------------------------------------------ render

    def _render_agent_queue(self, payload: dict) -> None:
        """Draw the three groups from one ``agent_queue`` reply."""
        self._queue_payload = payload if isinstance(payload, dict) else {}
        if getattr(self, "queue_root_label", None) is None:
            return
        root = str(self._queue_payload.get("root") or "")
        self._queue_root = root
        agent = self._queue_payload.get("agent") or {}
        configured = bool(agent.get("configured"))
        command = str(agent.get("command") or "").strip()
        self.queue_root_label.setText(f"队列根目录：{root or QUEUE_NO_ROOT}")
        if configured:
            self.queue_agent_label.setText(f"智能体：已配置 · {command}")
        else:
            self.queue_agent_label.setText("智能体：未配置 · 仅文件协议（任务包仍可导出，结果可手写）")

        tasks = self._queue_payload.get("tasks") or []
        inbox = self._queue_payload.get("inbox") or []
        processed = self._queue_payload.get("processed") or []

        tree = getattr(self, "agent_queue_tree", None)
        if tree is None:
            return
        selected = self._selected_task_id()
        tree.blockSignals(True)
        tree.clear()
        self._add_queue_group(tree, QUEUE_OUTBOX_TITLE, tasks, QUEUE_OUTBOX_EMPTY)
        self._add_queue_group(tree, QUEUE_INBOX_TITLE, inbox, QUEUE_INBOX_EMPTY)
        self._add_queue_group(tree, QUEUE_HISTORY_TITLE, processed, QUEUE_HISTORY_EMPTY)
        if selected:
            self._select_task(selected)
        tree.blockSignals(False)
        self._refresh_queue_buttons()
        if not tasks and not processed:
            self._queue_status(QUEUE_NO_ROOT if not root else "")

    def _add_queue_group(
        self,
        tree: QTreeWidget,
        title: str,
        tasks: list,
        empty_text: str,
    ) -> None:
        group = QTreeWidgetItem([f"{title}  ({len(tasks)})"])
        group.setData(0, ROLE_KIND, "group")
        group.setToolTip(0, title)
        flags = group.flags()
        group.setFlags(flags & ~Qt.ItemFlag.ItemIsSelectable)
        tree.addTopLevelItem(group)
        group.setExpanded(True)
        if not tasks:
            empty = QTreeWidgetItem([empty_text])
            empty.setData(0, ROLE_KIND, "empty")
            empty.setFlags(flags & ~Qt.ItemFlag.ItemIsSelectable)
            group.addChild(empty)
            return
        for task in tasks:
            item = QTreeWidgetItem(
                [
                    str(task.get("id") or ""),
                    self._queue_time(task),
                    str(task.get("document_count") or len(task.get("documents") or [])),
                    STATE_LABELS.get(str(task.get("state") or ""), str(task.get("state") or "")),
                    self._queue_preview_text(task),
                ]
            )
            item.setData(0, ROLE_KIND, "task")
            item.setData(0, ROLE_ID, str(task.get("id") or ""))
            item.setToolTip(0, str(task.get("path") or ""))
            item.setToolTip(4, self._queue_preview_tooltip(task))
            group.addChild(item)

    @staticmethod
    def _queue_time(task: dict) -> str:
        if task.get("state") == "processed":
            return str(task.get("absorbed_at") or task.get("created_at") or "").replace("T", " ")[:16]
        return str(task.get("created_at") or "").replace("T", " ")[:16]

    @staticmethod
    def _queue_preview_text(task: dict) -> str:
        preview = task.get("preview") or {}
        if str(task.get("state") or "") != "ready":
            return "—"
        parts = []
        if int(preview.get("sections") or 0):
            parts.append(f"章节主题 {preview['sections']}")
        if int(preview.get("labels") or 0):
            parts.append(f"分类建议 {preview['labels']}")
        if int(preview.get("new_labels") or 0):
            parts.append(f"新分类 {preview['new_labels']}")
        if int(preview.get("proposals") or 0):
            parts.append(f"变更提案 {preview['proposals']}")
        if int(preview.get("summaries") or 0) and not parts:
            parts.append(f"摘要 {preview['summaries']}")
        return "将暂存：" + " · ".join(parts) if parts else "将暂存：无"

    @staticmethod
    def _queue_preview_tooltip(task: dict) -> str:
        preview = task.get("preview") or {}
        return (
            f"摘要 {int(preview.get('summaries') or 0)} 条\n"
            f"章节主题 {int(preview.get('sections') or 0)} 条\n"
            f"分类建议 {int(preview.get('labels') or 0)} 条\n"
            f"新分类 {int(preview.get('new_labels') or 0)} 条\n"
            f"变更提案 {int(preview.get('proposals') or 0)} 条（需在「变更提案」里审阅）"
        )

    def _refresh_queue_buttons(self) -> None:
        task = self._selected_queue_task()
        ready = bool(task) and task.get("state") == "ready"
        processed = bool(task) and task.get("state") == "processed"
        for name in ("queue_open_button", "queue_copy_button", "queue_archive_button"):
            button = getattr(self, name, None)
            if button is not None:
                button.setEnabled(bool(task))
        if getattr(self, "queue_absorb_button", None) is not None:
            self.queue_absorb_button.setEnabled(ready)
        if getattr(self, "queue_archive_button", None) is not None:
            self.queue_archive_button.setEnabled(bool(task) and not processed)

    def _selected_task_id(self) -> str:
        task = self._selected_queue_task()
        return str(task.get("id") or "") if task else ""

    def _select_task(self, task_id: str) -> None:
        tree = getattr(self, "agent_queue_tree", None)
        if tree is None:
            return
        for index in range(tree.topLevelItemCount()):
            group = tree.topLevelItem(index)
            for child_index in range(group.childCount()):
                child = group.child(child_index)
                if str(child.data(0, ROLE_ID) or "") == task_id:
                    tree.setCurrentItem(child)
                    return
