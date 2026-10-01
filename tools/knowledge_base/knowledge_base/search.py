"""Hybrid retrieval: FTS5 relevance fused with vector similarity.

* The full-text side relies on the bigram-expanded column produced by ``textutil.to_grams``
  (see that module for why trigram/unicode61 alone cannot serve Chinese queries).
* The vector side uses ``sqlite-vec`` KNN over vectors cached by chunk content hash.
* The two ranked lists are merged with Reciprocal Rank Fusion, which needs no score
  normalisation and behaves well when the two scorers are on different scales.
* Highlighting happens in Python against the *original* text, because the indexed text is a
  derived bigram expansion that would be unreadable if shown to a user.
* ``collection_id`` restricts every stage to one subtree of the category tree, resolved with
  a recursive CTE so the caller never has to ship a list of document ids around.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from knowledge_base.store import Database
from knowledge_base.textutil import (
    fts_query,
    fts_query_loose,
    highlight_spans,
    search_terms,
    snippet,
)

RRF_K = 60

# Maximum vector distance accepted when semantic hits stand alone (no keyword hits at all).
# bge models return unit vectors, so distance 1.0 equals cosine similarity ~0.5. Measured on
# a 60 document corpus: paraphrases of known content scored 0.69-0.71, topical but absent
# terms 0.89, nonsense 1.01 and unrelated text 1.23. Without this cut-off a keyword that
# exists nowhere still returns "hits" that look authoritative.
DEFAULT_MAX_DISTANCE = 1.0

_COLLECTION_CTE = (
    "WITH RECURSIVE scope(cid) AS ("
    "  SELECT ? "
    "  UNION ALL "
    "  SELECT c.id FROM collections c JOIN scope ON c.parent_id = scope.cid"
    ") "
)

_SCOPE_FILTER = (
    " AND EXISTS (SELECT 1 FROM document_collections dc "
    "              WHERE dc.document_id = d.id "
    "                AND dc.collection_id IN (SELECT cid FROM scope))"
)


def _scope(collection_id: int | None) -> tuple[str, str, tuple]:
    """Return ``(cte_sql, extra_where, params)`` for an optional category scope."""
    if collection_id is None:
        return "", "", ()
    return _COLLECTION_CTE, _SCOPE_FILTER, (int(collection_id),)


@dataclass
class SearchResult:
    chunk_id: int
    doc_id: int
    abs_path: str
    rel_path: str
    title: str
    heading_path: str
    body: str
    start_line: int
    end_line: int
    score: float
    origin: str
    snippet: str = ""
    spans: list[tuple[int, int]] = field(default_factory=list)
    heading_spans: list[tuple[int, int]] = field(default_factory=list)

    @property
    def matched_heading(self) -> bool:
        """True when the query matched the heading breadcrumb but not the body text.

        A hit such as a query for ``增量更新`` matching the ``## 增量更新`` heading has
        nothing to highlight inside the body, so the UI highlights the breadcrumb instead.
        """
        return not self.spans and bool(self.heading_spans)


def fts_search(
    db: Database, query: str, limit: int, *, collection_id: int | None = None
) -> list[tuple[int, float]]:
    """Return ``(chunk_id, bm25)`` ordered best first. bm25() is negative-is-better.

    The strict expression is tried first; only when it finds nothing is the recall-oriented
    OR expression used, so precise queries keep their precision.
    """
    cte, scope, scope_params = _scope(collection_id)
    for expression in (fts_query(query), fts_query_loose(query)):
        if not expression:
            continue
        try:
            rows = db.query(
                f"""
                {cte}
                SELECT chunks_fts.rowid AS chunk_id, bm25(chunks_fts, 1.0, 0.4) AS score
                  FROM chunks_fts
                  JOIN chunks c ON c.id = chunks_fts.rowid
                  JOIN documents d ON d.id = c.doc_id
                 WHERE chunks_fts MATCH ? AND d.status = 'active'{scope}
                 ORDER BY score
                 LIMIT ?
                """,
                (*scope_params, expression, limit),
            )
        except Exception:  # noqa: BLE001 - a malformed MATCH must not break search
            continue
        if rows:
            return [(row["chunk_id"], float(row["score"])) for row in rows]
    return []


def like_search(
    db: Database, query: str, limit: int, *, collection_id: int | None = None
) -> list[tuple[int, float]]:
    """Fallback scan used when the MATCH expression yields nothing.

    Measured at ~8 ms over 20k chunks, so it is cheap enough to keep as a safety net for
    unusual queries (punctuation-only, mixed scripts, very short input).
    """
    needle = query.strip()
    if len(needle) < 1:
        return []
    cte, scope, scope_params = _scope(collection_id)
    rows = db.query(
        f"""
        {cte}
        SELECT c.id AS chunk_id
          FROM chunks c
          JOIN documents d ON d.id = c.doc_id
         WHERE d.status = 'active' AND c.body LIKE ?{scope}
         LIMIT ?
        """,
        (*scope_params, f"%{needle}%", limit),
    )
    return [(row["chunk_id"], 0.0) for row in rows]


def vector_search(
    db: Database, vector: bytes, limit: int, *, collection_id: int | None = None
) -> list[tuple[int, float]]:
    """Return ``(chunk_id, distance)`` ordered nearest first."""
    if not db.vec_enabled:
        return []
    cte, scope, scope_params = _scope(collection_id)
    try:
        rows = db.query(
            f"""
            {cte}
            SELECT c.id AS chunk_id, sub.distance AS distance
              FROM (SELECT rowid, distance FROM vec_cache WHERE embedding MATCH ? AND k = ?) sub
              JOIN embed_cache e ON e.id = sub.rowid
              JOIN chunks c ON c.sha256 = e.chunk_sha256
              JOIN documents d ON d.id = c.doc_id
             WHERE d.status = 'active'{scope}
             ORDER BY sub.distance
            """,
            (*scope_params, vector, limit),
        )
    except Exception:  # noqa: BLE001 - vector search is an accelerator, never required
        return []
    return [(row["chunk_id"], float(row["distance"])) for row in rows]


def reciprocal_rank_fusion(rankings: list[list[int]], *, k: int = RRF_K) -> dict[int, float]:
    """Fuse ranked id lists. Later lists must already be ordered best-first."""
    scores: dict[int, float] = {}
    for ranking in rankings:
        for position, chunk_id in enumerate(ranking, start=1):
            scores[chunk_id] = scores.get(chunk_id, 0.0) + 1.0 / (k + position)
    return scores


def _hydrate(
    db: Database,
    chunk_ids: list[int],
    scores: dict[int, float],
    origin: str,
    terms: list[str],
) -> list[SearchResult]:
    if not chunk_ids:
        return []
    placeholders = ",".join("?" for _ in chunk_ids)
    rows = db.query(
        f"""
        SELECT c.id AS chunk_id, c.doc_id, c.heading_path, c.body, c.start_line, c.end_line,
               d.abs_path, d.rel_path, d.title
          FROM chunks c
          JOIN documents d ON d.id = c.doc_id
         WHERE c.id IN ({placeholders})
        """,
        tuple(chunk_ids),
    )
    by_id = {row["chunk_id"]: row for row in rows}
    results: list[SearchResult] = []
    for chunk_id in chunk_ids:
        row = by_id.get(chunk_id)
        if row is None:
            continue
        body = row["body"]
        results.append(
            SearchResult(
                chunk_id=chunk_id,
                doc_id=row["doc_id"],
                abs_path=row["abs_path"],
                rel_path=row["rel_path"],
                title=row["title"],
                heading_path=row["heading_path"],
                body=body,
                start_line=row["start_line"],
                end_line=row["end_line"],
                score=scores.get(chunk_id, 0.0),
                origin=origin,
                snippet=snippet(body, terms),
                spans=highlight_spans(body, terms),
                heading_spans=highlight_spans(row["heading_path"] or "", terms),
            )
        )
    return results


def hybrid_search(
    db: Database,
    query: str,
    *,
    embedder=None,
    limit: int = 20,
    mode: str = "hybrid",
    error_sink: list[str] | None = None,
    max_distance: float | None = None,
    collection_id: int | None = None,
) -> list[SearchResult]:
    """Search the knowledge base.

    ``mode`` is one of ``hybrid`` (default), ``fts`` or ``vector``. A missing embedder or a
    database without vectors silently degrades ``hybrid`` to ``fts``.

    ``error_sink`` receives the reason whenever the vector half is skipped, so a caller can
    surface it instead of silently returning fewer results. A swallowed embedding error is
    how a real bug hid during development; do not remove this.

    ``embedder`` must already be loaded. This function never triggers a model load: doing so
    inside a search is exactly what used to freeze the interface.
    """
    query = (query or "").strip()
    if not query:
        return []
    terms = search_terms(query)
    pool = max(limit * 5, 50)

    fts_hits = fts_search(db, query, pool, collection_id=collection_id) if mode in ("hybrid", "fts") else []
    if not fts_hits and mode in ("hybrid", "fts"):
        fts_hits = like_search(db, query, pool, collection_id=collection_id)

    vector_hits: list[tuple[int, float]] = []
    if mode in ("hybrid", "vector") and embedder is not None and db.vec_enabled:
        try:
            from sqlite_vec import serialize_float32

            vector = serialize_float32(embedder.embed_query(query))
            vector_hits = vector_search(db, vector, pool, collection_id=collection_id)
        except Exception as exc:  # noqa: BLE001 - degrade, but never hide the reason
            if error_sink is not None:
                error_sink.append(f"vector search skipped: {type(exc).__name__}: {exc}")
    elif mode in ("hybrid", "vector") and error_sink is not None:
        if embedder is None:
            error_sink.append("vector search unavailable: no embedding model loaded")
        elif not db.vec_enabled:
            error_sink.append("vector search unavailable: database has no vector index")

    fts_order = [chunk_id for chunk_id, _ in fts_hits]
    vector_order = [chunk_id for chunk_id, _ in vector_hits]

    # Only when nothing matched by keyword do the semantic results have to stand on their
    # own, and only then is the relevance cut-off applied.
    if not fts_order and vector_order:
        limit_distance = DEFAULT_MAX_DISTANCE if max_distance is None else max_distance
        vector_hits = [(chunk_id, dist) for chunk_id, dist in vector_hits if dist <= limit_distance]
        vector_order = [chunk_id for chunk_id, _ in vector_hits]

    if mode == "fts" or (not vector_order and fts_order):
        origin = "fts"
        scores = {chunk_id: 1.0 / (position + 1) for position, chunk_id in enumerate(fts_order)}
        ordered = fts_order
    elif mode == "vector" or (vector_order and not fts_order):
        origin = "vector"
        scores = {chunk_id: 1.0 / (position + 1) for position, chunk_id in enumerate(vector_order)}
        ordered = vector_order
    else:
        origin = "hybrid"
        scores = reciprocal_rank_fusion([fts_order, vector_order])
        ordered = sorted(scores, key=lambda cid: scores[cid], reverse=True)

    ordered = [chunk_id for chunk_id in ordered if chunk_id is not None][:limit]
    return _hydrate(db, ordered, scores, origin, terms)
