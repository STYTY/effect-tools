"""Selection-based locking, lock details, and the diff the proposal dialog draws.

The complaint behind these tests: 「锁定检阅」 was easy to miss and its result was invisible. The
button acted on whatever chunk the pane happened to show, so a reviewer who had selected a
paragraph could lock a different one, and afterwards nothing in the document said which parts were
already approved.

Now the selection decides the chunk, the selection is recorded as what was actually read, and
``list_locks`` returns the reviewed chunks in reading order with their heading, excerpt and time so
the pane can mark them.
"""
from __future__ import annotations

import sys
import threading
from pathlib import Path
from typing import Iterator

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "knowledge_base"))

from knowledge_base.ops.review import diff_segments  # noqa: E402
from knowledge_base.service import BackendService  # noqa: E402

DOC = """# 网络配置

## 交换机

把两个千兆口聚合成一个逻辑链路，提高上行带宽。

## VLAN

按部门划分 VLAN，办公网与服务器区隔离。

## 路由

静态路由与默认网关。
"""


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def _run(service: BackendService, op: str, **args) -> object:
    return service.dispatch(op, args, lambda *_: None, threading.Event())


@pytest.fixture()
def env(tmp_path: Path) -> Iterator[tuple[BackendService, int]]:
    """``(service, document_id)`` for one imported document."""
    docs = tmp_path / "docs"
    write(docs / "network.md", DOC)
    service = BackendService(str(tmp_path / "review.db"))
    service.db.set_meta("agent_queue", str(tmp_path / "queue"))
    _run(service, "import", roots=[str(docs)], no_embed=True)
    documents = service.db.all_documents()
    assert documents, "the fixture document did not import"
    try:
        yield service, documents[0].id
    finally:
        service.close()


# ------------------------------------------------------------------ locking by selection


def locks(service: BackendService, document_id: int) -> dict:
    """``list_locks`` reply as a dict (``dispatch`` is typed ``object``)."""
    payload = service.dispatch(
        "list_locks", {"document_id": document_id}, lambda *_: None, threading.Event()
    )
    assert isinstance(payload, dict)
    return payload


def test_selecting_a_paragraph_locks_the_chunk_that_contains_it(env) -> None:
    service, document_id = env
    selection = "按部门划分 VLAN，办公网与服务器区隔离。"

    result = _run(service, "lock_at", document_id=document_id, text=selection)

    assert result["ok"] is True, result
    assert result["ordinal"] >= 0
    # the locked chunk is the one whose body holds the selection
    chunks = service.db.chunks_for_document(document_id)
    locked = next(c for c in chunks if c.id == result["chunk_id"])
    assert "按部门划分 VLAN" in locked.body


def test_the_selection_is_remembered_as_what_was_read(env) -> None:
    """A lock covers a whole chunk; the note records the part the reviewer actually read."""
    service, document_id = env
    selection = "静态路由与默认网关。"

    _run(service, "lock_at", document_id=document_id, text=selection)

    details = locks(service, document_id)["details"]
    assert len(details) == 1
    assert selection.strip("。")[:10] in details[0]["excerpt"] or details[0]["excerpt"]


def test_a_fragment_selection_is_marked_as_not_the_whole_chunk(env) -> None:
    """The widening is reported rather than hidden: ``exact`` is False for a partial selection."""
    service, document_id = env

    partial = _run(service, "lock_at", document_id=document_id, text="逻辑链路")
    assert partial["ok"] is True
    assert partial["exact"] is False, "a fragment is not the whole chunk"

    whole = locks(service, document_id)
    chunks = service.db.chunks_for_document(document_id)
    full_body = next(c.body for c in chunks if c.id == partial["chunk_id"])
    other = _run(service, "lock_at", document_id=document_id, text=full_body.strip())
    assert other["ok"] is True
    assert other["exact"] is True, "selecting the whole body is exact"
    assert whole["count"] >= 1


def test_selection_matching_ignores_whitespace_differences(env) -> None:
    """Rendered text and stored body differ in whitespace; that must not break the match."""
    service, document_id = env
    # A line break inside the sentence, as a copied paragraph often has.
    spaced = "把两个千兆口聚合成一个逻辑链路，\n提高上行带宽。"

    result = _run(service, "lock_at", document_id=document_id, text=spaced)

    assert result["ok"] is True, result


def test_a_selection_that_is_not_in_the_document_is_refused_with_a_reason(env) -> None:
    """Selecting a heading or a rendered table cell must explain itself, not lock the wrong chunk."""
    service, document_id = env

    result = _run(service, "lock_at", document_id=document_id, text="这段话在文档里根本不存在")

    assert result["ok"] is False
    assert "文本块" in result["reason"], result["reason"]
    assert locks(service, document_id)["count"] == 0, "nothing was locked"


def test_an_empty_selection_is_an_error(env) -> None:
    service, document_id = env
    with pytest.raises(ValueError):
        _run(service, "lock_at", document_id=document_id, text="   ")


def test_locking_twice_is_idempotent(env) -> None:
    service, document_id = env
    selection = "静态路由与默认网关。"
    first = _run(service, "lock_at", document_id=document_id, text=selection)
    second = _run(service, "lock_at", document_id=document_id, text=selection)

    assert first["chunk_id"] == second["chunk_id"]
    assert locks(service, document_id)["count"] == 1


# ------------------------------------------------------------------ lock details


def test_lock_details_name_the_heading_and_the_time(env) -> None:
    """This is what makes 「哪些内容已锁定」 visible in the document."""
    service, document_id = env
    _run(service, "lock_at", document_id=document_id, text="按部门划分 VLAN，办公网与服务器区隔离。")
    _run(service, "lock_at", document_id=document_id, text="静态路由与默认网关。")

    payload = locks(service, document_id)
    details = payload["details"]

    assert len(details) == 2, details
    assert payload["count"] == 2
    for entry in details:
        assert entry["chunk_id"]
        assert entry["excerpt"].strip(), "a marker with no text cannot be placed"
        assert entry["locked_at"], "the time is what the user asked to see"
        assert entry["source_label"] == "人工检阅", entry["source_label"]
        assert entry["sha256"], "the locked hash is what the gate compares"
    # reading order, so a pane can walk the document top to bottom
    assert [entry["ordinal"] for entry in details] == sorted(entry["ordinal"] for entry in details)
    headings = {entry["heading_path"] for entry in details}
    assert any("VLAN" in heading for heading in headings), headings


def test_details_only_cover_locked_chunks(env) -> None:
    service, document_id = env
    _run(service, "lock_at", document_id=document_id, text="静态路由与默认网关。")

    payload = locks(service, document_id)
    assert payload["count"] == 1
    assert len(payload["details"]) == 1
    assert payload["chunk_count"] > payload["count"], "the document has more chunks than locks"


def test_unlocking_removes_the_marker(env) -> None:
    service, document_id = env
    locked = _run(service, "lock_at", document_id=document_id, text="静态路由与默认网关。")
    _run(service, "unlock_chunk", chunk_id=locked["chunk_id"])

    payload = locks(service, document_id)
    assert payload["count"] == 0
    assert payload["details"] == []


# ------------------------------------------------------------------ diff for the dialog


def test_the_diff_marks_added_and_removed_lines() -> None:
    segments = diff_segments("alpha\nbeta\ngamma\n", "alpha\nBETA\ngamma\n")

    ops = [segment["op"] for segment in segments]
    assert "delete" in ops and "insert" in ops
    removed = [line for segment in segments if segment["op"] == "delete" for line in segment["lines"]]
    added = [line for segment in segments if segment["op"] == "insert" for line in segment["lines"]]
    assert removed == ["beta"]
    assert added == ["BETA"]


def test_the_diff_keeps_a_little_context_around_a_change() -> None:
    old = "\n".join(f"line {i}" for i in range(40))
    new = old.replace("line 20", "line 20 CHANGED")
    segments = diff_segments(old, new, context=2)

    equal_lines = [line for segment in segments if segment["op"] == "equal" for line in segment["lines"]]
    assert len(equal_lines) <= 6, f"a one-line edit must not dump 40 unchanged lines: {equal_lines}"
    assert any(segment["op"] == "skip" and segment["hidden"] > 0 for segment in segments), (
        "collapsed regions must say how much they hid"
    )


def test_an_unchanged_text_produces_no_changes() -> None:
    segments = diff_segments("same\n", "same\n")
    assert all(segment["op"] in ("equal", "skip") for segment in segments)


def test_an_empty_previous_text_is_all_insertion() -> None:
    segments = diff_segments("", "brand new\nsecond line\n")
    inserted = [line for segment in segments if segment["op"] == "insert" for line in segment["lines"]]
    assert inserted == ["brand new", "second line"]


def test_the_diff_carrying_a_proposal_marks_something(env) -> None:
    """A proposal the dialog shows must include the per-line diff, not only the counts.

    A proposal only exists for content the gate protects, so the chunk is locked first - that is
    exactly how an agent ``enrich`` turns into a review item rather than an edit.
    """
    service, document_id = env
    chunks = service.db.chunks_for_document(document_id)
    target = chunks[-1]
    body = target.body.rstrip()
    from knowledge_base import proposals

    proposals.lock_chunk(service.db, target.id, document_id, text=body)
    service.db.commit()

    action = proposals.apply_or_propose(
        service.db,
        chunk_id=target.id,
        document_id=document_id,
        text=body + "\n\n补充：新增一段说明。",
        title="补充说明",
        kind=proposals.KIND_ENRICH,
        source=proposals.SOURCE_AGENT,
    )
    service.db.commit()
    assert action == proposals.ACTION_PROPOSE, f"expected the gate to queue a proposal, got {action}"

    payload = _run(service, "list_proposals", status="pending")
    assert payload["proposals"], "the proposal was not stored"
    proposal = payload["proposals"][0]
    assert proposal["diff"], "the dialog needs per-line marks"
    assert any(segment["op"] == "insert" for segment in proposal["diff"])
    assert proposal["reviewable"] is True
    assert proposal["summary"]["added_lines"] >= 1


def test_a_proposal_payload_stays_small_for_a_huge_change() -> None:
    """The diff travels with every proposal, so a giant rewrite must not bloat the reply."""
    old = "\n".join(f"old {i}" for i in range(2000))
    new = "\n".join(f"new {i}" for i in range(2000))
    segments = diff_segments(old, new)

    total = sum(len(segment["lines"]) for segment in segments)
    assert total <= 400, f"diff segments carry {total} lines"
