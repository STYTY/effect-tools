"""Incremental ingestion.

The contract this module guarantees
-----------------------------------
1. Re-importing a tree that has not changed performs **zero** database writes. A test
   asserts this using ``sqlite3.Connection.total_changes``.
2. A changed document is not rebuilt from scratch: chunks are diffed by content hash, so
   only the paragraphs that actually changed are rewritten. Chunk ids are stable for
   unchanged text, which also keeps their embeddings reusable.
3. Deletions are soft. The document row survives with ``status='deleted'`` so the history is
   visible, while its chunks are dropped from the index. Because vectors are keyed by chunk
   content hash, restoring the file re-attaches them without re-running the model.
4. A move inside the same source is detected as a rename (content hash match against a
   deleted document) instead of delete + insert.
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterator

from knowledge_base.chunker import ParsedDocument, parse_document
from knowledge_base.store import Database, DocumentRow
from knowledge_base.textutil import normalize_text

MARKDOWN_SUFFIXES = {".md", ".markdown"}

IGNORED_DIRECTORIES = {
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    "env",
    "node_modules",
    "__pycache__",
    ".idea",
    ".vscode",
    ".mypy_cache",
    ".ruff_cache",
    ".pytest_cache",
    ".tox",
    "site-packages",
    "dist",
    "build",
}

ProgressCallback = Callable[[int, int, str], None]


@dataclass(frozen=True)
class FileState:
    abs_path: str
    rel_path: str
    size: int
    mtime_ns: int


@dataclass
class SyncStats:
    added: int = 0
    updated: int = 0
    deleted: int = 0
    skipped: int = 0
    renamed: int = 0
    chunks_added: int = 0
    chunks_removed: int = 0
    chunks_reused: int = 0
    errors: list[str] = field(default_factory=list)
    read_bytes: int = 0
    parsed_documents: int = 0

    def as_dict(self) -> dict[str, int]:
        return {
            "added": self.added,
            "updated": self.updated,
            "deleted": self.deleted,
            "skipped": self.skipped,
            "renamed": self.renamed,
        }

    def summary(self) -> str:
        return (
            f"added {self.added}, updated {self.updated}, deleted {self.deleted}, "
            f"renamed {self.renamed}, skipped {self.skipped} | "
            f"chunks +{self.chunks_added}/-{self.chunks_removed}, reused {self.chunks_reused}"
        )


def is_markdown(path: Path) -> bool:
    return path.suffix.lower() in MARKDOWN_SUFFIXES


def scan_markdown(
    root: Path, *, follow_symlinks: bool = False, limit: int | None = None
) -> list[FileState]:
    """Collect markdown files under ``root`` (a file path yields itself)."""
    root = Path(root)
    found: list[FileState] = []

    if root.is_file():
        if is_markdown(root):
            stat = root.stat()
            found.append(FileState(str(root.resolve()), root.name, stat.st_size, stat.st_mtime_ns))
        return found

    for current, dirnames, filenames in os.walk(root, followlinks=follow_symlinks):
        dirnames[:] = [name for name in dirnames if name not in IGNORED_DIRECTORIES]
        for filename in filenames:
            path = Path(current) / filename
            if not is_markdown(path):
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            found.append(
                FileState(
                    abs_path=str(path.resolve()),
                    rel_path=str(path.relative_to(root)),
                    size=stat.st_size,
                    mtime_ns=stat.st_mtime_ns,
                )
            )
            if limit is not None and len(found) >= limit:
                return sorted(found, key=lambda item: item.rel_path)
    return sorted(found, key=lambda item: item.rel_path)


def read_text(path: str) -> tuple[str, str]:
    """Read a markdown file, tolerating the encodings seen in the wild.

    Returns ``(text, encoding)``. GB18030 covers GBK/GB2312, which are common for Chinese
    documents produced on Windows.
    """
    raw = Path(path).read_bytes()
    for encoding in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return normalize_text(raw.decode(encoding)), encoding
        except UnicodeDecodeError:
            continue
    return normalize_text(raw.decode("utf-8", errors="replace")), "utf-8/replace"


def content_digest(text: str) -> str:
    """Hash the normalised text so CRLF/LF differences alone never trigger a rebuild."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _apply_document_chunks(
    db: Database,
    doc_id: int,
    parsed: ParsedDocument,
    stats: SyncStats,
) -> None:
    """Diff a document's chunks against what is stored, touching only what changed."""
    existing = db.chunk_hashes_for_document(doc_id)
    # A hash can legitimately repeat inside one document (identical paragraphs).
    available: dict[str, list[int]] = {}
    for chunk_hash, chunk_id in existing.items():
        available.setdefault(chunk_hash, []).append(chunk_id)

    for chunk in parsed.chunks:
        reused = available.get(chunk.sha256)
        if reused:
            chunk_id = reused.pop(0)
            db.update_chunk_position(
                chunk_id,
                ordinal=chunk.ordinal,
                start_line=chunk.start_line,
                end_line=chunk.end_line,
            )
            stats.chunks_reused += 1
        else:
            db.insert_chunk(
                doc_id=doc_id,
                ordinal=chunk.ordinal,
                heading_path=chunk.heading_path,
                body=chunk.body,
                sha256=chunk.sha256,
                start_line=chunk.start_line,
                end_line=chunk.end_line,
            )
            stats.chunks_added += 1

    for leftover in available.values():
        for chunk_id in leftover:
            db.delete_chunk(chunk_id)
            stats.chunks_removed += 1


def sync_source(
    db: Database,
    source_id: int,
    root: Path,
    *,
    force: bool = False,
    progress: ProgressCallback | None = None,
    touch_source: bool = True,
) -> SyncStats:
    """Bring the database in line with the markdown files under ``root``.

    ``touch_source=False`` suppresses the "last synced" timestamp update, which lets a
    caller (and the test suite) assert that an unchanged re-import performs no writes at
    all against the documents and chunks tables.
    """
    stats = SyncStats()
    root = Path(root)
    files = scan_markdown(root)
    total = len(files)

    # Two phase reconciliation. The set of documents that vanished is computed *before*
    # any file is written, so a rename performed between two imports is recognised in a
    # single pass instead of degrading into insert + delete.
    active_documents = db.documents_for_source(source_id, status="active")
    vanished_ids = {doc.id for doc in active_documents}
    vanished_by_hash: dict[str, DocumentRow] = {}
    for document in active_documents:
        vanished_by_hash.setdefault(document.sha256, document)

    resurrect_by_hash: dict[str, DocumentRow] = {
        doc.sha256: doc for doc in db.documents_for_source(source_id, status="deleted")
    }

    for index, file in enumerate(files, start=1):
        if progress is not None:
            progress(index, total, file.rel_path)

        existing = db.document_by_path(file.abs_path)
        if existing is not None:
            vanished_ids.discard(existing.id)

        if existing is not None and existing.status == "active" and not force:
            if existing.size == file.size and existing.mtime_ns == file.mtime_ns:
                stats.skipped += 1
                continue

        try:
            text, _encoding = read_text(file.abs_path)
        except OSError as exc:
            stats.errors.append(f"{file.rel_path}: {exc}")
            continue

        stats.read_bytes += len(text.encode("utf-8"))
        digest = content_digest(text)

        if existing is not None and existing.status == "active" and existing.sha256 == digest:
            # Content is identical even though mtime/size moved; refresh the file stat only,
            # never the parsed metadata.
            if existing.size != file.size or existing.mtime_ns != file.mtime_ns:
                db.refresh_document_stat(existing.id, size=file.size, mtime_ns=file.mtime_ns)
            stats.skipped += 1
            continue

        parsed = parse_document(text, fallback_title=Path(file.rel_path).stem)
        stats.parsed_documents += 1

        if existing is not None and existing.status == "active":
            _apply_document_chunks(db, existing.id, parsed, stats)
            db.update_document(
                existing.id,
                rel_path=file.rel_path,
                title=parsed.title,
                sha256=digest,
                size=file.size,
                mtime_ns=file.mtime_ns,
                front_matter=parsed.front_matter,
            )
            stats.updated += 1
            continue

        moved = vanished_by_hash.pop(digest, None)
        if moved is not None and moved.id in vanished_ids:
            # The same content reappeared under a new path inside this source: a rename.
            # Its chunks are still in place, so every chunk is reused and no vector is
            # recomputed.
            vanished_ids.discard(moved.id)
            _apply_document_chunks(db, moved.id, parsed, stats)
            db.update_document(
                moved.id,
                abs_path=file.abs_path,
                rel_path=file.rel_path,
                title=parsed.title,
                sha256=digest,
                size=file.size,
                mtime_ns=file.mtime_ns,
                front_matter=parsed.front_matter,
            )
            stats.renamed += 1
            continue

        restored = resurrect_by_hash.pop(digest, None)
        if restored is not None:
            # A previously deleted document came back; its vectors are still cached.
            vanished_ids.discard(restored.id)
            _apply_document_chunks(db, restored.id, parsed, stats)
            db.update_document(
                restored.id,
                abs_path=file.abs_path,
                rel_path=file.rel_path,
                title=parsed.title,
                sha256=digest,
                size=file.size,
                mtime_ns=file.mtime_ns,
                front_matter=parsed.front_matter,
            )
            stats.renamed += 1
            continue

        doc_id = db.insert_document(
            source_id=source_id,
            abs_path=file.abs_path,
            rel_path=file.rel_path,
            title=parsed.title,
            sha256=digest,
            size=file.size,
            mtime_ns=file.mtime_ns,
            front_matter=parsed.front_matter,
        )
        _apply_document_chunks(db, doc_id, parsed, stats)
        stats.added += 1

    # Whatever is left in vanished_ids was removed from disk: soft delete it and drop its
    # chunks from the index. The document row stays so the history remains visible.
    for document in active_documents:
        if document.id not in vanished_ids:
            continue
        for chunk in db.chunks_for_document(document.id):
            db.delete_chunk(chunk.id)
            stats.chunks_removed += 1
        db.mark_document_deleted(document.id)
        stats.deleted += 1

    if touch_source:
        db.touch_source(source_id)
    return stats


def embed_missing_chunks(
    db: Database,
    embedder,
    *,
    batch_size: int = 32,
    progress: ProgressCallback | None = None,
    limit: int | None = None,
) -> int:
    """Embed chunks that have no vector for the active model.

    Chunks whose content hash already exists in ``embed_cache`` are never returned by
    ``missing_embeddings``, so identical paragraphs are embedded at most once ever.
    """
    from sqlite_vec import serialize_float32

    pending = db.missing_embeddings(embedder.model_id)
    if limit is not None:
        pending = pending[:limit]
    total = len(pending)
    done = 0

    for start in range(0, total, batch_size):
        batch = pending[start : start + batch_size]
        vectors = embedder.embed_documents([chunk.body for chunk in batch])
        for chunk, vector in zip(batch, vectors):
            db.store_embedding(
                chunk.sha256, embedder.model_id, embedder.dim, serialize_float32(vector)
            )
        db.commit()
        done += len(batch)
        if progress is not None:
            progress(done, total, batch[-1].heading_path or "chunk")

    return done


def purge_deleted(db: Database) -> int:
    """Permanently remove soft-deleted documents."""
    removed = 0
    for document in db.all_documents(status="deleted"):
        db.hard_delete_document(document.id)
        removed += 1
    return removed
