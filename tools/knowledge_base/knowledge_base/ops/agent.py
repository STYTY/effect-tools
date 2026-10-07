"""The agent bridge: the optional CLI command and the file-inbox protocol.

The inbox is the primary interface because it cannot be broken by an agent changing its command
line: tasks are written as folders, results are read back as JSON. :meth:`AgentOps._merge_agent_facets`
is shared with the analysis pipeline so both paths absorb an agent's answer the same, idempotent
way.
"""

from __future__ import annotations

import os
import shutil
import threading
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

    @op("export_agent_tasks")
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

    @op("agent_queue")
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

    def _merge_agent_facets(self, document_id: int, payload: dict, labels: list[str]) -> int:
        """Append one agent answer to the facets already on a document's first chunk.

        Returns how many *new* facet rows were written. This is the single place that absorbs
        agent output, shared by the live pipeline (:meth:`AnalysisOps._agent_enrich`) and the
        file inbox (:meth:`_op_collect_agent_results`): both used to carry their own copy of the
        same "read the existing facets, drop what is known, append, write back" dance, and it was
        not obvious that the two copies had to stay identical.

        Idempotent by construction, which is what lets the inbox be drained on every start-up:
        rows whose ``(dimension, value)`` pair the chunk already carries are dropped, and the
        survivors are appended to the existing set rather than replacing it - so absorbing the
        same result twice cannot duplicate a facet.
        """
        from knowledge_base import agent

        chunks = self.db.chunks_for_document(int(document_id))
        if not chunks:
            return 0
        fresh_rows = agent.normalize(payload, labels)["facets"]
        if not fresh_rows:
            return 0
        target = chunks[0].id
        existing = [tuple(row) for row in self.db.facets_for_chunk(target)]
        known = {item[:2] for item in existing}
        fresh = [row for row in fresh_rows if row[:2] not in known]
        if not fresh:
            return 0
        self.db.replace_facets(target, int(document_id), [*existing, *fresh])
        return len(fresh)

    def _absorb_agent_enrichment(self, document_id: int, payload: dict) -> int:
        """Queue the agent's ``enrich`` entries as review proposals; never write content.

        Why this exists: an agent knows nothing about which paragraphs the user has already read
        and approved, so letting it append text directly would be exactly the silent overwrite the
        review gate forbids. The entries therefore become proposals (``agent_enrich``), which the
        user accepts or rejects in the 「变更提案」 dialog; acceptance is what creates the chunk.

        Returns how many *new* proposals were queued: the same agent output absorbed twice is a
        no-op, which is what keeps draining the inbox on every start-up safe.
        """
        from knowledge_base import proposals

        queued = 0
        for entry in proposals.normalize_enrichment(payload.get("enrich")):
            if (
                proposals.add_proposal(
                    self.db,
                    document_id=int(document_id),
                    chunk_id=None,  # no target row: acceptance appends the text as a new chunk
                    text=entry["text"],
                    kind=proposals.KIND_ENRICH,
                    source=proposals.SOURCE_AGENT,
                    title=entry.get("title"),
                )
                is not None
            ):
                queued += 1
        return queued

    @op("collect_agent_results")
    def _op_collect_agent_results(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        """Absorb whatever agents wrote, then archive each task under ``processed/``.

        Idempotent by construction: a task is moved once its results are merged, so running this
        on every start-up cannot apply the same facets twice.
        """
        from knowledge_base import agent

        base = self._queue_base()
        labels = [row.name for row in self.db.list_collections()]
        tasks = agent.pending_tasks(base)
        documents_merged = facets_merged = archived = proposals_queued = 0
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
                merged = self._merge_agent_facets(document_id, entry, labels)
                if merged:
                    facets_merged += merged
                    documents_merged += 1
                proposals_queued += self._absorb_agent_enrichment(document_id, entry)
            destination = agent.queue_root(base) / agent.PROCESSED_DIRNAME / folder.name
            destination.parent.mkdir(parents=True, exist_ok=True)
            if destination.exists():
                shutil.rmtree(destination, ignore_errors=True)
            shutil.move(str(folder), str(destination))
            archived += 1
        return {
            "documents": documents_merged,
            "facets": facets_merged,
            "proposals": proposals_queued,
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
