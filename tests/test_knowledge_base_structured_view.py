"""The structured view: badge summary, expandable groups, 出处 chips and typed staged rows.

Phase 0 adds no schema and no operation: this test drives a **real in-process backend**
(``BackendService`` on a scratch database under ``.e2e/``) and the real
``KnowledgeBaseWindow``, with the worker-process client replaced by an in-process adapter that
dispatches to that same service. That is the shape the window runs in (asynchronous replies, the
same purpose -> handler table), without paying for a subprocess or a model in a unit test.

What is asserted:

* the badge line counts the facets the reply actually holds;
* 展开 reveals the groups, caps them at five rows and offers 查看全部 for the rest;
* every row carries a 出处 chip that names an existing heading, and clicking it moves the preview
  (cursor and/or scroll offset) - the jump reuses ``_centre_on``, never ``centerCursor()``;
* a document with no facets shows the empty hint instead of a blank line;
* a staged entity renders as 「+ 实体 名称」 with a 出处 chip, the other kinds render as what they
  will become, and the chip opens the document without closing the review;
* dead targets show 出处已失效 (muted) instead of a dead link;
* the review surface still has no auto-accept control.
"""

from __future__ import annotations

import itertools
import os
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "knowledge_base"))

# Before PySide6 is imported: every verification in this project runs the widgets offscreen.
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from knowledge_base.service import BackendService  # noqa: E402
from knowledge_base.store import Database  # noqa: E402

from PySide6.QtCore import Qt, QObject, QTimer, Signal  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QApplication,
    QCheckBox,
    QLabel,
    QPushButton,
    QWidget,
)

WORK = ROOT.parent / ".e2e"
SAMPLES = ROOT / "samples" / "docs"
DB_PATH = WORK / "structured-view.db"


def _qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _pump(app: QApplication, seconds: float = 0.05) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        app.processEvents()
        time.sleep(0.002)


def _wait(app: QApplication, predicate, timeout: float = 6.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        app.processEvents()
        try:
            if predicate():
                return True
        except RuntimeError:
            # A widget from a previous reply can be deleted between polls; keep waiting.
            pass
        time.sleep(0.005)
    return bool(predicate())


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

    # ---- calls ------------------------------------------------------------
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


class _Corpus:
    def __init__(self, service: BackendService, documents: list, target, plain, chunks: list) -> None:
        self.service = service
        self.documents = documents
        self.target = target          # 生产网络变更记录, the document with accepted agent facets
        self.plain = plain            # a document whose facets the empty-state test removes
        self.chunks = chunks          # target's chunks, in reading order


@pytest.fixture(scope="module")
def corpus():
    """Three real sample documents, analysed, plus staged agent facets accepted into one of them."""
    pytest.importorskip("PySide6")
    WORK.mkdir(parents=True, exist_ok=True)
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(str(DB_PATH) + suffix)
        if candidate.exists():
            candidate.unlink()

    # Create the database with the local HTTP API switched off *before* BackendService opens it, so
    # this UI test does not bind a port or write a discovery file.
    seed = Database(str(DB_PATH), dim=None)
    seed.set_meta("api_enabled", "0")
    seed.close()

    service = BackendService(str(DB_PATH))
    try:
        imported = _run(service, "import", roots=[str(SAMPLES)], no_embed=True)
        assert imported.get("totals"), imported
        _run(service, "analyze", use_agent=False)  # explicit, even though import auto-analyses

        documents = service.db.all_documents()
        assert len(documents) == 3, [document.rel_path for document in documents]
        target = next(document for document in documents if document.rel_path == "网络变更-2026-10-11.md")
        plain = next(document for document in documents if document.rel_path == "release-notes-v1.2.0.md")
        chunks = service.db.chunks_for_document(target.id)
        assert len(chunks) >= 5
        by_heading = {chunk.heading_path.split(" > ")[-1]: chunk for chunk in chunks}
        late = by_heading["结果"]
        middle = by_heading["回退方案"]
        first = chunks[0]

        batch = service.db.staged_batch("structured-view-task")
        staged_specs = [
            # Accepted below: these become the document's agent-produced structured facts.
            ("entity", "CORE-SW-01", late, 0.96),
            ("tag", "网络变更", late, 0.90),
            ("topic", "回退步骤与校验点", late, 0.88),
            ("summary", "核心交换机升级与回退记录", first, 0.92),
            ("label", "运维", first, 0.93),
        ]
        for kind, value, chunk, score in staged_specs:
            assert service.db.stage_change(
                batch_id=batch,
                doc_id=target.id,
                chunk_id=chunk.id,
                kind=kind,
                dimension=kind,
                value=value,
                score=score,
            ) == "staged"
        pending = _run(service, "staged_changes", states=["pending"])["items"]
        wanted = {(kind, value) for kind, value, _chunk, _score in staged_specs}
        ids = [item["id"] for item in pending if (item["kind"], item["value"]) in wanted]
        assert len(ids) == len(staged_specs)
        accepted = _run(service, "accept_staged_changes", ids=ids)
        assert accepted["accepted"] == len(staged_specs), accepted

        # Left pending for the review-dialog tests: one row per typed kind, and a body rewrite.
        pending_specs = [
            ("entity", "VLAN 300", by_heading["备注"], 0.81),
            ("label", "待定分类", late, 0.90),
            ("new_label", "新类", first, 1.0),
            ("tag", "待审标签", middle, 0.75),
            ("summary", "待审摘要", first, 0.90),
            ("topic", "待审主题", middle, 0.86),
            ("content", "999", late, 0.0),
        ]
        for kind, value, chunk, score in pending_specs:
            service.db.stage_change(
                batch_id=batch,
                doc_id=target.id,
                chunk_id=chunk.id,
                kind=kind,
                dimension=kind,
                value=value,
                score=score,
            )

        yield _Corpus(service, documents, target, plain, chunks)
    finally:
        service.close()
        for suffix in ("", "-wal", "-shm"):
            candidate = Path(str(DB_PATH) + suffix)
            if candidate.exists():
                candidate.unlink()


@pytest.fixture()
def window(corpus, monkeypatch):
    """A real ``KnowledgeBaseWindow`` wired to the in-process service (no worker process)."""
    import knowledge_base.ui.window as window_module

    app = _qapp()
    monkeypatch.setattr(window_module, "BackendClient", lambda _options: _InProcessClient(corpus.service))
    win = window_module.KnowledgeBaseWindow(db_path=corpus.service.db_path)
    win.resize(1240, 760)
    win.show()
    _pump(app, 0.15)
    # Opening the window starts the metadata queries; asking for the browsing list is the same
    # call the browser and the F5/Ctrl+E shortcuts make, and it is what puts a document on screen.
    win.browse()
    assert _wait(app, lambda: win.browse_view.topLevelItemCount() == 3)
    try:
        yield win
    finally:
        win.close()
        win.deleteLater()
        _pump(app, 0.05)


def _browse_row(window, document_id: int):
    from knowledge_base.ui.constants import ROLE_ID

    view = window.browse_view
    for index in range(view.topLevelItemCount()):
        item = view.topLevelItem(index)
        if item.data(0, ROLE_ID) == document_id:
            return item
    return None


def _select_document(window, app: QApplication, document_id: int) -> bool:
    if not _wait(app, lambda: _browse_row(window, document_id) is not None):
        return False
    window.browse_view.setCurrentItem(_browse_row(window, document_id))
    selected = _wait(
        app,
        lambda: (window._current_document or {}).get("id") == document_id
        and bool(window.facets_label.text()),
    )
    if not selected:
        return False
    # Selecting a document asks for its text *and* its facets; the text reply deliberately asks for
    # the facets again (a document opened from search does not go through the browser), so a second
    # identical reply can still be on its way after the label is filled. The tests below render a
    # synthetic reply and must not race that background refresh - on a slow runner it landed after
    # the synthetic render and put the previous rows back.
    return _wait(
        app,
        lambda: not ({"read_file", "document_facets"} & set(window._purpose)),
    )


def _facets(service: BackendService, document_id: int) -> dict:
    payload = _run(service, "document_facets", document_id=document_id)
    assert isinstance(payload, dict)
    return payload


def _unique_counts(facets: list[dict]) -> dict[str, int]:
    seen: dict[str, set[str]] = {}
    for facet in facets:
        seen.setdefault(str(facet["dimension"]), set()).add(str(facet["value"]))
    return {dimension: len(values) for dimension, values in seen.items()}


# ------------------------------------------------------------- badge line and groups


def test_badge_line_counts_what_the_facets_reply_holds(corpus, window) -> None:
    app = _qapp()
    assert _select_document(window, app, corpus.target.id)

    reply = _facets(corpus.service, corpus.target.id)
    counts = _unique_counts(reply["facets"])
    text = window.facets_label.text()

    # The four semantic dimensions are the ones the phase-0 summary names, in this order.
    assert text.startswith(
        f"结构化：实体 {counts['entity']} · 标签 {counts['tag']} · "
        f"主题 {counts['topic']} · 摘要 {counts['summary']}"
    )
    assert counts["entity"] == 1 and counts["tag"] == 1
    # The rule-extracted facts are not hidden by replacing the old 抽取维度 line.
    assert f"关键词 {counts['keyword']}" in text
    assert f"分类 {counts['label']}" in text

    # Collapsed by default, with a control that says so.
    assert window.structured_toggle.isVisible()
    assert window.structured_toggle.text() == "展开"
    assert not window.structured_scroll.isVisible()
    assert window._structured_expanded is False


def test_expanding_shows_groups_capped_at_five_rows_with_view_all(corpus, window) -> None:
    app = _qapp()
    assert _select_document(window, app, corpus.target.id)

    if not getattr(window, "_structured_expanded", False):
        window.structured_toggle.click()
        _pump(app, 0.05)
    assert window.structured_toggle.text() == "收起"
    assert window.structured_scroll.isVisible()

    headers = [label.text() for label in window.structured_body.findChildren(QLabel, "structuredGroupHeader")]
    for expected in ("实体", "标签", "主题", "摘要", "分类", "关键词"):
        assert any(header.startswith(expected) for header in headers), (expected, headers)

    keyword_group = window.structured_body.findChild(QWidget, "structuredGroup_keyword")
    assert keyword_group is not None
    rows = keyword_group.findChildren(QWidget, "structuredRow")
    assert len(rows) == 5, "a collapsed group shows five rows and no more"
    more = keyword_group.findChildren(QPushButton, "structuredViewAll")
    assert len(more) == 1 and more[0].text().startswith("查看全部")

    reply = _facets(corpus.service, corpus.target.id)
    keyword_total = _unique_counts(reply["facets"])["keyword"]
    assert keyword_total > 5
    more[0].click()
    _pump(app, 0.05)
    keyword_group = window.structured_body.findChild(QWidget, "structuredGroup_keyword")
    assert len(keyword_group.findChildren(QWidget, "structuredRow")) == keyword_total
    assert keyword_group.findChildren(QPushButton, "structuredViewAll")[0].text() == "收起"

    # The state is remembered for the session: switching document and back keeps it open.
    assert window._structured_expanded is True
    assert "keyword" in window._structured_show_all


def test_every_row_has_a_source_chip_and_clicking_one_moves_the_preview(corpus, window) -> None:
    app = _qapp()
    assert _select_document(window, app, corpus.target.id)
    if not getattr(window, "_structured_expanded", False):
        window.structured_toggle.click()
        _pump(app, 0.05)

    headings = {
        part.strip()
        for chunk in corpus.chunks
        for part in str(chunk.heading_path or "").split(">")
        if part.strip()
    }
    chips = window.structured_body.findChildren(QPushButton, "sourceChip")
    assert chips, "every row needs a 出处 chip"
    for chip in chips:
        assert chip.text().startswith("§") or chip.text() == "§全文", chip.text()
        if chip.text().startswith("§") and chip.text() != "§全文":
            assert chip.text()[1:] in headings, f"{chip.text()!r} does not name an existing heading"
        assert chip.isEnabled(), "a live chunk must offer a working link"

    jump = next(chip for chip in chips if chip.text() == "§结果")
    before_cursor = window.preview.textCursor().position()
    before_scroll = window.preview.verticalScrollBar().value()
    jump.click()
    _pump(app, 0.05)
    after_cursor = window.preview.textCursor().position()
    after_scroll = window.preview.verticalScrollBar().value()
    assert (after_cursor != before_cursor) or (after_scroll != before_scroll), (
        "the 出处 chip must move the QTextBrowser; centerCursor() would silently do nothing"
    )
    assert "结果" in window.preview.textCursor().block().text()


def test_a_citation_is_shown_on_hover_and_source_labels_the_score(corpus, window) -> None:
    """v9: the reply carries source and the supporting sentence; the row shows both.

    ``source`` is what the view needed to stop printing a bare number; the quote is exposed on
    hover (the row itself stays one compact line). Both are asserted from a rendered reply rather
    than from the payload, because the rendering is the part that was missing.
    """
    from knowledge_base.ui.panels import PanelsMixin

    app = _qapp()
    assert _select_document(window, app, corpus.target.id)
    quote = "若升级后 30 分钟内出现路由震荡，执行回退"
    late = next(chunk for chunk in corpus.chunks if chunk.heading_path.endswith("结果"))
    window._render_structured_area(
        {
            "facets": [
                {
                    "dimension": "topic",
                    "value": "回退步骤与校验点",
                    "score": 0.88,
                    "source": "agent",
                    "chunk_id": late.id,
                    "ordinal": late.ordinal,
                    "heading_path": late.heading_path,
                    "quoted": quote,
                    "span_start": 0,
                    "span_end": len(quote),
                }
            ],
            "filing": {},
        }
    )
    if not getattr(window, "_structured_expanded", False):
        window.structured_toggle.click()
        _pump(app, 0.05)

    # Locate the row by its value, not by being the first label in the body: the contract is
    # "this value carries this citation", and row order is not part of it.
    value = next(
        (
            label
            for label in window.structured_body.findChildren(QLabel, "structuredValue")
            if label.text() == "回退步骤与校验点"
        ),
        None,
    )
    assert value is not None, "the rendered row must be the one the reply carried"
    assert value.toolTip().endswith(f"原文：{quote}")
    score = value.parentWidget().findChild(QLabel, "structuredScore")
    assert score is not None
    assert score.text() == "置信度 0.88", "source=agent must be labelled 置信度"
    assert f"原文：{quote}" in score.toolTip()
    # The other honest label, from the same stored-source rule.
    assert PanelsMixin._facet_score_text({"score": 0.5, "source": "embedding"}) == "相似度 0.50"
    assert PanelsMixin._facet_score_text({"score": 0.5}) == "0.50", (
        "a row with no source still gets a bare number, never a guessed label"
    )


def test_document_without_facets_shows_the_empty_hint(corpus, window) -> None:
    from knowledge_base.ui.panels import STRUCTURED_EMPTY

    app = _qapp()
    corpus.service.db.execute("DELETE FROM chunk_facets WHERE doc_id = ?", (corpus.plain.id,))
    corpus.service.db.commit()

    assert _select_document(window, app, corpus.plain.id)
    assert _wait(app, lambda: window.facets_label.text() == STRUCTURED_EMPTY)
    assert window.facets_label.text() == STRUCTURED_EMPTY
    assert not window.structured_toggle.isVisible(), "nothing to expand, no control"
    assert not window.structured_scroll.isVisible()


def test_a_chunk_without_a_heading_jumps_by_ordinal_and_body_prefix(corpus, window) -> None:
    """The #ordinal fallback still has to land on the chunk, not silently do nothing.

    The reply has no body text; the preview has the document source, so the client replays the
    importer's chunker for that ordinal and searches its first substantial line. No new op.
    """
    app = _qapp()
    assert _select_document(window, app, corpus.target.id)
    late = next(chunk for chunk in corpus.chunks if chunk.heading_path.endswith("结果"))
    window._render_structured_area(
        {
            "facets": [
                {
                    "dimension": "entity",
                    "value": "CORE-SW-01",
                    "score": 0.9,
                    "chunk_id": late.id,
                    "ordinal": late.ordinal,
                    "heading_path": "",
                }
            ],
            "filing": {},
        }
    )
    if not getattr(window, "_structured_expanded", False):
        window.structured_toggle.click()
        _pump(app, 0.05)
    chip = window.structured_body.findChild(QPushButton, "sourceChip")
    assert chip is not None and chip.text().startswith(("#", "§")), chip.text()
    before = window.preview.textCursor().position()
    chip.click()
    _pump(app, 0.05)
    assert window.preview.textCursor().position() != before
    block = window.preview.textCursor().block().text()
    assert block.strip(), "the jump must land on text"
    assert ("升级完成" in block) or ("结果" in block), block


def test_a_facet_without_a_live_chunk_shows_a_muted_source_chip(corpus, window) -> None:
    """The reply joins chunks, but a stored row can still name a chunk that is gone."""
    from knowledge_base.ui.panels import STRUCTURED_STALE

    app = _qapp()
    assert _select_document(window, app, corpus.target.id)
    window._render_structured_area(
        {
            "facets": [
                {
                    "dimension": "entity",
                    "value": "幽灵实体",
                    "score": 0.5,
                    "chunk_id": 999999,
                    "ordinal": None,
                    "heading_path": "",
                }
            ],
            "filing": {},
        }
    )
    if not getattr(window, "_structured_expanded", False):
        window.structured_toggle.click()
        _pump(app, 0.05)
    chips = window.structured_body.findChildren(QPushButton, "sourceChip")
    chip = next((c for c in chips if c.text() == STRUCTURED_STALE), None)
    assert chip is not None
    assert chip.text() == STRUCTURED_STALE
    assert not chip.isEnabled(), "a dead target must not be a clickable link"


# ------------------------------------------------------------------ staged review


def _open_staged(window, app: QApplication) -> None:
    from knowledge_base.ui.constants import ROLE_KIND

    window.open_staged_changes()
    assert _wait(
        app,
        lambda: window.staged_tree is not None and window.staged_tree.topLevelItemCount() > 0,
    )
    for index in range(window.staged_tree.topLevelItemCount()):
        item = window.staged_tree.topLevelItem(index)
        assert str(item.data(0, ROLE_KIND) or "") == "document"


def _field(window, label: str):
    document = window.staged_tree.topLevelItem(0)
    for index in range(document.childCount()):
        child = document.child(index)
        if child.text(0).startswith(label):
            return child
    raise AssertionError(f"field {label!r} not found")


def test_staged_rows_are_typed_and_keep_checkbox_marker_and_source(corpus, window) -> None:
    app = _qapp()
    _open_staged(window, app)

    entity = _field(window, "实体").child(0)
    assert entity.text(0) == "+ 实体 VLAN 300"
    assert not entity.checkState(0) == Qt.CheckState.Checked, "the row must still start unchecked"
    chip = window.staged_tree.itemWidget(entity, 1)
    assert chip is not None and chip.text() == "§备注" and chip.isEnabled()

    assert _field(window, "分类").child(0).text(0) == "+ 分类 待定分类"
    assert _field(window, "新分类").child(0).text(0) == "+ 分类 新类"
    tag = _field(window, "标签").child(0)
    assert tag.text(0) == "+ 待审标签" and tag.text(2) == "0.75"
    assert _field(window, "摘要").child(0).text(0) == "+ 待审摘要"
    assert _field(window, "主题").child(0).text(0) == "+ 待审主题"
    content = _field(window, "正文补充").child(0)
    assert content.text(0).startswith("~ 提案 #"), "content keeps the existing diff-style row"


def test_staged_source_chip_opens_the_document_without_closing_the_review(corpus, window) -> None:
    app = _qapp()
    _open_staged(window, app)
    entity = _field(window, "实体").child(0)
    chip = window.staged_tree.itemWidget(entity, 1)
    assert chip is not None

    before = window.preview.textCursor().position()
    chip.click()
    assert _wait(app, lambda: (window._current_document or {}).get("id") == corpus.target.id)
    assert _wait(app, lambda: "备注" in window.preview.textCursor().block().text())
    assert window.preview.textCursor().position() != before
    assert window.staged_dialog.isVisible(), "the review must stay open while the preview moves"


def test_staged_review_has_no_auto_accept_control(window) -> None:
    app = _qapp()
    _open_staged(window, app)
    buttons = [button.text() for button in window.staged_dialog.findChildren(QPushButton)]
    assert buttons
    assert not any("自动" in text or "auto" in text.lower() for text in buttons), buttons
    assert not any("全部接受" in text or "一律" in text for text in buttons), buttons
    assert window.staged_dialog.findChildren(QCheckBox) == [], (
        "checkboxes live in the tree items; a standalone one would be an accept-all switch"
    )


def test_a_stale_staged_target_shows_a_muted_source_chip(corpus, window) -> None:
    from knowledge_base.ui.panels import STRUCTURED_STALE

    app = _qapp()
    _open_staged(window, app)
    payload = dict(window._staged_payload)
    items = [dict(item) for item in payload.get("items") or []]
    assert items
    items[0]["state"] = "stale"
    items[0]["state_label"] = "已过期"
    payload["items"] = items
    payload["groups"] = [
        {
            "document_id": items[0]["document_id"],
            "title": items[0].get("document_title") or "",
            "rel_path": items[0].get("rel_path") or "",
            "fields": [
                {"kind": items[0]["kind"], "kind_label": items[0].get("kind_label"), "items": [items[0]]}
            ],
        }
    ]
    window._render_staged(payload)
    _pump(app, 0.05)
    row = window.staged_tree.topLevelItem(0).child(0).child(0)
    chip = window.staged_tree.itemWidget(row, 1)
    assert chip is not None
    assert chip.text() == STRUCTURED_STALE
    assert not chip.isEnabled()


if __name__ == "__main__":
    # ``_bootstrap/run-verified.ps1`` executes a script, not a pytest command line.
    raise SystemExit(
        pytest.main([str(Path(__file__).resolve()), "-q", "--no-header", "-p", "no:cacheprovider"])
    )
