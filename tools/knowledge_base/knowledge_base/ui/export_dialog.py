"""The 「导出整理稿」 dialog: choose a scope, an organisation and a destination, then write one file.

Why a dialog at all, when the operation has sensible defaults: a Markdown export is a *deliverable*.
It gets mailed, pasted into a wiki, or handed to someone who has never seen this tool, and the two
choices that matter - what goes in, and how it is grouped - cannot be inferred from the current
selection. The dialog asks exactly those two questions plus where to put it, and nothing else.

The organisation choice is a single-select rather than checkboxes because the export has one
hierarchy by construction; offering "grouped by category *and* by source" would promise a document
that cannot exist.
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtWidgets import (
    QCheckBox,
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

#: Imported rather than duplicated: the menu labels and the operation's accepted keys must not drift.
from knowledge_base.export_md import DEFAULT_SCHEME, SCHEMES


class ExportDialog(QDialog):
    """Ask for the two decisions, then hand them to the window."""

    def __init__(self, window) -> None:
        super().__init__(window)
        self.window = window
        self.setWindowTitle("导出整理稿（Markdown）")
        self.setMinimumWidth(620)

        layout = QVBoxLayout(self)

        intro = QLabel(
            "把知识库导出成<b>一个分层级的 Markdown 文档</b>：目录、整库汇总，"
            "以及按下方方式归类后的每篇文档正文。"
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)

        body = QFrame()
        body.setObjectName("panel")
        form = QFormLayout(body)
        form.setContentsMargins(16, 14, 16, 14)

        self.scope = QComboBox()
        # 0 marks "whole library" everywhere else in this codebase, so it is used here too.
        self.scope.addItem("整个知识库", 0)
        # The window already caches the collection list for the left-hand tree, so the dialog reads
        # that rather than issuing its own request - it opens instantly and cannot race a refresh.
        collections = getattr(window, "_collections", None) or []
        for collection in collections:
            if isinstance(collection, dict):
                name = str(collection.get("name") or "未命名")
                parent = collection.get("parent_id")
                if parent:
                    # Nested collections read as "父 / 子" so two same-named children are tellable
                    # apart in a flat combo box.
                    parent_name = next(
                        (
                            str(item.get("name"))
                            for item in collections
                            if isinstance(item, dict) and item.get("id") == parent
                        ),
                        "",
                    )
                    if parent_name:
                        name = f"{parent_name} / {name}"
                self.scope.addItem(name, int(collection.get("id") or 0))
        current = getattr(window, "_scope_id", None)
        if current:
            index = self.scope.findData(int(current))
            if index >= 0:
                self.scope.setCurrentIndex(index)
        self.scope.setToolTip("导出哪一部分：整库，或左栏里选中的那个分类（含其子分类）。")
        form.addRow("导出范围", self.scope)

        self.scheme = QComboBox()
        for key, label in SCHEMES.items():
            self.scheme.addItem(label, key)
        default_index = self.scheme.findData(DEFAULT_SCHEME)
        if default_index >= 0:
            self.scheme.setCurrentIndex(default_index)
        self.scheme.setToolTip(
            "文档放在哪一层章节下：\n"
            "· 按归档分类：用左栏的分类做章节（推荐）\n"
            "· 按来源目录：用导入时的来源文件夹做章节\n"
            "· 不分组：一个平铺的文档列表"
        )
        form.addRow("组织方式", self.scheme)

        self.include_summary = QCheckBox("在开头加「知识汇总」（跨文档聚合的主题与取值）")
        self.include_summary.setChecked(True)
        self.include_toc = QCheckBox("生成目录（可点击跳转）")
        self.include_toc.setChecked(True)
        self.include_paths = QCheckBox("每篇标注源文件相对路径")
        self.include_paths.setChecked(True)
        self.include_paths.setToolTip(
            "便于回溯到原文件。若要把导出稿发给外部，可以关掉它。"
        )
        form.addRow("", self.include_summary)
        form.addRow("", self.include_toc)
        form.addRow("", self.include_paths)

        destination = QWidget()
        destination.setLayout(QHBoxLayout())
        destination.layout().setContentsMargins(0, 0, 0, 0)
        self.path = QLineEdit()
        self.path.setText(str(self._default_path()))
        browse = QPushButton("另存为…")
        browse.clicked.connect(self._choose_path)
        destination.layout().addWidget(self.path, 1)
        destination.layout().addWidget(browse)
        form.addRow("保存到", destination)

        hint = QLabel(
            "导出只读索引与源文件，<b>不改动知识库</b>；已锁定/已检阅的标记不会写进导出稿。"
        )
        hint.setWordWrap(True)
        hint.setObjectName("subtitle")
        form.addRow("", hint)

        layout.addWidget(body)

        buttons = QDialogButtonBox()
        self.run_button = buttons.addButton("开始导出", QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.addButton("取消", QDialogButtonBox.ButtonRole.RejectRole)
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    # ------------------------------------------------------------------ helpers

    def _default_path(self) -> Path:
        """Beside the database, named after the scope, so the file is where the library lives."""
        scope_name = self.scope.currentText()
        safe = "".join(ch for ch in scope_name if ch not in '\\/:*?"<>|').strip() or "知识库"
        base = Path(getattr(self.window, "db_path", Path.cwd()))
        folder = base.parent if base.is_dir() else Path.cwd()
        return folder / f"{safe}-整理稿.md"

    def _choose_path(self) -> None:
        chosen, _filter = QFileDialog.getSaveFileName(
            self, "保存整理稿", str(self.path.text() or self._default_path()),
            "Markdown 文档 (*.md)",
        )
        if chosen:
            self.path.setText(chosen)

    def _accept(self) -> None:
        target = self.path.text().strip()
        if not target:
            self.path.setText(str(self._default_path()))
            return
        self.accept()

    def payload(self) -> dict:
        """The arguments for ``kb_export``, straight off the controls."""
        return {
            "out": self.path.text().strip(),
            "collection_id": self.scope.currentData() or 0,
            "scheme": self.scheme.currentData() or DEFAULT_SCHEME,
            "include_summary": self.include_summary.isChecked(),
            "include_toc": self.include_toc.isChecked(),
            "include_paths": self.include_paths.isChecked(),
        }


class ExportMixin:
    """Open the dialog and report what the export produced."""

    def open_export_dialog(self) -> None:
        from knowledge_base.ui.export_dialog import ExportDialog

        dialog = ExportDialog(self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        payload = dialog.payload()
        self._export_target = payload.get("out", "")
        self.run_heavy("kb_export", **payload)

    def _finish_kb_export(self, _purpose: str, _rid: int, data: object) -> None:
        """Report the written file, and offer the two things a reader wants next.

        A path alone is not an answer: the file has to be openable, and its size has to be visible
        long enough to notice that a 3 MB export is not what was intended.
        """
        payload = data if isinstance(data, dict) else {}
        if payload.get("cancelled"):
            self.statusBar().showMessage("导出已取消。", 6000)
            return
        path = str(payload.get("path") or "")
        if not path:
            self.statusBar().showMessage("导出没有产生文件。", 8000)
            return
        documents = int(payload.get("documents") or 0)
        size_kb = int(payload.get("bytes") or 0) / 1024
        missing = payload.get("missing_documents") or []
        lines = [
            f"文件：{path}",
            f"范围：{payload.get('scope', '')}",
            f"组织方式：{payload.get('scheme_label', '')}",
            f"文档：{documents} 篇 · 章节：{payload.get('sections', 0)} 个 · "
            f"大小：{size_kb:.1f} KB",
        ]
        if missing:
            # Named rather than counted: "3 篇缺失" is not actionable, the paths are.
            lines.append("")
            lines.append(f"⚠ 有 {len(missing)} 篇在索引里但源文件已不存在，导出稿里已标注：")
            lines.extend(f"  · {item}" for item in missing[:10])
            if len(missing) > 10:
                lines.append(f"  · …另有 {len(missing) - 10} 篇")
        self._show_task_report("整理稿已导出", "\n".join(lines))
        self._last_export_path = path
