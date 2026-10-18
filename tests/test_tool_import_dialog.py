"""导入工具对话框的离屏检查（Qt，无模型）。

不弹真实模态窗口：对话框把检测后的候选、错误文本和确认文本都暴露成可读的方法，这里直接
断言这些内容。启动确认用 monkeypatch 截获 ``QMessageBox.question`` 的文本，证明真正展示给
用户的是绝对路径与 SHA-256，而不是只测试一个同名的辅助函数。
"""

from __future__ import annotations

import os
import hashlib
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication, QMessageBox

from effect_tools.catalog import TOOLS
from effect_tools.import_dialog import (
    ToolImportDialog,
    confirm_launch,
    launch_confirmation_text,
)
from effect_tools.toolkit import ToolkitError, merge_tools


def _app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _folder_with_exe(tmp_path: Path, name: str = "demo") -> Path:
    folder = tmp_path / name
    folder.mkdir()
    (folder / f"{name}.exe").write_bytes(b"MZ demo payload")
    return folder


def test_dialog_lists_candidates_and_confirmation_shows_path_and_hash(tmp_path) -> None:
    _app()
    folder = _folder_with_exe(tmp_path)
    dialog = ToolImportDialog(tmp_path / "tools")

    assert dialog.load_source(folder) is True
    assert dialog.candidate_labels() == ["demo.exe（可执行文件）"]
    # 只有一个候选时自动选中，用户仍然能看见它。
    assert dialog.selected_candidate() is not None
    assert dialog.selected_candidate().entry == "demo.exe"

    imported = dialog.perform_import()
    text = dialog.confirmation_text(imported)

    assert str(imported.entry_path) in text
    assert imported.manifest is not None
    assert imported.manifest.sha256 in text
    assert imported.manifest.sha256 == hashlib.sha256(b"MZ demo payload").hexdigest()
    assert str(imported.entry_path).endswith("demo.exe")

    dialog.close()


def test_dialog_lists_multiple_candidates_and_requires_a_choice(tmp_path) -> None:
    _app()
    folder = tmp_path / "two"
    folder.mkdir()
    (folder / "alpha.exe").write_bytes(b"a")
    (folder / "beta.exe").write_bytes(b"b")
    dialog = ToolImportDialog(tmp_path / "tools")

    assert dialog.load_source(folder) is True
    assert dialog.candidate_labels() == ["alpha.exe（可执行文件）", "beta.exe（可执行文件）"]
    # 有歧义时不预选，也不替用户猜。
    assert dialog.selected_candidate() is None
    with pytest.raises(ToolkitError):
        dialog.perform_import()

    dialog.select_candidate(1)
    imported = dialog.perform_import()
    assert imported.manifest is not None
    assert imported.manifest.entry == "beta.exe"

    dialog.close()


def test_dialog_reports_the_searched_locations_when_empty(tmp_path) -> None:
    _app()
    folder = tmp_path / "empty"
    folder.mkdir()
    dialog = ToolImportDialog(tmp_path / "tools")

    assert dialog.load_source(folder) is False
    assert dialog.detection is None
    assert "*.exe" in dialog.error_label.text()
    assert "__main__.py" in dialog.error_label.text()
    assert str(folder) in dialog.error_label.text()
    assert dialog.import_button.isEnabled() is False

    dialog.close()


def test_launch_confirmation_shows_absolute_path_and_hash(tmp_path, monkeypatch) -> None:
    _app()
    folder = _folder_with_exe(tmp_path, "launchme")
    dialog = ToolImportDialog(tmp_path / "tools")
    assert dialog.load_source(folder) is True
    imported = dialog.perform_import()

    card = merge_tools(TOOLS, (imported,))[-1]
    assert card.imported is True
    assert card.sha256 == imported.manifest.sha256  # type: ignore[union-attr]

    captured: dict[str, str] = {}

    def fake_question(parent, title, text, buttons, default):
        captured["title"] = title
        captured["text"] = text
        return QMessageBox.StandardButton.No

    monkeypatch.setattr(QMessageBox, "question", fake_question)

    assert confirm_launch(None, card) is False
    assert captured["text"] == launch_confirmation_text(card)
    assert card.executable in captured["text"]
    assert card.sha256 in captured["text"]
    assert "确认" in captured["title"]

    dialog.close()
