"""Browsing and searching: document lists, tags, the recently-viewed list, retrieval.

The scope helpers live here because every browse-flavoured operation needs to turn one tree node
into a set of collections: ``_collection_scope`` for a query, ``_scoped_documents`` for the
document-level operations that the analysis and agent domains run over a subtree.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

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

    # ------------------------------------------------------------------ knowledge tree

    @op("knowledge_tree")
    def _op_knowledge_tree(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        """The library as a tree, in one of three shapes.

        * ``headings``  - source → document → heading path (H1/H2/H3), from the stored
          ``heading_path`` of every chunk. This is the document outline the reader expects.
        * ``folders``   - source → the directories the files actually live in.
        * ``analysis``  - source → document → facet dimension → value, i.e. what 智能梳理 produced.
          This is the view that makes an analysis run visible: with no facets extracted yet the
          tree says so instead of looking empty for no reason.

        Light on purpose: it reads already-indexed rows and never touches the model, so it is safe
        to call while a heavy job runs.
        """
        mode = str(args.get("mode") or "headings")
        if mode not in ("headings", "folders", "analysis"):
            raise ValueError(f"未知的知识树模式：{mode}")
        scope = args.get("collection_id")
        limit = int(args.get("limit") or 2000)

        documents = self._scoped_documents(scope)[:limit]
        sources = {source.id: source for source in self.db.list_sources()}
        roots: dict[object, dict] = {}

        for document in documents:
            if cancel.is_set():
                return {"mode": mode, "root": None, "cancelled": True}
            chunks = self.db.chunks_for_document(document.id)
            if mode == "headings":
                children = self._heading_children(chunks)
            elif mode == "folders":
                children = self._folder_children(document)
            else:
                children = self._facet_children(document)

            source = sources.get(getattr(document, "source_id", None))
            source_key = source.id if source else 0
            source_label = Path(source.path).name if source and source.path else "未归属来源"
            node = roots.setdefault(
                source_key,
                {"id": f"src:{source_key}", "label": source_label, "kind": "source",
                 "count": 0, "children": []},
            )
            # A folder-mode tree already carries the directory structure under the document, so
            # the document itself is the leaf there; the other two modes nest further.
            node["children"].append({
                "id": f"doc:{document.id}",
                "label": document.title or Path(document.rel_path).name,
                "kind": "document",
                "count": len(chunks),
                "doc_id": document.id,
                "children": children,
            })
            node["count"] = int(node["count"]) + 1

        total_docs = sum(int(node["count"]) for node in roots.values())
        # Count every node the caller will walk, including the root and each source: a "nodes"
        # that only summed the subtrees disagreed with the tree it was describing.
        total_nodes = 1 + sum(_count_nodes(node) for node in roots.values())
        return {
            "mode": mode,
            "root": {
                "id": "root",
                "label": _ROOT_LABELS[mode],
                "kind": "root",
                "count": total_docs,
                "children": sorted(roots.values(), key=lambda item: str(item["label"])),
            },
            "documents": total_docs,
            "nodes": total_nodes,
            "mode_label": _ROOT_LABELS[mode],
        }

    def _heading_children(self, chunks) -> list[dict]:
        """Build a heading hierarchy from ``chunk.heading_path`` values.

        The stored path is already " > "-joined by the chunker; nesting it here means a reader can
        collapse H1 → H2 → H3 instead of seeing one flat list of paths.
        """
        root: list[dict] = []
        index: dict[tuple[str, ...], dict] = {}
        for chunk in chunks:
            parts = [part.strip() for part in str(chunk.heading_path or "").split(">") if part.strip()]
            if not parts:
                continue
            trail: tuple[str, ...] = ()
            level = root
            for part in parts:
                trail = trail + (part,)
                node = index.get(trail)
                if node is None:
                    node = {"id": "h:" + " / ".join(trail), "label": part, "kind": "heading",
                            "count": 0, "children": []}
                    index[trail] = node
                    level.append(node)
                level = node["children"]
            index[trail]["count"] = int(index[trail]["count"]) + 1
        return root

    def _folder_children(self, document) -> list[dict]:
        """The directories between the source root and the file, as a chain of nodes."""
        rel = str(document.rel_path or "").replace("\\", "/")
        parts = [part for part in rel.split("/") if part]
        if len(parts) <= 1:
            return []
        children: list[dict] = []
        level = children
        trail: list[str] = []
        for part in parts[:-1]:
            trail.append(part)
            node = {"id": "f:" + "/".join(trail), "label": part, "kind": "folder",
                    "count": 1, "children": []}
            level.append(node)
            level = node["children"]
        return children

    def _facet_children(self, document) -> list[dict]:
        """Facet dimension → value, i.e. exactly what the analysis stored for this document."""
        rows = self.db.facets_for_document(document.id)
        by_dimension: dict[str, list[dict]] = {}
        for row in rows:
            dimension = str(row["dimension"] or "其他")
            by_dimension.setdefault(dimension, []).append({
                "id": f"x:{document.id}:{dimension}:{row['value']}",
                "label": str(row["value"]),
                "kind": "facet",
                "count": 1,
                "score": round(float(row["score"] or 0.0), 3),
                "chunk_id": row["chunk_id"],
                "children": [],
            })
        return [
            {"id": f"d:{document.id}:{dimension}", "label": dimension, "kind": "dimension",
             "count": len(values), "children": values}
            for dimension, values in sorted(by_dimension.items())
        ]


#: What the tree root is called in each mode - the UI shows this verbatim.
_ROOT_LABELS = {
    "headings": "按标题层级",
    "folders": "按目录结构",
    "analysis": "按梳理结果",
}


def _count_nodes(node: dict) -> int:
    return 1 + sum(_count_nodes(child) for child in node.get("children") or [])
