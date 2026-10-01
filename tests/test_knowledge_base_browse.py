"""Tests for browsing: document lists, tags, sorting and the recently-viewed list.

These run the backend service in-process (no worker) because they check the data the front end
browses with, not the process boundary - that is covered by test_knowledge_base_split.py.
"""

from __future__ import annotations

import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "knowledge_base"))

from knowledge_base.service import BackendService  # noqa: E402

DOC = """---
title: {title}
tags: [{tags}]
---

# {title}

{body}

## 小节

更多内容。
"""


def _make_corpus(root: Path, count: int = 6) -> None:
    root.mkdir(parents=True, exist_ok=True)
    for index in range(count):
        tag = "alpha" if index % 2 == 0 else "beta"
        (root / f"doc-{index:02d}.md").write_text(
            DOC.format(title=f"文档 {index:02d}", tags=tag, body="正文内容" * (index + 1)),
            encoding="utf-8",
        )


def _service(tmp_path: Path, corpus: Path) -> BackendService:
    service = BackendService(str(tmp_path / "browse.db"))
    # no_embed keeps these tests about browsing: they neither need nor want the model.
    service.dispatch(
        "import", {"roots": [str(corpus)], "no_embed": True}, lambda *_: None, threading.Event()
    )
    return service


def test_browse_lists_every_document(tmp_path: Path) -> None:
    corpus = tmp_path / "docs"
    _make_corpus(corpus)
    service = _service(tmp_path, corpus)
    try:
        payload = service.dispatch("browse_documents", {}, lambda *_: None, threading.Event())
        assert payload["total"] == 6
        assert len(payload["documents"]) == 6
        first = payload["documents"][0]
        for key in ("id", "abs_path", "rel_path", "title", "chunk_count", "mtime_ns", "tags"):
            assert key in first
    finally:
        service.close()


def test_browse_sort_orders(tmp_path: Path) -> None:
    corpus = tmp_path / "docs"
    _make_corpus(corpus)
    service = _service(tmp_path, corpus)
    try:
        by_title = service.dispatch(
            "browse_documents", {"sort": "title"}, lambda *_: None, threading.Event()
        )
        titles = [item["title"] for item in by_title["documents"]]
        assert titles == sorted(titles)

        by_chunks = service.dispatch(
            "browse_documents", {"sort": "chunks"}, lambda *_: None, threading.Event()
        )
        counts = [item["chunk_count"] for item in by_chunks["documents"]]
        assert counts == sorted(counts, reverse=True)
    finally:
        service.close()


def test_browse_filters_by_tag(tmp_path: Path) -> None:
    corpus = tmp_path / "docs"
    _make_corpus(corpus)
    service = _service(tmp_path, corpus)
    try:
        tags = service.dispatch("browse_tags", {}, lambda *_: None, threading.Event())
        assert {entry["tag"] for entry in tags} == {"alpha", "beta"}
        assert all(entry["count"] == 3 for entry in tags)

        only_alpha = service.dispatch(
            "browse_documents", {"tag": "alpha"}, lambda *_: None, threading.Event()
        )
        assert only_alpha["total"] == 3
        assert all("alpha" in item["tags"] for item in only_alpha["documents"])
    finally:
        service.close()


def test_browse_respects_the_collection_scope(tmp_path: Path) -> None:
    corpus = tmp_path / "docs"
    _make_corpus(corpus)
    service = _service(tmp_path, corpus)
    try:
        collections = service.dispatch("list_collections", {}, lambda *_: None, threading.Event())
        source_collection = next(row for row in collections if row["kind"] == "source")

        scoped = service.dispatch(
            "browse_documents", {"collection_id": source_collection["id"]}, lambda *_: None, threading.Event()
        )
        assert scoped["total"] == 6

        empty = service.dispatch("create_collection", {"name": "空分类"}, lambda *_: None, threading.Event())
        nothing = service.dispatch(
            "browse_documents", {"collection_id": empty["id"]}, lambda *_: None, threading.Event()
        )
        assert nothing["documents"] == []
        assert nothing["total"] == 0
    finally:
        service.close()


def test_recently_viewed_round_trip(tmp_path: Path) -> None:
    corpus = tmp_path / "docs"
    _make_corpus(corpus)
    service = _service(tmp_path, corpus)
    try:
        listed = service.dispatch("browse_documents", {}, lambda *_: None, threading.Event())
        ids = [item["id"] for item in listed["documents"]]

        for document_id in ids[:3]:
            service.dispatch("mark_viewed", {"document_id": document_id}, lambda *_: None, threading.Event())

        recent = service.dispatch("recent_documents", {}, lambda *_: None, threading.Event())
        assert [item["id"] for item in recent["documents"]] == [ids[2], ids[1], ids[0]]

        # Re-viewing an old document must move it to the front, not duplicate it.
        service.dispatch("mark_viewed", {"document_id": ids[0]}, lambda *_: None, threading.Event())
        again = service.dispatch("recent_documents", {}, lambda *_: None, threading.Event())
        assert [item["id"] for item in again["documents"]] == [ids[0], ids[2], ids[1]]
    finally:
        service.close()


def test_recent_list_survives_a_reopen(tmp_path: Path) -> None:
    corpus = tmp_path / "docs"
    _make_corpus(corpus)
    service = _service(tmp_path, corpus)
    try:
        listed = service.dispatch("browse_documents", {}, lambda *_: None, threading.Event())
        document_id = listed["documents"][0]["id"]
        service.dispatch("mark_viewed", {"document_id": document_id}, lambda *_: None, threading.Event())
    finally:
        service.close()

    reopened = BackendService(str(tmp_path / "browse.db"))
    try:
        recent = reopened.dispatch("recent_documents", {}, lambda *_: None, threading.Event())
        assert [item["id"] for item in recent["documents"]] == [document_id]
    finally:
        reopened.close()


def test_browse_total_is_reported_for_paging(tmp_path: Path) -> None:
    corpus = tmp_path / "docs"
    _make_corpus(corpus, count=10)
    service = _service(tmp_path, corpus)
    try:
        page = service.dispatch(
            "browse_documents", {"limit": 4, "offset": 0}, lambda *_: None, threading.Event()
        )
        assert len(page["documents"]) == 4
        assert page["total"] == 10, "the total must reflect the whole scope, not the page"
    finally:
        service.close()
