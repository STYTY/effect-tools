"""The classification tree: one navigable table of contents instead of three parallel lists.

The left column used to present the library as three flat views - a category tree, a tag list and a
recent list - and nothing tied them together. This module drives the **real** window (offscreen)
against a **real in-process backend** on a scratch database under ``.e2e/`` and asserts the shape
the redesign asks for:

* the tree has a category hierarchy **and** a tag axis (second axis) **and** a recent view, all in
  the same widget, with documents as leaves;
* a document filed into two categories appears under each of them and carries the muted
  ``也属于 …`` annotation on both rows - multi-membership is stated, not implied;
* selecting a category still filters the middle list, selecting a tag does the same, and selecting
  a document leaf previews it **without** rewriting the browse scope;
* dropping a document leaf on a category still files it (the drag handler is exercised directly:
  the synthetic-drop path is the same code a real drag reaches);
* a background tree refresh (``refresh_all``) does not steal an in-flight search: the query text,
  the results view and the tag selection survive. This is the rid-guard / coalescing-render bug
  class the module documentation warns about.

The worker process is replaced by an in-process adapter (the same shape
``test_knowledge_base_structured_view.py`` uses) so the test runs model-free and without a
subprocess: replies still arrive on a later event-loop turn, exactly like the real client's.
"""

from __future__ import annotations

import itertools
import os
import shutil
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "knowledge_base"))

# Before PySide6 is imported: the whole suite runs the widgets offscreen (tests/conftest.py does
# this for pytest; this keeps a direct ``python tests/...py`` run honest too).
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from knowledge_base.service import BackendService  # noqa: E402
from knowledge_base.store import Database  # noqa: E402
from knowledge_base.ui.constants import ROLE_ID, ROLE_KIND, ROLE_TAG  # noqa: E402

from PySide6.QtCore import QMimeData, QObject, QPointF, Qt, QTimer, Signal  # noqa: E402
from PySide6.QtGui import QDropEvent  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

WORK = ROOT.parent / ".e2e"
SAMPLES = ROOT / "samples" / "docs"
#: Scratch state is per process: two verification lanes (or a stale run) may execute the suite at the
#: same time, and a fixed scratch path makes them fight over the SQLite file on Windows.
EXTRA = WORK / f"classification-tree-extra-{os.getpid()}"
DB_PATH = WORK / f"classification-tree-{os.getpid()}.db"

#: The extra documents. They carry front-matter tags because the tag axis is built from the stored
#: front matter (that is what ``browse_tags`` counts), and the samples have none.
EXTRA_DOCS = {
    "回滚手册.md": """---
title: 回滚手册
tags: [回滚, 运维]
---

# 回滚手册

## 分批回滚窗口

网络变更失败时按批次回滚，每批之间保留十分钟观察窗口。
""",
    "固件升级.md": """---
title: 固件升级
tags: [固件]
---

# 固件升级

## 升级前检查

确认双机主备状态正常后再开始固件升级，升级期间业务走备机。
""",
    "补丁记录.md": """---
title: 补丁记录
tags: [回滚]
---

# 补丁记录

## 回滚演练

每季度做一次回滚演练，记录恢复耗时与校验点。
""",
}


def _qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _pump(app: QApplication, seconds: float = 0.05) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        app.processEvents()
        time.sleep(0.002)


def _wait(app: QApplication, predicate, timeout: float = 8.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        app.processEvents()
        try:
            if predicate():
                return True
        except RuntimeError:
            # A QTreeWidgetItem from a previous render can be deleted between two polls.
            pass
        time.sleep(0.005)
    try:
        return bool(predicate())
    except RuntimeError:
        return False


def _run(service: BackendService, op: str, **args):
    return service.dispatch(op, args, lambda *_: None, threading.Event())


# --------------------------------------------------------------------- in-process client


class _InProcessClient(QObject):
    """The window's client surface, dispatching straight into a ``BackendService``.

    ``finished`` is emitted through ``QTimer.singleShot(0, ...)`` rather than directly: the window
    records the request's *purpose* only after ``submit`` returns, so a synchronous emit would route
    every reply to the "no handler" path. Deferring it is what makes this adapter behave like the
    real client, whose replies always arrive on a later event-loop turn.
    """

    ready = Signal(dict)
    progress = Signal(int, int, int, str)
    finished = Signal(int, object)
    failed = Signal(int, str)
    log = Signal(str)
    crashed = Signal(str)

    def __init__(self, service: BackendService) -> None:
        super().__init__()
        self.service = service
        self._rids = itertools.count(1)
        self.ready_payload = {"pid": os.getpid(), "worker": {"pid": os.getpid()}}

    def submit(self, op: str, **args) -> int:
        rid = next(self._rids)
        try:
            data = self.service.dispatch(
                op,
                args,
                lambda done, total, text: self.progress.emit(rid, done, total, text),
                threading.Event(),
            )
        except Exception as exc:  # noqa: BLE001 - mirrors the worker's error reply
            QTimer.singleShot(0, lambda rid=rid, message=str(exc): self.failed.emit(rid, message))
            return rid
        QTimer.singleShot(0, lambda rid=rid, data=data: self.finished.emit(rid, data))
        return rid

    def is_alive(self) -> bool:
        return True

    @property
    def pid(self) -> int:
        return os.getpid()

    def cancel(self, _rid: int | None = None) -> None:
        return None

    def restart(self) -> None:
        return None

    def shutdown(self, timeout: float = 5.0) -> None:
        return None


# ------------------------------------------------------------------------- fixture


@pytest.fixture(scope="module")
def corpus():
    """The three samples plus three tagged documents, filed into a small category hierarchy."""
    pytest.importorskip("PySide6")
    WORK.mkdir(parents=True, exist_ok=True)
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(str(DB_PATH) + suffix)
        if candidate.exists():
            candidate.unlink()
    shutil.rmtree(EXTRA, ignore_errors=True)
    EXTRA.mkdir(parents=True, exist_ok=True)
    for name, text in EXTRA_DOCS.items():
        (EXTRA / name).write_text(text, encoding="utf-8", newline="\n")

    # Create the database with the local HTTP API switched off *before* BackendService opens it, so
    # this UI test does not bind a port or write a discovery file. Automatic analysis is off too:
    # the tree only needs documents, categories and tags, and the model-free run should stay fast.
    seed = Database(str(DB_PATH), dim=None)
    seed.set_meta("api_enabled", "0")
    seed.set_meta("auto_analyze", "0")
    seed.close()

    service = BackendService(str(DB_PATH))
    try:
        imported = _run(service, "import", roots=[str(SAMPLES), str(EXTRA)], no_embed=True)
        assert imported.get("totals"), imported

        by_rel = {document.rel_path: document.id for document in service.db.all_documents()}
        assert len(by_rel) == 6, sorted(by_rel)
        network_doc = by_rel["网络变更-2026-10-11.md"]
        release_doc = by_rel["release-notes-v1.2.0.md"]
        patch_doc = by_rel["补丁记录.md"]

        def create(name: str, parent: int | None = None) -> int:
            return int(_run(service, "create_collection", name=name, parent_id=parent)["id"])

        operations = create("运维")
        changes = create("变更管理", operations)
        network = create("网络变更", changes)
        releases = create("发布记录", changes)
        recovery = create("故障恢复", operations)

        # The document the whole feature is about: one file, two sibling categories.
        _run(service, "assign_documents", collection_id=network, document_ids=[network_doc])
        _run(service, "assign_documents", collection_id=recovery, document_ids=[network_doc])
        _run(service, "assign_documents", collection_id=releases, document_ids=[release_doc])
        # A single-membership document used by the drop test.
        _run(service, "assign_documents", collection_id=network, document_ids=[patch_doc])
        # 最近查看 must be populated before the tree is inspected; opening a document does this,
        # but the tree test reads it without driving the preview first.
        _run(service, "mark_viewed", document_id=network_doc)

        yield {
            "service": service,
            "by_rel": by_rel,
            "network_doc": network_doc,
            "release_doc": release_doc,
            "patch_doc": patch_doc,
            "collections": {
                "运维": operations,
                "变更管理": changes,
                "网络变更": network,
                "发布记录": releases,
                "故障恢复": recovery,
            },
        }
    finally:
        service.close()
        for suffix in ("", "-wal", "-shm"):
            candidate = Path(str(DB_PATH) + suffix)
            if candidate.exists():
                candidate.unlink()
        shutil.rmtree(EXTRA, ignore_errors=True)


@pytest.fixture()
def window(corpus, monkeypatch):
    """A real ``KnowledgeBaseWindow`` wired to the in-process service (no worker process)."""
    import knowledge_base.ui.window as window_module

    app = _qapp()
    monkeypatch.setattr(window_module, "BackendClient", lambda _options: _InProcessClient(corpus["service"]))
    win = window_module.KnowledgeBaseWindow(db_path=corpus["service"].db_path)
    win.resize(1240, 760)
    win.show()
    _pump(app, 0.2)
    win.browse()
    assert _wait(app, lambda: win.browse_view.topLevelItemCount() == 6), "browse list never filled"
    # The tree is filled by several replies (collections, tags, recent, one leaf list per category);
    # wait for the hierarchy itself and for the leaf requests to drain, so the assertions below
    # never race the first paint (or hold an item that the next repaint deletes).
    assert _wait(app, lambda: _item(win, kind="collection", name="网络变更") is not None), "tree never drew"
    _settle_tree(app, win)
    try:
        yield win
    finally:
        win.close()
        win.deleteLater()
        _pump(app, 0.05)


# ----------------------------------------------------------------------- tree helpers


def _walk(tree, root=None):
    """Every item in the tree, depth first."""
    stack = [root] if root is not None else [
        tree.topLevelItem(index) for index in range(tree.topLevelItemCount())
    ]
    stack.reverse()
    while stack:
        item = stack.pop()
        if item is None:
            continue
        yield item
        stack.extend(item.child(index) for index in range(item.childCount() - 1, -1, -1))


def _label(item) -> str:
    """The node's own name, without the count/suffix the label carries for the reader."""
    return item.text(0).split("  (")[0]


def _item(window, *, kind: str, name: str | None = None, doc_id: int | None = None,
          tag: str | None = None, root=None):
    for item in _walk(window.tree, root):
        if str(item.data(0, ROLE_KIND) or "") != kind:
            continue
        if name is not None and _label(item) != name:
            continue
        if tag is not None and item.data(0, ROLE_TAG) != tag:
            continue
        if doc_id is not None and item.data(0, ROLE_ID) != doc_id:
            continue
        return item
    return None


def _child_collection(parent, name: str):
    for index in range(parent.childCount()):
        child = parent.child(index)
        if str(child.data(0, ROLE_KIND) or "") == "collection" and _label(child) == name:
            return child
    return None


def _document_leaf(parent, document_id: int):
    for index in range(parent.childCount()):
        child = parent.child(index)
        if str(child.data(0, ROLE_KIND) or "") == "document" and child.data(0, ROLE_ID) == document_id:
            return child
    return None


def _top_level(window) -> list:
    return [window.tree.topLevelItem(index) for index in range(window.tree.topLevelItemCount())]


def _tag_root(window):
    return next((item for item in _top_level(window) if "标签" in item.text(0)), None)


def _recent_root(window):
    return next((item for item in _top_level(window) if "最近查看" in item.text(0)), None)


def _settle_tree(app: QApplication, window) -> None:
    """Wait until every leaf request has answered and the coalesced repaint has run.

    A background render replaces every QTreeWidgetItem, so a test that keeps an item across a
    repaint holds a deleted C++ object (the same trap the harness comments warn about). Settling
    first makes the next lookup safe to use without pumping events again.
    """
    assert _wait(app, lambda: not getattr(window, "_tree_docs_pending", set()))
    _pump(app, 0.1)



# ------------------------------------------------------------------------- the shape


def test_one_tree_holds_categories_tags_and_recent(corpus, window) -> None:
    """The three views are one tree: 全部文档 → categories, 标签 second axis, 最近查看 last."""
    app = _qapp()
    assert _wait(app, lambda: _tag_root(window) is not None and _recent_root(window) is not None)
    assert _wait(app, lambda: _recent_root(window).childCount() >= 1, timeout=8), "recent axis has no documents"

    roots = _top_level(window)
    assert roots[0].text(0).startswith("全部文档"), [item.text(0) for item in roots]
    assert "6" in roots[0].text(0), roots[0].text(0)
    tag_index = next(index for index, item in enumerate(roots) if "标签" in item.text(0))
    recent_index = next(index for index, item in enumerate(roots) if "最近查看" in item.text(0))
    assert tag_index < recent_index, "the tag axis sits above 最近查看, as the TOC shape asks"

    # The category hierarchy is nested, not flat: 运维 / 变更管理 / 网络变更.
    operations = _item(window, kind="collection", name="运维")
    assert operations is not None
    changes = _child_collection(operations, "变更管理")
    assert changes is not None, [operations.child(i).text(0) for i in range(operations.childCount())]
    network = _child_collection(changes, "网络变更")
    assert network is not None
    assert _child_collection(changes, "发布记录") is not None
    assert _child_collection(operations, "故障恢复") is not None

    # Documents are leaves under the category that holds them.
    leaf = _document_leaf(network, corpus["network_doc"])
    assert leaf is not None, [network.child(i).text(0) for i in range(network.childCount())]
    assert leaf.text(0)

    # The tag axis lists tags, and each tag's documents hang under it.
    tag_root = _tag_root(window)
    tags = {str(tag_root.child(index).data(0, ROLE_TAG)) for index in range(tag_root.childCount())}
    assert {"回滚", "固件"} <= tags, tags
    rollback = next(
        tag_root.child(index) for index in range(tag_root.childCount())
        if str(tag_root.child(index).data(0, ROLE_TAG)) == "回滚"
    )
    assert rollback.childCount() >= 2, "a tag must lead to the documents carrying it"

    # 最近查看 leads to the document that was viewed.
    recent_leaf = _document_leaf(_recent_root(window), corpus["network_doc"])
    assert recent_leaf is not None


def test_a_document_in_two_categories_says_so_on_both_rows(corpus, window) -> None:
    """Multi-membership is visible: the same document appears twice, each row naming the other."""
    network = _item(window, kind="collection", name="网络变更")
    recovery = _item(window, kind="collection", name="故障恢复")
    assert network is not None and recovery is not None

    under_network = _document_leaf(network, corpus["network_doc"])
    under_recovery = _document_leaf(recovery, corpus["network_doc"])
    assert under_network is not None, "the document must appear under 网络变更"
    assert under_recovery is not None, "the same document must also appear under 故障恢复"

    assert "也属于" in under_network.text(1), under_network.text(1)
    assert "运维 / 故障恢复" in under_network.text(1), under_network.text(1)
    assert "也属于" in under_recovery.text(1), under_recovery.text(1)
    assert "运维 / 变更管理 / 网络变更" in under_recovery.text(1), under_recovery.text(1)

    # A single-membership document must *not* wear the annotation.
    single = _document_leaf(network, corpus["patch_doc"])
    assert single is not None
    assert single.text(1) == "", f"one category is not multi-membership: {single.text(1)!r}"


def test_selecting_a_category_still_filters_the_middle_list(corpus, window) -> None:
    app = _qapp()
    network = _item(window, kind="collection", name="网络变更")
    assert network is not None
    window.tree.setCurrentItem(network)

    network_id = corpus["collections"]["网络变更"]
    assert _wait(app, lambda: window._scope_kind == "collection" and window._scope_id == network_id)
    assert _wait(
        app,
        lambda: window.browse_view.topLevelItemCount() == 2
        and "网络变更" in window.result_hint.text()
        and "浏览中" not in window.result_hint.text(),
    ), f"rows={window.browse_view.topLevelItemCount()} hint={window.result_hint.text()!r}"
    # The scope chip keeps the harness-visible string format.
    assert window._scope_display_text(window._scope_name) in window.scope_label.text()


def test_selecting_a_tag_filters_the_middle_list(corpus, window) -> None:
    app = _qapp()
    tag_root = _tag_root(window)
    firmware = next(
        tag_root.child(index) for index in range(tag_root.childCount())
        if str(tag_root.child(index).data(0, ROLE_TAG)) == "固件"
    )
    window.tree.setCurrentItem(firmware)
    assert _wait(app, lambda: window._scope_kind == "tag" and window._scope_tag == "固件")
    assert _wait(
        app,
        lambda: window.browse_view.topLevelItemCount() == 1
        and "#固件" in window.result_hint.text()
        and "浏览中" not in window.result_hint.text(),
    ), f"rows={window.browse_view.topLevelItemCount()} hint={window.result_hint.text()!r}"


def test_selecting_a_document_leaf_previews_it_without_changing_the_scope(corpus, window) -> None:
    app = _qapp()
    network = _item(window, kind="collection", name="网络变更")
    leaf = _document_leaf(network, corpus["network_doc"])
    assert leaf is not None

    window.tree.setCurrentItem(leaf)
    assert _wait(app, lambda: (window._current_document or {}).get("id") == corpus["network_doc"])
    assert _wait(app, lambda: len(window.preview.toPlainText()) > 0), "the document never rendered"
    # A leaf is a reading action, not a filter: the browse scope stays 全部文档.
    assert window._scope_kind == "all" and window._scope_id is None
    assert window.view_stack.currentWidget() is window.browse_view


def test_dropping_a_document_leaf_on_a_category_files_it(corpus, window) -> None:
    """The drag target still accepts a document: the tree's own drop path calls the assignment."""
    app = _qapp()
    # Opening a leaf marks it viewed, which refreshes 最近查看 and repaints the whole tree. Settle
    # first so the item handles used below are not deleted by that background render.
    _settle_tree(app, window)
    network = _item(window, kind="collection", name="网络变更")
    leaf = _document_leaf(network, corpus["patch_doc"])
    assert leaf is not None
    window.tree.setCurrentItem(leaf)
    _settle_tree(app, window)

    target = _item(window, kind="collection", name="发布记录")
    assert target is not None
    window.tree.scrollToItem(target)
    rect = window.tree.visualItemRect(target)
    assert rect.height() > 0, "the drop target is not on screen, the drag cannot be simulated"
    dragged = window.tree.currentItem()
    assert dragged is not None and str(dragged.data(0, ROLE_KIND)) == "document", (
        "the leaf must still be the current item for the internal drag path"
    )

    event = QDropEvent(
        QPointF(rect.center()),
        Qt.DropAction.CopyAction,
        QMimeData(),
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    window.tree.dropEvent(event)

    publishes = corpus["collections"]["发布记录"]

    def filed() -> bool:
        listed = _run(corpus["service"], "browse_documents", collection_id=publishes)
        return any(document["id"] == corpus["patch_doc"] for document in listed["documents"])

    assert _wait(app, filed, timeout=8), "the drop handler did not assign the document"

    # And the tree catches up through the normal background refresh: the leaf appears under
    # 发布记录, carrying 也属于 运维 / 变更管理 / 网络变更 because it now has two filings.
    def filed_leaf():
        node = _item(window, kind="collection", name="发布记录")
        return node is not None and _document_leaf(node, corpus["patch_doc"]) is not None

    assert _wait(app, filed_leaf), "the tree never showed the document under its new category"
    leaf_now = _document_leaf(_item(window, kind="collection", name="发布记录"), corpus["patch_doc"])
    assert leaf_now is not None
    assert "也属于" in leaf_now.text(1), leaf_now.text(1)


def test_a_background_tree_refresh_does_not_steal_an_in_flight_search(corpus, window) -> None:
    """The known bug class: a refresh re-renders the tree, re-selects a *different* tag, and a
    scope "change" clears the query and flips the results view. Both guards must hold."""
    app = _qapp()
    tag_root = _tag_root(window)
    # 固件 sorts second (fewer documents than 回滚), so "the first tag" is a different node: a
    # refresh that matched tags by kind instead of by value would move the selection to 回滚.
    firmware = next(
        tag_root.child(index) for index in range(tag_root.childCount())
        if str(tag_root.child(index).data(0, ROLE_TAG)) == "固件"
    )
    window.tree.setCurrentItem(firmware)
    assert _wait(app, lambda: window._scope_tag == "固件")

    window.search_input.setText("回滚")
    window.run_search()
    assert _wait(app, lambda: bool(window._hits), timeout=10), "search never answered"
    assert window.view_stack.currentWidget() is window.result_list

    # A refresh is what an import finishing, a timer pass or F5 does: several replies, each able
    # to repaint the tree. The query, the results view and the tag selection must all survive.
    window.refresh_all()
    _pump(app, 0.6)
    window._schedule_tree_render()
    _pump(app, 0.3)

    assert window.search_input.text() == "回滚"
    assert window.view_stack.currentWidget() is window.result_list, "a refresh flipped the results view"
    assert (window._scope_kind, window._scope_tag) == ("tag", "固件")
    current = window.tree.currentItem()
    assert current is not None and str(current.data(0, ROLE_TAG)) == "固件", (
        "the background render moved the tree selection to another tag"
    )
    assert bool(window._hits), "the hits were cleared by the refresh"


def test_tree_repaints_are_coalesced_into_one_per_turn(window) -> None:
    """Several replies land in one turn; the tree must be rebuilt once, not once per reply.

    This is the other half of the refresh contract: the rid guards decide *what* may be painted,
    ``_schedule_tree_render`` decides *how often*. Both exist because a refresh used to rebuild
    the whole tree (with per-item stylesheet work) several times in a single turn.
    """
    app = _qapp()
    _settle_tree(app, window)
    calls: list[int] = []
    original = window._render_tree
    window._render_tree = lambda: calls.append(1)  # instance attribute shadows the bound method
    try:
        window._tree_dirty = False
        window._schedule_tree_render()
        window._schedule_tree_render()
        window._schedule_tree_render()
        assert calls == [], "the repaint must wait for the event-loop turn"
        _pump(app, 0.1)
        assert len(calls) == 1, f"the tree repainted {len(calls)} times for one turn"
    finally:
        del window._render_tree
        window._tree_dirty = False


def test_a_stale_leaf_reply_cannot_repaint_a_newer_tree(window) -> None:
    """The rid guard for the leaf lists: a reply from a previous refresh is dropped, not cached."""
    app = _qapp()
    _settle_tree(app, window)
    window._tree_generation = 41
    window._tree_document_rids[10_000] = ("collection:999", 40)
    window._finish_tree_documents("tree_documents", 10_000, {"documents": [{"id": 777}]})
    assert "collection:999" not in window._tree_documents, (
        "a reply from the previous refresh was accepted"
    )
    assert 10_000 not in window._tree_document_rids, "the stale request must be forgotten"

    # A reply from the current generation is accepted and cached.
    window._tree_document_rids[10_001] = ("collection:999", 41)
    window._finish_tree_documents("tree_documents", 10_001, {"documents": [{"id": 777}]})
    assert window._tree_documents["collection:999"] == [{"id": 777}]


if __name__ == "__main__":  # pragma: no cover - executed directly by the run-verified lane
    # ``run-verified.ps1 -Script tests/test_knowledge_base_classification_tree.py`` runs this file
    # with the venv interpreter; pytest is the runner it already is when collected by the suite.
    raise SystemExit(
        pytest.main([__file__, "-q", "--no-header", "-n0", "-p", "no:cacheprovider"])
    )
