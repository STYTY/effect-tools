"""Review-gated content changes: the operations behind the 「变更提案」 dialog.

The rule lives in :mod:`knowledge_base.proposals`; this module is only the service surface for
it, plus the one place that knows how a proposal should read to a person (the kind/source labels
and the line-level summary).

Acceptance is heavy on purpose. It rewrites chunk bodies, rebuilds the full-text index and
re-locks the accepted chunks, which is exactly the kind of work that must not run on the worker's
main loop: the window sends it as a heavy job, where progress and cancellation already work.
Everything else here is a single short query and stays light.
"""

from __future__ import annotations

import threading

from knowledge_base import proposals
from knowledge_base.ops.registry import Progress, op

#: How each stored kind/source reads in the dialog. Unknown values fall through unchanged
#: rather than being hidden, so a new producer is still visible before this table knows it.
KIND_LABELS = {
    proposals.KIND_IMPORT: "源文件改动",
    proposals.KIND_ENRICH: "智能体补充",
    proposals.KIND_CREATE: "智能体新建",
}
SOURCE_LABELS = {
    proposals.SOURCE_SYNC: "增量同步",
    proposals.SOURCE_AGENT: "智能体",
    proposals.SOURCE_REVIEW: "人工检阅",
}


class ReviewOps:
    """List, accept and reject proposals; lock and unlock chunks."""

    # ------------------------------------------------------------------ reads

    def _pending_proposal_ids(self) -> list[int]:
        return [int(row["id"]) for row in proposals.list_proposals(self.db, status="pending")]

    def _proposal_payload(self, row: dict) -> dict:
        """One proposal as the dialog needs it: who, why, and how much changed."""
        previous = row.get("previous_text")
        proposed = row.get("proposed_text")
        return {
            "id": int(row["id"]),
            "document_id": int(row["document_id"]),
            "document_title": row.get("document_title") or row.get("rel_path") or "",
            "rel_path": row.get("rel_path") or "",
            "chunk_id": row.get("chunk_id"),
            "kind": str(row.get("kind") or ""),
            "kind_label": KIND_LABELS.get(str(row.get("kind") or ""), str(row.get("kind") or "")),
            "source": str(row.get("source") or ""),
            "source_label": SOURCE_LABELS.get(
                str(row.get("source") or ""), str(row.get("source") or "")
            ),
            "title": row.get("title") or "",
            "previous_text": previous or "",
            "proposed_text": proposed or "",
            "summary": proposals.summarize_change(previous, proposed),
            "status": str(row.get("status") or "pending"),
            "created_at": str(row.get("created_at") or ""),
        }

    @op("list_proposals")
    def _op_list_proposals(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        """Pending proposals plus the counts the toolbar button shows."""
        rows = proposals.list_proposals(
            self.db,
            status=str(args.get("status") or "pending"),
            limit=int(args.get("limit") or 500),
        )
        return {
            "proposals": [self._proposal_payload(dict(row)) for row in rows],
            "counts": proposals.proposal_counts(self.db),
        }

    @op("proposal_counts")
    def _op_proposal_counts(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        return {"counts": proposals.proposal_counts(self.db)}

    @op("list_locks")
    def _op_list_locks(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        """Which chunks of a document are reviewed, for the preview pane's lock label.

        The count is what the preview pane's label shows; ``target_chunk_id``/``target_locked`` are
        what its 「锁定检阅」 button acts on, and ``fully_locked`` tells the caller whether there is
        still an unlocked chunk left to walk to.
        """
        document_id = int(args["document_id"])
        locks = proposals.locks_for_document(self.db, document_id)
        chunks = self.db.query(
            "SELECT id, sha256 FROM chunks WHERE doc_id = ? ORDER BY ordinal, id", (document_id,)
        )
        locked_ids = {int(entry["chunk_id"]) for entry in locks}
        # The toggle acts on the chunk the user is looking at, not blindly on the first one: the
        # preview pane names a chunk and the pane's own button locks that one. With no name given
        # the first unlocked chunk is used, which is what "lock this document" means.
        wanted = args.get("chunk_id")
        target = None
        if wanted is not None:
            target = next((row for row in chunks if int(row["id"]) == int(wanted)), None)
        if target is None:
            target = next((row for row in chunks if int(row["id"]) not in locked_ids), None)
        if target is None and chunks:
            target = chunks[0]
        return {
            "locks": locks,
            "count": len(locks),
            "chunk_count": len(chunks),
            "target_chunk_id": int(target["id"]) if target is not None else None,
            "target_locked": bool(target is not None and int(target["id"]) in locked_ids),
            # A document is "locked" for the button's purposes once every chunk carries a lock;
            # until then there is still a review action left to offer.
            "target_sha256": str(target["sha256"])[:12] if target is not None else "",
            "fully_locked": bool(chunks) and len(locked_ids) >= len(chunks),
        }

    # ---------------------------------------------------------------- writes

    @op("accept_proposals", heavy=True)
    def _op_accept_proposals(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        """Apply approved changes, then answer with the remaining queue.

        An empty ``ids`` means "every pending proposal". The queue is returned in the same reply
        so the dialog can redraw itself without a second round trip.
        """
        ids = [int(item) for item in (args.get("ids") or [])] or self._pending_proposal_ids()
        total = len(ids)
        applied = created = 0
        failures: list[str] = []
        for index, proposal_id in enumerate(ids, start=1):
            if cancel.is_set():
                break
            progress(index, max(total, 1), f"应用提案 {index}/{total}")
            result = proposals.accept(self.db, proposal_id)
            if result.get("applied"):
                applied += 1
                created += 1 if result.get("created_chunk") else 0
            else:
                failures.append(f"#{proposal_id}：{result.get('reason')}")
        return {
            "applied": applied,
            "created_chunks": created,
            "failures": failures,
            "cancelled": cancel.is_set(),
            "counts": proposals.proposal_counts(self.db),
            "proposals": [
                self._proposal_payload(dict(row))
                for row in proposals.list_proposals(self.db, status="pending")
            ],
        }

    @op("reject_proposals")
    def _op_reject_proposals(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        """Refuse changes: the content stays and those proposals never come back."""
        ids = [int(item) for item in (args.get("ids") or [])] or self._pending_proposal_ids()
        rejected = 0
        for proposal_id in ids:
            proposals.reject(self.db, proposal_id)
            rejected += 1
        return {
            "rejected": rejected,
            "counts": proposals.proposal_counts(self.db),
            "proposals": [
                self._proposal_payload(dict(row))
                for row in proposals.list_proposals(self.db, status="pending")
            ],
        }

    @op("lock_chunk")
    def _op_lock_chunk(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        """Mark a chunk as reviewed, recording its current body unless a text is given."""
        chunk_id = int(args["chunk_id"])
        rows = self.db.query("SELECT doc_id, body FROM chunks WHERE id = ?", (chunk_id,))
        if not rows:
            return {"ok": False, "reason": "文本块不存在"}
        row = rows[0]
        document_id = int(args.get("document_id") or row["doc_id"])
        text = args.get("text")
        digest = proposals.lock_chunk(
            self.db,
            chunk_id,
            document_id,
            text=str(text) if text is not None else str(row["body"]),
            source=proposals.SOURCE_REVIEW,
            note=str(args.get("note") or "") or None,
        )
        return {"ok": True, "chunk_id": chunk_id, "document_id": document_id, "sha256": digest[:12]}

    @op("unlock_chunk")
    def _op_unlock_chunk(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        """Drop the review mark so the next sync may write to the chunk again."""
        chunk_id = int(args["chunk_id"])
        proposals.unlock_chunk(self.db, chunk_id)
        return {"ok": True, "chunk_id": chunk_id}
