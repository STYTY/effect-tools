"""Drag-and-drop coverage for the EROFS parser window.

A real OS drag cannot be synthesised reliably in a headless test, so these tests call the window's
drag handlers directly with real Qt drag/drop events (``QDragEnterEvent``/``QDragLeaveEvent``/
``QDropEvent``) carrying a ``QMimeData`` with file URLs. ``ExtractWorker`` is replaced by a
recording stub, so no ``fsck.erofs`` process is launched; ``_extract_finished`` is called by hand
to advance the queue, which is exactly what the worker's signal would do.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Iterator
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QMimeData, QObject, QPoint, QPointF, Qt, QUrl, Signal
from PySide6.QtGui import QDragEnterEvent, QDragLeaveEvent, QDropEvent
from PySide6.QtWidgets import QApplication

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "erofs_parser"))

import erofs_parser.main as erofs_main
from erofs_parser.main import SUPPORTED_IMAGE_SUFFIXES, ErofsParserWindow


@pytest.fixture(scope="module")
def qt_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


class RecordingWorker(QObject):
    """Stand-in for ``ExtractWorker``: records the start, never spawns a process."""

    log = Signal(str)
    finished_with_code = Signal(int)

    def __init__(self, fsck_path: Path, image_path: Path, output_dir: Path) -> None:
        super().__init__()
        self.fsck_path = Path(fsck_path)
        self.image_path = Path(image_path)
        self.output_dir = Path(output_dir)
        self.started = False

    def start(self) -> None:  # pragma: no cover - overridden in the fixture
        self.started = True


@pytest.fixture()
def harness(
    tmp_path: Path, qt_app: QApplication, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[ErofsParserWindow, list[tuple[Path, Path]]]]:
    """A window wired to fake runtime binaries and a recording worker."""
    fsck = tmp_path / "fsck.erofs.exe"
    fsck.write_bytes(b"")
    cygwin = tmp_path / "cygwin.dll"
    cygwin.write_bytes(b"")
    monkeypatch.setattr(erofs_main, "find_fsck_erofs", lambda: fsck)
    monkeypatch.setattr(erofs_main, "find_cygwin_dll", lambda: cygwin)

    started: list[tuple[Path, Path]] = []

    class Worker(RecordingWorker):
        def start(self) -> None:
            self.started = True
            started.append((self.image_path, self.output_dir))

    monkeypatch.setattr(erofs_main, "ExtractWorker", Worker)
    window = ErofsParserWindow()
    window.show()
    try:
        yield window, started
    finally:
        window.close()


def _mime(*paths: Path) -> QMimeData:
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(path)) for path in paths])
    return mime


def _drag_enter(mime: QMimeData) -> QDragEnterEvent:
    return QDragEnterEvent(
        QPoint(5, 5),
        Qt.DropAction.CopyAction,
        mime,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )


def _drop(mime: QMimeData) -> QDropEvent:
    return QDropEvent(
        QPointF(5.0, 5.0),
        Qt.DropAction.CopyAction,
        mime,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )


def _perform_enter(window: ErofsParserWindow, *paths: Path) -> bool:
    """Call the drag-enter handler; the local ``mime`` outlives the synchronous call."""
    mime = _mime(*paths)
    return window.handle_drag_enter(_drag_enter(mime))


def _perform_drop(window: ErofsParserWindow, *paths: Path) -> None:
    """Call the drop handler; the local ``mime`` outlives the synchronous call."""
    mime = _mime(*paths)
    window.handle_drop(_drop(mime))


def _status(window: ErofsParserWindow) -> str:
    return window.statusBar().currentMessage()


def test_supported_extensions_match_the_open_dialog_filter() -> None:
    assert set(SUPPORTED_IMAGE_SUFFIXES) == {".img", ".erofs"}


def test_drag_enter_and_leave_toggle_the_highlight(harness, tmp_path: Path) -> None:
    window, started = harness
    image = tmp_path / "highlight.img"
    image.write_bytes(b"")

    assert window.drag_highlight is False
    assert window.drop_overlay.isVisible() is False

    assert _perform_enter(window, image) is True
    assert window.drag_highlight is True
    assert window.drop_overlay.isVisible() is True

    window.handle_drag_leave(QDragLeaveEvent())
    assert window.drag_highlight is False
    assert window.drop_overlay.isVisible() is False

    # A drop also clears the highlight.
    _perform_enter(window, image)
    _perform_drop(window, image)
    assert window.drag_highlight is False
    assert len(started) == 1


def test_single_supported_file_starts_a_parse(harness, tmp_path: Path) -> None:
    window, started = harness
    image = tmp_path / "system.img"
    image.write_bytes(b"")

    _perform_drop(window, image)

    assert len(started) == 1
    assert started[0][0] == image
    assert started[0][1] == image.with_name("system_output")
    assert window._busy is True
    assert "1/1" in _status(window)


def test_open_action_path_still_starts_a_parse(harness, tmp_path: Path) -> None:
    window, started = harness
    image = tmp_path / "button.img"
    image.write_bytes(b"")
    custom_output = tmp_path / "custom_output"
    window.image_input.setText(str(image))
    window.output_input.setText(str(custom_output))

    window._extract()

    assert [(item[0], item[1]) for item in started] == [(image, custom_output)]
    assert custom_output.is_dir()
    assert "1/1" in _status(window)


def test_two_files_queue_and_report_progress(harness, tmp_path: Path) -> None:
    window, started = harness
    first = tmp_path / "first.img"
    second = tmp_path / "second.erofs"
    first.write_bytes(b"")
    second.write_bytes(b"")

    _perform_drop(window, first, second)

    assert [item[0] for item in started] == [first]
    assert "1/2" in _status(window)

    window._extract_finished(0)

    assert [item[0] for item in started] == [first, second]
    assert "2/2" in _status(window)

    window._extract_finished(0)

    assert window._busy is False
    assert "2/2" in _status(window)
    assert "完成" in _status(window)


def test_failure_does_not_abort_the_rest_and_summary_names_it(harness, tmp_path: Path) -> None:
    window, started = harness
    good = tmp_path / "good.img"
    bad = tmp_path / "bad.img"
    good.write_bytes(b"")
    bad.write_bytes(b"")

    _perform_drop(window, good, bad)
    window._extract_finished(0)
    window._extract_finished(1)

    assert [item[0] for item in started] == [good, bad]
    status = _status(window)
    assert "2/2" in status
    assert "失败 1 个" in status
    assert bad.name in status
    assert "退出码 1" in status


def test_unsupported_extension_is_refused_with_a_reason(harness, tmp_path: Path) -> None:
    window, started = harness
    text_file = tmp_path / "notes.txt"
    text_file.write_text("not an image", encoding="utf-8")

    _perform_drop(window, text_file)

    assert started == []
    assert window._busy is False
    assert _status(window) == "不支持的文件类型：.txt"
    assert "不支持的文件类型：.txt" in window.log_output.toPlainText()


def test_folder_enumerates_its_images(harness, tmp_path: Path) -> None:
    window, started = harness
    folder = tmp_path / "dump"
    folder.mkdir()
    first = folder / "system.img"
    second = folder / "vendor.erofs"
    first.write_bytes(b"")
    second.write_bytes(b"")
    (folder / "notes.txt").write_text("ignored", encoding="utf-8")

    _perform_drop(window, folder)

    assert [item[0] for item in started] == [first]
    assert "1/2" in _status(window)

    window._extract_finished(0)

    assert [item[0] for item in started] == [first, second]
    assert "2/2" in _status(window)


def test_empty_folder_is_refused_with_a_reason(harness, tmp_path: Path) -> None:
    window, started = harness
    folder = tmp_path / "empty"
    folder.mkdir()

    _perform_drop(window, folder)

    assert started == []
    assert "文件夹中没有镜像文件" in _status(window)


def test_drop_during_a_running_parse_is_queued_not_started_twice(
    harness, tmp_path: Path
) -> None:
    window, started = harness
    first = tmp_path / "first.img"
    second = tmp_path / "second.img"
    first.write_bytes(b"")
    second.write_bytes(b"")

    _perform_drop(window, first)
    assert len(started) == 1
    assert "1/1" in _status(window)

    _perform_drop(window, second)

    assert len(started) == 1, "a second drop must not start a concurrent parse"
    assert len(window._queue) == 1
    assert window._batch_total == 2
    assert "1/2" in _status(window)

    window._extract_finished(0)

    assert [item[0] for item in started] == [first, second]
    assert "2/2" in _status(window)
    assert window._busy is True

    window._extract_finished(0)
    assert window._busy is False


def test_mixed_drop_parses_the_image_and_still_reports_the_rejected_file(
    harness, tmp_path: Path
) -> None:
    window, started = harness
    image = tmp_path / "system.img"
    image.write_bytes(b"")
    text_file = tmp_path / "readme.txt"
    text_file.write_text("nope", encoding="utf-8")

    _perform_drop(window, text_file, image)

    assert [item[0] for item in started] == [image]
    assert "不支持的文件类型：.txt" in window.log_output.toPlainText()


def test_non_file_drag_is_ignored_without_highlight(harness) -> None:
    window, _started = harness
    mime = QMimeData()
    mime.setText("plain text")

    event = _drag_enter(mime)
    assert window.handle_drag_enter(event) is False
    assert window.drag_highlight is False
    assert event.isAccepted() is False
