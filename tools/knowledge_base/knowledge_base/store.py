"""SQLite storage: schema, FTS5 index maintenance and the vector cache.

Layout decisions
----------------
* ``chunks_fts`` is a standalone FTS5 table whose rowid mirrors ``chunks.id``. It is not an
  external-content table because the indexed text is a *derived* bigram expansion that is
  not stored in ``chunks``; maintaining it explicitly in Python keeps one copy of it and
  makes the "rebuild index" maintenance action trivial.
* Vectors live in ``vec_cache``, a ``sqlite-vec`` virtual table keyed by the id of
  ``embed_cache``. The cache row is addressed by chunk content hash, so an unchanged
  paragraph is never re-embedded - not even when it moves to another file.
* ``sqlite-vec`` is optional: when the extension is unavailable the database still works
  and search silently degrades to full-text only.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Sequence

from knowledge_base.textutil import to_grams

SCHEMA_VERSION = 2

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sources(
  id INTEGER PRIMARY KEY,
  path TEXT NOT NULL UNIQUE,
  kind TEXT NOT NULL DEFAULT 'folder',
  added_at TEXT NOT NULL,
  last_sync_at TEXT
);

CREATE TABLE IF NOT EXISTS documents(
  id INTEGER PRIMARY KEY,
  source_id INTEGER REFERENCES sources(id) ON DELETE CASCADE,
  abs_path TEXT NOT NULL UNIQUE,
  rel_path TEXT NOT NULL DEFAULT '',
  title TEXT NOT NULL DEFAULT '',
  sha256 TEXT NOT NULL,
  size INTEGER NOT NULL DEFAULT 0,
  mtime_ns INTEGER NOT NULL DEFAULT 0,
  front_matter TEXT NOT NULL DEFAULT '{}',
  status TEXT NOT NULL DEFAULT 'active',
  first_seen TEXT NOT NULL,
  last_seen TEXT NOT NULL,
  last_run_id INTEGER
);
CREATE INDEX IF NOT EXISTS idx_documents_source ON documents(source_id);
CREATE INDEX IF NOT EXISTS idx_documents_sha ON documents(sha256);
CREATE INDEX IF NOT EXISTS idx_documents_status ON documents(status);

CREATE TABLE IF NOT EXISTS chunks(
  id INTEGER PRIMARY KEY,
  doc_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
  ordinal INTEGER NOT NULL,
  heading_path TEXT NOT NULL DEFAULT '',
  body TEXT NOT NULL,
  sha256 TEXT NOT NULL,
  start_line INTEGER NOT NULL DEFAULT 1,
  end_line INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_chunks_doc ON chunks(doc_id);
CREATE INDEX IF NOT EXISTS idx_chunks_sha ON chunks(sha256);

CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
  body_grams,
  heading_grams,
  tokenize='unicode61'
);

CREATE TABLE IF NOT EXISTS embed_cache(
  id INTEGER PRIMARY KEY,
  chunk_sha256 TEXT NOT NULL,
  model TEXT NOT NULL,
  dim INTEGER NOT NULL,
  UNIQUE(chunk_sha256, model)
);

CREATE TABLE IF NOT EXISTS import_runs(
  id INTEGER PRIMARY KEY,
  source_id INTEGER REFERENCES sources(id) ON DELETE SET NULL,
  started_at TEXT NOT NULL,
  finished_at TEXT,
  added INTEGER NOT NULL DEFAULT 0,
  updated INTEGER NOT NULL DEFAULT 0,
  deleted INTEGER NOT NULL DEFAULT 0,
  skipped INTEGER NOT NULL DEFAULT 0,
  renamed INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'running',
  note TEXT
);

CREATE TABLE IF NOT EXISTS collections(
  id INTEGER PRIMARY KEY,
  parent_id INTEGER REFERENCES collections(id) ON DELETE CASCADE,
  name TEXT NOT NULL,
  kind TEXT NOT NULL DEFAULT 'manual',
  rule TEXT,
  sort_order INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(parent_id, name)
);
CREATE INDEX IF NOT EXISTS idx_collections_parent ON collections(parent_id);
CREATE TABLE IF NOT EXISTS document_collections(
  document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
  collection_id INTEGER NOT NULL REFERENCES collections(id) ON DELETE CASCADE,
  added_at TEXT NOT NULL,
  PRIMARY KEY (document_id, collection_id)
);
CREATE INDEX IF NOT EXISTS idx_doccol_collection ON document_collections(collection_id);
"""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def default_db_path() -> Path:
    """Default location: user data, never the install directory (which is read-only)."""
    base = os.environ.get("LOCALAPPDATA")
    if base:
        return Path(base) / "effect-tools" / "knowledge.db"
    return Path.home() / ".effect-tools" / "knowledge.db"


def _tags_from_front_matter(front_matter: str | None) -> list[str]:
    """Pull ``tags`` out of a stored front matter blob.

    Done in Python rather than SQL because this SQLite build has no JSON1 extension, and the
    blob is small enough that parsing it per document is cheap.
    """
    if not front_matter:
        return []
    try:
        data = json.loads(front_matter)
    except (TypeError, ValueError):
        return []
    if not isinstance(data, dict):
        return []
    raw = data.get("tags")
    if isinstance(raw, str):
        return [raw.strip()] if raw.strip() else []
    if isinstance(raw, list):
        return [str(item).strip() for item in raw if str(item).strip()]
    return []


@dataclass(frozen=True)
class Source:
    id: int
    path: str
    kind: str
    added_at: str
    last_sync_at: str | None
    doc_count: int = 0


@dataclass(frozen=True)
class DocumentRow:
    id: int
    abs_path: str
    rel_path: str
    title: str
    sha256: str
    size: int
    mtime_ns: int
    status: str
    last_seen: str


@dataclass(frozen=True)
class ChunkRow:
    id: int
    doc_id: int
    ordinal: int
    heading_path: str
    body: str
    sha256: str
    start_line: int
    end_line: int


@dataclass(frozen=True)
class CollectionRow:
    id: int
    parent_id: int | None
    name: str
    kind: str          # manual | source | smart | tag
    rule: str | None
    sort_order: int
    doc_count: int


@dataclass(frozen=True)
class DocumentSummary:
    """A document as shown in a browsing list: metadata only, no chunk bodies."""

    id: int
    abs_path: str
    rel_path: str
    title: str
    size: int
    mtime_ns: int
    chunk_count: int
    tags: list[str]


class Database:
    """Thin owner of one SQLite connection plus the schema.

    A single connection guarded by a lock is enough here: ingestion runs in one worker
    thread while the UI only ever issues short read queries.
    """

    def __init__(self, path: str | Path, *, dim: int | None = None) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.dim = dim
        self.vec_enabled = False
        self._closed = False
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._create_schema()
        self._setup_vectors(dim)

    # ---------------------------------------------------------------- schema

    def _create_schema(self) -> None:
        with self._lock:
            self._conn.executescript(_SCHEMA)
            row = self._conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
            stored = int(row["value"]) if row is not None else 0
            if stored < 2:
                self._migrate_collections_v2_locked()
            self._conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES('schema_version', ?)",
                (str(SCHEMA_VERSION),),
            )
            self._conn.commit()

    def _migrate_collections_v2_locked(self) -> None:
        """v1 -> v2: give every existing source a ``kind='source'`` collection.

        Every active document of the source is attached to it. The step is idempotent:
        the collection is looked up by (parent, name) before it is created and the
        memberships are written with ``INSERT OR IGNORE``, so running it twice - or
        having it interrupted halfway - never duplicates a row.
        """
        sources = list(self._conn.execute("SELECT id, path FROM sources ORDER BY id"))
        for source in sources:
            name = Path(source["path"]).name or str(source["path"])
            collection_id = self._get_or_create_collection_locked(name, None, "source")
            self._conn.execute(
                """
                INSERT OR IGNORE INTO document_collections(document_id, collection_id, added_at)
                SELECT d.id, ?, ? FROM documents d
                 WHERE d.source_id=? AND d.status='active'
                """,
                (collection_id, utc_now(), source["id"]),
            )

    def _setup_vectors(self, dim: int | None) -> None:
        """Load sqlite-vec and size the vector table to the active model dimension."""
        if dim is None:
            stored = self.get_meta("embedding_dim")
            dim = int(stored) if stored else None
        if dim is None:
            return

        try:
            import sqlite_vec

            self._conn.enable_load_extension(True)
            self._conn.load_extension(sqlite_vec.loadable_path())
        except Exception:  # noqa: BLE001 - vector search is an optional accelerator
            self.vec_enabled = False
            return

        existing = self._conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='vec_cache'"
        ).fetchone()
        if existing is not None:
            stored = self.get_meta("embedding_dim")
            if stored is not None and int(stored) != dim:
                # A different model dimension cannot share the same vec0 table.
                self._conn.execute("DROP TABLE vec_cache")
                self._conn.execute("DELETE FROM embed_cache")
                existing = None
        if existing is None:
            self._conn.execute(f"CREATE VIRTUAL TABLE vec_cache USING vec0(embedding float[{dim}])")
        self._conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES('embedding_dim', ?)", (str(dim),)
        )
        self._conn.commit()
        self.dim = dim
        self.vec_enabled = True

    # ------------------------------------------------------------- plumbing

    def execute(self, sql: str, params: Sequence[object] = ()) -> sqlite3.Cursor:
        with self._lock:
            return self._conn.execute(sql, params)

    def query(self, sql: str, params: Sequence[object] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return list(self._conn.execute(sql, params))

    def commit(self) -> None:
        with self._lock:
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            try:
                self._conn.commit()
            except sqlite3.ProgrammingError:
                pass
            self._conn.close()

    @property
    def total_changes(self) -> int:
        """Number of rows changed since the connection opened; used to prove idempotency."""
        return self._conn.total_changes

    # ------------------------------------------------------------------ meta

    def get_meta(self, key: str) -> str | None:
        row = self.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row["value"] if row else None

    def set_meta(self, key: str, value: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)", (key, value)
            )
            self._conn.commit()

    # --------------------------------------------------------------- sources

    def add_source(self, path: str | Path, *, kind: str = "folder") -> int:
        resolved = str(Path(path).resolve())
        with self._lock:
            row = self._conn.execute("SELECT id FROM sources WHERE path=?", (resolved,)).fetchone()
            if row is not None:
                return int(row["id"])
            cursor = self._conn.execute(
                "INSERT INTO sources(path, kind, added_at) VALUES(?, ?, ?)",
                (resolved, kind, utc_now()),
            )
            self._conn.commit()
            return int(cursor.lastrowid)

    def list_sources(self) -> list[Source]:
        rows = self.query(
            """
            SELECT s.id, s.path, s.kind, s.added_at, s.last_sync_at,
                   (SELECT COUNT(*) FROM documents d
                     WHERE d.source_id = s.id AND d.status='active') AS doc_count
              FROM sources s
             ORDER BY s.path
            """
        )
        return [
            Source(
                id=row["id"],
                path=row["path"],
                kind=row["kind"],
                added_at=row["added_at"],
                last_sync_at=row["last_sync_at"],
                doc_count=row["doc_count"],
            )
            for row in rows
        ]

    def remove_source(self, source_id: int) -> None:
        with self._lock:
            doc_ids = [
                row["id"]
                for row in self._conn.execute(
                    "SELECT id FROM documents WHERE source_id=?", (source_id,)
                )
            ]
            for doc_id in doc_ids:
                self._delete_document_locked(doc_id)
            self._conn.execute("DELETE FROM sources WHERE id=?", (source_id,))
            self._conn.commit()

    def touch_source(self, source_id: int) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE sources SET last_sync_at=? WHERE id=?", (utc_now(), source_id)
            )
            self._conn.commit()

    # ----------------------------------------------------------- collections

    def list_collections(self) -> list[CollectionRow]:
        rows = self.query(
            """
            SELECT c.id, c.parent_id, c.name, c.kind, c.rule, c.sort_order,
                   (SELECT COUNT(*) FROM document_collections dc
                      JOIN documents d ON d.id = dc.document_id
                     WHERE dc.collection_id = c.id AND d.status='active') AS doc_count
              FROM collections c
             ORDER BY c.parent_id, c.sort_order, c.name
            """
        )
        return [
            CollectionRow(
                id=row["id"],
                parent_id=row["parent_id"],
                name=row["name"],
                kind=row["kind"],
                rule=row["rule"],
                sort_order=row["sort_order"],
                doc_count=row["doc_count"],
            )
            for row in rows
        ]

    def create_collection(
        self, name: str, parent_id: int | None = None, kind: str = "manual"
    ) -> int:
        """Create a collection, returning the id of the existing one on a name clash."""
        with self._lock:
            return self._get_or_create_collection_locked(name, parent_id, kind)

    def _find_collection_locked(self, name: str, parent_id: int | None) -> int | None:
        """Resolve a sibling name by hand: SQLite does not apply UNIQUE to NULL parents."""
        if parent_id is None:
            row = self._conn.execute(
                "SELECT id FROM collections WHERE name=? AND parent_id IS NULL", (name,)
            ).fetchone()
        else:
            row = self._conn.execute(
                "SELECT id FROM collections WHERE name=? AND parent_id=?", (name, parent_id)
            ).fetchone()
        return int(row["id"]) if row is not None else None

    def _get_or_create_collection_locked(
        self, name: str, parent_id: int | None, kind: str
    ) -> int:
        existing = self._find_collection_locked(name, parent_id)
        if existing is not None:
            return existing
        now = utc_now()
        cursor = self._conn.execute(
            """
            INSERT INTO collections(parent_id, name, kind, rule, sort_order, created_at, updated_at)
            VALUES(?, ?, ?, NULL, 0, ?, ?)
            """,
            (parent_id, name, kind, now, now),
        )
        self._conn.commit()
        return int(cursor.lastrowid)

    def rename_collection(self, collection_id: int, name: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE collections SET name=?, updated_at=? WHERE id=?",
                (name, utc_now(), collection_id),
            )
            self._conn.commit()

    def delete_collection(self, collection_id: int) -> None:
        """Drop a collection with its subtree and its memberships - never the documents."""
        with self._lock:
            ids = self._subtree_ids_locked(collection_id)
            if ids:
                placeholders = ",".join("?" for _ in ids)
                self._conn.execute(
                    f"DELETE FROM document_collections WHERE collection_id IN ({placeholders})",
                    ids,
                )
                self._conn.execute(
                    f"DELETE FROM collections WHERE id IN ({placeholders})", ids
                )
            self._conn.commit()

    def move_collection(self, collection_id: int, new_parent_id: int | None) -> None:
        """Re-parent a collection; a move into its own subtree would create a cycle."""
        with self._lock:
            row = self._conn.execute(
                "SELECT id FROM collections WHERE id=?", (collection_id,)
            ).fetchone()
            if row is None:
                raise ValueError(f"collection {collection_id} does not exist")
            if new_parent_id is not None:
                if new_parent_id == collection_id:
                    raise ValueError("a collection cannot be its own parent")
                if new_parent_id in set(self._subtree_ids_locked(collection_id)):
                    raise ValueError("a collection cannot be moved into its own subtree")
            self._conn.execute(
                "UPDATE collections SET parent_id=?, updated_at=? WHERE id=?",
                (new_parent_id, utc_now(), collection_id),
            )
            self._conn.commit()

    def assign_documents(self, collection_id: int, document_ids: list[int]) -> int:
        """Attach documents to a collection; returns how many memberships were new."""
        if not document_ids:
            return 0
        now = utc_now()
        added = 0
        with self._lock:
            for doc_id in dict.fromkeys(document_ids):
                cursor = self._conn.execute(
                    """
                    INSERT OR IGNORE INTO document_collections(document_id, collection_id, added_at)
                    VALUES(?, ?, ?)
                    """,
                    (doc_id, collection_id, now),
                )
                added += cursor.rowcount if cursor.rowcount > 0 else 0
            self._conn.commit()
        return added

    def unassign_documents(self, collection_id: int, document_ids: list[int]) -> int:
        if not document_ids:
            return 0
        removed = 0
        with self._lock:
            for doc_id in dict.fromkeys(document_ids):
                cursor = self._conn.execute(
                    "DELETE FROM document_collections WHERE collection_id=? AND document_id=?",
                    (collection_id, doc_id),
                )
                removed += cursor.rowcount if cursor.rowcount > 0 else 0
            self._conn.commit()
        return removed

    def collections_for_document(self, document_id: int) -> list[int]:
        rows = self.query(
            "SELECT collection_id FROM document_collections WHERE document_id=? ORDER BY collection_id",
            (document_id,),
        )
        return [int(row["collection_id"]) for row in rows]

    def collection_subtree_ids(self, collection_id: int) -> list[int]:
        """The collection itself plus every descendant, in no particular order."""
        return self._subtree_ids_locked(collection_id)

    def _subtree_ids_locked(self, collection_id: int) -> list[int]:
        rows = self._conn.execute(
            """
            WITH RECURSIVE subtree(id) AS (
                SELECT id FROM collections WHERE id=?
                UNION
                SELECT c.id FROM collections c JOIN subtree s ON c.parent_id = s.id
            )
            SELECT id FROM subtree
            """,
            (collection_id,),
        ).fetchall()
        return [int(row["id"]) for row in rows]

    def document_ids_in_collections(self, collection_ids: list[int]) -> list[int]:
        """Active documents belonging to any of the given collections."""
        ids = list(dict.fromkeys(collection_ids))
        if not ids:
            return []
        found: set[int] = set()
        for start in range(0, len(ids), 500):
            batch = ids[start : start + 500]
            placeholders = ",".join("?" for _ in batch)
            rows = self.query(
                f"""
                SELECT DISTINCT d.id FROM documents d
                  JOIN document_collections dc ON dc.document_id = d.id
                 WHERE d.status='active' AND dc.collection_id IN ({placeholders})
                """,
                batch,
            )
            found.update(int(row["id"]) for row in rows)
        return sorted(found)

    def auto_collection_for_source(self, source_id: int) -> int:
        """Get-or-create the ``kind='source'`` collection named after the source folder."""
        with self._lock:
            row = self._conn.execute(
                "SELECT path FROM sources WHERE id=?", (source_id,)
            ).fetchone()
            if row is None:
                raise ValueError(f"source {source_id} does not exist")
            name = Path(row["path"]).name or str(row["path"])
            return self._get_or_create_collection_locked(name, None, "source")

    # ------------------------------------------------------------- documents

    def document_by_path(self, abs_path: str) -> DocumentRow | None:
        row = self.execute("SELECT * FROM documents WHERE abs_path=?", (abs_path,)).fetchone()
        return self._to_document(row) if row else None

    def documents_for_source(self, source_id: int, *, status: str = "active") -> list[DocumentRow]:
        rows = self.query(
            "SELECT * FROM documents WHERE source_id=? AND status=? ORDER BY rel_path",
            (source_id, status),
        )
        return [self._to_document(row) for row in rows]

    def all_documents(self, *, status: str = "active") -> list[DocumentRow]:
        rows = self.query("SELECT * FROM documents WHERE status=? ORDER BY abs_path", (status,))
        return [self._to_document(row) for row in rows]

    @staticmethod
    def _to_document(row: sqlite3.Row) -> DocumentRow:
        return DocumentRow(
            id=row["id"],
            abs_path=row["abs_path"],
            rel_path=row["rel_path"],
            title=row["title"],
            sha256=row["sha256"],
            size=row["size"],
            mtime_ns=row["mtime_ns"],
            status=row["status"],
            last_seen=row["last_seen"],
        )

    def insert_document(
        self,
        *,
        source_id: int,
        abs_path: str,
        rel_path: str,
        title: str,
        sha256: str,
        size: int,
        mtime_ns: int,
        front_matter: dict,
    ) -> int:
        now = utc_now()
        with self._lock:
            cursor = self._conn.execute(
                """
                INSERT INTO documents(source_id, abs_path, rel_path, title, sha256, size,
                                      mtime_ns, front_matter, status, first_seen, last_seen)
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)
                """,
                (
                    source_id,
                    abs_path,
                    rel_path,
                    title,
                    sha256,
                    size,
                    mtime_ns,
                    json.dumps(front_matter, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            return int(cursor.lastrowid)

    def update_document(
        self,
        doc_id: int,
        *,
        rel_path: str,
        title: str,
        sha256: str,
        size: int,
        mtime_ns: int,
        front_matter: dict,
        abs_path: str | None = None,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                UPDATE documents
                   SET abs_path=COALESCE(?, abs_path), rel_path=?, title=?, sha256=?, size=?,
                       mtime_ns=?, front_matter=?, status='active', last_seen=?
                 WHERE id=?
                """,
                (
                    abs_path,
                    rel_path,
                    title,
                    sha256,
                    size,
                    mtime_ns,
                    json.dumps(front_matter, ensure_ascii=False),
                    utc_now(),
                    doc_id,
                ),
            )

    def refresh_document_stat(self, doc_id: int, *, size: int, mtime_ns: int) -> None:
        """Update only the file stat of an unchanged document.

        Kept separate from ``update_document`` so the stored front matter and title are
        never overwritten by a metadata-only refresh.
        """
        with self._lock:
            self._conn.execute(
                "UPDATE documents SET size=?, mtime_ns=?, last_seen=? WHERE id=?",
                (size, mtime_ns, utc_now(), doc_id),
            )

    def mark_document_deleted(self, doc_id: int) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE documents SET status='deleted', last_seen=? WHERE id=?", (utc_now(), doc_id)
            )

    def _delete_document_locked(self, doc_id: int) -> None:
        """Remove a document and its chunks (hard delete, used by purge)."""
        chunk_ids = [
            row["id"]
            for row in self._conn.execute("SELECT id FROM chunks WHERE doc_id=?", (doc_id,))
        ]
        for chunk_id in chunk_ids:
            self._conn.execute("DELETE FROM chunks_fts WHERE rowid=?", (chunk_id,))
        self._conn.execute("DELETE FROM chunks WHERE doc_id=?", (doc_id,))
        self._conn.execute("DELETE FROM documents WHERE id=?", (doc_id,))

    def hard_delete_document(self, doc_id: int) -> None:
        with self._lock:
            self._delete_document_locked(doc_id)
            self._conn.commit()

    # ---------------------------------------------------------------- chunks

    def chunks_for_document(self, doc_id: int) -> list[ChunkRow]:
        rows = self.query("SELECT * FROM chunks WHERE doc_id=? ORDER BY ordinal", (doc_id,))
        return [
            ChunkRow(
                id=row["id"],
                doc_id=row["doc_id"],
                ordinal=row["ordinal"],
                heading_path=row["heading_path"],
                body=row["body"],
                sha256=row["sha256"],
                start_line=row["start_line"],
                end_line=row["end_line"],
            )
            for row in rows
        ]

    def chunk_hashes_for_document(self, doc_id: int) -> dict[str, int]:
        rows = self.query("SELECT id, sha256 FROM chunks WHERE doc_id=?", (doc_id,))
        return {row["sha256"]: row["id"] for row in rows}

    def insert_chunk(
        self,
        *,
        doc_id: int,
        ordinal: int,
        heading_path: str,
        body: str,
        sha256: str,
        start_line: int,
        end_line: int,
    ) -> int:
        with self._lock:
            cursor = self._conn.execute(
                """
                INSERT INTO chunks(doc_id, ordinal, heading_path, body, sha256, start_line, end_line)
                VALUES(?, ?, ?, ?, ?, ?, ?)
                """,
                (doc_id, ordinal, heading_path, body, sha256, start_line, end_line),
            )
            chunk_id = int(cursor.lastrowid)
            self._conn.execute(
                "INSERT INTO chunks_fts(rowid, body_grams, heading_grams) VALUES(?, ?, ?)",
                (chunk_id, to_grams(body), to_grams(heading_path)),
            )
            return chunk_id

    def delete_chunk(self, chunk_id: int) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM chunks_fts WHERE rowid=?", (chunk_id,))
            self._conn.execute("DELETE FROM chunks WHERE id=?", (chunk_id,))

    def update_chunk_position(self, chunk_id: int, *, ordinal: int, start_line: int, end_line: int) -> None:
        """Refresh metadata for a chunk whose text is unchanged."""
        with self._lock:
            self._conn.execute(
                "UPDATE chunks SET ordinal=?, start_line=?, end_line=? WHERE id=?",
                (ordinal, start_line, end_line, chunk_id),
            )

    def rebuild_fts(self) -> int:
        """Rebuild the full-text index from the chunks table."""
        with self._lock:
            self._conn.execute("DELETE FROM chunks_fts")
            rows = list(
                self._conn.execute("SELECT id, body, heading_path FROM chunks ORDER BY id")
            )
            self._conn.executemany(
                "INSERT INTO chunks_fts(rowid, body_grams, heading_grams) VALUES(?, ?, ?)",
                [(row["id"], to_grams(row["body"]), to_grams(row["heading_path"])) for row in rows],
            )
            self._conn.commit()
            return len(rows)

    # ------------------------------------------------------------ embeddings

    def embed_cache_ids(self, hashes: Iterable[str], model: str) -> dict[str, int]:
        """Return ``{chunk_sha256: embed_cache_id}`` for hashes already embedded."""
        hashes = list(dict.fromkeys(hashes))
        if not hashes:
            return {}
        found: dict[str, int] = {}
        # Chunked to stay well under SQLite's variable limit.
        for start in range(0, len(hashes), 500):
            batch = hashes[start : start + 500]
            placeholders = ",".join("?" for _ in batch)
            rows = self.query(
                f"SELECT id, chunk_sha256 FROM embed_cache WHERE model=? AND chunk_sha256 IN ({placeholders})",
                (model, *batch),
            )
            found.update({row["chunk_sha256"]: row["id"] for row in rows})
        return found

    def store_embedding(self, chunk_sha256: str, model: str, dim: int, vector: bytes) -> int:
        with self._lock:
            cursor = self._conn.execute(
                "INSERT OR IGNORE INTO embed_cache(chunk_sha256, model, dim) VALUES(?, ?, ?)",
                (chunk_sha256, model, dim),
            )
            if cursor.rowcount == 0:
                row = self._conn.execute(
                    "SELECT id FROM embed_cache WHERE chunk_sha256=? AND model=?",
                    (chunk_sha256, model),
                ).fetchone()
                cache_id = int(row["id"])
            else:
                cache_id = int(cursor.lastrowid)
                if self.vec_enabled:
                    self._conn.execute(
                        "INSERT INTO vec_cache(rowid, embedding) VALUES(?, ?)",
                        (cache_id, vector),
                    )
            return cache_id

    def vectors_for_hashes(self, hashes: Sequence[str], model: str) -> dict[str, bytes]:
        """Fetch stored vectors so a re-imported chunk never needs re-embedding."""
        if not hashes or not self.vec_enabled:
            return {}
        out: dict[str, bytes] = {}
        for start in range(0, len(hashes), 400):
            batch = hashes[start : start + 400]
            placeholders = ",".join("?" for _ in batch)
            rows = self.query(
                f"""
                SELECT e.chunk_sha256 AS h, v.embedding AS vec
                  FROM embed_cache e
                  JOIN vec_cache v ON v.rowid = e.id
                 WHERE e.model=? AND e.chunk_sha256 IN ({placeholders})
                """,
                (model, *batch),
            )
            for row in rows:
                out[row["h"]] = row["vec"]
        return out

    def missing_embeddings(self, model: str) -> list[ChunkRow]:
        """Chunks that still have no vector for the active model."""
        rows = self.query(
            """
            SELECT c.* FROM chunks c
             WHERE NOT EXISTS (
                   SELECT 1 FROM embed_cache e
                    WHERE e.chunk_sha256 = c.sha256 AND e.model = ?
             )
             ORDER BY c.id
            """,
            (model,),
        )
        return [
            ChunkRow(
                id=row["id"],
                doc_id=row["doc_id"],
                ordinal=row["ordinal"],
                heading_path=row["heading_path"],
                body=row["body"],
                sha256=row["sha256"],
                start_line=row["start_line"],
                end_line=row["end_line"],
            )
            for row in rows
        ]

    def drop_vectors(self) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM embed_cache")
            if self.vec_enabled:
                self._conn.execute("DELETE FROM vec_cache")
            self._conn.commit()

    # ------------------------------------------------------------------ runs

    def start_run(self, source_id: int | None) -> int:
        with self._lock:
            cursor = self._conn.execute(
                "INSERT INTO import_runs(source_id, started_at) VALUES(?, ?)",
                (source_id, utc_now()),
            )
            self._conn.commit()
            return int(cursor.lastrowid)

    def finish_run(self, run_id: int, *, status: str, stats: dict[str, int], note: str = "") -> None:
        with self._lock:
            self._conn.execute(
                """
                UPDATE import_runs
                   SET finished_at=?, status=?, added=?, updated=?, deleted=?, skipped=?,
                       renamed=?, note=?
                 WHERE id=?
                """,
                (
                    utc_now(),
                    status,
                    stats.get("added", 0),
                    stats.get("updated", 0),
                    stats.get("deleted", 0),
                    stats.get("skipped", 0),
                    stats.get("renamed", 0),
                    note,
                    run_id,
                ),
            )
            self._conn.commit()

    # -------------------------------------------------------------- browsing

    #: Sort keys accepted by :meth:`list_documents`, mapped to SQL fragments.
    _DOCUMENT_SORTS = {
        "mtime": "d.mtime_ns DESC",
        "mtime_asc": "d.mtime_ns ASC",
        "title": "LOWER(d.title) ASC",
        "path": "LOWER(d.rel_path) ASC",
        "size": "d.size DESC",
        "chunks": "chunk_count DESC",
    }

    def list_documents(
        self,
        *,
        collection_ids: Sequence[int] | None = None,
        tag: str | None = None,
        sort: str = "mtime",
        limit: int = 500,
        offset: int = 0,
        status: str = "active",
    ) -> list[DocumentSummary]:
        """Browse documents without searching.

        ``collection_ids`` restricts to those collections (the caller passes a resolved
        subtree), ``tag`` matches a front matter tag. Tags are extracted in Python because
        this SQLite build has no JSON1 extension.
        """
        order = self._DOCUMENT_SORTS.get(sort, self._DOCUMENT_SORTS["mtime"])
        clauses = ["d.status = ?"]
        params: list[object] = [status]

        if collection_ids:
            placeholders = ",".join("?" for _ in collection_ids)
            clauses.append(
                f"d.id IN (SELECT document_id FROM document_collections "
                f"WHERE collection_id IN ({placeholders}))"
            )
            params.extend(int(item) for item in collection_ids)

        sql = f"""
            SELECT d.id, d.abs_path, d.rel_path, d.title, d.size, d.mtime_ns, d.front_matter,
                   (SELECT COUNT(*) FROM chunks c WHERE c.doc_id = d.id) AS chunk_count
              FROM documents d
             WHERE {' AND '.join(clauses)}
             ORDER BY {order}
             LIMIT ? OFFSET ?
        """
        params.extend([max(int(limit), 1), max(int(offset), 0)])
        rows = self.query(sql, tuple(params))

        summaries: list[DocumentSummary] = []
        for row in rows:
            tags = _tags_from_front_matter(row["front_matter"])
            if tag and tag not in tags:
                continue
            summaries.append(
                DocumentSummary(
                    id=row["id"],
                    abs_path=row["abs_path"],
                    rel_path=row["rel_path"],
                    title=row["title"],
                    size=row["size"],
                    mtime_ns=row["mtime_ns"],
                    chunk_count=row["chunk_count"],
                    tags=tags,
                )
            )
        return summaries

    def tag_counts(self, *, status: str = "active") -> list[tuple[str, int]]:
        """Every front matter tag with how many documents carry it, most used first."""
        rows = self.query("SELECT front_matter FROM documents WHERE status = ?", (status,))
        counts: dict[str, int] = {}
        for row in rows:
            for tag in _tags_from_front_matter(row["front_matter"]):
                counts[tag] = counts.get(tag, 0) + 1
        return sorted(counts.items(), key=lambda item: (-item[1], item[0]))

    def documents_by_ids(self, document_ids: Sequence[int]) -> list[DocumentSummary]:
        """Summaries for specific ids, preserving the order the ids were given in."""
        wanted = [int(item) for item in document_ids]
        if not wanted:
            return []
        placeholders = ",".join("?" for _ in wanted)
        rows = self.query(
            f"""
            SELECT d.id, d.abs_path, d.rel_path, d.title, d.size, d.mtime_ns, d.front_matter,
                   (SELECT COUNT(*) FROM chunks c WHERE c.doc_id = d.id) AS chunk_count
              FROM documents d
             WHERE d.id IN ({placeholders})
            """,
            tuple(wanted),
        )
        by_id = {
            row["id"]: DocumentSummary(
                id=row["id"],
                abs_path=row["abs_path"],
                rel_path=row["rel_path"],
                title=row["title"],
                size=row["size"],
                mtime_ns=row["mtime_ns"],
                chunk_count=row["chunk_count"],
                tags=_tags_from_front_matter(row["front_matter"]),
            )
            for row in rows
        }
        return [by_id[item] for item in wanted if item in by_id]

    # ----------------------------------------------------------------- stats

    def stats(self) -> dict[str, int]:
        row = self.query(
            """
            SELECT
              (SELECT COUNT(*) FROM sources) AS sources,
              (SELECT COUNT(*) FROM documents WHERE status='active') AS documents,
              (SELECT COUNT(*) FROM documents WHERE status='deleted') AS deleted_documents,
              (SELECT COUNT(*) FROM chunks) AS chunks,
              (SELECT COUNT(*) FROM embed_cache) AS embeddings
            """
        )[0]
        return {
            "sources": row["sources"],
            "documents": row["documents"],
            "deleted_documents": row["deleted_documents"],
            "chunks": row["chunks"],
            "embeddings": row["embeddings"],
        }
