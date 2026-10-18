"""Catalogue operations: health, statistics, sources, categories and raw reads.

These answer the questions the left column and the header ask, so they must never touch the
embedding model - a browse refresh that loaded a model would stall the worker's main loop. The
preview limit lives here because reading a document for display is the only consumer.
"""

from __future__ import annotations

import json
import threading

from knowledge_base.ops.registry import Progress, op
from knowledge_base.sync import read_text


#: A preview is for reading, not for loading a whole book into the widget.
PREVIEW_LIMIT_CHARS = 2_000_000


class LibraryOps:
    """Ping, statistics, sources, category editing and document detail."""

    @op("ping")
    def _op_ping(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        import os
        import sys

        return {"pid": os.getpid(), "frozen": bool(getattr(sys, "frozen", False)), "db": str(self.db_path)}

    @op("stats")
    def _op_stats(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        totals = dict(self.db.stats())
        totals["db_path"] = str(self.db_path)
        totals["db_bytes"] = self.db_path.stat().st_size if self.db_path.exists() else 0
        totals["vectors"] = bool(self.db.vec_enabled)
        totals["model_id"] = self.model_id
        # Whether an import analyses automatically. Read here (the light stats query the window
        # already sends) rather than in a request of its own, so the settings checkbox has a value
        # without adding another round trip at start-up.
        totals["auto_analyze"] = str(self.db.get_meta("auto_analyze") or "1").strip().lower() not in (
            "0",
            "false",
            "off",
            "no",
        )
        return totals

    @op("list_sources")
    def _op_list_sources(self, args: dict, progress: Progress, cancel: threading.Event) -> list[dict]:
        return [
            {
                "id": source.id,
                "path": source.path,
                "kind": source.kind,
                "added_at": source.added_at,
                "last_sync_at": source.last_sync_at,
                "doc_count": source.doc_count,
            }
            for source in self.db.list_sources()
        ]

    @op("list_collections")
    def _op_list_collections(self, args: dict, progress: Progress, cancel: threading.Event) -> list[dict]:
        return [
            {
                "id": row.id,
                "parent_id": row.parent_id,
                "name": row.name,
                "kind": row.kind,
                "rule": row.rule,
                "sort_order": row.sort_order,
                "doc_count": row.doc_count,
            }
            for row in self.db.list_collections()
        ]

    @op("create_collection")
    def _op_create_collection(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        parent = args.get("parent_id")
        if parent is not None and int(parent) <= 0:
            parent = None
        collection_id = self.db.create_collection(
            str(args["name"]).strip(), int(parent) if parent is not None else None, str(args.get("kind", "manual"))
        )
        return {"id": collection_id}

    @op("rename_collection")
    def _op_rename_collection(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        self.db.rename_collection(int(args["id"]), str(args["name"]).strip())
        return {"ok": True}

    @op("delete_collection")
    def _op_delete_collection(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        self.db.delete_collection(int(args["id"]))
        return {"ok": True}

    @op("move_collection")
    def _op_move_collection(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        parent = args.get("parent_id")
        self.db.move_collection(int(args["id"]), int(parent) if parent not in (None, 0) else None)
        return {"ok": True}

    @op("assign_documents")
    def _op_assign_documents(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        added = self.db.assign_documents(int(args["collection_id"]), [int(x) for x in args.get("document_ids", [])])
        return {"added": added}

    @op("unassign_documents")
    def _op_unassign_documents(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        removed = self.db.unassign_documents(int(args["collection_id"]), [int(x) for x in args.get("document_ids", [])])
        return {"removed": removed}

    @op("document_detail")
    def _op_document_detail(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        document_id = int(args["document_id"])
        rows = self.db.query(
            """
            SELECT d.id, d.abs_path, d.rel_path, d.title, d.status, d.size, d.front_matter,
                   (SELECT COUNT(*) FROM chunks c WHERE c.doc_id = d.id) AS chunk_count,
                   (SELECT COUNT(*) FROM content_locks l WHERE l.document_id = d.id) AS locked_count
              FROM documents d WHERE d.id = ?
            """,
            (document_id,),
        )
        if not rows:
            raise ValueError(f"document {document_id} not found")
        row = rows[0]
        try:
            front_matter = json.loads(row["front_matter"] or "{}")
        except Exception:  # noqa: BLE001
            front_matter = {}
        tags = front_matter.get("tags") if isinstance(front_matter, dict) else None
        return {
            "id": row["id"],
            "abs_path": row["abs_path"],
            "rel_path": row["rel_path"],
            "title": row["title"],
            "status": row["status"],
            "size": row["size"],
            "chunk_count": row["chunk_count"],
            # How many chunks of this document carry a review lock; the preview pane shows it so
            # the user can see that the document is protected before wondering why a sync
            # "did nothing".
            "locked_count": row["locked_count"],
            "tags": tags if isinstance(tags, list) else [],
            "collections": self.db.collections_for_document(document_id),
        }

    @op("read_file")
    def _op_read_file(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        path = str(args["path"])
        text, encoding = read_text(path)
        truncated = len(text) > PREVIEW_LIMIT_CHARS
        return {
            "text": text[:PREVIEW_LIMIT_CHARS],
            "encoding": encoding,
            "truncated": truncated,
            "bytes": len(text.encode("utf-8")),
        }
