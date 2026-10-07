"""Browsing and searching: document lists, tags, the recently-viewed list, retrieval.

The scope helpers live here because every browse-flavoured operation needs to turn one tree node
into a set of collections: ``_collection_scope`` for a query, ``_scoped_documents`` for the
document-level operations that the analysis and agent domains run over a subtree.
"""

from __future__ import annotations

import json
import threading
import time

from knowledge_base.ops.registry import Progress, op
from knowledge_base.search import hybrid_search


class BrowseOps:
    """Reading the library without a query, and retrieving with one."""

    def _collection_scope(self, collection_id: object) -> list[int] | None:
        """Resolve a category node to every collection beneath it."""
        if collection_id in (None, 0, "", "0"):
            return None
        return self.db.collection_subtree_ids(int(collection_id))

    @staticmethod
    def _document_payload(summary) -> dict:
        return {
            "id": summary.id,
            "abs_path": summary.abs_path,
            "rel_path": summary.rel_path,
            "title": summary.title,
            "size": summary.size,
            "mtime_ns": summary.mtime_ns,
            "chunk_count": summary.chunk_count,
            "tags": list(summary.tags),
        }

    @op("browse_documents")
    def _op_browse_documents(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        """List documents for browsing, without a search query.

        Supports the tree scope, a tag filter and several sort orders so the front end can
        present the library as something to read through rather than only search.
        """
        scope = self._collection_scope(args.get("collection_id"))
        tag = args.get("tag") or None
        sort = str(args.get("sort") or "mtime")
        limit = int(args.get("limit") or 500)
        offset = int(args.get("offset") or 0)

        documents = self.db.list_documents(
            collection_ids=scope, tag=str(tag) if tag else None, sort=sort, limit=limit, offset=offset
        )
        total = self._count_documents(scope, str(tag) if tag else None)
        return {
            "documents": [self._document_payload(item) for item in documents],
            "total": total,
            "sort": sort,
            "scope": scope,
        }

    def _count_documents(self, scope: list[int] | None, tag: str | None) -> int:
        """Cheap total for the current browse scope, so the UI can say "顯示 N / 共 M"."""
        # list_documents already filters tags in Python, so count in the same way but without
        # materialising chunk counts: one query over ids plus one pass over the tag blobs.
        if scope:
            placeholders = ",".join("?" for _ in scope)
            rows = self.db.query(
                f"""
                SELECT d.front_matter FROM documents d
                 WHERE d.status='active' AND d.id IN (
                       SELECT document_id FROM document_collections
                        WHERE collection_id IN ({placeholders}))
                """,
                tuple(int(item) for item in scope),
            )
        else:
            rows = self.db.query("SELECT front_matter FROM documents WHERE status='active'")
        if not tag:
            return len(rows)
        from knowledge_base.store import _tags_from_front_matter

        return sum(1 for row in rows if tag in _tags_from_front_matter(row["front_matter"]))

    @op("browse_tags")
    def _op_browse_tags(self, args: dict, progress: Progress, cancel: threading.Event) -> list[dict]:
        return [{"tag": tag, "count": count} for tag, count in self.db.tag_counts()]

    @op("mark_viewed")
    def _op_mark_viewed(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        """Remember a document as recently read; the list lives in the meta table."""
        document_id = int(args["document_id"])
        recent = self._recent_ids()
        recent = [item for item in recent if item != document_id]
        recent.insert(0, document_id)
        self.db.set_meta("recent_documents", json.dumps(recent[:30]))
        return {"recent": recent[:30]}

    @op("recent_documents")
    def _op_recent_documents(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        limit = int(args.get("limit") or 20)
        ids = self._recent_ids()[:limit]
        documents = self.db.documents_by_ids(ids)
        return {"documents": [self._document_payload(item) for item in documents]}

    def _recent_ids(self) -> list[int]:
        raw = self.db.get_meta("recent_documents")
        if not raw:
            return []
        try:
            data = json.loads(raw)
        except ValueError:
            return []
        return [int(item) for item in data if isinstance(item, (int, float, str))]

    @op("search")
    def _op_search(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        query = str(args.get("query", "")).strip()
        mode = str(args.get("mode", "hybrid"))
        limit = int(args.get("limit", 50))
        collection_id = args.get("collection_id")
        collection_id = int(collection_id) if collection_id not in (None, 0) else None

        embedder = self.embedder if self.embedder.loaded else None
        errors: list[str] = []
        started = time.monotonic()
        hits = hybrid_search(
            self.db,
            query,
            embedder=embedder,
            limit=limit,
            mode=mode,
            error_sink=errors,
            collection_id=collection_id,
        )
        elapsed_ms = (time.monotonic() - started) * 1000
        return {
            "query": query,
            "mode": mode,
            "elapsed_ms": round(elapsed_ms, 1),
            "errors": errors,
            "hits": [
                {
                    "chunk_id": hit.chunk_id,
                    "doc_id": hit.doc_id,
                    "abs_path": hit.abs_path,
                    "rel_path": hit.rel_path,
                    "title": hit.title,
                    "heading_path": hit.heading_path,
                    "body": hit.body,
                    "start_line": hit.start_line,
                    "end_line": hit.end_line,
                    "score": hit.score,
                    "origin": hit.origin,
                    "snippet": hit.snippet,
                    "spans": hit.spans,
                    "heading_spans": hit.heading_spans,
                }
                for hit in hits
            ],
        }

    def _scoped_documents(self, collection_id: object):
        documents = self.db.all_documents()
        if collection_id in (None, 0, "", "0"):
            return documents
        allowed = set(self.db.document_ids_in_collections(self.db.collection_subtree_ids(int(collection_id))))
        return [document for document in documents if document.id in allowed]
