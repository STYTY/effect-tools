"""End-to-end tests for the review gate: sync, the service operations and the agent inbox.

The unit tests in ``test_knowledge_base_proposals.py`` cover the mechanism on its own. These cover
the wiring, which is where the feature actually lives: the incremental sync must route a changed
body through the gate, the service operations must be the only way the window touches a proposal,
and an agent's ``enrich`` output must land in the queue instead of in a chunk body.

Every assertion about "the content did not change" reads ``chunks.body`` directly through SQL
rather than through an API that could itself be the thing that is broken.
"""

from __future__ import annotations

import json
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "knowledge_base"))

from knowledge_base import proposals  # noqa: E402
from knowledge_base.service import BackendService  # noqa: E402

DOC = """---
title: 审阅门控
tags: [kb]
---

# 审阅门控

## 第一段

这一段是普通正文，用来验证未锁定文本块的写入路径保持原样。

## 第二段

这一段会被锁定，随后源文件里的对应段落会被改写。

## 第三段

第三段保持不动，用来证明增量导入没有整篇重建。
"""

#: The rewritten second paragraph. Shorter than the original on purpose: a same-length edit can be
#: hidden from the size+mtime fast path, which is a known way for this kind of test to flake.
EDITED_SECOND = "这一段在源文件里被改写成了完全不同的内容。"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _service(tmp_path: Path) -> BackendService:
    service = BackendService(str(tmp_path / "review.db"))
    _write(tmp_path / "docs" / "gate.md", DOC)
    service.dispatch(
        "import", {"roots": [str(tmp_path / "docs")], "no_embed": True}, lambda *_: None, threading.Event()
    )
    return service


def _document(service: BackendService):
    documents = service.db.all_documents()
    assert documents, "the corpus must have been imported"
    return documents[0]


def _chunk(service: BackendService, document_id: int, *, contains: str):
    for chunk in service.db.chunks_for_document(document_id):
        if contains in chunk.body:
            return chunk
    raise AssertionError(f"no chunk of document {document_id} contains {contains!r}")


def _body(service: BackendService, chunk_id: int) -> str:
    """The stored body, straight from the table - not through any helper that could lie."""
    rows = service.db.query("SELECT body FROM chunks WHERE id = ?", (int(chunk_id),))
    return str(rows[0]["body"]) if rows else ""


def _lock(service: BackendService, chunk_id: int) -> list:
    return service.db.query(
        "SELECT content_sha256 FROM content_locks WHERE chunk_id = ?", (int(chunk_id),)
    )


def _pending(service: BackendService) -> list[dict]:
    return service.dispatch("list_proposals", {}, lambda *_: None, threading.Event())["proposals"]


# ------------------------------------------------------------------------ the gate


def test_unlocked_chunk_is_written_exactly_as_before(tmp_path: Path) -> None:
    """No lock means the incremental path is untouched: the edit is written, no proposal appears."""
    service = _service(tmp_path)
    try:
        document = _document(service)
        target = _chunk(service, document.id, contains="普通正文")
        assert not _lock(service, target.id)

        _write(tmp_path / "docs" / "gate.md", DOC.replace("这一段是普通正文", "这一段换了写法但仍未被锁定"))
        result = service.dispatch(
            "import", {"roots": [str(tmp_path / "docs")], "no_embed": True}, lambda *_: None, threading.Event()
        )

        assert result["totals"]["updated"] == 1
        assert result["totals"]["proposed"] == 0
        assert _pending(service) == []
        bodies = [chunk.body for chunk in service.db.chunks_for_document(document.id)]
        assert any("换了写法" in body for body in bodies), "an unlocked change must reach the database"
    finally:
        service.close()


def test_locked_chunk_with_identical_text_is_skipped(tmp_path: Path) -> None:
    """Same hash as the approved version: nothing to write and nothing to review."""
    service = _service(tmp_path)
    try:
        document = _document(service)
        target = _chunk(service, document.id, contains="会被锁定")
        service.dispatch(
            "lock_chunk", {"chunk_id": target.id, "document_id": document.id}, lambda *_: None, threading.Event()
        )

        # Touch the file without changing the approved paragraph, so the document is re-parsed
        # (the size changes) while that paragraph's hash stays exactly the same.
        _write(tmp_path / "docs" / "gate.md", DOC + "\n新增的一小段，与已锁定内容无关。\n")
        result = service.dispatch(
            "import",
            {"roots": [str(tmp_path / "docs")], "no_embed": True},
            lambda *_: None,
            threading.Event(),
        )

        assert result["totals"]["proposed"] == 0
        assert _pending(service) == []
        assert _body(service, target.id) == target.body
    finally:
        service.close()


def test_locked_chunk_with_different_text_becomes_a_proposal_and_is_not_written(tmp_path: Path) -> None:
    """The point of the feature: the stored body keeps the approved version."""
    service = _service(tmp_path)
    try:
        document = _document(service)
        target = _chunk(service, document.id, contains="会被锁定")
        service.dispatch(
            "lock_chunk", {"chunk_id": target.id, "document_id": document.id}, lambda *_: None, threading.Event()
        )
        approved_sha = _lock(service, target.id)[0]["content_sha256"]

        edited = DOC.replace("这一段会被锁定，随后源文件里的对应段落会被改写。", EDITED_SECOND)
        _write(tmp_path / "docs" / "gate.md", edited)
        result = service.dispatch(
            "import", {"roots": [str(tmp_path / "docs")], "no_embed": True}, lambda *_: None, threading.Event()
        )

        assert result["totals"]["proposed"] == 1, result["summary"]
        pending = _pending(service)
        assert len(pending) == 1
        assert pending[0]["kind"] == proposals.KIND_IMPORT
        assert pending[0]["source"] == proposals.SOURCE_SYNC
        assert pending[0]["previous_text"] == target.body
        assert EDITED_SECOND in pending[0]["proposed_text"]
        assert pending[0]["summary"]["added_lines"] >= 1

        # The stored body is byte-for-byte the approved one, and the lock still names its hash.
        assert _body(service, target.id) == target.body, "a proposed change must not be written"
        assert _lock(service, target.id)[0]["content_sha256"] == approved_sha
    finally:
        service.close()


# ------------------------------------------------------- accept / reject through the service


def test_accepting_through_the_service_applies_relocks_and_reindexes(tmp_path: Path) -> None:
    service = _service(tmp_path)
    try:
        document = _document(service)
        target = _chunk(service, document.id, contains="会被锁定")
        service.dispatch(
            "lock_chunk", {"chunk_id": target.id, "document_id": document.id}, lambda *_: None, threading.Event()
        )
        _write(
            tmp_path / "docs" / "gate.md",
            DOC.replace("这一段会被锁定，随后源文件里的对应段落会被改写。", EDITED_SECOND),
        )
        service.dispatch(
            "import", {"roots": [str(tmp_path / "docs")], "no_embed": True}, lambda *_: None, threading.Event()
        )
        pending = _pending(service)
        assert len(pending) == 1

        accepted = service.dispatch(
            "accept_proposals", {"ids": [pending[0]["id"]]}, lambda *_: None, threading.Event()
        )

        assert accepted["applied"] == 1, accepted
        assert accepted["failures"] == []
        assert _body(service, target.id) == EDITED_SECOND, "accepting must write the new text"
        assert _lock(service, target.id)[0]["content_sha256"] == proposals.content_sha(EDITED_SECOND), (
            "accepting must re-lock at the new hash, or the next sync would overwrite it"
        )
        assert _pending(service) == []
        assert accepted["counts"]["accepted"] == 1

        # The full-text index is rebuilt from the bodies, so the approved text is findable.
        found = service.dispatch(
            "search", {"query": "完全不同的内容", "mode": "fts", "limit": 5}, lambda *_: None, threading.Event()
        )
        assert any(hit["chunk_id"] == target.id for hit in found["hits"]), found
    finally:
        service.close()


def test_accepting_makes_the_next_sync_a_no_op(tmp_path: Path) -> None:
    """Re-locking is what stops the next sync from proposing the same edit again."""
    service = _service(tmp_path)
    try:
        document = _document(service)
        target = _chunk(service, document.id, contains="会被锁定")
        service.dispatch(
            "lock_chunk", {"chunk_id": target.id, "document_id": document.id}, lambda *_: None, threading.Event()
        )
        _write(
            tmp_path / "docs" / "gate.md",
            DOC.replace("这一段会被锁定，随后源文件里的对应段落会被改写。", EDITED_SECOND),
        )
        service.dispatch(
            "import", {"roots": [str(tmp_path / "docs")], "no_embed": True}, lambda *_: None, threading.Event()
        )
        service.dispatch("accept_proposals", {"ids": []}, lambda *_: None, threading.Event())

        again = service.dispatch(
            "import", {"roots": [str(tmp_path / "docs")], "no_embed": True}, lambda *_: None, threading.Event()
        )

        assert again["totals"]["proposed"] == 0, "the approved text must not be proposed again"
        assert _pending(service) == []
        assert _body(service, target.id) == EDITED_SECOND
    finally:
        service.close()


def test_rejecting_keeps_the_content_and_does_not_requeue(tmp_path: Path) -> None:
    service = _service(tmp_path)
    try:
        document = _document(service)
        target = _chunk(service, document.id, contains="会被锁定")
        service.dispatch(
            "lock_chunk", {"chunk_id": target.id, "document_id": document.id}, lambda *_: None, threading.Event()
        )
        _write(
            tmp_path / "docs" / "gate.md",
            DOC.replace("这一段会被锁定，随后源文件里的对应段落会被改写。", EDITED_SECOND),
        )
        service.dispatch(
            "import", {"roots": [str(tmp_path / "docs")], "no_embed": True}, lambda *_: None, threading.Event()
        )
        pending = _pending(service)
        assert len(pending) == 1

        rejected = service.dispatch(
            "reject_proposals", {"ids": [pending[0]["id"]]}, lambda *_: None, threading.Event()
        )
        assert rejected["rejected"] == 1
        assert _body(service, target.id) == target.body, "rejecting must leave the content alone"
        assert _pending(service) == []

        # The same source edit, imported again: the rejected proposal must not come back.
        service.dispatch(
            "import", {"roots": [str(tmp_path / "docs")], "no_embed": True}, lambda *_: None, threading.Event()
        )
        assert _pending(service) == [], "a rejected proposal must not be re-queued by another sync"
        assert _body(service, target.id) == target.body
    finally:
        service.close()


# ------------------------------------------------------------------ the agent's enrich


def test_agent_enrich_lands_as_a_proposal_and_creates_a_chunk_on_accept(tmp_path: Path) -> None:
    service = _service(tmp_path)
    try:
        document = _document(service)
        before = len(service.db.chunks_for_document(document.id))
        queue = tmp_path / "queue"
        service.db.set_meta("agent_queue", str(queue))
        export = service.dispatch("export_agent_tasks", {"batch": 10}, lambda *_: None, threading.Event())
        task = export["tasks"][0]
        Path(task["output"]).write_text(
            json.dumps(
                {
                    "documents": [
                        {
                            "id": document.id,
                            "summary": "一句话摘要",
                            "enrich": [{"title": "补充说明", "text": "智能体建议补充的正文内容。"}],
                        }
                    ]
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        collected = service.dispatch("collect_agent_results", {}, lambda *_: None, threading.Event())

        assert collected["proposals"] == 1, collected
        pending = _pending(service)
        assert len(pending) == 1
        assert pending[0]["kind"] == proposals.KIND_ENRICH
        assert pending[0]["source"] == proposals.SOURCE_AGENT
        assert pending[0]["chunk_id"] is None
        assert "智能体建议补充" in pending[0]["proposed_text"]
        assert len(service.db.chunks_for_document(document.id)) == before, (
            "an enrichment proposal must not write content by itself"
        )

        accepted = service.dispatch("accept_proposals", {"ids": []}, lambda *_: None, threading.Event())
        assert accepted["applied"] == 1
        assert accepted["created_chunks"] == 1

        after = service.db.chunks_for_document(document.id)
        assert len(after) == before + 1, "acceptance is what creates the chunk"
        new_chunk = after[-1]
        assert "智能体建议补充的正文内容。" in new_chunk.body
        assert _lock(service, new_chunk.id), "the accepted addition is locked like any approved content"
    finally:
        service.close()


def test_proposal_counts_track_each_status(tmp_path: Path) -> None:
    service = _service(tmp_path)
    try:
        document = _document(service)
        target = _chunk(service, document.id, contains="会被锁定")
        service.dispatch(
            "lock_chunk", {"chunk_id": target.id, "document_id": document.id}, lambda *_: None, threading.Event()
        )
        assert service.dispatch("proposal_counts", {}, lambda *_: None, threading.Event())["counts"]["pending"] == 0

        _write(
            tmp_path / "docs" / "gate.md",
            DOC.replace("这一段会被锁定，随后源文件里的对应段落会被改写。", EDITED_SECOND),
        )
        service.dispatch(
            "import", {"roots": [str(tmp_path / "docs")], "no_embed": True}, lambda *_: None, threading.Event()
        )
        counts = service.dispatch("proposal_counts", {}, lambda *_: None, threading.Event())["counts"]
        assert counts["pending"] == 1

        first = _pending(service)[0]["id"]
        # A second import of the same edited file: the queue must not grow, because the same
        # proposal (same chunk, same hash) is already known.
        service.dispatch(
            "import", {"roots": [str(tmp_path / "docs")], "no_embed": True}, lambda *_: None, threading.Event()
        )
        assert service.dispatch("proposal_counts", {}, lambda *_: None, threading.Event())["counts"]["pending"] == 1

        service.dispatch("reject_proposals", {"ids": [first]}, lambda *_: None, threading.Event())
        counts = service.dispatch("proposal_counts", {}, lambda *_: None, threading.Event())["counts"]
        assert counts["pending"] == 0
        assert counts["rejected"] == 1
    finally:
        service.close()


# --------------------------------------------------------------------------- locks


def test_lock_and_unlock_are_reported_by_the_service(tmp_path: Path) -> None:
    service = _service(tmp_path)
    try:
        document = _document(service)
        target = _chunk(service, document.id, contains="普通正文")

        locked = service.dispatch(
            "lock_chunk", {"chunk_id": target.id, "document_id": document.id}, lambda *_: None, threading.Event()
        )
        assert locked["ok"] is True
        locks = service.dispatch(
            "list_locks", {"document_id": document.id}, lambda *_: None, threading.Event()
        )
        assert [entry["chunk_id"] for entry in locks["locks"]] == [target.id]

        detail = service.dispatch(
            "document_detail", {"document_id": document.id}, lambda *_: None, threading.Event()
        )
        assert detail["locked_count"] == 1, "the preview pane reads the lock count from here"

        service.dispatch("unlock_chunk", {"chunk_id": target.id}, lambda *_: None, threading.Event())
        assert _lock(service, target.id) == []
        assert service.dispatch("list_locks", {"document_id": document.id}, lambda *_: None, threading.Event())["count"] == 0
    finally:
        service.close()


def test_locking_a_missing_chunk_is_reported_not_raised(tmp_path: Path) -> None:
    service = _service(tmp_path)
    try:
        result = service.dispatch(
            "lock_chunk", {"chunk_id": 999999, "document_id": 1}, lambda *_: None, threading.Event()
        )
        assert result["ok"] is False and result["reason"]
    finally:
        service.close()
