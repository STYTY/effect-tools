import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from effect_tools.catalog import TOOLS, tools_for_category
from effect_tools.main import ToolboxWindow


def _app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def test_window_starts_with_all_tool_cards() -> None:
    _app()
    window = ToolboxWindow()

    assert window.windowTitle() == "effect-tools"
    assert len(window.cards) == len(TOOLS)
    assert window.grid.count() == len(TOOLS)

    window.close()


def test_category_filter_updates_visible_cards() -> None:
    _app()
    window = ToolboxWindow()

    window._filter_tools("File Parsing")

    assert window.grid.count() == len(tools_for_category("File Parsing"))

    window.close()


def test_tool_executable_candidates_include_release_layout() -> None:
    candidates = ToolboxWindow._tool_executable_candidates(TOOLS[0])

    assert any("release" in str(path) for path in candidates)
    assert candidates[0].name == "erofs-parser.exe"
