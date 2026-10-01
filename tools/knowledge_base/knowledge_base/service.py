"""Backend service: every database, embedding and filesystem operation lives here.

This module deliberately does **not** import Qt. It is executed inside a separate worker
process (see ``worker.py``), which keeps the UI process free of onnxruntime and of any
long-running work, and lets a stuck job be cancelled or killed without touching the window.

Contract with the front end
---------------------------
* The UI never opens the database, never loads the model and never reads a document file.
* Every operation is described by ``(op, args)`` and returns JSON/pickle friendly data.
* Heavy operations receive a ``progress(done, total, text)`` callback and a
  ``cancel`` :class:`threading.Event`; they poll it between work units.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import threading
import time
import traceback
import zipfile
from pathlib import Path
from typing import Callable, Iterable

from knowledge_base.embed import DEFAULT_MODEL, MODEL_CATALOG, Embedder, spec_for
from knowledge_base.search import hybrid_search
from knowledge_base.store import Database, default_db_path
from knowledge_base.sync import embed_missing_chunks, purge_deleted, read_text, scan_markdown, sync_source

Progress = Callable[[int, int, str], None]


def debug_log(message: str) -> None:
    """Append a diagnostic line when ``KB_DEBUG_LOG`` points at a file.

    The worker process has no console (and detaches its standard streams), so when something
    stalls there is otherwise no way to see how far it got. Set ``KB_DEBUG_LOG`` to a path to
    get stage-by-stage timings from the backend.
    """
    import os

    target = os.environ.get("KB_DEBUG_LOG")
    if not target:
        return
    try:
        with open(target, "a", encoding="utf-8") as handle:
            handle.write(f"{time.strftime('%H:%M:%S')} [pid {os.getpid()}] {message}\n")
    except OSError:
        pass

# Operations that may take seconds to minutes. They run on a dedicated thread inside the
# worker process, one at a time, and report progress.
HEAVY_OPS = {
    "load_model",
    "import",
    "analyze",
    "apply_suggestions",
    "rebuild_fts",
    "purge",
    "vacuum",
    "reindex_vectors",
    "export_model_pack",
}

# Operations that must answer quickly; they run on the worker's main loop.
LIGHT_OPS = {
    "ping",
    "stats",
    "model_sources",
    "list_sources",
    "list_collections",
    "create_collection",
    "rename_collection",
    "delete_collection",
    "move_collection",
    "assign_documents",
    "unassign_documents",
    "document_detail",
    "browse_documents",
    "browse_tags",
    "list_facets",
    "document_facets",
    "add_seed",
    "list_suggestions",
    "agent_status",
    "agent_queue",
    "export_agent_tasks",
    "collect_agent_results",
    "set_agent_queue",
    "recent_documents",
    "mark_viewed",
    "search",
    "read_file",
    "model_status",
    "set_model",
}

PREVIEW_LIMIT_CHARS = 2_000_000


def _noop(done: int, total: int, text: str) -> None:  # pragma: no cover - trivial
    return None


class BackendService:
    """Owns the database connection, the embedding model and the import pipeline."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        *,
        model_id: str | None = None,
        model_cache: str | Path | None = None,
        endpoint: str | None = None,
    ) -> None:
        self.db_path = Path(db_path) if db_path else default_db_path()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)

        # Read the persisted model choice first, then open the database *with that model's
        # dimension*: a vec0 table cannot be created without it, and without it
        # store_embedding silently skips the vector write, leaving a database whose vectors
        # exist as cache rows but are not searchable.
        stored_model = self._read_stored_model()
        self.model_id = model_id or stored_model or DEFAULT_MODEL
        spec = spec_for(self.model_id)
        self.db = Database(self.db_path, dim=spec.dim if spec else None)
        self._embed_lock = threading.Lock()

        stored_cache = self.db.get_meta("model_cache")
        self.model_cache = Path(model_cache or stored_cache) if (model_cache or stored_cache) else None
        self.endpoint = endpoint or self.db.get_meta("hf_endpoint")
        self.embedder = self._make_embedder()

    def _read_stored_model(self) -> str | None:
        """Peek at the persisted model id without opening a second pooled connection."""
        if not self.db_path.exists():
            return None
        try:
            connection = sqlite3.connect(str(self.db_path))
        except sqlite3.Error:
            return None
        try:
            row = connection.execute("SELECT value FROM meta WHERE key='model_id'").fetchone()
            return str(row[0]) if row and row[0] else None
        except sqlite3.Error:
            return None  # the table does not exist yet on a brand new file
        finally:
            connection.close()

    # ------------------------------------------------------------------ helpers

    def _make_embedder(self) -> Embedder:
        """Build an embedder whose vector dimension matches the stored vector table."""
        return Embedder(self.model_id, cache_dir=self.model_cache, endpoint=self.endpoint)

    def _sync_vector_dim(self) -> None:
        """Re-open the database when the active model dimension changed."""
        dim = self.embedder.dim or None
        if dim is not None and dim != self.db.dim:
            self.db.close()
            self.db = Database(self.db_path, dim=dim)

    def _progress_reporter(self, progress: Progress) -> Progress:
        """Coalesce progress updates so the IPC queue is not flooded."""
        state = {"last": 0.0, "last_done": -1}

        def report(done: int, total: int, text: str) -> None:
            now = time.monotonic()
            if done == state["last_done"]:
                return
            if now - state["last"] < 0.05 and done < total:
                return
            state["last"] = now
            state["last_done"] = done
            progress(done, total, text)

        return report

    # ---------------------------------------------------------------- dispatch

    def dispatch(self, op: str, args: dict, progress: Progress = _noop, cancel: threading.Event | None = None) -> object:
        """Route one request. Raises on failure; the worker turns that into an error reply."""
        handler = getattr(self, f"_op_{op}", None)
        if handler is None:
            raise ValueError(f"unknown operation: {op}")
        if cancel is None:
            cancel = threading.Event()
        if op in HEAVY_OPS:
            debug_log(f"begin {op} args={ {k: v for k, v in (args or {}).items() if k != 'document_ids'} }")
        started = time.monotonic()
        try:
            result = handler(args or {}, self._progress_reporter(progress), cancel)
        except Exception as exc:  # noqa: BLE001
            debug_log(f"fail  {op} after {time.monotonic() - started:.2f}s: {type(exc).__name__}: {exc}")
            raise
        if op in HEAVY_OPS:
            debug_log(f"end   {op} after {time.monotonic() - started:.2f}s")
        return result

    # ------------------------------------------------------------------- light

    def _op_ping(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        import os
        import sys

        return {"pid": os.getpid(), "frozen": bool(getattr(sys, "frozen", False)), "db": str(self.db_path)}

    def _op_stats(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        totals = dict(self.db.stats())
        totals["db_path"] = str(self.db_path)
        totals["db_bytes"] = self.db_path.stat().st_size if self.db_path.exists() else 0
        totals["vectors"] = bool(self.db.vec_enabled)
        totals["model_id"] = self.model_id
        return totals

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

    def _op_create_collection(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        parent = args.get("parent_id")
        if parent is not None and int(parent) <= 0:
            parent = None
        collection_id = self.db.create_collection(
            str(args["name"]).strip(), int(parent) if parent is not None else None, str(args.get("kind", "manual"))
        )
        return {"id": collection_id}

    def _op_rename_collection(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        self.db.rename_collection(int(args["id"]), str(args["name"]).strip())
        return {"ok": True}

    def _op_delete_collection(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        self.db.delete_collection(int(args["id"]))
        return {"ok": True}

    def _op_move_collection(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        parent = args.get("parent_id")
        self.db.move_collection(int(args["id"]), int(parent) if parent not in (None, 0) else None)
        return {"ok": True}

    def _op_assign_documents(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        added = self.db.assign_documents(int(args["collection_id"]), [int(x) for x in args.get("document_ids", [])])
        return {"added": added}

    def _op_unassign_documents(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        removed = self.db.unassign_documents(int(args["collection_id"]), [int(x) for x in args.get("document_ids", [])])
        return {"removed": removed}

    def _op_document_detail(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        document_id = int(args["document_id"])
        rows = self.db.query(
            """
            SELECT d.id, d.abs_path, d.rel_path, d.title, d.status, d.size, d.front_matter,
                   (SELECT COUNT(*) FROM chunks c WHERE c.doc_id = d.id) AS chunk_count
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
            "tags": tags if isinstance(tags, list) else [],
            "collections": self.db.collections_for_document(document_id),
        }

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

    # --------------------------------------------------------------- analysis

    def _agent_command(self) -> str:
        from knowledge_base import agent

        return agent.resolve_command(self.db.get_meta("agent_command"))

    def _op_agent_status(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        from knowledge_base import agent

        info = agent.status(self.db.get_meta("agent_command") or None)
        info["contract"] = agent.describe_contract()
        return info

    def _op_set_agent(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        from knowledge_base import agent

        command = str(args.get("command") or "").strip()
        self.db.set_meta("agent_command", command)
        if command:
            os.environ[agent.ENV_COMMAND] = command
        else:
            os.environ.pop(agent.ENV_COMMAND, None)
        return self._op_agent_status({}, progress, cancel)

    def _op_list_facets(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        payload = {
            "dimensions": [
                {"dimension": name, "values": values, "documents": docs}
                for name, values, docs in self.db.facet_dimension_counts()
            ]
        }
        dimension = args.get("dimension")
        if dimension:
            payload["values"] = [
                {"value": value, "documents": docs}
                for value, docs in self.db.facet_value_counts(str(dimension))
            ]
        return payload

    def _op_add_seed(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        """Register one seed snippet for a collection (the few-shot examples of the A layer)."""
        self.db.add_seed(int(args["collection_id"]), str(args.get("text") or ""))
        return {"seeds": self.db.seed_counts()}

    def _op_document_facets(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        rows = self.db.facets_for_document(int(args["document_id"]))
        return {
            "facets": [
                {
                    "dimension": row["dimension"],
                    "value": row["value"],
                    "score": float(row["score"]),
                    "chunk_id": row["chunk_id"],
                }
                for row in rows
            ]
        }

    def _op_list_suggestions(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        rows = self.db.list_suggestions(
            status=str(args.get("status") or "pending"), limit=int(args.get("limit") or 500)
        )
        return {
            "suggestions": [
                {
                    "id": row["id"],
                    "document_id": row["document_id"],
                    "collection_id": row["collection_id"],
                    "collection_name": row["collection_name"],
                    "title": row["title"] or row["rel_path"],
                    "rel_path": row["rel_path"],
                    "score": round(float(row["score"]), 4),
                    "method": row["method"],
                }
                for row in rows
            ]
        }

    def _op_apply_suggestions(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        """Accept suggestions: assign the documents and mark the rows accepted."""
        pending = {int(row["id"]): row for row in self.db.list_suggestions(status="pending", limit=10000)}
        ids = [int(item) for item in (args.get("ids") or pending.keys())]
        by_collection: dict[int, list[int]] = {}
        for suggestion_id in ids:
            row = pending.get(suggestion_id)
            if row is not None:
                by_collection.setdefault(int(row["collection_id"]), []).append(int(row["document_id"]))
        assignments = 0
        for index, (collection_id, document_ids) in enumerate(by_collection.items(), start=1):
            if cancel.is_set():
                break
            progress(index, max(len(by_collection), 1), f"归类 {index}/{len(by_collection)}")
            assignments += self.db.assign_documents(collection_id, document_ids)
        return {"assignments": assignments, "accepted": self.db.set_suggestion_status(ids, "accepted")}

    def _op_analyze(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        """Extract facets from new/changed chunks, then suggest where documents belong.

        Incremental by construction: chunks that already carry facets are skipped, so running this
        after every import only touches what changed. Extraction is rule-based (exact and free);
        when an agent command is configured the documents are also sent there for
        summary/tags/entities and the results are merged.
        """
        from knowledge_base import agent, analyze

        started = time.monotonic()
        documents = self.db.all_documents()
        scope = args.get("collection_id")
        if scope not in (None, 0, "", "0"):
            allowed = set(self.db.document_ids_in_collections(self.db.collection_subtree_ids(int(scope))))
            documents = [document for document in documents if document.id in allowed]

        already = self.db.analyzed_chunk_ids()
        limit = int(args.get("limit") or 0)
        chunks_done = skipped = facet_rows = keywords = 0
        touched_documents = 0

        for index, document in enumerate(documents, start=1):
            if cancel.is_set():
                break
            progress(index, len(documents), f"梳理 {Path(document.rel_path).name}")
            touched = False
            for chunk in self.db.chunks_for_document(document.id):
                if cancel.is_set():
                    break
                if chunk.id in already:
                    skipped += 1
                    continue
                body = chunk.body or ""
                rows = [facet.as_row() for facet in analyze.extract_facets(body)]
                phrases = analyze.keyphrases(body, limit=8)
                rows.extend(("keyword", phrase, 1.0, "rule", -1, -1) for phrase in phrases)
                self.db.replace_facets(chunk.id, document.id, rows)
                facet_rows += len(rows)
                keywords += len(phrases)
                chunks_done += 1
                touched = True
            touched_documents += 1 if touched else 0
            if limit and chunks_done >= limit:
                break

        agent_note = ""
        command = self._agent_command()
        if command and args.get("use_agent", True) and not cancel.is_set():
            try:
                agent_note = f"智能体补充 {self._agent_enrich(documents, command, progress, cancel)} 篇"
            except Exception as exc:  # noqa: BLE001 - local facets stand on their own
                agent_note = f"智能体不可用：{exc}"
                debug_log(f"analyze: agent -> {exc}")

        filing = self._suggest_filings(documents, progress, cancel)
        return {
            "cancelled": cancel.is_set(),
            "scanned_documents": len(documents),
            "documents": touched_documents,
            "chunks": chunks_done,
            "skipped_chunks": skipped,
            "facets": facet_rows,
            "keywords": keywords,
            "suggestions": filing["count"],
            "method": filing["method"],
            "seeded_collections": filing["seeded"],
            "agent": agent_note,
            "seconds": round(time.monotonic() - started, 2),
        }

    def _agent_enrich(self, documents, command: str, progress: Progress, cancel: threading.Event) -> int:
        from knowledge_base import agent

        labels = [row.name for row in self.db.list_collections()]
        written = 0
        batch: list[dict] = []

        def flush() -> None:
            nonlocal batch, written
            if not batch:
                return
            result = agent.run(command, batch, labels=labels)
            if not result.ok:
                raise RuntimeError(result.reason)
            for entry in batch:
                payload = result.documents.get(int(entry["id"]))
                chunks = self.db.chunks_for_document(int(entry["id"]))
                if not payload or not chunks:
                    continue
                target = chunks[0].id
                existing = [tuple(row) for row in self.db.facets_for_chunk(target)]
                known = {item[:2] for item in existing}
                fresh = [row for row in agent.normalize(payload, labels)["facets"] if row[:2] not in known]
                if fresh:
                    self.db.replace_facets(target, int(entry["id"]), [*existing, *fresh])
                    written += 1
            batch = []

        for document in documents:
            if cancel.is_set():
                break
            try:
                text = Path(document.abs_path).read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            batch.append({"id": document.id, "text": text})
            if len(batch) >= agent.DEFAULT_BATCH:
                progress(0, 1, f"智能体分析中（已完成 {written} 篇）")
                flush()
        flush()
        return written

    def _suggest_filings(self, documents, progress: Progress, cancel: threading.Event) -> dict:
        """Score documents against collections that have seeds (nearest prototype + head)."""
        from knowledge_base import analyze

        seeds = self.db.all_seeds()
        if not seeds:
            return {"count": 0, "method": "no-seeds", "seeded": 0}
        if not (self.embedder.loaded or self.embedder.is_cached()):
            return {"count": 0, "method": "no-model", "seeded": len(seeds)}
        with self._embed_lock:
            if not self.embedder.ensure_model():
                return {"count": 0, "method": "no-model", "seeded": len(seeds)}

        names = {row.id: row.name for row in self.db.list_collections()}
        by_name = {name: identity for identity, name in names.items()}
        collection_vectors: dict[str, list[list[float]]] = {}
        for collection_id, texts in seeds.items():
            name = names.get(int(collection_id))
            if not name:
                continue
            with self._embed_lock:
                collection_vectors[name] = [
                    list(map(float, vector)) for vector in self.embedder.embed_documents(texts)
                ]
        if len(collection_vectors) < 2:
            return {"count": 0, "method": "needs-2-collections", "seeded": len(collection_vectors)}

        head = analyze.SoftmaxHead.from_json(self.db.load_head("filing") or "")
        rows: list[tuple[int, int, float]] = []
        for index, document in enumerate(documents, start=1):
            if cancel.is_set():
                break
            progress(index, len(documents), f"归档评估 {Path(document.rel_path).name}")
            chunks = self.db.chunks_for_document(document.id)
            if not chunks:
                continue
            with self._embed_lock:
                vectors = [
                    list(map(float, vector))
                    for vector in self.embedder.embed_documents([chunk.body or "" for chunk in chunks[:12]])
                ]
            vector = analyze.document_vector(vectors)
            if not vector:
                continue
            prototype = analyze.classify_by_prototype(vector, collection_vectors, top=3)
            fused = analyze.fuse_scores(prototype, head.predict(vector) if head.weights else [])
            for label, score in fused:
                identity = by_name.get(label)
                if identity is not None and score > 0:
                    rows.append((document.id, identity, score))

        self.db.clear_suggestions()
        method = "prototype+head" if head.weights else "prototype"
        return {
            "count": self.db.record_suggestions(rows, method=method),
            "method": method,
            "seeded": len(collection_vectors),
        }

    # -------------------------------------------------- agent inbox (no CLI)

    def _queue_base(self) -> Path | None:
        configured = self.db.get_meta("agent_queue")
        return Path(configured) if configured else None

    def _scoped_documents(self, collection_id: object):
        documents = self.db.all_documents()
        if collection_id in (None, 0, "", "0"):
            return documents
        allowed = set(self.db.document_ids_in_collections(self.db.collection_subtree_ids(int(collection_id))))
        return [document for document in documents if document.id in allowed]

    def _op_export_agent_tasks(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        """Write task packages for the file-inbox protocol.

        Nothing here depends on how the agent is invoked: the package contains one file per
        document plus a README that names the exact path to write results to.
        """
        from knowledge_base import agent

        documents = self._scoped_documents(args.get("collection_id"))
        batch = max(int(args.get("batch") or 8), 1)
        labels = [row.name for row in self.db.list_collections()]
        texts: list[dict] = []
        for index, document in enumerate(documents, start=1):
            if cancel.is_set():
                break
            progress(index, len(documents), f"导出 {Path(document.rel_path).name}")
            try:
                text = Path(document.abs_path).read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            texts.append({"id": document.id, "text": text})

        created: list[dict] = []
        for start in range(0, len(texts), batch):
            if cancel.is_set():
                break
            created.append(
                agent.export_task(self._queue_base(), documents=texts[start : start + batch], labels=labels)
            )
        return {
            "tasks": created,
            "documents": sum(len(item["documents"]) for item in created),
            "queue": str(agent.queue_root(self._queue_base())),
        }

    def _op_agent_queue(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        from knowledge_base import agent

        tasks = agent.pending_tasks(self._queue_base())
        pending = []
        for folder in tasks:
            entries, reason = agent.read_results(folder)
            pending.append({"task": folder.name, "ready": bool(entries), "note": reason if not entries else ""})
        return {
            "root": str(agent.queue_root(self._queue_base())),
            "pending": pending,
            "pending_count": len(tasks),
            "ready_count": sum(1 for item in pending if item["ready"]),
            "help": agent.result_scanner_snippet(),
        }

    def _op_collect_agent_results(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        """Absorb whatever agents wrote, then archive each task under ``processed/``.

        Idempotent by construction: a task is moved once its results are merged, so running this
        on every start-up cannot apply the same facets twice.
        """
        from knowledge_base import agent

        base = self._queue_base()
        labels = [row.name for row in self.db.list_collections()]
        tasks = agent.pending_tasks(base)
        documents_merged = facets_merged = archived = 0
        skipped: list[str] = []

        for index, folder in enumerate(tasks, start=1):
            if cancel.is_set():
                break
            entries, reason = agent.read_results(folder)
            if not entries:
                skipped.append(reason or folder.name)
                continue
            progress(index, len(tasks), f"吸收 {folder.name}")
            for entry in entries:
                try:
                    document_id = int(entry.get("id"))
                except (TypeError, ValueError):
                    continue
                chunks = self.db.chunks_for_document(document_id)
                if not chunks:
                    continue
                fresh_rows = agent.normalize(entry, labels)["facets"]
                if not fresh_rows:
                    continue
                target = chunks[0].id
                existing = [tuple(row) for row in self.db.facets_for_chunk(target)]
                known = {item[:2] for item in existing}
                fresh = [row for row in fresh_rows if row[:2] not in known]
                if fresh:
                    self.db.replace_facets(target, document_id, [*existing, *fresh])
                    facets_merged += len(fresh)
                    documents_merged += 1
            destination = agent.queue_root(base) / agent.PROCESSED_DIRNAME / folder.name
            destination.parent.mkdir(parents=True, exist_ok=True)
            if destination.exists():
                shutil.rmtree(destination, ignore_errors=True)
            shutil.move(str(folder), str(destination))
            archived += 1
        return {
            "documents": documents_merged,
            "facets": facets_merged,
            "tasks": archived,
            "skipped": skipped,
            "queue": str(agent.queue_root(base)),
        }

    def _op_set_agent_queue(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        path = str(args.get("path") or "").strip()
        self.db.set_meta("agent_queue", path)
        info = self._op_agent_queue({}, progress, cancel)
        info["configured"] = path
        return info

    # --------------------------------------------------------------- browsing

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

    def _op_browse_tags(self, args: dict, progress: Progress, cancel: threading.Event) -> list[dict]:
        return [{"tag": tag, "count": count} for tag, count in self.db.tag_counts()]

    def _op_mark_viewed(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        """Remember a document as recently read; the list lives in the meta table."""
        document_id = int(args["document_id"])
        recent = self._recent_ids()
        recent = [item for item in recent if item != document_id]
        recent.insert(0, document_id)
        self.db.set_meta("recent_documents", json.dumps(recent[:30]))
        return {"recent": recent[:30]}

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

    # ------------------------------------------------------------------- model

    def _op_model_status(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        from knowledge_base import model_store

        spec = spec_for(self.model_id)
        return {
            "model_id": self.model_id,
            "repo": self.embedder.hf_repo,
            "license": spec.license if spec else "unknown",
            "dim": self.embedder.dim,
            "catalog": [
                {
                    "model_id": item.model_id,
                    "label": item.label,
                    "dim": item.dim,
                    "size_gb": item.size_gb,
                    "license": item.license,
                    "note": item.note,
                }
                for item in MODEL_CATALOG
            ],
            "loaded": self.embedder.loaded,
            "available": self.embedder.available and self.embedder.loaded,
            "cached": self.embedder.is_cached(),
            "cache_dir": str(self.embedder.cache_dir),
            "model_folder": str(self.embedder.model_folder),
            "endpoint": self.embedder.endpoint,
            "reason": self.embedder.reason,
            "vector_index": bool(self.db.vec_enabled),
            # Model management view: where a preset would come from, and the download order.
            "preset": model_store.find_bundled_model(None, self.embedder.hf_repo) is not None,
            "sources": [
                {"name": name, "endpoint": url} for name, url in model_store.sources_for(self.endpoint)
            ],
        }

    def _op_set_model(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        model_id = str(args.get("model_id") or self.model_id)
        if spec_for(model_id) is None:
            raise ValueError(f"model {model_id!r} is not in the commercial-use catalogue")
        cache = args.get("cache_dir")
        endpoint = args.get("endpoint")
        self.model_id = model_id
        if cache:
            self.model_cache = Path(str(cache))
        if endpoint is not None:
            self.endpoint = str(endpoint) or None
        self.db.set_meta("model_id", self.model_id)
        if self.model_cache is not None:
            self.db.set_meta("model_cache", str(self.model_cache))
        if self.endpoint:
            self.db.set_meta("hf_endpoint", self.endpoint)
        self.embedder = self._make_embedder()
        self._sync_vector_dim()
        return {"model_id": self.model_id, "cache_dir": str(self.embedder.cache_dir), "dim": self.embedder.dim}

    def _op_load_model(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        """One-click model load: preset deploy, download if needed, load, then warm up."""
        from knowledge_base import model_store

        if args.get("model_id") and args["model_id"] != self.model_id:
            self._op_set_model(args, progress, cancel)

        offline_pack = args.get("offline_pack")
        if offline_pack:
            progress(0, 4, "导入离线模型包…")
            self.import_offline_pack(Path(str(offline_pack)))
            progress(1, 4, "离线包已就位")

        self._sync_vector_dim()
        progress(1, 4, "准备模型…")
        if cancel.is_set():
            return {"cancelled": True}

        used_source = ""
        if not self.embedder.is_cached():
            # A preset model shipped in the installation beats any download.
            deployed = model_store.deploy_bundled_model(
                None,
                self.embedder.hf_repo,
                self.embedder.cache_dir,
                progress=progress,
            )
            if deployed:
                used_source = "安装包内预置模型"
                progress(2, 4, "预置模型已就位")

        if not self.embedder.is_cached():
            progress(2, 4, f"下载模型 {self.model_id}…")
            result = model_store.download_model(
                self.embedder.hf_repo,
                self.embedder.cache_dir,
                endpoint=self.endpoint,
                progress=progress,
                cancel=cancel,
            )
            if cancel.is_set():
                return {"cancelled": True}
            if not result.ok:
                raise RuntimeError(
                    f"模型下载失败（{result.reason}）。可以：1) 设置里换一个下载源或镜像；"
                    "2) 用「导入离线模型包」选择已下载好的 zip；3) 使用带预置模型的安装包。"
                )
            used_source = f"{result.source}（{result.seconds:.1f}s）"

        progress(3, 4, "加载模型到内存…")
        with self._embed_lock:
            loaded = self.embedder.ensure_model()
        if not loaded:
            # The cache may hold a truncated file (an interrupted earlier download). Throw it
            # away and fetch the model properly instead of reporting the model as unavailable.
            reason = self.embedder.reason or "模型加载失败"
            debug_log(f"load_model: first attempt failed -> {reason}")
            progress(3, 4, "缓存中的模型疑似不完整，正在重新下载…")
            self.embedder.purge_model_cache()
            result = model_store.download_model(
                self.embedder.hf_repo,
                self.embedder.cache_dir,
                endpoint=self.endpoint,
                progress=progress,
                cancel=cancel,
            )
            if cancel.is_set():
                return {"cancelled": True}
            if not result.ok:
                raise RuntimeError(
                    f"模型加载失败，且重新下载也失败（{result.reason}）。"
                    "可以：1) 设置里换一个下载源；2) 用「导入离线模型包」；3) 使用带预置模型的安装包。"
                )
            used_source = f"{result.source}（重下 {result.seconds:.1f}s）"
            with self._embed_lock:
                loaded = self.embedder.ensure_model()
            if not loaded:
                raise RuntimeError(
                    f"{reason}；重新下载后仍无法加载：{self.embedder.reason or '未知原因'}"
                )

        progress(4, 4, "预热推理…")
        with self._embed_lock:
            self.embedder.embed_query("warmup")
        return {
            "model_id": self.model_id,
            "dim": self.embedder.dim,
            "license": self.embedder.license,
            "cache_dir": str(self.embedder.cache_dir),
            "source": used_source or "本地缓存",
            "repo": self.embedder.hf_repo,
        }

    def _op_model_sources(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        """Diagnostics for the settings dialog: sources, paths, preset availability."""
        from knowledge_base import model_store

        info = model_store.environment_summary()
        info["preset"] = model_store.find_bundled_model(None, self.embedder.hf_repo) is not None
        info["cached"] = self.embedder.is_cached()
        info["cache_dir"] = str(self.embedder.cache_dir)
        info["repo"] = self.embedder.hf_repo
        return info

    def _op_export_model_pack(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        """Zip the cached model so it can be carried to an offline machine."""
        from knowledge_base import model_store

        archive = Path(str(args["archive"]))
        progress(0, 1, "打包模型…")
        path = model_store.export_offline_pack(self.embedder.cache_dir, self.embedder.hf_repo, archive)
        progress(1, 1, "打包完成")
        return {"archive": str(path), "bytes": path.stat().st_size}

    def import_offline_pack(self, pack: Path) -> Path:
        """Install a model from a zip or a plain folder.

        Two layouts are accepted: an existing ``models--org--name`` cache tree (what this
        tool's own model directory looks like), or a flat folder holding the ONNX file plus
        tokenizer files, which is rewritten into the cache layout huggingface_hub expects.
        """
        cache = self.embedder.cache_dir
        cache.mkdir(parents=True, exist_ok=True)
        target = self.embedder.model_folder

        if pack.is_file() and pack.suffix.lower() == ".zip":
            staging = cache / "_offline_import"
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)
            staging.mkdir(parents=True)
            with zipfile.ZipFile(pack) as archive:
                archive.extractall(staging)
            source = self._locate_model_root(staging)
        elif pack.is_dir():
            source = self._locate_model_root(pack)
        else:
            raise ValueError(f"无法识别的离线包：{pack}")

        if source is None:
            raise ValueError("离线包里找不到 .onnx 模型文件或 tokenizer.json")

        if target.exists():
            shutil.rmtree(target, ignore_errors=True)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(source), str(target))

        # huggingface_hub needs refs/main -> snapshot directory to resolve local files.
        refs = target / "refs"
        snapshots = target / "snapshots"
        if snapshots.exists():
            entries = [entry for entry in snapshots.iterdir() if entry.is_dir()]
            if entries and not refs.exists():
                refs.mkdir(parents=True, exist_ok=True)
                (refs / "main").write_text(entries[0].name, encoding="utf-8")
        if not self.embedder.is_cached():
            raise ValueError("离线包安装后仍未找到 .onnx，请检查包内容")
        return target

    @staticmethod
    def _locate_model_root(root: Path) -> Path | None:
        """Find either a models-- cache tree or a flat directory holding the model files."""
        for candidate in root.rglob("models--*"):
            if candidate.is_dir() and any(candidate.rglob("*.onnx")):
                return candidate
        for candidate in [root, *(item for item in root.rglob("*") if item.is_dir())]:
            onnx = list(candidate.glob("*.onnx"))
            tokenizer = list(candidate.glob("tokenizer.json"))
            if onnx and tokenizer:
                snapshot = candidate / "snapshots" / "offline"
                snapshot.parent.mkdir(parents=True, exist_ok=True)
                snapshot.mkdir(exist_ok=True)
                for file in candidate.iterdir():
                    if file.is_file():
                        shutil.move(str(file), str(snapshot / file.name))
                (candidate / "refs").mkdir(parents=True, exist_ok=True)
                (candidate / "refs" / "main").write_text("offline", encoding="utf-8")
                return candidate
        return None

    # ------------------------------------------------------------------ heavy

    def _op_import(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        roots = [Path(str(item)) for item in args.get("roots", [])]
        if not roots:
            raise ValueError("没有指定要导入的目录")

        for root in roots:
            if not root.exists():
                raise ValueError(f"路径不存在：{root}")

        totals = {"added": 0, "updated": 0, "deleted": 0, "renamed": 0, "skipped": 0}
        summary: list[str] = []

        for root in roots:
            if cancel.is_set():
                return {"cancelled": True, "summary": summary, "totals": totals}
            source_id = self.db.add_source(root, kind="folder" if root.is_dir() else "file")
            run_id = self.db.start_run(source_id)
            files = scan_markdown(root)
            total = max(len(files), 1)

            def report(done: int, _total: int, text: str, _root=root, _total_files=total) -> None:
                progress(done, _total_files, f"{_root.name}: {text}")

            stats = sync_source(self.db, source_id, root, progress=report)
            self.db.commit()
            self.db.finish_run(run_id, status="ok", stats=stats.as_dict())
            debug_log(f"import: synced {root.name} -> {stats.summary()}")
            for key in totals:
                totals[key] += stats.as_dict().get(key, 0)
            summary.append(f"{root.name}: {stats.summary()}")

            # Automatic organisation: every imported source gets its own collection.
            collection_id = self.db.auto_collection_for_source(source_id)
            document_ids = [doc.id for doc in self.db.documents_for_source(source_id, status="active")]
            if document_ids:
                self.db.assign_documents(collection_id, document_ids)
            debug_log(f"import: organised {len(document_ids)} documents into collection {collection_id}")

        # Embedding is an accelerator, never a prerequisite. Two rules here:
        #  1. never start a 90 MB model download behind the user's back - if the model is not
        #     already loaded or cached, ingest text only and say how to finish the job;
        #  2. a model problem (unwritable cache, missing runtime) must not fail the import,
        #     because the text index is already complete and searchable.
        usable_model = self.embedder.loaded or self.embedder.is_cached()
        if args.get("no_embed"):
            summary.append("按请求跳过向量化")
        elif not usable_model:
            summary.append("向量化未执行（模型未加载）：点「一键加载模型」后再同步一次即可补齐")
        elif cancel.is_set():
            summary.append("向量化未执行（已取消）")
        else:
            self._sync_vector_dim()
            debug_log(f"import: embedding start (vec_enabled={self.db.vec_enabled} loaded={self.embedder.loaded})")
            try:
                embedded = embed_missing_chunks(
                    self.db,
                    self.embedder,
                    batch_size=8,
                    progress=lambda done, total, text: progress(done, total, f"向量化 {text}"),
                )
                debug_log(f"import: embedding done -> {embedded}")
                summary.append(f"新增向量 {embedded} 块")
                totals["embedded"] = embedded
            except Exception as exc:  # noqa: BLE001 - keep the text index usable
                debug_log(f"import: embedding failed -> {type(exc).__name__}: {exc}")
                totals["embedded"] = 0
                totals["embedding_error"] = f"{type(exc).__name__}: {exc}"
                summary.append(f"向量化失败（全文检索仍可用）：{exc}")

        return {"cancelled": cancel.is_set(), "summary": summary, "totals": totals}

    def _op_rebuild_fts(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        """Rebuild the full-text index in batches so progress is real and cancelling works.

        Implemented here rather than as a single database call because the front end needs
        progress on a potentially large table, and because the store layer stays untouched.
        """
        from knowledge_base.textutil import to_grams

        rows = self.db.query("SELECT id, body, heading_path FROM chunks ORDER BY id")
        total = len(rows)
        batch_size = 500
        done = 0
        self.db.execute("DELETE FROM chunks_fts")
        self.db.commit()
        for start in range(0, total, batch_size):
            if cancel.is_set():
                return {"chunks": done, "cancelled": True}
            for row in rows[start : start + batch_size]:
                self.db.execute(
                    "INSERT INTO chunks_fts(rowid, body_grams, heading_grams) VALUES(?, ?, ?)",
                    (row["id"], to_grams(row["body"]), to_grams(row["heading_path"])),
                )
            self.db.commit()
            done = min(start + batch_size, total)
            progress(done, total, "重建全文索引")
        return {"chunks": done, "cancelled": False}

    def _op_purge(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        removed = purge_deleted(self.db)
        return {"removed": removed}

    def _op_vacuum(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        progress(0, 1, "整理数据库…")
        self.db.execute("VACUUM")
        self.db.commit()
        return {"ok": True}

    def _op_reindex_vectors(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        """Re-embed everything (used after switching to a model with a different dimension)."""
        self.db.drop_vectors()
        total = len(self.db.missing_embeddings(self.model_id))
        embedded = embed_missing_chunks(
            self.db, self.embedder, batch_size=8, progress=progress
        )
        return {"embedded": embedded, "pending": total}

    # ----------------------------------------------------------------- close

    def close(self) -> None:
        try:
            self.db.close()
        except Exception:  # noqa: BLE001
            pass


def error_payload(exc: BaseException) -> dict:
    return {"error": f"{type(exc).__name__}: {exc}", "traceback": traceback.format_exc()}


__all__ = ["BackendService", "HEAVY_OPS", "LIGHT_OPS", "Progress", "error_payload"]
