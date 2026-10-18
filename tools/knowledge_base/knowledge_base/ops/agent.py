"""The agent bridge: the optional CLI command and the file-inbox protocol.

The inbox is the primary interface because it cannot be broken by an agent changing its command
line: tasks are written as folders, results are read back as JSON. Absorption only *stages* what
an agent wrote (see :mod:`knowledge_base.ops.staging`): the live tables change when the user
accepts an item, never automatically.

The queue surface (「智能体队列」) reads the same ``agent_queue`` operation, extended here with a
structured listing: outbox (waiting), inbox (results ready) and history (already absorbed). Each
pending task carries a *preview* of what absorbing it would stage - sections, labels, summaries and
proposals - so the review gate can be trusted before the write instead of after it.
"""

from __future__ import annotations

import json
import os
import shutil
import threading
import time
from pathlib import Path

from knowledge_base.ops.registry import Progress, op


class AgentOps:
    """Configure the agent, export task packages and absorb what it wrote."""

    def _agent_command(self) -> str:
        from knowledge_base import agent

        return agent.resolve_command(self.db.get_meta("agent_command"))

    @op("agent_status")
    def _op_agent_status(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        from knowledge_base import agent

        info = agent.status(self.db.get_meta("agent_command") or None)
        info["contract"] = agent.describe_contract()
        return info

    @op("set_agent")
    def _op_set_agent(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        from knowledge_base import agent

        command = str(args.get("command") or "").strip()
        self.db.set_meta("agent_command", command)
        if command:
            os.environ[agent.ENV_COMMAND] = command
        else:
            os.environ.pop(agent.ENV_COMMAND, None)
        return self._op_agent_status({}, progress, cancel)

    def _queue_base(self) -> Path | None:
        configured = self.db.get_meta("agent_queue")
        return Path(configured) if configured else None

    def _candidate_labels(self) -> list[str]:
        """The categories an agent may file into: **user** categories only.

        Import-mirror collections (``kind='source'``) are bookkeeping - one per imported folder -
        and they are not a taxonomy. Before this filter a fresh library exported the folder name as
        its only candidate ("corpus"), so an agent was told to "choose only from this list" with a
        list that contains no real category. When this returns nothing the README switches to
        ``suggested_categories`` (free-form proposals, reviewed before anything is created).
        """
        return [
            row.name
            for row in self.db.list_collections()
            if str(getattr(row, "kind", "") or "manual") != "source"
        ]

    def _document_sections(self, document) -> list[dict]:
        """The document's chunks in the wire form the agent contract expects.

        Shared by the export operation, the post-import automatic export and the UI's 「AI 整理」
        action, so all three describe a document the same way. Capped in ``agent.section_entries``
        (40 sections, 1200 characters each) to keep a task package small.
        """
        from knowledge_base import agent

        return agent.section_entries(self.db.chunks_for_document(document.id))

    @op("export_agent_tasks")
    def _op_export_agent_tasks(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        """Write task packages for the file-inbox protocol.

        Nothing here depends on how the agent is invoked: the package contains one file per
        document plus a README that names the exact path to write results to. ``document_ids``
        narrows the export to specific documents (the document view's 「AI 整理」 action uses it);
        :meth:`_export_tasks_for` is the same code without the argument parsing.
        """
        documents = self._scoped_documents(args.get("collection_id"))
        wanted = {int(item) for item in (args.get("document_ids") or [])}
        if wanted:
            documents = [document for document in documents if int(document.id) in wanted]
        batch = max(int(args.get("batch") or 8), 1)
        return self._export_tasks_for(documents, batch=batch, progress=progress, cancel=cancel)

    def _export_tasks_for(self, documents, *, batch: int = 8, progress: Progress, cancel: threading.Event) -> dict:
        from knowledge_base import agent

        labels = self._candidate_labels()
        texts: list[dict] = []
        for index, document in enumerate(documents, start=1):
            if cancel.is_set():
                break
            progress(index, len(documents), f"导出 {Path(document.rel_path).name}")
            try:
                text = Path(document.abs_path).read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            texts.append(
                {
                    "id": document.id,
                    "rel_path": document.rel_path,
                    "text": text,
                    "sections": self._document_sections(document),
                }
            )

        created: list[dict] = []
        for start in range(0, len(texts), batch):
            if cancel.is_set():
                break
            created.append(
                agent.export_task(
                    self._queue_base(),
                    documents=texts[start : start + batch],
                    labels=labels,
                    # The URL only - never a token.  The README can point an agent at the live API;
                    # the credential stays something the user hands over separately.
                    api_url=self._api_url(),
                )
            )
        return {
            "tasks": created,
            "documents": sum(len(item["documents"]) for item in created),
            "queue": str(agent.queue_root(self._queue_base())),
        }

    # ----------------------------------------------------------- structured listing

    @op("agent_queue")
    def _op_agent_queue(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        """The queue as three groups: outbox (waiting), inbox (ready) and processed (history).

        Light, deliberately: it only reads the task folders and the small JSON files an agent
        already wrote - the same files the old listing read to answer "is a result ready?". It never
        embeds, never imports and never touches a document body, so it is safe to answer on the
        worker's main loop while a heavy job runs.

        Each pending task also carries ``preview``: what absorbing it would *stage*, counted with
        the same rules the staging path applies (unknown labels dropped, chunk ids validated against
        the document), so the number shown before the write is the number the review surface shows.
        """
        from knowledge_base import agent

        base = self._queue_base()
        root = agent.queue_root(base)
        labels = self._candidate_labels()
        status = agent.status(self.db.get_meta("agent_command") or None)

        tasks: list[dict] = []
        inbox: list[dict] = []
        for folder in agent.pending_tasks(base):
            entry = self._queue_entry(folder, labels)
            if entry["state"] == "ready":
                inbox.append(entry)
            tasks.append(entry)

        processed = self._processed_entries(root, labels)
        # The legacy fields are kept: ``_render_queue`` in settings and the existing tests read
        # ``pending_count`` / ``ready_count`` / ``root`` / ``help``. New consumers use the groups.
        return {
            "root": str(root),
            "agent": {
                "configured": status["configured"],
                "command": status["command"],
                "mode": status["mode"],
            },
            "candidate_labels": labels,
            "tasks": tasks,
            "inbox": inbox,
            "processed": processed,
            "pending": [
                {"task": item["id"], "ready": item["state"] == "ready", "note": item["note"]}
                for item in tasks
            ],
            "pending_count": len(tasks),
            "ready_count": len(inbox),
            "outbox_count": len(tasks),
            "processed_count": len(processed),
            "help": agent.result_scanner_snippet(),
        }

    @staticmethod
    def _task_created_at(folder: Path) -> str:
        """When the package was written: task.json's timestamp, else the folder's mtime."""
        payload = AgentOps._read_task_json(folder)
        created = str(payload.get("created_at") or "").strip()
        if created:
            return created
        try:
            return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(folder.stat().st_mtime))
        except OSError:
            return ""

    @staticmethod
    def _read_task_json(folder: Path) -> dict:
        path = Path(folder) / "task.json"
        try:
            payload = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError):
            return {}
        return payload if isinstance(payload, dict) else {}

    def _queue_entry(self, folder: Path, labels: list[str]) -> dict:
        from knowledge_base import agent

        entries, reason = agent.read_results(folder)
        files = agent.result_files(folder)
        if entries:
            state = "ready"
        elif files:
            state = "failed"  # a result file exists but cannot be parsed: stay for a retry
        else:
            state = "pending"
        metadata = self._read_task_json(folder)
        document_ids = [int(item) for item in metadata.get("document_ids") or [] if str(item).isdigit()]
        if not document_ids:
            document_ids = sorted(
                int(path.stem) for path in (Path(folder) / "documents").glob("*.md") if path.stem.isdigit()
            )
        return {
            "id": Path(folder).name,
            "path": str(folder),
            "created_at": self._task_created_at(folder),
            "documents": document_ids,
            "document_count": len(document_ids),
            "state": state,
            "result_files": files,
            "note": reason if state != "ready" else "",
            "preview": self._preview_entries(entries, labels),
            "prompt": agent.task_prompt(folder),
        }

    def _processed_entries(self, root: Path, labels: list[str], *, limit: int = 50) -> list[dict]:
        """Absorbed tasks, newest first: the audit trail the history group shows."""
        from knowledge_base import agent

        base = Path(root) / agent.PROCESSED_DIRNAME
        if not base.is_dir():
            return []
        folders = sorted((item for item in base.iterdir() if item.is_dir()), key=lambda item: item.name, reverse=True)
        result: list[dict] = []
        for folder in folders[:limit]:
            entry = self._queue_entry(folder, labels)
            entry["state"] = "processed"
            entry["absorbed_at"] = self._processed_at(folder)
            result.append(entry)
        return result

    @staticmethod
    def _processed_at(folder: Path) -> str:
        try:
            return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(folder.stat().st_mtime))
        except OSError:
            return ""

    def _preview_entries(self, entries: list[dict], labels: list[str]) -> dict:
        """What absorbing these results would write, counted the way the absorb path writes it.

        Rule-for-rule the same filters the staging path applies: a label not in the candidate list
        is dropped, a section whose ``chunk_id`` is not this document's chunk is dropped, and
        ``enrich`` is counted as proposals, not content. That is what makes the number trustworthy
        before absorption.
        """
        from knowledge_base import agent, proposals

        counts = {
            "sections": 0,
            "labels": 0,
            "summaries": 0,
            "proposals": 0,
            "new_labels": 0,
            "documents": 0,
        }
        chunk_ids: dict[int, set[int]] = {}
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            try:
                document_id = int(entry.get("id"))
            except (TypeError, ValueError):
                continue
            if document_id not in chunk_ids:
                chunk_ids[document_id] = self.db.chunk_ids_for_document(document_id)
            valid = chunk_ids[document_id]
            if not valid:
                continue
            counts["documents"] += 1
            normalized = agent.normalize(entry, labels)
            document_rows = normalized["facets"]
            if any(row[0] == "summary" for row in document_rows):
                counts["summaries"] += 1
            counts["labels"] += sum(1 for row in document_rows if row[0] == "label")
            for section in normalized["sections"]:
                if int(section["chunk_id"]) not in valid:
                    continue
                rows = section["facets"]
                if any(row[0] == "topic" for row in rows):
                    counts["sections"] += 1
                counts["labels"] += sum(1 for row in rows if row[0] == "label")
            counts["proposals"] += len(proposals.normalize_enrichment(entry.get("enrich")))
            counts["new_labels"] += len(normalized.get("suggested_categories") or [])
        counts["total"] = sum(
            counts[key] for key in ("sections", "labels", "summaries", "proposals", "new_labels")
        )
        return counts

    @op("archive_agent_task")
    def _op_archive_agent_task(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        """Move one task to ``processed/`` **without absorbing it**.

        The outbox's 「归档」 action. Kept separate from absorbing on purpose: "I do not want this
        result" and "I want this result applied" are different decisions, and folding them together
        is how a discard button silently writes data.
        """
        from knowledge_base import agent

        task = str(args.get("task") or "").strip()
        if not task:
            raise ValueError("没有指定任务")
        base = self._queue_base()
        folder = agent.queue_root(base) / agent.PENDING_DIRNAME / task
        if not folder.is_dir():
            raise ValueError(f"任务不存在：{task}")
        destination = agent.queue_root(base) / agent.PROCESSED_DIRNAME / task
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.exists():
            shutil.rmtree(destination, ignore_errors=True)
        shutil.move(str(folder), str(destination))
        return {"archived": 1, "task": task}

    # ------------------------------------------------------------------ staging

    @staticmethod
    def _staged_kind(dimension: str) -> str:
        """The review-surface kind a normalised facet dimension belongs to ("" = not stageable)."""
        if dimension in ("summary", "tag", "topic", "label"):
            return dimension
        if dimension.startswith("entity:"):
            return "entity"
        return ""

    def _stage_one(
        self,
        counts: dict,
        batch_id: int,
        document_id: int,
        chunk_id: int,
        kind: str,
        dimension: str,
        value: str,
        score: float,
        *,
        before: str = "",
        present: bool = False,
        quoted: str = "",
    ) -> None:
        """Stage one item and count the outcome; the database decides remembered vs new."""
        result = self.db.stage_change(
            batch_id=batch_id,
            doc_id=document_id,
            chunk_id=chunk_id,
            kind=kind,
            dimension=dimension,
            value=value,
            score=score,
            before=before,
            already_present=present,
            quoted=quoted,
        )
        if result == "staged":
            counts["staged"] = int(counts.get("staged") or 0) + 1
            if kind == "topic":
                counts["sections"] = int(counts.get("sections") or 0) + 1
        elif result == "already_present":
            counts["already_present"] = int(counts.get("already_present") or 0) + 1
        else:
            counts["remembered"] = int(counts.get("remembered") or 0) + 1

    @staticmethod
    def _entry_quote(entry: dict) -> str:
        """The supporting sentence an agent attached to a whole document entry or section."""
        if not isinstance(entry, dict):
            return ""
        return str(entry.get("quoted") or "").strip()

    @staticmethod
    def _item_quote(entry: dict, dimension: str, value: str) -> str:
        """A per-item quote for an entity or label, matched by its normalised value.

        The wire format is optional and additive: ``{"label": "版本", "value": "v7.1.9",
        "quoted": "..."}``. Older agents simply omit it, and ``agent.normalize`` is untouched -
        it only ever returned the facet row, so the quote is read from the raw payload here.
        """
        if not isinstance(entry, dict):
            return ""
        if dimension.startswith("entity:"):
            for entity in entry.get("entities") or []:
                if not isinstance(entity, dict):
                    continue
                if str(entity.get("value") or "").strip()[:200] == value:
                    return str(entity.get("quoted") or "").strip()
        elif dimension == "label":
            for item in entry.get("labels") or []:
                if isinstance(item, dict) and str(item.get("label") or "").strip()[:60] == value:
                    return str(item.get("quoted") or "").strip()
        return ""

    def _stage_agent_result(
        self, document_id: int, payload: dict, labels: list[str], batch_id: int
    ) -> dict:
        """Put one agent answer into the staging area. **Writes no live row.**

        This is the single absorption path, shared by the file inbox
        (:meth:`_op_collect_agent_results`) and the live agent pass
        (:meth:`AnalysisOps._agent_enrich`). It only ever writes ``staged_changes``:

        * document-level facets (summary / tag / entity / label) target the document's first chunk;
        * ``sections`` rows target the chunk the answer names, and only when that chunk really
          belongs to this document - a chunk id is just a number in JSON, and mis-attributing a
          topic to another document would corrupt both;
        * ``suggested_categories`` become ``new_label`` items (the reason is kept in ``before`` so
          accepting can create the category *with* its description);
        * ``enrich`` stays a review proposal (its content-lock semantics are unchanged) and is
          additionally staged as a ``content`` item, so one surface reviews the whole batch.

        ``already_present`` is computed here, against the live table, and recorded as a state: the
        reviewer sees "已存在" instead of being asked about a no-op. A previously rejected item is
        not staged again at all.
        """
        from knowledge_base import agent

        counts = {
            "documents": 0,
            "staged": 0,
            "already_present": 0,
            "remembered": 0,
            "sections": 0,
            "content": 0,
        }
        chunks = self.db.chunks_for_document(int(document_id))
        if not chunks:
            return counts
        normalized = agent.normalize(payload, labels)
        first_chunk = int(chunks[0].id)
        valid = {int(chunk.id) for chunk in chunks}
        document_quote = self._entry_quote(payload)
        raw_sections: dict[int, dict] = {}
        for item in payload.get("sections") or []:
            if not isinstance(item, dict):
                continue
            try:
                raw_sections[int(item.get("chunk_id"))] = item
            except (TypeError, ValueError):
                continue

        for row in normalized["facets"]:
            dimension, value, score = str(row[0]), str(row[1]), float(row[2])
            kind = self._staged_kind(dimension)
            if not kind:
                continue
            self._stage_one(
                counts,
                batch_id,
                document_id,
                first_chunk,
                kind,
                dimension,
                value,
                score,
                present=self.db.facet_exists(first_chunk, dimension, value),
                quoted=self._item_quote(payload, dimension, value) or document_quote,
            )

        for section in normalized["sections"]:
            chunk_id = int(section["chunk_id"])
            if chunk_id not in valid:
                continue
            raw_section = raw_sections.get(chunk_id) or {}
            section_quote = self._entry_quote(raw_section) or document_quote
            for row in section["facets"]:
                dimension, value, score = str(row[0]), str(row[1]), float(row[2])
                kind = self._staged_kind(dimension)
                if not kind:
                    continue
                self._stage_one(
                    counts,
                    batch_id,
                    document_id,
                    chunk_id,
                    kind,
                    dimension,
                    value,
                    score,
                    present=self.db.facet_exists(chunk_id, dimension, value),
                    quoted=self._item_quote(raw_section, dimension, value) or section_quote,
                )

        existing_collections = {row.name for row in self.db.list_collections()}
        for suggestion in normalized["suggested_categories"]:
            name = str(suggestion.get("name") or "").strip()
            if not name:
                continue
            self._stage_one(
                counts,
                batch_id,
                document_id,
                0,  # document-level: a category is not attached to a chunk
                "new_label",
                "category",
                name,
                1.0,
                before=str(suggestion.get("reason") or ""),
                present=name in existing_collections,
            )

        for proposal_id in self._queue_enrichment_proposals(document_id, payload):
            self._stage_one(
                counts, batch_id, document_id, 0, "content", "content", str(proposal_id), 1.0
            )
            counts["content"] = int(counts.get("content") or 0) + 1

        if counts["staged"] or counts["already_present"] or counts["remembered"]:
            counts["documents"] = 1
        return counts

    def _queue_enrichment_proposals(self, document_id: int, payload: dict) -> list[int]:
        """Queue the agent's ``enrich`` entries as review proposals; return their ids.

        Why this exists: an agent knows nothing about which paragraphs the user has already read
        and approved, so letting it append text directly would be exactly the silent overwrite the
        review gate forbids. The entries therefore become proposals (``agent_enrich``), which the
        staging surface accepts or rejects; acceptance is what creates the chunk.
        """
        from knowledge_base import proposals

        queued: list[int] = []
        for entry in proposals.normalize_enrichment(payload.get("enrich")):
            proposal_id = proposals.add_proposal(
                self.db,
                document_id=int(document_id),
                chunk_id=None,  # no target row: acceptance appends the text as a new chunk
                text=entry["text"],
                kind=proposals.KIND_ENRICH,
                source=proposals.SOURCE_AGENT,
                title=entry.get("title"),
            )
            if proposal_id is not None:
                queued.append(int(proposal_id))
        return queued

    @op("collect_agent_results")
    def _op_collect_agent_results(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        """Stage whatever agents wrote, then archive each task under ``processed/``.

        **Nothing is applied here.** Every summary, tag, entity, section topic, label, suggested
        category and content proposal becomes an item in a staged batch; the live tables
        (``chunk_facets`` / ``document_collections`` / ``content_locks``) are untouched until the
        user accepts an item in 「待审核变更」. That is the user's git-merge requirement.

        ``tasks`` narrows the run to specific task ids (the queue surface's per-row 「吸收结果」);
        an empty/missing value means "every pending task".

        Idempotent by construction: a task is moved once staged, and staging the same item twice is
        an ``INSERT OR IGNORE`` on the batch's unique key.
        """
        from knowledge_base import agent

        base = self._queue_base()
        labels = self._candidate_labels()
        wanted = {str(item) for item in (args.get("tasks") or []) if str(item).strip()}
        tasks = [
            folder
            for folder in agent.pending_tasks(base)
            if not wanted or folder.name in wanted
        ]
        totals = {
            "documents": 0,
            "staged": 0,
            "already_present": 0,
            "remembered": 0,
            "sections": 0,
            "proposals": 0,
        }
        archived = 0
        batches: list[int] = []
        skipped: list[str] = []

        for index, folder in enumerate(tasks, start=1):
            if cancel.is_set():
                break
            entries, reason = agent.read_results(folder)
            if not entries:
                skipped.append(reason or folder.name)
                continue
            progress(index, len(tasks), f"暂存 {folder.name}")
            batch_id = self.db.staged_batch(folder.name, source="agent")
            batches.append(batch_id)
            for entry in entries:
                try:
                    document_id = int(entry.get("id"))
                except (TypeError, ValueError):
                    continue
                counts = self._stage_agent_result(document_id, entry, labels, batch_id)
                totals["documents"] += counts["documents"]
                totals["staged"] += counts["staged"]
                totals["already_present"] += counts["already_present"]
                totals["remembered"] += counts["remembered"]
                totals["sections"] += counts["sections"]
                totals["proposals"] += counts["content"]
            self.db.close_batch_if_reviewed(batch_id)
            destination = agent.queue_root(base) / agent.PROCESSED_DIRNAME / folder.name
            destination.parent.mkdir(parents=True, exist_ok=True)
            if destination.exists():
                shutil.rmtree(destination, ignore_errors=True)
            shutil.move(str(folder), str(destination))
            archived += 1
        return {
            "documents": totals["documents"],
            "staged": totals["staged"],
            "already_present": totals["already_present"],
            "remembered": totals["remembered"],
            "sections": totals["sections"],
            "proposals": totals["proposals"],
            #: Live rows written by absorption. Always 0, and reported explicitly so a caller can
            #: assert the promise instead of inferring it from an absence.
            "written": 0,
            "batches": batches,
            "tasks": archived,
            "skipped": skipped,
            "queue": str(agent.queue_root(base)),
        }

    @op("set_agent_queue")
    def _op_set_agent_queue(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        path = str(args.get("path") or "").strip()
        self.db.set_meta("agent_queue", path)
        info = self._op_agent_queue({}, progress, cancel)
        info["configured"] = path
        return info
