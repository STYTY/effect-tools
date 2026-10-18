"""Citations: an accepted facet keeps the sentence that supports it.

Two sources of truth, in this order:

1. the agent's own ``quoted`` field, read from the result payload at absorption time and stored on
   the staged row (the payload is gone by the time the user accepts);
2. otherwise the surrounding line of the chunk, derived **only** when the facet value actually
   occurs in the chunk body.

If neither exists the citation is written with ``quoted = NULL`` - acceptance must record "no quote
available", never invent a sentence. Rejected items write nothing, so they have no citation.

The end-to-end case at the bottom runs the model-free path on ``samples/docs``: import, analyse,
export a task package, write a stub result, absorb (asserting zero live writes), accept and reject,
then inspect the live facet rows and their citations.
"""

from __future__ import annotations

import json
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "knowledge_base"))

from knowledge_base.service import BackendService  # noqa: E402
from knowledge_base.store import Database  # noqa: E402

SAMPLES = ROOT / "samples" / "docs"

BODY = (
    "## 回退方案\n"
    "若升级后 30 分钟内出现路由震荡，执行回退：加载备份配置并重启。\n"
)

QUOTE = "执行回退：加载备份配置并重启"


def _run(service: BackendService, op: str, **args):
    return service.dispatch(op, args, lambda *_: None, threading.Event())


def _service(tmp_path: Path, name: str = "citations.db") -> BackendService:
    db_path = tmp_path / name
    seed = Database(db_path, dim=None)
    seed.set_meta("api_enabled", "0")
    seed.close()
    return BackendService(db_path)


def _insert_document(db: Database, tmp_path: Path, body: str = BODY) -> tuple[int, int]:
    with db._lock:
        db._conn.execute(
            "INSERT INTO documents(source_id, rel_path, abs_path, sha256, title, mtime_ns, size, "
            "front_matter, status, first_seen, last_seen) "
            "VALUES (NULL, 'a.md', ?, 'x', 'a', 0, 1, '{}', 'active', 'now', 'now')",
            (str(tmp_path / "a.md"),),
        )
        document_id = int(db._conn.execute("SELECT last_insert_rowid() AS id").fetchone()["id"])
        db._conn.execute(
            "INSERT INTO chunks(doc_id, ordinal, heading_path, body, sha256, start_line, end_line) "
            "VALUES (?, 1, '回退方案', ?, 'h', 1, 2)",
            (document_id, body),
        )
        chunk_id = int(db._conn.execute("SELECT last_insert_rowid() AS id").fetchone()["id"])
        db._conn.commit()
    return document_id, chunk_id


def _stage_and_accept(
    service: BackendService,
    document_id: int,
    chunk_id: int,
    *,
    kind: str,
    dimension: str,
    value: str,
    quoted: str | None = None,
) -> int:
    """Stage one item, accept it, and return the live facet id."""
    batch = service.db.staged_batch(f"task-{value}")
    kwargs = dict(
        batch_id=batch,
        doc_id=document_id,
        chunk_id=chunk_id,
        kind=kind,
        dimension=dimension,
        value=value,
        quoted=quoted,
    )
    assert service.db.stage_change(**kwargs) == "staged"
    item = _run(service, "staged_changes", states=["pending"])["items"][0]
    assert item["quoted"] == (quoted or ""), "the staged payload keeps its quote for the reviewer"
    accepted = _run(service, "accept_staged_changes", ids=[item["id"]])
    assert accepted["accepted"] == 1, accepted
    rows = service.db.query(
        "SELECT id FROM chunk_facets WHERE chunk_id=? AND dimension=? AND value=?",
        (chunk_id, dimension, value),
    )
    assert len(rows) == 1
    return int(rows[0]["id"])


# ------------------------------------------------------------------- the two quote sources


def test_the_payload_quote_is_stored_with_its_span_on_accept(tmp_path: Path) -> None:
    service = _service(tmp_path)
    try:
        document_id, chunk_id = _insert_document(service.db, tmp_path)
        facet_id = _stage_and_accept(
            service,
            document_id,
            chunk_id,
            kind="tag",
            dimension="tag",
            value="回退",
            quoted=QUOTE,
        )
        citation = service.db.facet_citation(facet_id)
        assert citation is not None
        assert citation["quoted"] == QUOTE
        # The quote really occurs in the chunk, so the offsets address it exactly.
        assert BODY[citation["span_start"]:citation["span_end"]] == QUOTE

        reply = _run(service, "document_facets", document_id=document_id)
        row = next(item for item in reply["facets"] if item["value"] == "回退")
        assert row["source"] == "agent", "the reply must carry the source that labels the score"
        assert row["quoted"] == QUOTE
        assert BODY[row["span_start"]:row["span_end"]] == QUOTE
    finally:
        service.close()


def test_without_a_payload_quote_the_surrounding_line_is_used(tmp_path: Path) -> None:
    service = _service(tmp_path)
    try:
        document_id, chunk_id = _insert_document(service.db, tmp_path)
        facet_id = _stage_and_accept(
            service,
            document_id,
            chunk_id,
            kind="topic",
            dimension="topic",
            value="加载备份配置",
        )
        citation = service.db.facet_citation(facet_id)
        assert citation["quoted"] == "若升级后 30 分钟内出现路由震荡，执行回退：加载备份配置并重启。"
        assert BODY[citation["span_start"]:citation["span_end"]] == citation["quoted"]
    finally:
        service.close()


def test_no_quote_and_no_matching_line_stores_null(tmp_path: Path) -> None:
    """Neither source can produce a sentence: NULL is the honest answer, not a nearby line."""
    service = _service(tmp_path)
    try:
        document_id, chunk_id = _insert_document(service.db, tmp_path)
        facet_id = _stage_and_accept(
            service,
            document_id,
            chunk_id,
            kind="tag",
            dimension="tag",
            value="文档里并不存在的说法",
        )
        citation = service.db.facet_citation(facet_id)
        assert citation is not None, "acceptance still records that no quote was available"
        assert citation["quoted"] is None
        assert citation["span_start"] == -1 and citation["span_end"] == -1

        reply = _run(service, "document_facets", document_id=document_id)
        row = next(item for item in reply["facets"] if item["value"] == "文档里并不存在的说法")
        assert row["quoted"] == ""
        assert row["span_start"] == -1 and row["span_end"] == -1
    finally:
        service.close()


def test_a_payload_quote_not_in_the_chunk_keeps_the_quote_but_no_span(tmp_path: Path) -> None:
    service = _service(tmp_path)
    try:
        document_id, chunk_id = _insert_document(service.db, tmp_path)
        quote = "这句话来自同一篇文档的另一个小节"
        facet_id = _stage_and_accept(
            service,
            document_id,
            chunk_id,
            kind="tag",
            dimension="tag",
            value="跨节引用",
            quoted=quote,
        )
        citation = service.db.facet_citation(facet_id)
        assert citation["quoted"] == quote, "the agent's sentence is still evidence"
        assert citation["span_start"] == -1 and citation["span_end"] == -1, (
            "a span that does not address the chunk body would be a lie"
        )
    finally:
        service.close()


def test_a_rejected_item_writes_no_facet_and_no_citation(tmp_path: Path) -> None:
    service = _service(tmp_path)
    try:
        document_id, chunk_id = _insert_document(service.db, tmp_path)
        batch = service.db.staged_batch("reject-task")
        service.db.stage_change(
            batch_id=batch, doc_id=document_id, chunk_id=chunk_id, kind="tag",
            dimension="tag", value="要拒绝的标签", quoted=QUOTE,
        )
        service.db.stage_change(
            batch_id=batch, doc_id=document_id, chunk_id=chunk_id, kind="tag",
            dimension="tag", value="要接受的标签", quoted=QUOTE,
        )
        pending = _run(service, "staged_changes", states=["pending"])["items"]
        reject_id = next(item["id"] for item in pending if item["value"] == "要拒绝的标签")
        accept_id = next(item["id"] for item in pending if item["value"] == "要接受的标签")

        assert _run(service, "reject_staged_changes", ids=[reject_id])["rejected"] == 1
        accepted = _run(service, "accept_staged_changes", ids=[accept_id])
        assert accepted["accepted"] == 1

        assert service.db.query(
            "SELECT 1 FROM chunk_facets WHERE value = '要拒绝的标签'"
        ) == []
        facets = service.db.query("SELECT id, value FROM chunk_facets")
        assert [row["value"] for row in facets] == ["要接受的标签"]
        citations = service.db.query("SELECT facet_id, quoted FROM facet_citations")
        assert len(citations) == 1
        assert citations[0]["facet_id"] == facets[0]["id"]
        assert citations[0]["quoted"] == QUOTE
    finally:
        service.close()


# --------------------------------------------------------- end to end on the sample corpus


def test_model_free_end_to_end_on_the_sample_corpus(tmp_path: Path) -> None:
    """Import -> analyse -> export -> stub result -> absorb -> accept/reject -> inspect.

    The agent is a JSON file; no model, no network, no live write during absorption. The stub
    carries ``sections`` (chunk_id/topic/labels), document ``tags``, ``entities`` and one ``quoted``
    support sentence. One extra staged item names the ``版本`` alias through the same staging API,
    because an agent payload cannot name an arbitrary facet dimension (``agent.normalize`` only
    emits summary/tag/entity/label/topic) - acceptance is where the canonical dimension must land.
    """
    service = _service(tmp_path, "e2e.db")
    queue = tmp_path / "queue"
    service.db.set_meta("agent_queue", str(queue))
    try:
        imported = _run(service, "import", roots=[str(SAMPLES)], no_embed=True, auto_analyze=False)
        assert imported["totals"]["added"] == 3
        analyzed = _run(service, "analyze", use_agent=False, suggest=False)
        assert analyzed["chunks"] > 0

        _run(service, "create_collection", name="运维")
        documents = service.db.all_documents()
        assert len(documents) == 3
        target = next(d for d in documents if d.rel_path == "网络变更-2026-10-11.md")
        chunks = service.db.chunks_for_document(target.id)
        by_heading = {chunk.heading_path.split(" > ")[-1]: chunk for chunk in chunks}
        rollback = by_heading["回退方案"]
        support = "若升级后 30 分钟内出现路由震荡，执行回退：加载备份配置并重启，预计耗时 12 分钟。"
        assert support in rollback.body, "the stub quote must really support the section"

        task = _run(service, "export_agent_tasks", document_ids=[target.id])["tasks"][0]
        stub = {
            "documents": [
                {
                    "id": target.id,
                    "tags": ["网络变更", "固件升级"],
                    "entities": [{"label": "设备", "value": "CORE-SW-01"}],
                    "sections": [
                        {
                            "chunk_id": rollback.id,
                            "topic": "回退步骤与校验点",
                            "labels": [{"label": "运维", "score": 0.9}],
                            "quoted": support,
                        }
                    ],
                }
            ]
        }
        Path(task["output"]).write_text(json.dumps(stub, ensure_ascii=False), encoding="utf-8")
        collected = _run(service, "collect_agent_results")

        # Absorption is staging only: it reports zero live writes, and there are none.
        assert collected["written"] == 0
        assert collected["staged"] == 5, collected  # 2 tags + 1 entity + 1 topic + 1 label
        assert service.db.query(
            "SELECT COUNT(*) AS n FROM chunk_facets WHERE source = 'agent'"
        )[0]["n"] == 0

        # One aliased dimension through the same staging path (see the docstring).
        batch_id = int(
            service.db.query("SELECT id FROM staged_batches ORDER BY id DESC LIMIT 1")[0]["id"]
        )
        assert service.db.stage_change(
            batch_id=batch_id,
            doc_id=target.id,
            chunk_id=rollback.id,
            kind="entity",
            dimension="版本",
            value="v7.1.9",
            quoted="核心交换机堆叠固件由 v7.1.4 升级至 v7.1.9",
        ) == "staged"

        pending = _run(service, "staged_changes", states=["pending"])["items"]
        assert len(pending) == 6
        rejected_item = next(item for item in pending if item["value"] == "固件升级")
        accepted = _run(
            service,
            "accept_staged_changes",
            ids=[item["id"] for item in pending if item["id"] != rejected_item["id"]],
        )
        assert accepted["accepted"] == 5, accepted
        assert accepted["failed"] == 0
        assert _run(service, "reject_staged_changes", ids=[rejected_item["id"]])["rejected"] == 1

        # ---- live facets: canonical dimension, source, and the rejected item absent
        live_agent = service.db.query(
            "SELECT id, dimension, value FROM chunk_facets WHERE source = 'agent'"
        )
        dimensions = {row["dimension"] for row in live_agent}
        assert "version" in dimensions, "the 版本 alias landed under the canonical dimension"
        assert "版本" not in dimensions
        assert {"tag", "entity:设备", "topic", "label", "version"} <= dimensions
        assert all(row["value"] != "固件升级" for row in live_agent)

        reply = _run(service, "document_facets", document_id=target.id)
        agent_rows = [item for item in reply["facets"] if item["source"] == "agent"]
        assert agent_rows, "the reply must project source so the view can label the score"
        assert {item["source"] for item in reply["facets"]} >= {"rule", "agent"}
        topic_row = next(item for item in agent_rows if item["dimension"] == "topic")
        assert topic_row["quoted"] == support
        version_row = next(item for item in agent_rows if item["dimension"] == "version")
        assert version_row["quoted"] == "核心交换机堆叠固件由 v7.1.4 升级至 v7.1.9"

        # ---- citations: one per accepted item, including the cross-chunk payload quote
        citations = {
            int(row["facet_id"]): row
            for row in service.db.query("SELECT * FROM facet_citations")
        }
        assert set(citations) == {int(row["id"]) for row in live_agent}
        # The accepted entity/tag rows with no payload quote fall back to their line (or NULL);
        # the topic and the aliased version carry the sentences the stub/label supplied.
        topic_facet = next(row for row in live_agent if row["dimension"] == "topic")
        assert citations[int(topic_facet["id"])]["quoted"] == support
        version_facet = next(row for row in live_agent if row["dimension"] == "version")
        assert citations[int(version_facet["id"])]["quoted"] == (
            "核心交换机堆叠固件由 v7.1.4 升级至 v7.1.9"
        )
        # Every accepted tag has a citation row too (the quote may be derived or NULL, but the
        # evidence record exists).
        for tag in (row for row in live_agent if row["dimension"] == "tag"):
            assert int(tag["id"]) in citations
        # The rejected item has neither a live facet nor a citation.
        assert all(
            row["quoted"] != "固件升级" for row in service.db.query("SELECT quoted FROM facet_citations")
        )
    finally:
        service.close()


if __name__ == "__main__":  # pragma: no cover - run-verified entry point
    raise SystemExit(
        pytest.main([str(Path(__file__).resolve()), "-q", "--no-header", "-p", "no:cacheprovider"])
    )
