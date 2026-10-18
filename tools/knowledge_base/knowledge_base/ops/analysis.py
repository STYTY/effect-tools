"""Facets, seeds, filing suggestions and the analysis pipeline.

Everything here is rule-based and incremental by construction: only chunks without facets are
extracted, and the agent (when one is configured) is an *addition* to the local rules - a failure
there must never lose the local result.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from knowledge_base.diagnostics import debug_log
from knowledge_base.ops.registry import Progress, op
from knowledge_base.store import DocumentRow, SEED_DESCRIPTION, SEED_SAMPLE


class AnalysisOps:
    """Extraction, seed examples and the suggestions they produce."""

    @op("list_facets")
    def _op_list_facets(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        payload = {
            "dimensions": [
                {"dimension": name, "values": values, "documents": docs}
                for name, values, docs in self.db.facet_dimension_counts()
            ],
            # Every registered dimension, canonical and unknown alike. An unknown one is not an
            # error - it is a term nobody has reviewed yet, and this is where that review starts.
            "terms": [
                {
                    "dimension": row["dimension"],
                    "canonical": row["canonical"],
                    "aliases": self._term_aliases(row["aliases"]),
                    "language": row["language"],
                }
                for row in self.db.facet_terms()
            ],
        }
        dimension = args.get("dimension")
        if dimension:
            payload["values"] = [
                {"value": value, "documents": docs}
                for value, docs in self.db.facet_value_counts(str(dimension))
            ]
        return payload

    @staticmethod
    def _term_aliases(raw: object) -> list[str]:
        """Decode ``facet_terms.aliases`` for the review surface; tolerate a hand-edited row."""
        if isinstance(raw, (list, tuple)):
            return [str(item) for item in raw]
        text = str(raw or "").strip()
        if not text:
            return []
        try:
            parsed = json.loads(text)
        except ValueError:
            return [item.strip() for item in text.split(",") if item.strip()]
        if isinstance(parsed, list):
            return [str(item) for item in parsed]
        return []

    @op("list_seeds")
    def _op_list_seeds(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        collection_id = int(args["collection_id"])
        return {
            "collection_id": collection_id,
            "seeds": [
                {
                    "id": row["id"],
                    "text": row["text"],
                    "kind": row["kind"],
                    "kind_label": "分类说明" if row["kind"] == SEED_DESCRIPTION else "种子",
                    "created_at": row["created_at"],
                }
                for row in self.db.seeds_for_collection(collection_id)
            ],
        }

    @op("remove_seed")
    def _op_remove_seed(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        self.db.remove_seed(int(args["seed_id"]))
        return {"removed": int(args["seed_id"])}

    @op("seed_counts")
    def _op_seed_counts(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        """How many seed examples AND category descriptions each collection has.

        ``descriptions`` is separate rather than folded into ``seeds``: the tree labels them
        differently (``种子2`` vs ``说明``), and a description is one per category, not a sample.
        """
        return {
            "seeds": {str(key): value for key, value in self.db.seed_counts().items()},
            "descriptions": {
                str(key): value for key, value in self.db.description_counts().items()
            },
        }

    @op("add_seed")
    def _op_add_seed(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        """Register one seed snippet for a collection (the few-shot examples of the A layer)."""
        kind = SEED_DESCRIPTION if args.get("kind") == SEED_DESCRIPTION else SEED_SAMPLE
        self.db.add_seed(int(args["collection_id"]), str(args.get("text") or ""), kind=kind)
        return self._op_seed_counts({}, progress, cancel)

    @op("set_collection_description")
    def _op_set_collection_description(
        self, args: dict, progress: Progress, cancel: threading.Event
    ) -> dict:
        """Set (or clear, with an empty string) a category's one-line description.

        A description is prototype text like a seed - it goes through the same embedding and
        comparison - but it answers a different question: a *fresh* library has no sample seeds at
        all, and without a description the classifier has nothing to compare against. This is what
        makes the no-agent fallback usable on day one.
        """
        collection_id = int(args["collection_id"])
        self.db.set_description(collection_id, str(args.get("text") or ""))
        return {
            "collection_id": collection_id,
            "description": self.db.description_for_collection(collection_id),
            **self._op_seed_counts({}, progress, cancel),
        }

    @op("document_facets")
    def _op_document_facets(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        """The document's facets, plus where they sit and what the filing stage decided.

        The section topics are attached to the section's own chunk, so ``ordinal`` and
        ``heading_path`` travel with every row: the document view can then print "某小节：一句话主题"
        instead of a flat list that hides which section is about what. ``filing`` tells the view
        which of the two honest outcomes to show - a suggestion with its confidence, or the explicit
        「置信度不足，未给出建议」 - instead of leaving a bare blank.
        """
        document_id = int(args["document_id"])
        rows = self.db.facets_with_chunks_for_document(document_id)
        return {
            "facets": [
                {
                    "dimension": row["dimension"],
                    "value": row["value"],
                    "score": float(row["score"]),
                    # ``source`` is what lets the view say 置信度 (agent/model) or 相似度
                    # (embedding/similarity) instead of printing a bare number.
                    "source": str(row["source"] or ""),
                    "chunk_id": row["chunk_id"],
                    "ordinal": int(row["ordinal"]),
                    "heading_path": row["heading_path"] or "",
                    # The supporting sentence, when acceptance recorded one. ``quoted``/``spans``
                    # are NULL/-1 for a rule-extracted facet and for an accepted facet whose
                    # chunk no longer contains the value.
                    "quoted": str(row["quoted"] or ""),
                    "span_start": int(row["span_start"]) if row["span_start"] is not None else -1,
                    "span_end": int(row["span_end"]) if row["span_end"] is not None else -1,
                }
                for row in rows
            ],
            "filing": self._filing_status(document_id),
        }

    def _filing_status(self, document_id: int) -> dict:
        """What the last analysis concluded for this document, as a UI-ready verdict."""
        rows = self.db.suggestions_for_document(document_id)
        if rows:
            best = rows[0]
            return {
                "state": "suggested",
                "collection_name": best["collection_name"],
                "collection_id": int(best["collection_id"]),
                "score": round(float(best["score"]), 4),
                "method": best["method"],
            }
        try:
            last = json.loads(self.db.get_meta("filing_last") or "{}")
        except ValueError:
            last = {}
        if not isinstance(last, dict):
            last = {}
        if last.get("abstained"):
            return {
                "state": "abstained",
                "min_margin": last.get("min_margin"),
                "method": last.get("method") or "no-confidence",
            }
        return {
            "state": "unknown",
            "method": last.get("method") or "",
            "min_margin": last.get("min_margin"),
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

        Incremental by construction: a chunk is skipped when ``chunk_analysis`` says the current
        engine already looked at it, so running this after every import only touches what changed.
        The state row is written even when extraction finds nothing - that is what makes "the
        second run processes 0 chunks" true rather than approximately true. Extraction is
        rule-based (exact and free); when an agent command is configured the documents are also
        sent there for summary/tags/entities and the results are merged.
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
                # The vocabulary hook: ``版本`` and ``VERSION`` must land under the one canonical
                # dimension, exactly as they do when staging an agent answer.
                rows = analyze.canonical_facet_rows(rows, self.db.resolve_facet_dimension)
                self.db.replace_facets(chunk.id, document.id, rows)
                # Record the state *after* the facets, and unconditionally: a chunk that yields
                # no facets is analysed, not un-analysed (the evaluation found exactly one such
                # chunk being re-processed on every pass).
                self.db.record_analysis(chunk.id, facet_count=len(rows))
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
                documents_seen, staged = self._agent_enrich(documents, command, progress, cancel)
                agent_note = (
                    f"智能体补充 {documents_seen} 篇：{staged} 项已进入「待审核变更」，待你逐条确认"
                )
            except Exception as exc:  # noqa: BLE001 - local facets stand on their own
                agent_note = f"智能体不可用：{exc}"
                debug_log(f"analyze: agent -> {exc}")

        filing = (
            self._suggest_filings(documents, progress, cancel)
            if args.get("suggest", True)
            else {
                "count": 0,
                "method": "skipped",
                "seeded": 0,
                "samples": len(self.db.seed_counts()),
                "described": len(self.db.description_counts()),
            }
        )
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
            "seed_samples": filing.get("samples", 0),
            "seed_descriptions": filing.get("described", 0),
            "filing_scored": filing.get("scored", 0),
            "filing_decided": filing.get("decided", 0),
            "filing_abstained": filing.get("abstained", 0),
            "abstain_rate": filing.get("abstain_rate", 0.0),
            "min_margin": filing.get("min_margin"),
            "agent": agent_note,
            "seconds": round(time.monotonic() - started, 2),
        }

    def _agent_enrich(self, documents, command: str, progress: Progress, cancel: threading.Event) -> tuple[int, int]:
        """Ask the agent about the documents and **stage** its answer: ``(documents, staged items)``.

        Staged, not written: the live-pipeline path obeys the same rule as the file inbox - every
        agent-produced item waits in 「待审核变更」 for the user. The return value is what the
        completion report quotes; nothing here changes a facet.
        """
        from knowledge_base import agent

        # User categories only: import-mirror "source" collections are bookkeeping, not a taxonomy.
        labels = self._candidate_labels()
        batch_id = self.db.staged_batch(
            f"analyze-{time.strftime('%Y%m%d-%H%M%S')}-{time.monotonic_ns()}", source="agent"
        )
        written = 0
        staged = 0
        batch: list[dict] = []

        def flush() -> None:
            nonlocal batch, written, staged
            if not batch:
                return
            result = agent.run(command, batch, labels=labels)
            if not result.ok:
                raise RuntimeError(result.reason)
            for entry in batch:
                payload = result.documents.get(int(entry["id"]))
                if not payload:
                    continue
                counts = self._stage_agent_result(int(entry["id"]), payload, labels, batch_id)
                staged += int(counts.get("staged") or 0)
                if counts.get("documents"):
                    written += 1
            batch = []

        for document in documents:
            if cancel.is_set():
                break
            try:
                text = Path(document.abs_path).read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            batch.append(
                {
                    "id": document.id,
                    "text": text,
                    # Section ids travel with the request so a section topic can be stored against
                    # the chunk it describes; an agent answer without sections is still accepted.
                    "sections": self._document_sections(document),
                }
            )
            if len(batch) >= agent.DEFAULT_BATCH:
                progress(0, 1, f"智能体分析中（已完成 {written} 篇）")
                flush()
        flush()
        self._last_agent_staged = staged
        return written, staged

    def _suggest_filings(self, documents, progress: Progress, cancel: threading.Event) -> dict:
        """Score documents against collections that have seeds (nearest prototype + head).

        The classifier is allowed to abstain: when the top-1 and the runner-up are closer than
        ``analyze.MIN_FILING_MARGIN`` no suggestion is recorded for that document, because the
        evaluation measured exactly that situation (median top1-vs-runner-up gap 0.0152, 49/83
        documents below 0.02, and a manually checked top-1 that was mostly wrong). The counts and
        the threshold travel back to the caller so the UI can say "置信度不足，未给出建议" and
        nobody has to guess why a document got nothing.
        """
        from knowledge_base import analyze

        described = len(self.db.description_counts())
        samples = len(self.db.seed_counts())

        def remember(payload: dict) -> dict:
            """Persist what this pass concluded, so the document view can explain a blank honestly.

            ``filing_last`` is a run-level summary, not per-document state: a document that has no
            suggestion row after a pass that abstained *somewhere* is exactly the 「置信度不足」 case
            the view must name. Without it, "no suggestion" and "the classifier refused" look
            identical to the user (and to a later click on a different document).
            """
            record = {
                "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "method": payload.get("method") or "",
                "abstained": int(payload.get("abstained") or 0),
                "scored": int(payload.get("scored") or 0),
                "min_margin": payload.get("min_margin"),
            }
            self.db.set_meta("filing_last", json.dumps(record, ensure_ascii=False))
            payload["described"] = described
            payload["samples"] = samples
            return payload

        seeds = self.db.all_seeds()
        if not seeds:
            return remember({"count": 0, "method": "no-seeds", "seeded": 0})
        if not (self.embedder.loaded or self.embedder.is_cached()):
            return remember({"count": 0, "method": "no-model", "seeded": len(seeds)})
        with self._embed_lock:
            if not self.embedder.ensure_model():
                return remember({"count": 0, "method": "no-model", "seeded": len(seeds)})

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
            return remember(
                {"count": 0, "method": "needs-2-collections", "seeded": len(collection_vectors)}
            )

        head = analyze.SoftmaxHead.from_json(self.db.load_head("filing") or "")

        # Pass 1: embed every document once. The classifier needs the corpus-wide distribution of
        # each category's similarity before it can score anything, and that distribution is only
        # knowable after this pass (see analyze.calibrate_categories for why it matters).
        vectors_by_document: list[tuple[DocumentRow, list[float]]] = []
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
                    for vector in self.embedder.embed_documents(
                        [chunk.body or "" for chunk in chunks[:12]]
                    )
                ]
            vector = analyze.document_vector(vectors)
            if not vector:
                continue
            vectors_by_document.append((document, vector))

        best_by_category: dict[str, list[float]] = {name: [] for name in collection_vectors}
        for _document, vector in vectors_by_document:
            for name, seeds in collection_vectors.items():
                scores = analyze.category_scores(vector, seeds)
                if scores is not None:
                    best_by_category[name].append(scores[1])
        calibration = analyze.calibrate_categories(best_by_category)

        # Pass 2: score, decide, abstain when the margin is too small to be worth a guess.
        rows: list[tuple[int, int, float]] = []
        scored = decided = abstained = 0
        for document, vector in vectors_by_document:
            decision = analyze.classify_with_margin(
                vector, collection_vectors, top=3, calibration=calibration
            )
            if not decision.ranked:
                continue
            scored += 1
            if decision.abstained:
                abstained += 1
                continue
            decided += 1
            if head.weights:
                fused = analyze.fuse_scores(decision.ranked, head.predict(vector))
            else:
                agent_labels = self.db.agent_labels_for_document(document.id)
                fused = (
                    analyze.fuse_scores(decision.ranked, agent_labels, head_weight=0.6)
                    if agent_labels
                    else decision.ranked
                )
            for label, score in fused:
                identity = by_name.get(label)
                if identity is not None and score > 0:
                    rows.append((document.id, identity, score))

        self.db.clear_suggestions()
        if rows:
            method = "prototype+head" if head.weights else "prototype"
        elif abstained:
            # Nothing was confident enough: the honest report is an explicit abstention, not a
            # bare zero that reads like "the feature did not run".
            method = "no-confidence"
        else:
            method = "prototype+head" if head.weights else "prototype"
        return remember({
            "count": self.db.record_suggestions(rows, method=method),
            "method": method,
            "seeded": len(collection_vectors),
            "scored": scored,
            "decided": decided,
            "abstained": abstained,
            "abstain_rate": round(abstained / scored, 4) if scored else 0.0,
            "min_margin": analyze.MIN_FILING_MARGIN,
        })
