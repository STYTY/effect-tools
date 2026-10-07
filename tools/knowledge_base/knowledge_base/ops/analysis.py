"""Facets, seeds, filing suggestions and the analysis pipeline.

Everything here is rule-based and incremental by construction: only chunks without facets are
extracted, and the agent (when one is configured) is an *addition* to the local rules - a failure
there must never lose the local result.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path

from knowledge_base.diagnostics import debug_log
from knowledge_base.ops.registry import Progress, op


class AnalysisOps:
    """Extraction, seed examples and the suggestions they produce."""

    @op("list_facets")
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

    @op("list_seeds")
    def _op_list_seeds(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        collection_id = int(args["collection_id"])
        return {
            "collection_id": collection_id,
            "seeds": [
                {"id": row["id"], "text": row["text"], "created_at": row["created_at"]}
                for row in self.db.seeds_for_collection(collection_id)
            ],
        }

    @op("remove_seed")
    def _op_remove_seed(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        self.db.remove_seed(int(args["seed_id"]))
        return {"removed": int(args["seed_id"])}

    @op("seed_counts")
    def _op_seed_counts(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        """How many seed examples each collection has (the A layer's only input)."""
        return {"seeds": {str(key): value for key, value in self.db.seed_counts().items()}}

    @op("add_seed")
    def _op_add_seed(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        """Register one seed snippet for a collection (the few-shot examples of the A layer)."""
        self.db.add_seed(int(args["collection_id"]), str(args.get("text") or ""))
        return {"seeds": self.db.seed_counts()}

    @op("document_facets")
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

    @op("list_suggestions")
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

    @op("apply_suggestions", heavy=True)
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

    @op("analyze", heavy=True)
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
                if not payload:
                    continue
                # The merge itself lives in the agent domain, next to the file-inbox path that
                # has to stay byte-for-byte identical to this one.
                if self._merge_agent_facets(int(entry["id"]), payload, labels):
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
            # The agent's own judgement, when present, is a strong signal: weight it above the
            # trained head, which only ever sees embeddings.
            agent_labels = self.db.agent_labels_for_document(document.id)
            if agent_labels:
                fused = analyze.fuse_scores(prototype, agent_labels, head_weight=0.6)
            elif head.weights:
                fused = analyze.fuse_scores(prototype, head.predict(vector))
            else:
                fused = list(prototype)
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
