"""Review-gated content changes.

The rule this module implements, in one sentence: **content the user has reviewed is never
overwritten silently** - if an incremental update or an agent proposal would change it, the
change becomes a proposal that waits for approval instead.

Why it works this way: a lock stores the *hash of the approved text*, not a timestamp or a
boolean. That makes "is this the content I approved?" decidable, so an incremental sync can tell
three cases apart instead of guessing:

======================  ==========================================
state                   action
======================  ==========================================
no lock                 ``write``   - normal incremental behaviour, unchanged
locked, same hash       ``skip``    - nothing to do
locked, other hash      ``propose`` - store the change for review, leave the content alone
======================  ==========================================

Proposals are unique per ``(chunk_id, proposed_sha256)``, which makes absorbing the same agent
output twice a no-op and stops a rejected proposal from coming back on the next run.

This module deliberately knows nothing about Qt or the UI, and it talks to the database through
:class:`~knowledge_base.store.Database`'s plain ``query``/``execute`` interface so the review
gate can be unit-tested without a window or a worker process.
"""

from __future__ import annotations

import hashlib
import time
from typing import Iterable, Sequence

ACTION_WRITE = "write"
ACTION_SKIP = "skip"
ACTION_PROPOSE = "propose"

KIND_IMPORT = "import_update"
KIND_ENRICH = "agent_enrich"
KIND_CREATE = "agent_create"

SOURCE_REVIEW = "review"
SOURCE_SYNC = "sync"
SOURCE_AGENT = "agent"


def content_sha(text: str | None) -> str:
    """Hash of a chunk body, used as the identity of an approved version."""
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def decide(*, locked_sha: str | None, new_text: str | None) -> str:
    """What should happen to ``new_text`` for a chunk whose approved hash is ``locked_sha``."""
    if not locked_sha:
        return ACTION_WRITE
    return ACTION_SKIP if content_sha(new_text) == locked_sha else ACTION_PROPOSE


def summarize_change(previous: str | None, proposed: str | None) -> dict:
    """Cheap, dependency-free description of a change, for the review dialog."""
    old_lines = (previous or "").splitlines()
    new_lines = (proposed or "").splitlines()
    old_set, new_set = set(old_lines), set(new_lines)
    added = [line for line in new_lines if line not in old_set]
    removed = [line for line in old_lines if line not in new_set]
    first = next((line for line in new_lines if line not in old_set), "")
    return {
        "added_lines": len(added),
        "removed_lines": len(removed),
        "previous_lines": len(old_lines),
        "proposed_lines": len(new_lines),
        "preview": first[:160],
    }


# --------------------------------------------------------------------------- locks


def lock_info(db, chunk_id: int) -> dict | None:
    rows = db.query(
        "SELECT chunk_id, document_id, content_sha256, source, note, locked_at "
        "FROM content_locks WHERE chunk_id = ?",
        (int(chunk_id),),
    )
    return dict(rows[0]) if rows else None


def locked_sha(db, chunk_id: int) -> str | None:
    info = lock_info(db, chunk_id)
    return str(info["content_sha256"]) if info else None


def lock_chunk(
    db,
    chunk_id: int,
    document_id: int,
    *,
    text: str | None = None,
    sha: str | None = None,
    source: str = SOURCE_REVIEW,
    note: str | None = None,
) -> str:
    """Mark a chunk as reviewed, recording the hash of the approved text."""
    digest = sha or content_sha(text)
    db.execute(
        """
        INSERT INTO content_locks(chunk_id, document_id, content_sha256, source, note, locked_at)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(chunk_id) DO UPDATE SET
            content_sha256 = excluded.content_sha256,
            source = excluded.source,
            note = excluded.note,
            locked_at = excluded.locked_at
        """,
        (int(chunk_id), int(document_id), digest, str(source), note, time.strftime("%Y-%m-%dT%H:%M:%S")),
    )
    db.commit()
    return digest


def unlock_chunk(db, chunk_id: int) -> int:
    db.execute("DELETE FROM content_locks WHERE chunk_id = ?", (int(chunk_id),))
    db.commit()
    return int(chunk_id)


def locks_for_document(db, document_id: int) -> list[dict]:
    rows = db.query(
        "SELECT chunk_id, content_sha256, source, locked_at FROM content_locks "
        "WHERE document_id = ? ORDER BY chunk_id",
        (int(document_id),),
    )
    return [dict(row) for row in rows]


# ----------------------------------------------------------------------- proposals


def add_proposal(
    db,
    *,
    document_id: int,
    chunk_id: int | None,
    text: str,
    kind: str = KIND_ENRICH,
    source: str = SOURCE_AGENT,
    title: str | None = None,
    previous: str | None = None,
) -> int | None:
    """Queue a change for review. Returns ``None`` when this exact change is already known.

    ``INSERT OR IGNORE`` plus the unique index is what makes absorption idempotent: the same
    agent output absorbed twice does not create a second row, and a rejected proposal does not
    come back merely because the agent was run again.
    """
    digest = content_sha(text)
    db.execute(
        """
        INSERT OR IGNORE INTO change_proposals
            (document_id, chunk_id, kind, source, title, previous_text, proposed_text,
             proposed_sha256, status, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
        """,
        (
            int(document_id),
            int(chunk_id) if chunk_id is not None else None,
            str(kind),
            str(source),
            title,
            previous,
            text,
            digest,
            time.strftime("%Y-%m-%dT%H:%M:%S"),
        ),
    )
    db.commit()
    rows = db.query(
        "SELECT id FROM change_proposals WHERE proposed_sha256 = ? AND document_id = ? "
        "AND IFNULL(chunk_id, -1) = IFNULL(?, -1)",
        (digest, int(document_id), int(chunk_id) if chunk_id is not None else None),
    )
    return int(rows[0]["id"]) if rows else None


def apply_or_propose(
    db,
    chunk_id: int,
    document_id: int,
    text: str,
    *,
    source: str = SOURCE_SYNC,
    kind: str = KIND_IMPORT,
    title: str | None = None,
) -> str:
    """The review gate itself: decide, and queue a proposal when the content is protected.

    Returns one of :data:`ACTION_WRITE` (the caller may write), :data:`ACTION_SKIP` or
    :data:`ACTION_PROPOSE` (the caller must **not** write; the change is waiting for review).
    """
    action = decide(locked_sha=locked_sha(db, chunk_id), new_text=text)
    if action == ACTION_PROPOSE:
        current = db.query("SELECT body FROM chunks WHERE id = ?", (int(chunk_id),))
        add_proposal(
            db,
            document_id=document_id,
            chunk_id=chunk_id,
            text=text,
            kind=kind,
            source=source,
            title=title,
            previous=str(current[0]["body"]) if current else None,
        )
    return action


def list_proposals(db, *, status: str = "pending", limit: int = 500) -> list[dict]:
    rows = db.query(
        """
        SELECT p.id, p.document_id, p.chunk_id, p.kind, p.source, p.title,
               p.previous_text, p.proposed_text, p.status, p.created_at,
               d.title AS document_title, d.rel_path
          FROM change_proposals p
          JOIN documents d ON d.id = p.document_id
         WHERE p.status = ?
         ORDER BY p.created_at DESC, p.id DESC
         LIMIT ?
        """,
        (str(status), int(limit)),
    )
    return [dict(row) for row in rows]


def proposal_counts(db) -> dict[str, int]:
    rows = db.query("SELECT status, COUNT(*) AS total FROM change_proposals GROUP BY status")
    counts = {str(row["status"]): int(row["total"]) for row in rows}
    counts.setdefault("pending", 0)
    return counts


def accept(db, proposal_id: int) -> dict:
    """Apply an approved change and re-lock the content at its new hash.

    Re-locking is the point: without it the next incremental sync would overwrite exactly what
    the user just approved, and the review would have been pointless.
    """
    rows = db.query(
        "SELECT id, document_id, chunk_id, kind, proposed_text, proposed_sha256, status "
        "FROM change_proposals WHERE id = ?",
        (int(proposal_id),),
    )
    if not rows:
        return {"applied": False, "reason": "提案不存在"}
    row = dict(rows[0])
    if row["status"] != "pending":
        return {"applied": False, "reason": f"提案已是 {row['status']}"}

    text = str(row["proposed_text"])
    digest = str(row["proposed_sha256"])
    chunk_id = row["chunk_id"]
    created = False
    if chunk_id is None:
        # Enrichment without a target chunk: append it to the document as a new chunk, so the
        # approved text becomes part of the knowledge base rather than a note in a side table.
        chunk_id = _append_chunk(db, int(row["document_id"]), text, digest)
        created = True

    db.execute("UPDATE chunks SET body = ?, sha256 = ? WHERE id = ?", (text, digest, int(chunk_id)))
    db.commit()
    # The full-text index is built from the bodies, so an edited body has to be re-indexed.
    # Acceptance is a rare, user-driven action, so a rebuild is affordable here.
    try:
        db.rebuild_fts()
    except Exception:  # noqa: BLE001 - indexing must not block the approval
        pass
    lock_chunk(
        db,
        int(chunk_id),
        int(row["document_id"]),
        sha=digest,
        source=SOURCE_REVIEW,
        note=f"approved {row['kind']}",
    )
    db.execute(
        "UPDATE change_proposals SET status = 'accepted', reviewed_at = ? WHERE id = ?",
        (time.strftime("%Y-%m-%dT%H:%M:%S"), int(proposal_id)),
    )
    db.commit()
    return {"applied": True, "chunk_id": int(chunk_id), "created_chunk": created, "sha256": digest[:12]}


def reject(db, proposal_id: int) -> dict:
    """Refuse a change. The content stays as it is and the proposal is not queued again."""
    db.execute(
        "UPDATE change_proposals SET status = 'rejected', reviewed_at = ? WHERE id = ? AND status = 'pending'",
        (time.strftime("%Y-%m-%dT%H:%M:%S"), int(proposal_id)),
    )
    db.commit()
    return {"rejected": True, "id": int(proposal_id)}


def accept_many(db, proposal_ids: Iterable[int]) -> dict:
    applied = created = 0
    failures: list[str] = []
    for proposal_id in proposal_ids:
        result = accept(db, int(proposal_id))
        if result.get("applied"):
            applied += 1
            created += 1 if result.get("created_chunk") else 0
        else:
            failures.append(str(result.get("reason")))
    return {"applied": applied, "created_chunks": created, "failures": failures}


def _append_chunk(db, document_id: int, text: str, digest: str) -> int:
    rows = db.query("SELECT MAX(ordinal) AS top FROM chunks WHERE doc_id = ?", (int(document_id),))
    ordinal = int(rows[0]["top"] or 0) + 1
    db.execute(
        """
        INSERT INTO chunks(doc_id, ordinal, heading_path, body, sha256, start_line, end_line)
        VALUES (?, ?, ?, ?, ?, 1, 1)
        """,
        (int(document_id), ordinal, "检阅补充", text, digest),
    )
    db.commit()
    rows = db.query(
        "SELECT id FROM chunks WHERE doc_id = ? AND ordinal = ?", (int(document_id), ordinal)
    )
    return int(rows[0]["id"])


def normalize_enrichment(entries: Sequence[dict] | None) -> list[dict]:
    """Turn the agent's ``enrich`` payload into proposals.

    Accepted shapes, both deliberately forgiving:
      ``{"enrich": [{"title": "...", "text": "..."}]}``
      ``{"enrich": ["..."]}``
    """
    proposals: list[dict] = []
    for entry in entries or []:
        if isinstance(entry, str):
            text = entry.strip()
            if text:
                proposals.append({"title": "补充说明", "text": text})
            continue
        if not isinstance(entry, dict):
            continue
        text = str(entry.get("text") or entry.get("content") or "").strip()
        if text:
            proposals.append({"title": str(entry.get("title") or "补充说明")[:80], "text": text})
    return proposals
