"""The dimension vocabulary: one canonical name per fact, and the v8 -> v9 upgrade.

The gap this closes is measurable: ``版本``, ``version`` and ``VERSION`` used to be three rows in
``chunk_facets``, so every count, filter and group treated one fact as three. The fix is a table
(``facet_terms``) plus one resolver, applied at the two places that write a facet:

* staging an agent item (``stage_change``), before the fingerprint is computed, so a remembered
  refusal of ``版本`` also covers ``version``;
* the analysis pipeline (``analyze.canonical_facet_rows`` called by ``ops/analysis.py``).

An unknown dimension is **kept as written** and registered with itself as canonical - never
dropped and never silently renamed. These tests also pin the ``source`` projection that lets the
structured view label a score as 置信度 rather than a bare number.
"""

from __future__ import annotations

import json
import sqlite3
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "knowledge_base"))

from knowledge_base import analyze  # noqa: E402
from knowledge_base.service import BackendService  # noqa: E402
from knowledge_base.store import (  # noqa: E402
    FACET_TERM_SEEDS,
    SCHEMA_VERSION,
    Database,
)

DOC = """---
title: 版本记录
---

# 版本记录

## 升级

核心交换机由 v7.1.9 升级，窗口 2026-10-11。
"""


def _run(service: BackendService, op: str, **args):
    return service.dispatch(op, args, lambda *_: None, threading.Event())


def _service(tmp_path: Path) -> BackendService:
    db_path = tmp_path / "vocabulary.db"
    # Create the file with the local HTTP API off before the service opens it, like the other
    # backend tests do: this suite must not bind a port or write a discovery file.
    seed = Database(db_path, dim=None)
    seed.set_meta("api_enabled", "0")
    seed.close()
    return BackendService(db_path)


def _insert_document(db: Database, tmp_path: Path) -> tuple[int, int]:
    """One document + one chunk, written directly (no importer, no analyser)."""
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
            "VALUES (?, 0, '升级', '核心交换机由 v7.1.9 升级。', 'h', 1, 1)",
            (document_id,),
        )
        chunk_id = int(db._conn.execute("SELECT last_insert_rowid() AS id").fetchone()["id"])
        db._conn.commit()
    return document_id, chunk_id


# --------------------------------------------------------------------- schema + starter set


def test_schema_version_is_ten() -> None:
    assert SCHEMA_VERSION == 10


def test_the_starter_vocabulary_only_names_dimensions_a_rule_produces() -> None:
    """No invented taxonomy: every seeded canonical is a name ``analyze.RULES`` really emits."""
    rule_names = {name for name, _pattern, _fold in analyze.RULES}
    seeded = {canonical for canonical, _aliases, _language in FACET_TERM_SEEDS}
    assert seeded == rule_names
    assert {"date", "version", "path", "url", "email", "ip", "size", "percent",
            "marker", "issue", "hash", "identifier"} == seeded
    for canonical, aliases, language in FACET_TERM_SEEDS:
        assert aliases, f"{canonical} has no aliases, so it could never be matched"
        assert language == "zh"
    assert "版本" in next(aliases for canonical, aliases, _ in FACET_TERM_SEEDS if canonical == "version")


def test_the_seed_is_idempotent_and_a_user_term_survives(tmp_path: Path) -> None:
    path = tmp_path / "seed.db"
    first = Database(path)
    first.resolve_facet_dimension("自定义维度")  # registers an unknown term
    first.close()

    second = Database(path)
    try:
        terms = {row["dimension"] for row in second.facet_terms()}
        assert "自定义维度" in terms, "an unknown term must survive a reopen"
        assert {canonical for canonical, _aliases, _language in FACET_TERM_SEEDS} <= terms
    finally:
        second.close()


# --------------------------------------------------------------------- the resolver


def test_aliases_and_case_resolve_to_one_canonical(tmp_path: Path) -> None:
    db = Database(tmp_path / "resolve.db")
    try:
        for spelling in ("版本", "version", "VERSION", "Version", "版本号", " 版本 "):
            assert db.resolve_facet_dimension(spelling) == "version", spelling
        assert db.resolve_facet_dimension("日期") == "date"
        assert db.resolve_facet_dimension("链接") == "url"
        # Two spellings are one term, not two rows.
        assert db.query("SELECT COUNT(*) AS n FROM facet_terms WHERE canonical='version'")[0]["n"] == 1
    finally:
        db.close()


def test_an_unknown_dimension_is_kept_as_written_and_registered(tmp_path: Path) -> None:
    db = Database(tmp_path / "unknown.db")
    try:
        assert db.resolve_facet_dimension("自定义维度") == "自定义维度"
        row = db.query(
            "SELECT dimension, canonical, aliases, language FROM facet_terms WHERE dimension='自定义维度'"
        )
        assert len(row) == 1
        assert row[0]["canonical"] == "自定义维度"
        assert row[0]["aliases"] == "[]"
        assert row[0]["language"] == ""
        # Case-insensitive for a registered unknown too: the first spelling wins, nothing splits.
        assert db.resolve_facet_dimension("Foo") == "Foo"
        assert db.resolve_facet_dimension("FOO") == "Foo"
    finally:
        db.close()


def test_a_composite_entity_dimension_is_not_rewritten(tmp_path: Path) -> None:
    """``entity:版本`` is a label for one entity kind, not an alias of the version dimension."""
    db = Database(tmp_path / "entity.db")
    try:
        assert db.resolve_facet_dimension("entity:版本") == "entity:版本"
        assert db.resolve_facet_dimension("entity:VERSION") == "entity:VERSION"
    finally:
        db.close()


# ------------------------------------------------------------------ applied at staging time


def test_staging_normalises_an_alias_before_fingerprinting(tmp_path: Path) -> None:
    db = Database(tmp_path / "staging.db")
    try:
        document_id, chunk_id = _insert_document(db, tmp_path)
        batch = db.staged_batch("alias-task")
        assert db.stage_change(
            batch_id=batch,
            doc_id=document_id,
            chunk_id=chunk_id,
            kind="tag",
            dimension="版本",
            value="v7.1.9",
        ) == "staged"
        item = db.staged_items()[0]
        assert item["dimension"] == "version", "the alias must land under the canonical dimension"
        assert "版本" not in {row["dimension"] for row in db.facet_terms()}

        # The fingerprint was computed from the canonical dimension: rejecting the first spelling
        # also remembers the second one.
        db.remember_rejection(
            db.staged_fingerprint(document_id, chunk_id, "tag", "version", "v7.1.9"),
            reason="test",
        )
        assert db.stage_change(
            batch_id=batch,
            doc_id=document_id,
            chunk_id=chunk_id,
            kind="tag",
            dimension="VERSION",
            value="v7.1.9",
        ) == "remembered"
    finally:
        db.close()


def test_staging_leaves_non_facet_pseudo_dimensions_alone(tmp_path: Path) -> None:
    """``content`` and ``new_label`` carry a proposal id / the literal ``category``, not a fact."""
    db = Database(tmp_path / "pseudo.db")
    try:
        document_id, chunk_id = _insert_document(db, tmp_path)
        batch = db.staged_batch("pseudo-task")
        db.stage_change(
            batch_id=batch, doc_id=document_id, chunk_id=0, kind="new_label",
            dimension="category", value="甲类",
        )
        db.stage_change(
            batch_id=batch, doc_id=document_id, chunk_id=0, kind="content",
            dimension="content", value="7",
        )
        assert {row["dimension"] for row in db.staged_items()} == {"category", "content"}
        terms = {row["dimension"] for row in db.facet_terms()}
        assert "category" not in terms and "content" not in terms
    finally:
        db.close()


# ------------------------------------------------------------- applied when analysis writes


def test_analysis_writes_the_canonical_dimension(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The analysis pipeline goes through the same resolver as staging.

    The extractor is replaced with one that emits an alias; everything else (the chunk loop, the
    write, the state row) is the real operation.
    """
    service = _service(tmp_path)
    try:
        docs = tmp_path / "docs"
        docs.mkdir()
        (docs / "a.md").write_text(DOC, encoding="utf-8")
        _run(service, "import", roots=[str(docs)], no_embed=True, auto_analyze=False)

        monkeypatch.setattr(
            analyze,
            "extract_facets",
            lambda _body: [analyze.Facet(dimension="版本", value="v7.1.9")],
        )
        monkeypatch.setattr(analyze, "keyphrases", lambda _body, limit=8: [])
        reply = _run(service, "analyze", use_agent=False, suggest=False)
        assert reply["chunks"] > 0

        dimensions = {
            row["dimension"]
            for document in service.db.all_documents()
            for chunk in service.db.chunks_for_document(document.id)
            for row in service.db.facets_for_chunk(chunk.id)
        }
        assert "version" in dimensions
        assert "版本" not in dimensions
    finally:
        service.close()


# --------------------------------------------------------------- source in the reply (v9)


def test_document_facets_projects_source(tmp_path: Path) -> None:
    service = _service(tmp_path)
    try:
        document_id, chunk_id = _insert_document(service.db, tmp_path)
        service.db.add_facet_if_missing(
            chunk_id=chunk_id, doc_id=document_id, dimension="tag", value="alpha", source="agent"
        )
        service.db.add_facet_if_missing(
            chunk_id=chunk_id, doc_id=document_id, dimension="keyword", value="beta", source="rule"
        )
        reply = _run(service, "document_facets", document_id=document_id)
        by_value = {item["value"]: item for item in reply["facets"]}
        # This is exactly what lets PanelsMixin._facet_score_text say 置信度 vs a bare number.
        assert by_value["alpha"]["source"] == "agent"
        assert by_value["beta"]["source"] == "rule"
        # A rule facet has no citation yet, but the keys are always present and honest.
        assert by_value["beta"]["quoted"] == ""
        assert by_value["beta"]["span_start"] == -1
        assert by_value["beta"]["span_end"] == -1
    finally:
        service.close()


# ------------------------------------------------------------------- v8 -> v9 migration


def test_a_v8_database_upgrades_and_keeps_facets_staged_rows_and_rejections(tmp_path: Path) -> None:
    path = tmp_path / "old-v8.db"
    db = Database(path)
    try:
        document_id, chunk_id = _insert_document(db, tmp_path)
        db.add_facet_if_missing(
            chunk_id=chunk_id, doc_id=document_id, dimension="tag", value="要留下的标签"
        )
        batch = db.staged_batch("v8-task")
        assert db.stage_change(
            batch_id=batch, doc_id=document_id, chunk_id=chunk_id, kind="tag",
            dimension="tag", value="待审标签",
        ) == "staged"
        db.remember_rejection("fingerprint-that-must-survive", reason="review-rejected")
    finally:
        db.close()

    # Rebuild the database as v8 left it: no vocabulary, no citations, no quoted column.
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("ALTER TABLE staged_changes DROP COLUMN quoted")
        conn.execute("DROP TABLE facet_citations")
        conn.execute("DROP TABLE facet_terms")
        conn.execute("UPDATE meta SET value = '8' WHERE key = 'schema_version'")
        conn.commit()
    finally:
        conn.close()

    upgraded = Database(path)
    try:
        assert upgraded.get_meta("schema_version") == str(SCHEMA_VERSION)
        # Existing data is untouched: the facet, the staged row and the remembered refusal.
        assert upgraded.facet_exists(chunk_id, "tag", "要留下的标签")
        staged = upgraded.staged_items()[0]
        assert staged["value"] == "待审标签" and staged["state"] == "pending"
        assert staged["quoted"] is None, "an old staged row has no quote to keep"
        assert upgraded.rejection_remembered("fingerprint-that-must-survive")

        # The new structures are present and usable immediately.
        terms = {row["dimension"] for row in upgraded.facet_terms()}
        assert {"version", "date", "path"} <= terms
        assert upgraded.resolve_facet_dimension("版本") == "version"
        assert upgraded.stage_change(
            batch_id=batch, doc_id=document_id, chunk_id=chunk_id, kind="tag",
            dimension="版本", value="新值", quoted="支持的原文",
        ) == "staged"
        quoted_rows = upgraded.query(
            "SELECT dimension, quoted FROM staged_changes WHERE value = '新值'"
        )
        assert quoted_rows[0]["dimension"] == "version"
        assert quoted_rows[0]["quoted"] == "支持的原文"
        assert upgraded.query("SELECT COUNT(*) AS n FROM facet_citations")[0]["n"] == 0
    finally:
        upgraded.close()


if __name__ == "__main__":  # pragma: no cover - run-verified entry point
    raise SystemExit(
        pytest.main([str(Path(__file__).resolve()), "-q", "--no-header", "-p", "no:cacheprovider"])
    )
