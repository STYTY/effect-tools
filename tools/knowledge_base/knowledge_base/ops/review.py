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

#: How much of a selection is kept as the lock note. A reviewer who selects three paragraphs should
#: not paste three paragraphs into a note field; the chunk itself is the lock, the note is the
#: record of what was read.
MAX_LOCK_NOTE = 240

#: Cap on the diff that travels with a proposal. The dialog shows a side-by-side comparison; past a
#: few hundred lines nobody reads it, and the payload would be sent on every refresh.
MAX_DIFF_LINES = 400


def diff_segments(previous: str, proposed: str, *, context: int = 2) -> list[dict]:
    """A line-level diff a dialog can highlight directly.

    ``summarize_change`` answers "how much changed" with counts; this answers "which lines", which
    is what a side-by-side view needs in order to mark them. It is a plain longest-common-subsequence
    walk, deliberately not a third-party diff: the inputs are single chunks, not files, so the
    quadratic table is small and the dependency is not worth it.

    Each segment is ``{"op": "equal"|"insert"|"delete", "lines": [...]}``, in reading order.
    Unchanged runs longer than ``2 * context`` are collapsed into one ``"skip"`` segment carrying
    how many lines are hidden, so a one-word edit in a long paragraph does not produce a wall of
    unchanged text.
    """
    old = (previous or "").splitlines()
    new = (proposed or "").splitlines()
    # LCS table over lines. Chunks are short; the guard keeps a pathological input bounded.
    if len(old) * len(new) > 250_000:
        return [{"op": "replace-all", "lines": new[:MAX_DIFF_LINES]}]

    table = [[0] * (len(new) + 1) for _ in range(len(old) + 1)]
    for i in range(len(old) - 1, -1, -1):
        row, next_row = table[i], table[i + 1]
        for j in range(len(new) - 1, -1, -1):
            row[j] = next_row[j + 1] + 1 if old[i] == new[j] else max(next_row[j], row[j + 1])

    raw: list[tuple[str, str]] = []
    i = j = 0
    while i < len(old) and j < len(new):
        if old[i] == new[j]:
            raw.append(("equal", old[i]))
            i += 1
            j += 1
        elif table[i + 1][j] >= table[i][j + 1]:
            raw.append(("delete", old[i]))
            i += 1
        else:
            raw.append(("insert", new[j]))
            j += 1
    while i < len(old):
        raw.append(("delete", old[i]))
        i += 1
    while j < len(new):
        raw.append(("insert", new[j]))
        j += 1

    # Merge runs, then collapse the unchanged runs that sit between changes.
    runs: list[dict] = []
    for op, line in raw:
        if runs and runs[-1]["op"] == op:
            runs[-1]["lines"].append(line)
        else:
            runs.append({"op": op, "lines": [line]})

    kept: list[dict] = []
    for index, run in enumerate(runs):
        if run["op"] != "equal":
            kept.append(run)
            continue
        first, last = index == 0, index == len(runs) - 1
        head = run["lines"][:context] if not first else []
        tail = run["lines"][-context:] if not last else []
        hidden = len(run["lines"]) - len(head) - len(tail)
        if head:
            kept.append({"op": "equal", "lines": head})
        if hidden > 0:
            kept.append({"op": "skip", "lines": [], "hidden": hidden})
        if tail:
            kept.append({"op": "equal", "lines": tail})

    total = sum(len(segment["lines"]) for segment in kept)
    if total > MAX_DIFF_LINES:
        kept = kept[:MAX_DIFF_LINES]
    return kept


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
            # The dialog draws this directly: per-line added/deleted marks instead of making the
            # reader compare two panes by eye.
            "diff": diff_segments(previous or "", proposed or ""),
            "status": str(row.get("status") or "pending"),
            "created_at": str(row.get("created_at") or ""),
            # Batch actions are only offered for things that can actually be applied; a proposal
            # that would fail on accept is shown with its reason instead of being pre-ticked.
            "reviewable": bool(str(row.get("status") or "pending") == "pending"),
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

        ``details`` is the same information in reading order, one entry per *locked* chunk, carrying
        the heading it sits under, a short excerpt, when it was reviewed and by what. That is what
        makes 「哪些内容已锁定」 answerable inside the document: the pane can mark each reviewed
        paragraph and say when it was approved, instead of showing one aggregate count.
        """
        document_id = int(args["document_id"])
        locks = proposals.locks_for_document(self.db, document_id)
        chunks = self.db.query(
            "SELECT id, ordinal, heading_path, body, sha256 FROM chunks "
            "WHERE doc_id = ? ORDER BY ordinal, id",
            (document_id,),
        )
        locked_ids = {int(entry["chunk_id"]) for entry in locks}
        lock_by_chunk = {int(entry["chunk_id"]): entry for entry in locks}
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

        details = []
        for row in chunks:
            chunk_id = int(row["id"])
            lock = lock_by_chunk.get(chunk_id)
            if lock is None:
                continue
            details.append({
                "chunk_id": chunk_id,
                "ordinal": int(row["ordinal"]),
                "heading_path": str(row["heading_path"] or ""),
                "excerpt": " ".join(str(row["body"] or "").split())[:80],
                "locked_at": str(lock.get("locked_at") or ""),
                "source": str(lock.get("source") or ""),
                "source_label": SOURCE_LABELS.get(
                    str(lock.get("source") or ""), str(lock.get("source") or "")
                ),
                "sha256": str(lock.get("content_sha256") or "")[:12],
            })

        return {
            "locks": locks,
            "details": details,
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

    @op("lock_at")
    def _op_lock_at(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        """Lock the chunk the reader selected text in, and remember what they actually reviewed.

        Selection-based locking exists because the previous flow was too easy to miss: the button
        acted on whatever chunk the pane happened to be showing, so a reviewer who had selected a
        paragraph could lock a different one. Here the selection decides the chunk.

        A lock covers a whole chunk, because that is the unit the sync gate compares. A selection
        inside a chunk therefore locks that chunk and records the selected text as the note, so the
        marker can say *what* was read rather than implying the whole chunk was. The decision is
        reported back (``exact``) instead of being silently widened.
        """
        text = str(args.get("text") or "").strip()
        if not text:
            raise ValueError("没有选中文本")
        document_id = int(args["document_id"])
        if len(text) > MAX_LOCK_NOTE:
            text = text[:MAX_LOCK_NOTE].rstrip() + "…"

        needle = " ".join(text.split()).lower()
        rows = self.db.query(
            "SELECT id, ordinal, heading_path, body FROM chunks WHERE doc_id = ? ORDER BY ordinal, id",
            (document_id,),
        )
        match = None
        for row in rows:
            haystack = " ".join(str(row["body"] or "").split()).lower()
            if needle and needle in haystack:
                match = row
                break
        if match is None:
            # Fall back to the longest line of the selection: a reviewer may have dragged across a
            # boundary, and half a paragraph is still a real anchor.
            for piece in sorted((p.strip() for p in text.splitlines()), key=len, reverse=True):
                if len(piece) < 8:
                    continue
                candidate = " ".join(piece.split()).lower()
                for row in rows:
                    haystack = " ".join(str(row["body"] or "").split()).lower()
                    if candidate in haystack:
                        match = row
                        break
                if match is not None:
                    break
        if match is None:
            return {
                "ok": False,
                "reason": "选中的文字不在本文档任何文本块里（可能来自标题或渲染后的表格）。"
                          "请选中正文段落再锁定。",
            }

        chunk_id = int(match["id"])
        body = " ".join(str(match["body"] or "").split())
        exact = needle in body.lower() and len(needle) >= len(body) - 2
        proposals.lock_chunk(
            self.db,
            chunk_id,
            document_id,
            text=str(match["body"] or ""),
            source=proposals.SOURCE_REVIEW,
            note=text,
        )
        return {
            "ok": True,
            "chunk_id": chunk_id,
            "document_id": document_id,
            "ordinal": int(match["ordinal"]),
            "heading_path": str(match["heading_path"] or ""),
            "excerpt": body[:80],
            "sha256": proposals.locked_sha(self.db, chunk_id),
            "exact": exact,
            "note": text,
        }

    @op("unlock_chunk")
    def _op_unlock_chunk(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        """Drop the review mark so the next sync may write to the chunk again."""
        chunk_id = int(args["chunk_id"])
        proposals.unlock_chunk(self.db, chunk_id)
        return {"ok": True, "chunk_id": chunk_id}
