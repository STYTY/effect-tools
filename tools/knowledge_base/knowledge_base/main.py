"""PySide6 front end - entry point and the module other code imports.

The window itself now lives in :mod:`knowledge_base.ui`, split by panel; this module stays the
stable surface every other file already depends on: the packaged executable (``__main__.py``),
``build_exe.py``, the CLI and the verification scripts under ``_bootstrap`` all import
``KnowledgeBaseWindow``, the role constants, ``HEADLESS``, ``asset_icon``, ``MODE_HELP`` and
``SORT_MODES`` from here. Re-exporting rather than moving the importers keeps that promise without
keeping a 2000-line module alive, and ``main()`` stays here because it is what the executable runs.

What the window is: a pure view. It never opens the database, never loads a model and never reads a
document file - every one of those operations is submitted to the backend process through
:class:`~knowledge_base.client.BackendClient` and the answer arrives as a Qt signal, so the GUI
thread only ever does rendering and input handling.
"""

from __future__ import annotations

import sys
from pathlib import Path

from PySide6.QtWidgets import QApplication

# Re-exported: rule-3 public surface plus the names the verification scripts and the build use.
from knowledge_base.ui.constants import (
    CANCEL_GRACE_SECONDS,
    HEADLESS,
    HEAVY_OPS,
    MODE_HELP,
    ROLE_ID,
    ROLE_INDEX,
    ROLE_KIND,
    ROLE_TAG,
    SEARCH_MODES,
    SORT_MODES,
    _format_mtime,
    asset_icon,
)
from knowledge_base.ui.panels import CollectionTree
from knowledge_base.ui.settings import SettingsDialog
from knowledge_base.ui.window import KnowledgeBaseWindow

__all__ = [
    "CANCEL_GRACE_SECONDS",
    "HEADLESS",
    "HEAVY_OPS",
    "MODE_HELP",
    "ROLE_ID",
    "ROLE_INDEX",
    "ROLE_KIND",
    "ROLE_TAG",
    "SEARCH_MODES",
    "SORT_MODES",
    "CollectionTree",
    "KnowledgeBaseWindow",
    "SettingsDialog",
    "asset_icon",
    "main",
]


def _parse_launch_args(argv: list[str]) -> tuple[Path | None, str | None, Path | None, Path | None, bool]:
    """Accept ``--db``, ``--model-cache``, ``--selftest``, ``--corpus`` and ``--windowed``."""
    import argparse

    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--db", default=None)
    parser.add_argument("--model-cache", default=None)
    parser.add_argument("--selftest", default=None)
    parser.add_argument("--corpus", default=None)
    #: The knowledge base starts **maximised** (the user asked for 全屏; maximised keeps the title bar
    #: and the taskbar, which is what a desktop utility should do, and F11 gives true fullscreen).
    #: ``--windowed`` is the escape hatch: it opens at ~90% of the screen instead, so a specific size
    #: can still be captured from the packaged exe, and so an automated run can keep full control of
    #: the geometry. The maximise call lives here - in the real application's entry path - and never
    #: in the widget, because the verification harness builds the window and then resizes it.
    parser.add_argument("--windowed", "--no-maximize", dest="windowed", action="store_true")
    known, _remaining = parser.parse_known_args(argv[1:])
    return (
        Path(known.db) if known.db else None,
        known.model_cache,
        Path(known.selftest) if known.selftest else None,
        Path(known.corpus) if known.corpus else None,
        bool(known.windowed),
    )


def _terminate(code: int) -> int:
    """Exit without waiting for onnxruntime's non-daemon threads.

    ``sys.stdout``/``sys.stderr`` are None in a PyInstaller ``--windowed`` build, and an
    unhandled exception there would make the bootloader show an invisible modal error box
    that keeps the process alive forever, so flushing is guarded.
    """
    import os

    for stream in (sys.stdout, sys.stderr):
        try:
            if stream is not None:
                stream.flush()
        except Exception:  # noqa: BLE001
            pass
    os._exit(code)
    return code  # unreachable


def main() -> int:
    # Must run first: in a frozen build the worker is a re-execution of this executable with
    # a --multiprocessing-fork argument, and freeze_support() dispatches it to the worker
    # instead of opening a second window (and spawning another worker, forever).
    import multiprocessing as mp

    mp.freeze_support()

    db_path, model_cache, selftest_report, corpus, windowed = _parse_launch_args(sys.argv)

    if selftest_report is not None:
        from knowledge_base.cli import selftest

        return _terminate(
            selftest(db_path=db_path, corpus=corpus, model_cache=model_cache, report_path=selftest_report)
        )

    app = QApplication(sys.argv)
    app.setOrganizationName("STYTY")
    app.setApplicationName("effect-tools-knowledge-base")
    app.setWindowIcon(asset_icon("knowledge-base"))
    window = KnowledgeBaseWindow(db_path=db_path, model_cache=model_cache)
    # The opening policy lives here, in the application entry path, and not in the widget:
    # ``KnowledgeBaseWindow`` is constructed and then resized by every verification script under
    # ``_bootstrap``, so a widget that maximised itself on show would silently change what each of
    # those screenshots and geometry assertions is looking at. The offscreen platform (headless
    # verification) is never maximised either.
    if windowed or HEADLESS:
        window.apply_windowed_size()
        window.show()
    else:
        window.showMaximized()
    return _terminate(app.exec())


if __name__ == "__main__":
    raise SystemExit(main())
