"""Tests for the knowledge base core: chunking, incremental sync, retrieval.

The tool package lives outside ``src``, so it is added to ``sys.path`` the same way
``tests/test_erofs_parser_core.py`` does for its tool.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "knowledge_base"))

from knowledge_base.chunker import build_chunks, parse_document, split_front_matter
from knowledge_base.search import (
    fts_search,
    hybrid_search,
    like_search,
    reciprocal_rank_fusion,
    vector_search,
)
from knowledge_base.store import Database
from knowledge_base.sync import (
    SyncStats,
    content_digest,
    purge_deleted,
    read_text,
    scan_markdown,
    sync_source,
)
from knowledge_base.textutil import (
    fts_query,
    highlight_spans,
    normalize_text,
    search_terms,
    snippet,
    to_grams,
)

DOC_A = """---
title: 知识库设计
tags: [kb, design]
---

# 知识库设计

## 增量更新

只处理发生变化的文档，未变的文件直接跳过，避免整库重建。

## 检索

全文检索与向量检索融合排序。

```python
def sync():
    # 这段代码块不能被切断
    return True
```
"""

DOC_B = """# EROFS 笔记

解析器需要把 fsck.erofs.exe 和 cygwin1.dll 放在同一个目录里。

| 文件 | 说明 |
| --- | --- |
| fsck.erofs.exe | 校验与解包 |
| cygwin1.dll | 运行时 |
"""


def write(path: Path, text: str, encoding: str = "utf-8") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding=encoding, newline="\n")
    return path


@pytest.fixture()
def db(tmp_path: Path):
    database = Database(tmp_path / "kb.db")
    yield database
    database.close()


@pytest.fixture()
def corpus(tmp_path: Path) -> Path:
    root = tmp_path / "docs"
    write(root / "kb.md", DOC_A)
    write(root / "erofs.md", DOC_B)
    return root


# --------------------------------------------------------------------- textutil


def test_to_grams_expands_chinese_into_bigrams() -> None:
    assert to_grams("知识库") == "知识 识库"
    assert to_grams("增量") == "增量"
    assert to_grams("库") == "库"


def test_to_grams_keeps_latin_words_whole() -> None:
    assert to_grams("EROFS 解析器 v2") == "erofs 解析 析器 v2"


def test_fts_query_builds_phrase_for_chinese_and_terms_for_latin() -> None:
    assert fts_query("知识库") == '"知识 识库"'
    assert fts_query("hello world") == '"hello" AND "world"'
    assert fts_query("") == ""


def test_highlight_spans_finds_chinese_and_latin() -> None:
    text = "增量更新很重要，incremental sync also matters"
    spans = highlight_spans(text, search_terms("增量更新 incremental"))
    marked = "".join(text[start:end] for start, end in spans)
    assert "增量" in marked
    assert "incremental" in marked


def test_snippet_centres_on_the_hit() -> None:
    text = "开头 " * 80 + "目标关键词" + " 结尾 " * 80
    excerpt = snippet(text, ["目标关键词"])
    assert "目标关键词" in excerpt


def test_normalize_text_folds_line_endings() -> None:
    assert normalize_text("a\r\nb\rc") == "a\nb\nc"


# ---------------------------------------------------------------------- chunker


def test_front_matter_is_parsed_and_lines_are_offset() -> None:
    metadata, body, consumed = split_front_matter(DOC_A)
    assert metadata["title"] == "知识库设计"
    assert consumed == 4  # the four lines of the header block, delimiters included
    assert not body.startswith("---")


def test_broken_front_matter_never_destroys_content() -> None:
    text = "---\ntitle: [unclosed\n---\n\nbody text\n"
    metadata, body, consumed = split_front_matter(text)
    assert metadata == {}
    assert body == text
    assert consumed == 0


def test_chunks_carry_heading_path_and_real_line_numbers() -> None:
    parsed = parse_document(DOC_A, fallback_title="fallback")
    assert parsed.title == "知识库设计"
    assert parsed.chunks
    paths = {chunk.heading_path for chunk in parsed.chunks}
    assert any("增量更新" in path for path in paths)
    # Line numbers must point into the original file including front matter.
    original_lines = DOC_A.split("\n")
    for chunk in parsed.chunks:
        assert 1 <= chunk.start_line <= len(original_lines)
        assert chunk.start_line <= chunk.end_line


def test_code_fence_is_never_split_across_chunks() -> None:
    parsed = parse_document(DOC_A)
    holders = [chunk for chunk in parsed.chunks if "def sync()" in chunk.body]
    assert holders, "the code block must be indexed"
    for chunk in holders:
        assert chunk.body.count("```") % 2 == 0


def test_table_block_is_kept_whole() -> None:
    parsed = parse_document(DOC_B)
    holders = [chunk for chunk in parsed.chunks if "fsck.erofs.exe" in chunk.body]
    assert holders
    assert any("cygwin1.dll" in chunk.body for chunk in holders)


def test_oversized_paragraph_is_split_and_stays_indexable() -> None:
    body = "# 大文档\n\n" + "。".join(f"第{i}句内容用于测试切分逻辑" for i in range(400))
    chunks = build_chunks(body, target_chars=300, max_chars=400)
    assert len(chunks) > 1
    assert all(len(chunk.body) <= 600 for chunk in chunks)


# ------------------------------------------------------------------------- sync


def test_first_import_adds_documents_and_chunks(db: Database, corpus: Path) -> None:
    source_id = db.add_source(corpus)
    stats = sync_source(db, source_id, corpus, touch_source=False)

    assert stats.added == 2
    assert stats.updated == 0
    assert stats.chunks_added > 0
    totals = db.stats()
    assert totals["documents"] == 2
    assert totals["chunks"] == stats.chunks_added


def test_second_import_of_unchanged_tree_writes_nothing(db: Database, corpus: Path) -> None:
    source_id = db.add_source(corpus)
    sync_source(db, source_id, corpus, touch_source=False)
    db.commit()

    before = db.total_changes
    stats = sync_source(db, source_id, corpus, touch_source=False)
    after = db.total_changes

    assert stats.skipped == 2
    assert stats.added == 0 and stats.updated == 0 and stats.deleted == 0
    assert stats.chunks_added == 0 and stats.chunks_removed == 0
    assert after == before, "an unchanged re-import must not write to the database"


def test_editing_one_paragraph_reuses_the_other_chunks(db: Database, corpus: Path) -> None:
    source_id = db.add_source(corpus)
    sync_source(db, source_id, corpus, touch_source=False)
    document = db.document_by_path(str((corpus / "kb.md").resolve()))
    assert document is not None
    before_ids = {chunk.sha256: chunk.id for chunk in db.chunks_for_document(document.id)}

    edited = DOC_A.replace("只处理发生变化的文档", "只处理被修改过的文档")
    write(corpus / "kb.md", edited)
    stats = sync_source(db, source_id, corpus, touch_source=False)

    assert stats.updated == 1
    assert stats.skipped == 1
    assert stats.chunks_reused > 0, "unchanged chunks must keep their identity"
    assert stats.chunks_added >= 1

    after_ids = {chunk.sha256: chunk.id for chunk in db.chunks_for_document(document.id)}
    unchanged = set(before_ids) & set(after_ids)
    assert unchanged, "at least one chunk hash survived the edit"
    assert all(before_ids[h] == after_ids[h] for h in unchanged)


def test_deleting_a_file_soft_deletes_and_drops_it_from_the_index(db: Database, corpus: Path) -> None:
    source_id = db.add_source(corpus)
    sync_source(db, source_id, corpus, touch_source=False)
    (corpus / "erofs.md").unlink()

    stats = sync_source(db, source_id, corpus, touch_source=False)

    assert stats.deleted == 1
    assert db.stats()["deleted_documents"] == 1
    assert hybrid_search(db, "fsck.erofs") == [], "deleted content must leave the index"
    assert db.stats()["documents"] == 1

    removed = purge_deleted(db)
    assert removed == 1
    assert db.stats()["deleted_documents"] == 0


def test_renaming_a_file_is_detected_as_a_move(db: Database, corpus: Path) -> None:
    source_id = db.add_source(corpus)
    sync_source(db, source_id, corpus, touch_source=False)
    document = db.document_by_path(str((corpus / "erofs.md").resolve()))
    assert document is not None
    chunks_before = db.chunks_for_document(document.id)

    (corpus / "erofs.md").rename(corpus / "erofs-renamed.md")
    stats = sync_source(db, source_id, corpus, touch_source=False)

    assert stats.renamed == 1
    assert stats.added == 0 and stats.deleted == 0
    assert stats.chunks_reused == len(chunks_before)
    assert stats.chunks_removed == 0
    renamed = db.document_by_path(str((corpus / "erofs-renamed.md").resolve()))
    assert renamed is not None
    assert renamed.id == document.id


def test_partial_edit_keeps_vectors_reusable_by_content_hash(tmp_path: Path) -> None:
    """The embedding cache is addressed by content hash, so surviving chunks stay cached."""
    sqlite_vec = pytest.importorskip("sqlite_vec")
    root = tmp_path / "docs"
    write(root / "kb.md", DOC_A)

    database = Database(tmp_path / "vectored.db", dim=4)
    try:
        source_id = database.add_source(root)
        sync_source(database, source_id, root, touch_source=False)
        document = database.document_by_path(str((root / "kb.md").resolve()))
        chunks = database.chunks_for_document(document.id)
        for chunk in chunks:
            database.store_embedding(
                chunk.sha256, "test-model", 4, sqlite_vec.serialize_float32([1.0, 0.0, 0.0, 0.0])
            )
        database.commit()
        assert database.stats()["embeddings"] == len(chunks)

        write(root / "kb.md", DOC_A.replace("只处理发生变化的文档", "只处理被修改过的文档"))
        sync_source(database, source_id, root, touch_source=False)

        # Only the edited chunk changed content; the untouched clauses still resolve.
        surviving = [chunk.sha256 for chunk in database.chunks_for_document(document.id)]
        cached = database.embed_cache_ids(surviving, "test-model")
        assert len(cached) >= len(chunks) - 1, "unchanged chunks must still be cached"
    finally:
        database.close()


def test_gbk_encoded_file_is_readable(tmp_path: Path, db: Database) -> None:
    root = tmp_path / "gbk"
    write(root / "legacy.md", "# 旧文档\n\n这是 GBK 编码的中文内容。\n", encoding="gb18030")
    text, encoding = read_text(str(root / "legacy.md"))
    assert "GBK 编码" in text
    assert encoding in ("gb18030", "utf-8")

    source_id = db.add_source(root)
    stats = sync_source(db, source_id, root, touch_source=False)
    assert stats.added == 1
    assert hybrid_search(db, "中文内容"), "GBK content must be searchable"


def test_scan_skips_ignored_directories(tmp_path: Path) -> None:
    root = tmp_path / "tree"
    write(root / "keep.md", "# keep\n")
    write(root / ".venv" / "skip.md", "# skip\n")
    write(root / "node_modules" / "skip.md", "# skip\n")
    write(root / "notes.txt", "not markdown")

    files = scan_markdown(root)
    assert [Path(item.rel_path).name for item in files] == ["keep.md"]


def test_content_digest_ignores_line_ending_style() -> None:
    assert content_digest(normalize_text("a\r\nb")) == content_digest(normalize_text("a\nb"))


# ----------------------------------------------------------------------- search


def test_chinese_two_character_query_matches(db: Database, corpus: Path) -> None:
    """Regression test for the bigram design: trigram cannot match a 2-char query."""
    source_id = db.add_source(corpus)
    sync_source(db, source_id, corpus, touch_source=False)

    for query in ("增量", "知识库", "增量更新", "检索"):
        results = hybrid_search(db, query, mode="fts")
        assert results, f"{query!r} should match the indexed Chinese text"


def test_latin_query_matches(db: Database, corpus: Path) -> None:
    source_id = db.add_source(corpus)
    sync_source(db, source_id, corpus, touch_source=False)
    results = hybrid_search(db, "cygwin1.dll", mode="fts")
    assert results
    assert any("cygwin1.dll" in hit.body for hit in results)


def test_search_results_expose_location_and_highlight(db: Database, corpus: Path) -> None:
    source_id = db.add_source(corpus)
    sync_source(db, source_id, corpus, touch_source=False)
    hit = hybrid_search(db, "增量更新", mode="fts")[0]

    assert hit.rel_path.endswith(".md")
    assert hit.start_line >= 1
    # The query may match the heading breadcrumb rather than the body text, in which case
    # the highlight belongs to the breadcrumb.
    assert hit.spans or hit.heading_spans, "a hit must carry highlight spans somewhere"
    assert "增量更新" in hit.heading_path


def test_body_match_produces_body_highlight(db: Database, corpus: Path) -> None:
    source_id = db.add_source(corpus)
    sync_source(db, source_id, corpus, touch_source=False)
    hit = hybrid_search(db, "整库重建", mode="fts")[0]

    assert hit.spans, "a body match must highlight inside the body"
    assert hit.matched_heading is False
    assert "整库重建" in hit.snippet


def test_fts_search_ranking_prefers_the_matching_document(db: Database, corpus: Path) -> None:
    source_id = db.add_source(corpus)
    sync_source(db, source_id, corpus, touch_source=False)
    rows = fts_search(db, "向量检索融合", 10)
    assert rows
    chunk_id = rows[0][0]
    body = db.query("SELECT body FROM chunks WHERE id=?", (chunk_id,))[0]["body"]
    assert "向量检索融合" in body


def test_like_search_is_a_working_fallback(db: Database, corpus: Path) -> None:
    source_id = db.add_source(corpus)
    sync_source(db, source_id, corpus, touch_source=False)
    assert like_search(db, "cygwin1.dll", 5)


def test_reciprocal_rank_fusion_prefers_agreement() -> None:
    scores = reciprocal_rank_fusion([[7, 9, 11], [9, 13]])
    assert max(scores, key=lambda key: scores[key]) == 9


def test_vector_search_returns_nearest_chunk(tmp_path: Path) -> None:
    sqlite_vec = pytest.importorskip("sqlite_vec")
    database = Database(tmp_path / "vec.db", dim=4)
    try:
        root = tmp_path / "docs"
        write(root / "a.md", "# 甲\n\n关于增量同步的内容。\n")
        write(root / "b.md", "# 乙\n\n完全不同的主题。\n")
        source_id = database.add_source(root)
        sync_source(database, source_id, root, touch_source=False)

        chunks = database.query("SELECT id, doc_id, sha256 FROM chunks ORDER BY id")
        target = chunks[0]
        for index, chunk in enumerate(chunks):
            vector = [1.0, 0.0, 0.0, 0.0] if chunk["id"] == target["id"] else [0.0, 1.0, 0.0, 0.0]
            database.store_embedding(chunk["sha256"], "test-model", 4, sqlite_vec.serialize_float32(vector))
        database.commit()

        hits = vector_search(database, sqlite_vec.serialize_float32([1.0, 0.0, 0.0, 0.0]), 5)
        assert hits
        assert hits[0][0] == target["id"]
        assert hits[0][1] == pytest.approx(0.0, abs=1e-6)
    finally:
        database.close()


def test_hybrid_search_degrades_to_fts_without_vectors(db: Database, corpus: Path) -> None:
    source_id = db.add_source(corpus)
    sync_source(db, source_id, corpus, touch_source=False)
    results = hybrid_search(db, "增量", embedder=None, mode="hybrid")
    assert results
    assert results[0].origin in ("fts", "hybrid")


def test_empty_query_returns_nothing(db: Database, corpus: Path) -> None:
    source_id = db.add_source(corpus)
    sync_source(db, source_id, corpus, touch_source=False)
    assert hybrid_search(db, "   ") == []


# ------------------------------------------------------------------------ store


def test_rebuild_fts_restores_index(db: Database, corpus: Path) -> None:
    source_id = db.add_source(corpus)
    sync_source(db, source_id, corpus, touch_source=False)
    db.execute("DELETE FROM chunks_fts")
    db.commit()
    assert not fts_search(db, "增量", 5)

    restored = db.rebuild_fts()
    assert restored > 0
    assert fts_search(db, "增量", 5)


def test_sync_stats_summary_is_human_readable() -> None:
    stats = SyncStats(added=1, updated=2, deleted=3, skipped=4)
    assert "added 1" in stats.summary()
    assert stats.as_dict()["skipped"] == 4


def test_semantic_only_hits_are_filtered_by_relevance(tmp_path: Path) -> None:
    """A keyword that exists nowhere must not return unrelated neighbours as hits."""
    sqlite_vec = pytest.importorskip("sqlite_vec")
    root = tmp_path / "docs"
    write(root / "a.md", "# 甲\n\n关于增量同步的内容。\n")
    database = Database(tmp_path / "relevance.db", dim=4)
    try:
        source_id = database.add_source(root)
        sync_source(database, source_id, root, touch_source=False)
        chunks = database.query("SELECT id, sha256 FROM chunks ORDER BY id")

        # A stored vector far from the query vector: distance sqrt(2) > 1.0.
        for chunk in chunks:
            database.store_embedding(
                chunk["sha256"], "test-model", 4, sqlite_vec.serialize_float32([0.0, 1.0, 0.0, 0.0])
            )
        database.commit()

        class FixedEmbedder:
            model_id = "test-model"
            dim = 4
            available = True

            def embed_query(self, text):
                return [1.0, 0.0, 0.0, 0.0]

        assert hybrid_search(database, "zzzqqq 不存在的词汇", embedder=FixedEmbedder(), mode="vector") == []

        # The same query with a permissive threshold does return the neighbour.
        relaxed = hybrid_search(
            database,
            "zzzqqq 不存在的词汇",
            embedder=FixedEmbedder(),
            mode="vector",
            max_distance=2.0,
        )
        assert relaxed
    finally:
        database.close()


def test_keyword_hits_are_never_dropped_by_the_distance_filter(tmp_path: Path) -> None:
    """The cut-off only applies when the semantic side stands alone."""
    sqlite_vec = pytest.importorskip("sqlite_vec")
    root = tmp_path / "docs"
    write(root / "a.md", "# 甲\n\n关于增量同步的内容。\n")
    database = Database(tmp_path / "keyword.db", dim=4)
    try:
        source_id = database.add_source(root)
        sync_source(database, source_id, root, touch_source=False)
        chunk = database.query("SELECT id, sha256 FROM chunks ORDER BY id")[0]
        database.store_embedding(
            chunk["sha256"], "test-model", 4, sqlite_vec.serialize_float32([0.0, 1.0, 0.0, 0.0])
        )
        database.commit()

        class FixedEmbedder:
            model_id = "test-model"
            dim = 4
            available = True

            def embed_query(self, text):
                return [1.0, 0.0, 0.0, 0.0]

        # The keyword matches, so the distant vector must not suppress the result.
        results = hybrid_search(database, "增量", embedder=FixedEmbedder(), mode="hybrid")
        assert results
    finally:
        database.close()


# ----------------------------------------------------------------------- embedder


class _StubModel:
    """Mimics fastembed's output shape: one array per input text."""

    def __init__(self, dim: int = 4) -> None:
        self.dim = dim
        self.calls: list[list[str]] = []

    def embed(self, texts):
        self.calls.append(list(texts))
        for _ in texts:
            yield [0.1] * self.dim


def test_embed_query_returns_a_flat_vector_not_an_array() -> None:
    """Regression test: mapping float() over the outer iterable raised a TypeError."""
    from knowledge_base.embed import Embedder

    embedder = Embedder("BAAI/bge-small-zh-v1.5")
    embedder._model = _StubModel(dim=512)

    vector = embedder.embed_query("向量检索")
    assert isinstance(vector, list)
    assert len(vector) == 512
    assert all(isinstance(value, float) for value in vector)


def test_embed_documents_returns_one_vector_per_text() -> None:
    from knowledge_base.embed import Embedder

    embedder = Embedder("BAAI/bge-small-zh-v1.5")
    embedder._model = _StubModel(dim=8)

    vectors = embedder.embed_documents(["a", "b", "c"])
    assert len(vectors) == 3
    assert all(len(vector) == 8 for vector in vectors)


# ------------------------------------------------------------- retrieval quality


def test_loose_expression_recalls_compound_terms(tmp_path: Path, db: Database) -> None:
    """A query whose exact phrase is absent must still surface partial matches."""
    root = tmp_path / "loose"
    write(root / "a.md", "# 甲\n\n这里讨论向量索引的存储结构。\n")
    write(root / "b.md", "# 乙\n\n这里讨论混合检索的排序策略。\n")
    write(root / "c.md", "# 丙\n\n完全无关的主题。\n")
    source_id = db.add_source(root)
    sync_source(db, source_id, root, touch_source=False)

    assert hybrid_search(db, "向量检索", mode="fts"), (
        "the strict phrase is absent, so the loose fallback must provide recall"
    )


def test_vector_failure_is_reported_not_swallowed(tmp_path: Path) -> None:
    pytest.importorskip("sqlite_vec")
    root = tmp_path / "docs"
    write(root / "a.md", "# 甲\n\n关于增量同步的内容。\n")
    database = Database(tmp_path / "vecfail.db", dim=4)
    try:
        source_id = database.add_source(root)
        sync_source(database, source_id, root, touch_source=False)
        assert database.vec_enabled

        class BrokenEmbedder:
            model_id = "broken"

            def embed_query(self, text):
                raise RuntimeError("model exploded")

        errors: list[str] = []
        results = hybrid_search(database, "增量", embedder=BrokenEmbedder(), error_sink=errors)

        assert results, "full-text results must still be returned"
        assert errors and "model exploded" in errors[0], "the failure reason must be surfaced"
    finally:
        database.close()
