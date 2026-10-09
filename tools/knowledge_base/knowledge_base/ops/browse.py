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

    def _scoped_document_ids(self, collection_id: object) -> list[int]:
        """The same scope as :meth:`_scoped_documents`, as ids only.

        The Markdown export walks documents through their collections rather than through the flat
        list, so it cannot reuse the summaries and needs the ids alone.
        """
        return [int(document.id) for document in self._scoped_documents(collection_id)]

    # ------------------------------------------------------------------ knowledge tree

    @op("knowledge_tree")
    def _op_knowledge_tree(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        """The library as a tree, in one of five shapes.

        Two of them are **library-wide**, and they answer questions the per-document shapes cannot:

        * ``topics``      - dimension → value (sorted by how many documents carry it) → documents.
          The document stops being an obligatory middle layer, so "what is this library about?"
          becomes answerable, and a value found in twelve documents is *one* node instead of twelve
          scattered under twelve documents.
        * ``collections`` - collection → document → dimension → value. Aligned with the left-hand
          category tree, so "what has accumulated under this category?" is answerable.

        The other three are per-document views:

        * ``headings``  - source → document → heading path (H1/H2/H3), the document outline.
        * ``folders``   - source → the directories the files actually live in.
        * ``analysis``  - source → document → facet dimension → value.

        Light on purpose: it reads already-indexed rows and never touches the model, so it is safe
        to call while a heavy job runs.
        """
        mode = str(args.get("mode") or "topics")
        if mode not in ("topics", "collections", "headings", "folders", "analysis"):
            raise ValueError(f"未知的知识树模式：{mode}")
        scope = args.get("collection_id")
        limit = int(args.get("limit") or 2000)
        #: A value carried by a single document is noise in a library-wide view; it is counted but
        #: not expanded unless the caller asks for it.
        min_docs = max(int(args.get("min_docs") or 1), 1)

        if mode == "topics":
            return self._tree_topics(scope, limit, min_docs, cancel)
        if mode == "collections":
            return self._tree_collections(scope, limit, cancel)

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

    def _tree_topics(self, scope, limit: int, min_docs: int, cancel) -> dict:
        """The whole library as 维度 → 取值 → 文档.

        This is the view that treats a set of documents as one body of knowledge rather than as a
        list of files: the same value found in twelve documents is one node with ``docs=12``, and
        the documents are leaves under it.
        """
        collection_ids = self._collection_scope(scope)
        rows = self.db.facets_across_documents(collection_ids=collection_ids, limit=limit)

        by_dimension: dict[str, list[dict]] = {}
        singletons = 0
        for row in rows:
            if cancel.is_set():
                return {"mode": "topics", "root": None, "cancelled": True}
            dimension = str(row["dimension"] or "其他")
            docs = int(row["docs"] or 0)
            if docs < min_docs:
                singletons += 1
                continue
            documents = self.db.documents_for_facet(
                dimension, str(row["value"]), collection_ids=collection_ids, limit=50
            )
            by_dimension.setdefault(dimension, []).append({
                "id": f"t:{dimension}:{row['value']}",
                "label": str(row["value"]),
                "kind": "value",
                "count": docs,
                "score": round(float(row["score"] or 0.0), 3),
                "children": [
                    {
                        "id": f"doc:{item['id']}",
                        "label": str(item["title"] or Path(str(item["rel_path"])).name),
                        "kind": "document",
                        "count": 1,
                        "doc_id": int(item["id"]),
                        "children": [],
                    }
                    for item in documents
                ],
            })

        dimensions = [
            {
                "id": f"d:{dimension}",
                "label": dimension,
                "kind": "dimension",
                "count": len(values),
                "children": values,
            }
            for dimension, values in sorted(
                by_dimension.items(), key=lambda kv: (-len(kv[1]), kv[0])
            )
        ]
        total_values = sum(int(node["count"]) for node in dimensions)
        total_docs = len(self._scoped_documents(scope))
        root = {
            "id": "root",
            "label": _ROOT_LABELS["topics"],
            "kind": "root",
            "count": total_docs,
            "children": dimensions,
        }
        return {
            "mode": "topics",
            "root": root,
            "documents": total_docs,
            "nodes": _count_nodes(root),
            "values": total_values,
            # Reported rather than silently dropped: "why is my word not here?" has an answer.
            "hidden_singletons": singletons,
            "mode_label": _ROOT_LABELS["topics"],
        }

    def _tree_collections(self, scope, limit: int, cancel) -> dict:
        """The library as 分类 → 文档 → 维度 → 取值, aligned with the left-hand tree."""
        collections = self.db.list_collections()
        wanted = self._collection_scope(scope)
        if wanted:
            allowed = set(wanted)
            collections = [item for item in collections if int(item.id) in allowed]

        children: list[dict] = []
        for collection in collections:
            if cancel.is_set():
                return {"mode": "collections", "root": None, "cancelled": True}
            ids = self.db.document_ids_in_collections(
                self.db.collection_subtree_ids(int(collection.id))
            )
            if not ids:
                continue
            documents = self.db.documents_by_ids(ids)
            document_nodes = []
            for summary in documents[:limit]:
                document_nodes.append({
                    "id": f"doc:{summary.id}",
                    "label": summary.title or Path(summary.rel_path).name,
                    "kind": "document",
                    "count": summary.chunk_count,
                    "doc_id": int(summary.id),
                    "children": self._dimension_nodes_for_document(int(summary.id)),
                })
            children.append({
                "id": f"col:{collection.id}",
                "label": str(collection.name),
                "kind": "collection",
                "count": len(document_nodes),
                "collection_id": int(collection.id),
                "children": document_nodes,
            })

        root = {
            "id": "root",
            "label": _ROOT_LABELS["collections"],
            "kind": "root",
            "count": sum(int(node["count"]) for node in children),
            "children": children,
        }
        return {
            "mode": "collections",
            "root": root,
            "documents": int(root["count"]),
            "nodes": _count_nodes(root),
            "mode_label": _ROOT_LABELS["collections"],
        }

    def _dimension_nodes_for_document(self, document_id: int) -> list[dict]:
        """The same dimension → value shape the per-document tree uses, so both render alike."""
        rows = self.db.facets_for_document(document_id)
        by_dimension: dict[str, list[dict]] = {}
        for row in rows:
            dimension = str(row["dimension"] or "其他")
            by_dimension.setdefault(dimension, []).append({
                "id": f"x:{document_id}:{dimension}:{row['value']}",
                "label": str(row["value"]),
                "kind": "facet",
                "count": 1,
                "score": round(float(row["score"] or 0.0), 3),
                "chunk_id": row["chunk_id"],
                "children": [],
            })
        return [
            {
                "id": f"d:{document_id}:{dimension}",
                "label": dimension,
                "kind": "dimension",
                "count": len(values),
                "children": values,
            }
            for dimension, values in sorted(by_dimension.items())
        ]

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
    "topics": "按知识主题（全库）",
    "collections": "按归档分类",
    "headings": "按标题层级",
    "folders": "按目录结构",
    "analysis": "按梳理结果",
}


def _count_nodes(node: dict) -> int:
    return 1 + sum(_count_nodes(child) for child in node.get("children") or [])
