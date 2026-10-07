"""Tests for review-gated content changes.

The guarantee under test is narrow and important: **once the user has approved a piece of
content, nothing overwrites it silently** - not an incremental sync, not another agent run. The
change has to come back as a proposal.
"""

from __future__ import annotations

import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "knowledge_base"))

from knowledge_base import proposals  # noqa: E402
from knowledge_base.service import BackendService  # noqa: E402

DOC = """---
title: {title}
tags: [alpha]
---

# {title}

第一段正文，版本 v1.0.0。

第二段正文，用来做锁定实验。
"""


def _service(tmp_path: Path, count: int = 2) -> tuple[BackendService, list[int]]:
    corpus = tmp_path / "docs"
    corpus.mkdir(parents=True, exist_ok=True)
    for index in range(count):
        (corpus / f"doc-{index}.md").write_text(DOC.format(title=f"文档 {index}"), encoding="utf-8")
    service = BackendService(str(tmp_path / "proposals.db"))
    service.dispatch(
        "import", {"roots": [str(corpus)], "no_embed": True}, lambda *_: None, threading.Event()
    )
    documents = [row.id for row in service.db.all_documents()]
    return service, documents


def _first_chunk(db, document_id: int):
    return db.chunks_for_document(document_id)[0]


# ------------------------------------------------------------------ pure decisions


def test_decide_writes_when_nothing_is_locked() -> None:
    assert proposals.decide(locked_sha=None, new_text="任意内容") == proposals.ACTION_WRITE


def test_decide_skips_identical_content() -> None:
    text = "已经批准的内容"
    assert proposals.decide(locked_sha=proposals.content_sha(text), new_text=text) == proposals.ACTION_SKIP


def test_decide_proposes_when_locked_content_would_change() -> None:
    assert (
        proposals.decide(locked_sha=proposals.content_sha("旧内容"), new_text="新内容")
        == proposals.ACTION_PROPOSE
    )


def test_summarize_change_counts_lines() -> None:
    summary = proposals.summarize_change("a\nb\nc", "a\nB\nc\nd")
    assert summary["added_lines"] == 2
    assert summary["removed_lines"] == 1
    assert summary["preview"].startswith("B")


def test_normalize_enrichment_accepts_both_shapes() -> None:
    entries = proposals.normalize_enrichment([{"title": "示例", "text": "代码"}, "纯文本", {"text": ""}])
    assert len(entries) == 2
    assert entries[0]["title"] == "示例"
    assert entries[1]["title"] == "补充说明"


# ------------------------------------------------------------------ the review gate


def test_unlocked_content_is_written_directly(tmp_path: Path) -> None:
    service, documents = _service(tmp_path)
    try:
        chunk = _first_chunk(service.db, documents[0])
        action = proposals.apply_or_propose(service.db, chunk.id, documents[0], "新的正文")
        assert action == proposals.ACTION_WRITE
        assert proposals.proposal_counts(service.db)["pending"] == 0, "no lock means no proposal"
    finally:
        service.close()


def test_locked_content_is_not_overwritten(tmp_path: Path) -> None:
    """The core guarantee."""
    service, documents = _service(tmp_path)
    try:
        chunk = _first_chunk(service.db, documents[0])
        original = chunk.body
        proposals.lock_chunk(service.db, chunk.id, documents[0], text=original)

        action = proposals.apply_or_propose(
            service.db, chunk.id, documents[0], "增量同步想改成的样子", source=proposals.SOURCE_SYNC
        )

        assert action == proposals.ACTION_PROPOSE
        still = _first_chunk(service.db, documents[0])
        assert still.body == original, "the stored content must be untouched"
        pending = proposals.list_proposals(service.db)
        assert len(pending) == 1
        assert pending[0]["proposed_text"] == "增量同步想改成的样子"
        assert pending[0]["previous_text"] == original
        assert pending[0]["kind"] == proposals.KIND_IMPORT
    finally:
        service.close()


def test_locked_but_unchanged_content_is_skipped(tmp_path: Path) -> None:
    service, documents = _service(tmp_path)
    try:
        chunk = _first_chunk(service.db, documents[0])
        proposals.lock_chunk(service.db, chunk.id, documents[0], text=chunk.body)
        action = proposals.apply_or_propose(service.db, chunk.id, documents[0], chunk.body)
        assert action == proposals.ACTION_SKIP
        assert proposals.proposal_counts(service.db)["pending"] == 0
    finally:
        service.close()


def test_the_same_proposal_is_not_queued_twice(tmp_path: Path) -> None:
    service, documents = _service(tmp_path)
    try:
        chunk = _first_chunk(service.db, documents[0])
        proposals.lock_chunk(service.db, chunk.id, documents[0], text=chunk.body)
        for _attempt in range(3):
            proposals.apply_or_propose(service.db, chunk.id, documents[0], "重复的提案内容")
        assert proposals.proposal_counts(service.db)["pending"] == 1, "absorbing twice must be a no-op"
    finally:
        service.close()


def test_accept_applies_the_change_and_relocks(tmp_path: Path) -> None:
    service, documents = _service(tmp_path)
    try:
        chunk = _first_chunk(service.db, documents[0])
        proposals.lock_chunk(service.db, chunk.id, documents[0], text=chunk.body)
        proposals.apply_or_propose(service.db, chunk.id, documents[0], "用户批准的新正文")
        proposal = proposals.list_proposals(service.db)[0]

        result = proposals.accept(service.db, proposal["id"])

        assert result["applied"] is True
        assert _first_chunk(service.db, documents[0]).body == "用户批准的新正文"
        assert proposals.locked_sha(service.db, chunk.id) == proposals.content_sha("用户批准的新正文")
        assert proposals.proposal_counts(service.db)["pending"] == 0

        # Re-locked at the new hash: the next sync of the same text is a skip, not another proposal.
        assert (
            proposals.apply_or_propose(service.db, chunk.id, documents[0], "用户批准的新正文")
            == proposals.ACTION_SKIP
        )
        # ... and a *different* text is proposed again rather than written.
        assert (
            proposals.apply_or_propose(service.db, chunk.id, documents[0], "又一次改动")
            == proposals.ACTION_PROPOSE
        )
    finally:
        service.close()


def test_reject_keeps_the_content_and_does_not_requeue(tmp_path: Path) -> None:
    service, documents = _service(tmp_path)
    try:
        chunk = _first_chunk(service.db, documents[0])
        original = chunk.body
        proposals.lock_chunk(service.db, chunk.id, documents[0], text=original)
        proposals.apply_or_propose(service.db, chunk.id, documents[0], "不想要的改动")
        proposal = proposals.list_proposals(service.db)[0]

        proposals.reject(service.db, proposal["id"])
        assert _first_chunk(service.db, documents[0]).body == original
        assert proposals.proposal_counts(service.db)["rejected"] == 1

        # The agent running again must not resurrect the rejected change.
        proposals.apply_or_propose(service.db, chunk.id, documents[0], "不想要的改动")
        assert proposals.proposal_counts(service.db)["pending"] == 0
    finally:
        service.close()


def test_agent_enrichment_without_a_target_chunk_creates_one(tmp_path: Path) -> None:
    service, documents = _service(tmp_path)
    try:
        before = len(service.db.chunks_for_document(documents[0]))
        proposals.add_proposal(
            service.db,
            document_id=documents[0],
            chunk_id=None,
            text="agent 补充的说明与示例",
            kind=proposals.KIND_ENRICH,
            source=proposals.SOURCE_AGENT,
            title="补充说明",
        )
        proposal = proposals.list_proposals(service.db)[0]
        result = proposals.accept(service.db, proposal["id"])

        assert result["created_chunk"] is True
        chunks = service.db.chunks_for_document(documents[0])
        assert len(chunks) == before + 1
        assert any("agent 补充的说明与示例" in (chunk.body or "") for chunk in chunks)
        assert proposals.locked_sha(service.db, result["chunk_id"]) is not None
    finally:
        service.close()


def test_accept_many_reports_failures(tmp_path: Path) -> None:
    service, documents = _service(tmp_path)
    try:
        chunk = _first_chunk(service.db, documents[0])
        proposals.lock_chunk(service.db, chunk.id, documents[0], text=chunk.body)
        proposals.apply_or_propose(service.db, chunk.id, documents[0], "提案一")
        proposals.apply_or_propose(service.db, chunk.id, documents[0], "提案二")
        ids = [row["id"] for row in proposals.list_proposals(service.db)]

        result = proposals.accept_many(service.db, [*ids, 999999])

        assert result["applied"] == 2
        assert result["failures"], "an unknown id must be reported, not ignored silently"
    finally:
        service.close()


def test_locks_are_listed_per_document(tmp_path: Path) -> None:
    service, documents = _service(tmp_path)
    try:
        for document_id in documents:
            chunk = _first_chunk(service.db, document_id)
            proposals.lock_chunk(service.db, chunk.id, document_id, text=chunk.body)
        assert len(proposals.locks_for_document(service.db, documents[0])) == 1
        assert proposals.unlock_chunk(service.db, _first_chunk(service.db, documents[0]).id) > 0
        assert proposals.locks_for_document(service.db, documents[0]) == []
    finally:
        service.close()
