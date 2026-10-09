"""Long-running work: starting it, cancelling it, and saying how it went.

The window keeps a single ``_heavy_rid`` because the backend runs one heavy operation at a time, and
``_finish_heavy`` is the only way out of the busy state - so no path (success, failure, crash, or a
cancel that had to be forced) can strand the window with a spinner and disabled buttons.

Completion is reported through the status bar plus a details button, never a modal box: a modal
dialog in a headless run blocks the Qt event loop forever waiting for a click that never comes,
which is exactly what a finished import once looked like.
"""

from __future__ import annotations

import time

from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QPlainTextEdit,
    QVBoxLayout,
)

from knowledge_base.ui.constants import CANCEL_GRACE_SECONDS


class TaskMixin:
    """Submits heavy operations and owns the busy state while they run."""

    # --------------------------------------------------------------- import & tasks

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
            # Once the library has something in it, say that a watch folder exists. Measured on a
            # real user: the feature was implemented, documented, and still invisible, because
            # nothing in the interface pointed at the setting. A hint here costs one line and
            # arrives exactly when the user has just finished importing by hand.
            hint = self._watch_folder_hint()
            if hint:
                lines.append("")
                lines.append(hint)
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

    def _watch_folder_hint(self) -> str:
        """One line pointing at the watch folder, or "" once it is configured.

        Silence once configured is deliberate: a hint that keeps appearing after you have acted on
        it is noise, not help.
        """
        dialog = getattr(self, "settings_dialog", None)
        configured = ""
        if dialog is not None and hasattr(dialog, "watch_folder_value"):
            configured = dialog.watch_folder_value()
        if configured:
            return ""
        watch = getattr(self, "_watch", None) or {}
        if str(watch.get("ingest_folder") or "").strip():
            return ""
        return (
            "提示：设置 → 定时扫描 → 投递文件夹 可以指定一个目录，"
            "之后往里面丢文件就会自动索引进库（智能体也可以直接往里写）。"
        )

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
