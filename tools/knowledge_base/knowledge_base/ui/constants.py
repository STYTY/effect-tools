"""Widget-facing constants, plus the two helpers that exist only to serve them.

These are the names other modules - and the verification scripts under ``_bootstrap`` - import from
``knowledge_base.main``; they live in one leaf module so the window modules can share them without
importing each other. ``HEADLESS`` is read once at import time on purpose: it decides whether a
modal box may exist at all, because a dialog opened offscreen blocks the event loop until something
clicks it, which never happens.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QIcon


SEARCH_MODES = (("融合检索", "hybrid"), ("全文检索", "fts"), ("语义检索", "vector"))

#: What each search mode actually does, shown as a tooltip so the UI explains itself.
MODE_HELP = {
    "hybrid": (
        "融合检索（推荐）\n"
        "同时跑全文与语义两路，再用 RRF 融合排名。\n"
        "既能命中精确词，也能命中换了说法的同义表达。"
    ),
    "fts": (
        "全文检索\n"
        "SQLite FTS5 关键词匹配（bm25 排序），中文按双字切分。\n"
        "适合找确切的名字、路径、报错文本；不做同义扩展。"
    ),
    "vector": (
        "语义检索\n"
        "本地 ONNX 模型把查询与文本块编码成向量后做近邻检索。\n"
        "适合“意思相近但用词不同”的提问；需要先加载模型。"
    ),
}

SORT_MODES = (
    ("最近修改", "mtime"),
    ("最早修改", "mtime_asc"),
    ("标题", "title"),
    ("路径", "path"),
    ("体积", "size"),
    ("文本块数", "chunks"),
)

ROLE_KIND = Qt.ItemDataRole.UserRole       # 'all' | 'collection' | 'recent' | 'tag' | ...
ROLE_ID = Qt.ItemDataRole.UserRole + 1     # collection id or document id
ROLE_TAG = Qt.ItemDataRole.UserRole + 2    # tag name for tag nodes
ROLE_INDEX = Qt.ItemDataRole.UserRole + 3  # index into the current hit/document list

HEAVY_OPS = {
    "load_model",
    "import",
    "rebuild_fts",
    "purge",
    "vacuum",
    "reindex_vectors",
    # The two heavy operations that are not maintenance: they run over many documents and report
    # progress, so the window must treat them as busy-state jobs (this set is what decides that,
    # and ``_build_finish_handlers`` derives its "task finished" handler from it too).
    "analyze",
    "apply_suggestions",
    "accept_proposals",
    "accept_staged_changes",
    "export_model_pack",
    # 定时扫描: one pass walks every source folder and can import files, so the manual 「立即扫描」
    # button runs it as a heavy job like an import. The timer's own ticks go through
    # ``_watch_tick`` instead, which keeps its own "one pass at a time" guard.
    "watch_scan",
    # 智能体访问: flipping the local HTTP API on/off at runtime starts or stops a listening socket
    # and rewrites the discovery file, which is lifecycle work rather than a metadata write. The
    # token operations stay light (one small-table write each).
    "api_set_enabled",
}

# A modal dialog needs a human. When the window runs offscreen (automated verification) a
# modal box blocks the event loop until something is clicked that never will be, so error
# boxes are suppressed there and everything goes to the status bar instead.
HEADLESS = os.environ.get("QT_QPA_PLATFORM", "").lower() in {"offscreen", "minimal", "vnc"}

#: How long a cancel may stay unanswered before the backend is restarted to force it.
CANCEL_GRACE_SECONDS = 20


def _format_mtime(mtime_ns: int) -> str:
    """Relative time for the browsing table, Notion style."""
    if not mtime_ns:
        return "-"
    import datetime as _datetime

    stamp = _datetime.datetime.fromtimestamp(mtime_ns / 1_000_000_000)
    delta = _datetime.datetime.now() - stamp
    seconds = delta.total_seconds()
    if seconds < 90:
        return "刚刚"
    if seconds < 3600:
        return f"{int(seconds // 60)} 分钟前"
    if seconds < 86400:
        return f"{int(seconds // 3600)} 小时前"
    if delta.days < 30:
        return f"{delta.days} 天前"
    return stamp.strftime("%Y-%m-%d")


def _assets_dir() -> Path:
    """Find the bundled ``assets/icons`` directory.

    This used to be a fixed ``parents[3]`` hop from ``main.py``. Moving the function into ``ui/``
    added a directory level, which silently pointed that hop at ``tools/`` instead of the repository
    root - a window with no icon. Searching upwards for the directory makes the answer independent
    of how deep this module happens to sit.
    """
    for base in Path(__file__).resolve().parents:
        candidate = base / "assets" / "icons"
        if candidate.is_dir():
            return candidate
    return Path(__file__).resolve().parent / "assets"


def asset_icon(name: str) -> QIcon:
    """Load a bundled icon, tolerating a missing asset directory."""
    for candidate in (
        _assets_dir() / f"{name}.ico",
        Path(getattr(sys, "_MEIPASS", "")) / "assets" / "icons" / f"{name}.ico",
        Path(__file__).resolve().parent / "assets" / f"{name}.ico",
    ):
        if candidate.exists():
            return QIcon(str(candidate))
    return QIcon()
