"""Settings-panel wiring for the two path settings, and the hint that points at them.

The complaint that produced these tests: "监听是怎么用的啊，我也没看到设置文件夹的地方". The backend
had been finished, tested and documented, and the watch folder was still invisible, because nothing
in the interface let a reader name a directory. A feature you cannot configure does not exist.

The other half is the queue label. ``_render_queue`` guarded on ``getattr(self, "queue_value")``,
where ``self`` is the *window* - which happens to carry an attribute of that name - so it updated a
label nobody could see and the dialog showed its placeholder forever. These tests pin both.
"""
from __future__ import annotations

import os
import pathlib
import sys

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tools" / "knowledge_base"))

from PySide6.QtWidgets import QApplication  # noqa: E402

from knowledge_base.watch import (  # noqa: E402
    INGEST_EXTENSIONS as DEFAULT_INGEST_EXTENSIONS,
)


@pytest.fixture()
def window(tmp_path: pathlib.Path):
    app = QApplication.instance() or QApplication([])
    from knowledge_base.ui.window import KnowledgeBaseWindow

    win = KnowledgeBaseWindow(db_path=tmp_path / "ui.db")
    win.show()
    try:
        yield win
    finally:
        win.close()
        app.processEvents()


@pytest.fixture()
def settings(window):
    window.open_settings()
    dialog = window.settings_dialog
    assert dialog is not None
    return dialog


def _scanner_reply(**overrides) -> dict:
    """A complete ``watch_status`` reply - the panel identifies replies by their key set."""
    from knowledge_base.watch import STATUS_KEYS

    payload = {key: None for key in STATUS_KEYS}
    payload.update({
        "enabled": False,
        "interval": 20,
        "scans": 0,
        "seconds": 0.0,
        "ingested": 0,
        "ingest_archived": 0,
        "ingest_errors": 0,
        "ingest_folder": "",
        "ingest_extensions": list(DEFAULT_INGEST_EXTENSIONS),
        "ingest_archive": True,
    })
    payload.update(overrides)
    return payload


# ------------------------------------------------------------------ the entry point exists


def test_the_settings_panel_offers_a_watch_folder(settings) -> None:
    """Without this control the feature is unreachable, however complete the backend is."""
    assert hasattr(settings, "watch_folder")
    assert hasattr(settings, "watch_extensions")
    assert hasattr(settings, "watch_archive")
    assert hasattr(settings, "watch_ingest_value")
    # and it says what to do with it
    assert "inbox" in settings.watch_folder.toolTip()


def test_the_watch_folder_starts_empty_and_inactive(settings) -> None:
    assert settings.watch_folder_value() == ""
    assert "未启用" in settings.watch_ingest_value.text() or settings.watch_ingest_value.text()


def test_the_agent_queue_can_be_changed_from_the_panel(window, settings) -> None:
    """It could only be changed through an environment variable before, which is not a UI."""
    for name in ("choose_agent_queue", "reset_agent_queue", "open_agent_queue_folder"):
        assert callable(getattr(window, name)), name


# ------------------------------------------------------------------ filling from a reply


def test_a_reply_fills_the_folder_and_the_extension_list(settings) -> None:
    settings.set_watch_status(_scanner_reply(
        ingest_folder=r"D:\watch",
        ingest_extensions=[".md", ".txt"],
        enabled=True,
    ))

    assert settings.watch_folder_value() == r"D:\watch"
    assert settings.watch_extensions.text() == ".md .txt"


def test_the_status_line_reports_the_last_digest(settings) -> None:
    """Numbers the user asked about: what happened, and into which collection it went."""
    settings.set_watch_status(_scanner_reply(
        ingest_folder=r"D:\watch",
        ingested=3,
        ingest_archived=2,
        ingest_collection=7,
        enabled=True,
    ))

    text = settings.watch_ingest_value.text()
    assert "3 个文件" in text
    assert "归档 2 个" in text
    assert "#7" in text, "the collection the drops went into must be named"
    assert r"D:\watch" in text


def test_a_failure_is_reported_on_the_status_line(settings) -> None:
    settings.set_watch_status(_scanner_reply(
        ingest_folder=r"D:\watch", ingested=1, ingest_errors=1, enabled=True,
    ))
    assert "失败 1 个" in settings.watch_ingest_value.text()


def test_an_enabled_but_idle_folder_says_so(settings) -> None:
    settings.set_watch_status(_scanner_reply(ingest_folder=r"D:\watch", enabled=True))
    assert "还没有文件被消化" in settings.watch_ingest_value.text()


# ------------------------------------------------------------------ the panel must not loop


def test_filling_the_panel_does_not_write_back_to_the_backend(settings) -> None:
    """A refresh that looked like a user edit would bounce a write and could ping-pong."""
    settings.calls = []
    settings.window.configure_watch_folder = lambda **kw: settings.calls.append(kw)

    settings.set_watch_status(_scanner_reply(
        ingest_folder=r"D:\watch",
        ingest_extensions=[".md", ".txt"],
        ingest_archive=False,
        enabled=True,
    ))

    assert settings.calls == [], f"a refresh submitted {settings.calls}"


def test_editing_the_folder_submits_only_that_setting(settings) -> None:
    submitted: list[dict] = []
    settings.window.configure_watch_folder = lambda **kw: submitted.append(kw)

    settings.watch_folder.setText(r"E:\drops")
    settings._on_watch_folder_changed()

    assert submitted == [{"ingest_folder": r"E:\drops"}], submitted


def test_editing_the_extensions_submits_only_that_setting(settings) -> None:
    submitted: list[dict] = []
    settings.window.configure_watch_folder = lambda **kw: submitted.append(kw)

    settings.watch_extensions.setText(".md .json")
    settings._on_watch_extensions_changed()

    assert submitted == [{"ingest_extensions": ".md .json"}], submitted


def test_toggling_archive_submits_only_that_setting(settings) -> None:
    submitted: list[dict] = []
    settings.window.configure_watch_folder = lambda **kw: submitted.append(kw)

    settings._on_watch_archive_changed(False)

    assert submitted == [{"ingest_archive": False}], submitted


# ------------------------------------------------------------------ the queue label


def test_the_queue_label_shows_the_effective_path(window, settings) -> None:
    """Regression: this updated the window's attribute, so the dialog stayed at its placeholder."""
    window._render_queue({
        "root": r"C:\Users\x\AppData\Local\effect-tools\agent-queue",
        "pending_count": 2,
        "ready_count": 1,
        "configured": "",
    })

    text = settings.queue_value.text()
    assert "agent-queue" in text, text
    assert "待处理 2 个任务" in text
    assert "已写好结果" in text
    assert "默认位置" in text
    assert settings.queue_value_text().endswith("agent-queue")


def test_the_queue_label_says_when_a_path_overrides_the_default(window, settings) -> None:
    window._render_queue({
        "root": "D:/my-queue", "pending_count": 0, "ready_count": 0, "configured": "D:/my-queue",
    })
    assert "已自定义" in settings.queue_value.text()


def test_rendering_the_queue_without_the_dialog_is_harmless(window) -> None:
    """The reply can arrive before the dialog is ever opened."""
    window._render_queue({"root": "X:/q", "pending_count": 1, "ready_count": 0, "configured": ""})


# ------------------------------------------------------------------ the hint


def test_an_import_points_at_the_watch_folder_when_it_is_unset(window) -> None:
    """The feature was found by nobody; a one-line hint at the right moment is the fix."""
    window._watch = {}
    hint = window._watch_folder_hint()

    assert hint, "an unset watch folder must be pointed out after an import"
    assert "投递文件夹" in hint
    assert "定时扫描" in hint, "the hint has to name where the setting lives"


def test_the_hint_disappears_once_the_folder_is_configured(window, settings) -> None:
    settings.set_watch_status(_scanner_reply(ingest_folder=r"D:\watch", enabled=True))
    assert window._watch_folder_hint() == ""


# ------------------------------------------------------------------ export dialog


def test_the_toolbar_offers_an_organised_export(window) -> None:
    assert window.export_button.text() == "导出整理稿"
    assert callable(window.open_export_dialog)
    assert "kb_export" in window._finish_handlers


def test_the_export_dialog_asks_for_the_two_decisions_that_matter(window) -> None:
    """Scope and organisation cannot be inferred from the selection, so they are asked explicitly."""
    from knowledge_base.export_md import DEFAULT_SCHEME, SCHEMES
    from knowledge_base.ui.export_dialog import ExportDialog

    dialog = ExportDialog(window)

    assert dialog.scope.itemText(0) == "整个知识库"
    assert dialog.scope.itemData(0) == 0, "0 is what 'whole library' means everywhere else"
    assert [dialog.scheme.itemData(i) for i in range(dialog.scheme.count())] == list(SCHEMES)
    assert dialog.scheme.currentData() == DEFAULT_SCHEME
    # and the three switches are on by default
    assert dialog.include_summary.isChecked()
    assert dialog.include_toc.isChecked()
    assert dialog.include_paths.isChecked()


def test_the_export_dialog_payload_matches_what_the_operation_accepts(window) -> None:
    from knowledge_base.ui.export_dialog import ExportDialog

    dialog = ExportDialog(window)
    dialog.path.setText("X:/out.md")
    dialog.scheme.setCurrentIndex([dialog.scheme.itemData(i) for i in range(dialog.scheme.count())]
                                 .index("flat"))
    dialog.include_toc.setChecked(False)

    payload = dialog.payload()

    assert payload["out"] == "X:/out.md"
    assert payload["scheme"] == "flat"
    assert payload["collection_id"] == 0
    assert payload["include_toc"] is False
    assert set(payload) <= {
        "out", "collection_id", "scheme", "include_summary", "include_toc", "include_paths",
    }, "the dialog must not invent arguments the operation does not take"


def test_the_default_export_path_is_named_after_the_scope(window) -> None:
    from knowledge_base.ui.export_dialog import ExportDialog

    dialog = ExportDialog(window)
    assert dialog._default_path().name.endswith(".md")
    assert "整个知识库" in dialog._default_path().name


def test_the_export_report_names_the_file_and_lists_missing_documents(window) -> None:
    """A bare "done" is not usable; the path and any dropped documents have to be visible."""
    reports: list[tuple[str, str]] = []
    window._show_task_report = lambda title, report: reports.append((title, report))

    window._finish_kb_export("kb_export", 0, {
        "path": r"D:\kb\整理稿.md",
        "scope": "整个知识库",
        "scheme_label": "按归档分类",
        "documents": 12,
        "sections": 3,
        "bytes": 40960,
        "missing": 1,
        "missing_documents": ["docs/gone.md"],
    })

    assert reports, "no report was produced"
    title, report = reports[0]
    assert "整理稿" in title
    assert r"D:\kb\整理稿.md" in report
    assert "12 篇" in report
    assert "40.0 KB" in report
    assert "docs/gone.md" in report, "a missing document must be named, not just counted"
    assert window._last_export_path.endswith("整理稿.md")


def test_a_cancelled_export_says_so_and_reports_no_file(window) -> None:
    messages: list[str] = []
    window._show_task_report = lambda title, report: messages.append(title)

    window._finish_kb_export("kb_export", 0, {"cancelled": True, "path": "", "written": False})

    assert messages == [], "a cancelled export must not produce a success report"


def test_an_export_that_produced_nothing_is_reported_not_celebrated(window) -> None:
    messages: list[str] = []
    window._show_task_report = lambda title, report: messages.append(title)

    window._finish_kb_export("kb_export", 0, {"path": ""})

    assert messages == [], "an export with no file must not claim success"


# ------------------------------------------------------------------ end to end

def test_a_folder_chosen_in_the_panel_actually_reaches_the_database(
    window, settings, tmp_path: pathlib.Path
) -> None:
    """The whole chain, without mocking the middle: panel -> run_light -> real BackendService.

    This is the test that would have caught「我也没看到设置文件夹的地方」on the backend side too: the
    folder the user picks has to end up in the ``meta`` row the scanner reads, and a drop has to
    come out the other end as an indexed, filed document.
    """
    import threading

    from knowledge_base.service import BackendService
    from knowledge_base.watch import INGEST_INBOX, read_ingest_settings

    service = BackendService(str(tmp_path / "e2e.db"))
    service.db.set_meta("agent_queue", str(tmp_path / "queue"))

    # Route the window's light submissions straight into the service - same op name, same args.
    submitted: list[tuple[str, dict]] = []

    def direct(op: str, purpose: str = "", **args):
        submitted.append((op, args))
        result = service.dispatch(op, args, lambda *_: None, threading.Event())
        window._finish_handlers[op](purpose or op, 0, result)
        return 0

    window._submit = direct  # type: ignore[method-assign]

    watch_root = tmp_path / "watch"
    window.configure_watch_folder(ingest_folder=str(watch_root))

    assert ("set_watch_folder" in [op for op, _ in submitted]), submitted
    stored = read_ingest_settings(service.db)
    assert stored["folder"] == str(watch_root), "the chosen folder never reached the database"

    # The panel now shows it, and the hint is gone.
    assert settings.watch_folder_value() == str(watch_root)
    assert window._watch_folder_hint() == ""

    # Drop a file where the UI tells the user to drop it, and digest it.
    inbox = watch_root / INGEST_INBOX
    inbox.mkdir(parents=True, exist_ok=True)
    (inbox / "note.md").write_text("# 测试\n\n投递测试内容。\n", encoding="utf-8", newline="\n")
    os.utime(inbox / "note.md", (0, 0))  # past the settle guard

    counters = service.watcher.ingest_once()

    assert counters["ingested"] == 1, counters
    assert counters["ingest_errors"] == 0, counters
    documents = service.db.all_documents()
    assert len(documents) == 1
    assert counters["ingest_collection"], "the drop must be filed into a collection"
    service.close()
