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

import hashlib
import json
import os
import sqlite3
import threading
from dataclasses import dataclass
from datetime import date, datetime, time, timezone
from pathlib import Path
from typing import Iterable, Sequence

from knowledge_base.textutil import to_grams

SCHEMA_VERSION = 10

#: The starter vocabulary for :data:`facet_terms`: ``(canonical, aliases, language)``.
#:
#: It is drawn **only** from the dimensions `analyze.RULES` actually produces, so the table never
#: claims a fact type the extractor cannot find. ``canonical`` is the rule's own name (the string
#: already stored in ``chunk_facets.dimension``); the aliases are the Chinese spellings a person or
#: an agent is likely to send. A database seeded before this tuple grew keeps its rows - seeding is
#: ``INSERT OR IGNORE``.
FACET_TERM_SEEDS: tuple[tuple[str, tuple[str, ...], str], ...] = (
    ("date", ("日期", "时间"), "zh"),
    ("version", ("版本", "版本号"), "zh"),
    ("path", ("路径", "文件路径"), "zh"),
    ("url", ("链接", "网址", "链接地址"), "zh"),
    ("email", ("邮箱", "电子邮件"), "zh"),
    ("ip", ("IP地址", "IP 地址"), "zh"),
    ("size", ("大小", "文件大小", "体积"), "zh"),
    ("percent", ("百分比", "占比", "比例"), "zh"),
    ("marker", ("标记", "标记类型"), "zh"),
    ("issue", ("议题", "工单"), "zh"),
    ("hash", ("哈希", "哈希值"), "zh"),
    ("identifier", ("标识符", "标识"), "zh"),
)

#: Upper bound on a stored citation. A supporting sentence is shown in a tooltip, not read as a
#: paragraph, and an unbounded quote would make one staged row arbitrarily large.
CITATION_LIMIT = 200

#: ``collection_seeds.kind`` values. A *sample* is an example snippet of the category (the
#: few-shot prototype the classifier was built around); a *description* is one sentence saying what
#: the category collects ("本类收：部署步骤、回滚流程、值班手册"). Both are prototype text, which is
#: exactly what lets a brand-new library with zero samples still get sensible filing suggestions.
SEED_SAMPLE = "sample"
SEED_DESCRIPTION = "description"

#: Which extractor produced the facet rows. Stored per chunk in ``chunk_analysis`` so a future
#: change to the rules can invalidate old analysis *deliberately*: bump this string and every
#: chunk is re-analysed once, then marked again. It is versioned separately from the schema
#: because they answer different questions ("is the storage layout current?" vs "was this text
#: extracted by the current rules?").
ENGINE_VERSION = "2024.11-extract-1"

#: ``staged_changes`` as v10 defines it.  Kept as its own constant because the v9 -> v10 migration
#: has to *rebuild* the table (SQLite cannot drop the ``documents`` foreign key in place), and a
#: rebuild that used a second copy of the DDL would drift from the schema a fresh database gets.
#:
#: Two differences from v9:
#:
#: * ``doc_id`` no longer references ``documents``.  A suggestion is about the knowledge base, not
#:   about one document, so ``doc_id = 0`` is a legal "no document" value; the foreign key made
#:   that insert impossible, and deleting a document is already reported as ``stale`` by the
#:   accept path rather than silently discarding a review decision.
#: * ``payload`` carries kind-specific fields as JSON.  ``value``/``before``/``quoted`` are shaped
#:   for facets and citations (short, one line each); a suggestion has four prose fields plus a
#:   severity, so it gets its own slot instead of abusing those three.
_STAGED_CHANGES_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS staged_changes(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  batch_id INTEGER NOT NULL REFERENCES staged_batches(id) ON DELETE CASCADE,
  doc_id INTEGER NOT NULL DEFAULT 0,
  chunk_id INTEGER NOT NULL DEFAULT 0,
  kind TEXT NOT NULL,
  dimension TEXT NOT NULL DEFAULT '',
  value TEXT NOT NULL,
  score REAL NOT NULL DEFAULT 1.0,
  before TEXT NOT NULL DEFAULT '',
  quoted TEXT,
  -- v10: JSON for kinds whose fields do not fit the facet columns (currently ``suggestion``).
  payload TEXT NOT NULL DEFAULT '',
  state TEXT NOT NULL DEFAULT 'pending',
  fingerprint TEXT NOT NULL,
  created_at TEXT NOT NULL,
  UNIQUE(batch_id, doc_id, chunk_id, kind, dimension, value)
);
"""

_STAGED_CHANGES_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_staged_changes_state ON staged_changes(state, kind);
CREATE INDEX IF NOT EXISTS idx_staged_changes_doc ON staged_changes(doc_id);
"""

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

-- v3: extracted facets, few-shot seeds and automatic filing suggestions.
CREATE TABLE IF NOT EXISTS chunk_facets(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  chunk_id INTEGER NOT NULL REFERENCES chunks(id) ON DELETE CASCADE,
  doc_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
  dimension TEXT NOT NULL,
  value TEXT NOT NULL,
  score REAL NOT NULL DEFAULT 1.0,
  source TEXT NOT NULL DEFAULT 'rule',
  span_start INTEGER NOT NULL DEFAULT -1,
  span_end INTEGER NOT NULL DEFAULT -1,
  analyzed_at TEXT NOT NULL,
  UNIQUE(chunk_id, dimension, value)
);
CREATE INDEX IF NOT EXISTS idx_facets_dimension ON chunk_facets(dimension, value);
CREATE INDEX IF NOT EXISTS idx_facets_doc ON chunk_facets(doc_id);
CREATE TABLE IF NOT EXISTS collection_seeds(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  collection_id INTEGER NOT NULL REFERENCES collections(id) ON DELETE CASCADE,
  text TEXT NOT NULL,
  -- v6: 'sample' (an example snippet) or 'description' (what this category collects). Old rows
  -- default to 'sample', so an upgraded database keeps its existing seeds as samples unchanged.
  kind TEXT NOT NULL DEFAULT 'sample',
  created_at TEXT NOT NULL,
  UNIQUE(collection_id, text)
);
CREATE INDEX IF NOT EXISTS idx_seeds_collection ON collection_seeds(collection_id);
CREATE TABLE IF NOT EXISTS filing_suggestions(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
  collection_id INTEGER NOT NULL REFERENCES collections(id) ON DELETE CASCADE,
  score REAL NOT NULL,
  method TEXT NOT NULL DEFAULT 'prototype',
  status TEXT NOT NULL DEFAULT 'pending',
  created_at TEXT NOT NULL,
  UNIQUE(document_id, collection_id)
);
CREATE INDEX IF NOT EXISTS idx_suggestions_status ON filing_suggestions(status, score DESC);
CREATE TABLE IF NOT EXISTS classifier_heads(
  dimension TEXT PRIMARY KEY,
  payload TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

-- v4: review-gated content. A locked chunk records the *approved* content hash, so an
-- incremental update can tell "identical" from "would overwrite what the user already reviewed"
-- and turn the latter into a proposal instead of writing it.
CREATE TABLE IF NOT EXISTS content_locks(
  chunk_id INTEGER PRIMARY KEY REFERENCES chunks(id) ON DELETE CASCADE,
  document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
  content_sha256 TEXT NOT NULL,
  source TEXT NOT NULL DEFAULT 'review',
  note TEXT,
  locked_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_locks_document ON content_locks(document_id);
CREATE TABLE IF NOT EXISTS change_proposals(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
  chunk_id INTEGER REFERENCES chunks(id) ON DELETE CASCADE,
  kind TEXT NOT NULL,
  source TEXT NOT NULL DEFAULT 'agent',
  title TEXT,
  previous_text TEXT,
  proposed_text TEXT NOT NULL,
  proposed_sha256 TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending',
  created_at TEXT NOT NULL,
  reviewed_at TEXT,
  UNIQUE(chunk_id, proposed_sha256)
);
CREATE INDEX IF NOT EXISTS idx_proposals_status ON change_proposals(status, created_at);

-- v5: analysis *state*, not an inference. Before this table "already analysed" meant "has at
-- least one row in chunk_facets", so a chunk whose extraction legitimately produced nothing (a
-- Cargo directory-tree fence) was re-extracted on every run - the evaluation caught exactly one
-- such chunk being reprocessed on a pass that should have touched zero. One row per chunk is
-- written even when the extractor finds nothing, and engine_version records which extractor
-- wrote it so a rule change can invalidate stale analysis on purpose.
CREATE TABLE IF NOT EXISTS chunk_analysis(
  chunk_id INTEGER PRIMARY KEY REFERENCES chunks(id) ON DELETE CASCADE,
  analyzed_at TEXT NOT NULL,
  facet_count INTEGER NOT NULL DEFAULT 0,
  engine_version TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_chunk_analysis_engine ON chunk_analysis(engine_version);

-- v7: the agent staging area. Everything an agent produces lands here first and is applied item
-- by item only when the user accepts it - the live tables (chunk_facets, document_collections,
-- content_locks) are never written by absorption. It is a git-shaped review queue:
--
--   staged_batches   one absorption (one task package, or one live agent pass)
--   staged_changes   one atomic proposal, addressed at (doc_id, chunk_id) and carrying the
--                    state: pending | accepted | rejected | already_present | stale
--   staged_rejections a remembered "no" keyed by a stable fingerprint, so re-absorbing the same
--                    task does not re-propose what the user already refused
--
-- `chunk_id = 0` means document-level (a summary, a new category). It is NOT NULL on purpose:
-- SQLite treats NULLs as distinct in a UNIQUE key, which would let the same document-level item
-- be staged twice.
CREATE TABLE IF NOT EXISTS staged_batches(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id TEXT NOT NULL DEFAULT '',
  source TEXT NOT NULL DEFAULT 'agent',
  created_at TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending'
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_staged_batches_task ON staged_batches(task_id);
""" + _STAGED_CHANGES_TABLE_DDL + _STAGED_CHANGES_INDEX_DDL + """
CREATE TABLE IF NOT EXISTS staged_rejections(
  fingerprint TEXT PRIMARY KEY,
  reason TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL
);

-- v8: the local HTTP API's credentials and access log. Tokens are stored as a SHA-256 digest only;
-- the plaintext is returned once by SqliteTokenStore.create and never written here. Revoked and
-- expired rows are kept on purpose (the checker has to be able to say *why* a token was refused),
-- and ``bound_task_id`` is reserved for the phase-2 per-task tokens. The audit table is append-only:
-- one row per HTTP request, including the 401s that never authenticated.
CREATE TABLE IF NOT EXISTS api_tokens(
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  scope TEXT NOT NULL DEFAULT 'annotate',
  prefix TEXT NOT NULL,
  token_hash TEXT NOT NULL UNIQUE,
  created_at TEXT NOT NULL,
  expires_at TEXT,
  revoked_at TEXT,
  bound_task_id TEXT,
  last_used_at TEXT,
  use_count INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_api_tokens_hash ON api_tokens(token_hash);
CREATE TABLE IF NOT EXISTS api_audit(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  at TEXT NOT NULL,
  endpoint TEXT NOT NULL,
  method TEXT NOT NULL,
  status INTEGER NOT NULL,
  scope TEXT,
  token_id TEXT,
  bytes INTEGER NOT NULL DEFAULT 0,
  ms REAL NOT NULL DEFAULT 0
);

-- v9: a controlled vocabulary for facet dimensions, and the sentence that supports one facet.
--
--   facet_terms    maps an incoming dimension name (canonical spelling or any alias) to the one
--                  canonical dimension that is stored. Without it "版本", "version" and "VERSION"
--                  were three different facts. ``dimension`` is the stable key a facet row uses;
--                  ``canonical`` is its canonical spelling (kept separate so a display label can
--                  change later without rewriting stored facts). ``aliases`` is a JSON list.
--   facet_citations one row per accepted facet, carrying the supporting sentence and its offsets in
--                  the chunk body. ``quoted`` is nullable: when neither the payload nor the chunk
--                  text yields a quote, NULL is stored rather than a fabricated sentence.
CREATE TABLE IF NOT EXISTS facet_terms(
  dimension TEXT PRIMARY KEY,
  canonical TEXT NOT NULL,
  aliases TEXT NOT NULL DEFAULT '[]',
  language TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_facet_terms_canonical ON facet_terms(canonical);
CREATE TABLE IF NOT EXISTS facet_citations(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  facet_id INTEGER NOT NULL REFERENCES chunk_facets(id) ON DELETE CASCADE,
  doc_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
  chunk_id INTEGER NOT NULL DEFAULT 0,
  quoted TEXT,
  span_start INTEGER NOT NULL DEFAULT -1,
  span_end INTEGER NOT NULL DEFAULT -1,
  created_at TEXT NOT NULL,
  UNIQUE(facet_id)
);
CREATE INDEX IF NOT EXISTS idx_facet_citations_doc ON facet_citations(doc_id);

-- v10: the accepted half of the agent's optimisation suggestions.
--
-- The suggestion itself is staged (``staged_changes.kind = 'suggestion'``) and reviewed like every
-- other agent-produced item.  Only *acceptance* writes a row here; rejection writes nothing and is
-- remembered by the staging fingerprint in ``staged_rejections``, so the same suggestion is not
-- proposed again.  ``status`` is ``accepted`` at insert time and ``implemented`` after the user
-- marks it done; a rejected suggestion has no row at all, which is what keeps "rejected" and
-- "accepted" distinguishable without a second review surface.
CREATE TABLE IF NOT EXISTS optimization_suggestions(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  area TEXT NOT NULL,
  title TEXT NOT NULL,
  detail TEXT NOT NULL DEFAULT '',
  evidence TEXT NOT NULL DEFAULT '',
  severity TEXT NOT NULL DEFAULT 'medium',
  status TEXT NOT NULL DEFAULT 'accepted',
  source TEXT NOT NULL DEFAULT 'agent',
  created_at TEXT NOT NULL,
  reviewed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_optimization_suggestions_status
  ON optimization_suggestions(status, id);
"""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def default_db_path() -> Path:
    """Default location: user data, never the install directory (which is read-only)."""
    base = os.environ.get("LOCALAPPDATA")
    if base:
        return Path(base) / "effect-tools" / "knowledge.db"
    return Path.home() / ".effect-tools" / "knowledge.db"


def jsonable(value, depth: int = 0):
    """A copy of ``value`` that :func:`json.dumps` cannot reject.

    Front matter arrives as whatever PyYAML resolved, and YAML types an unquoted ``2026-10-08`` as a
    ``datetime.date``. ``json.dumps`` has no encoder for that, so ``insert_document`` raised
    ``TypeError: Object of type date is not JSON serializable`` and the *whole import* failed - any
    note with a dated header could not be ingested at all.

    Converted rather than dropped or refused, because a date is meaningful metadata and losing it
    would silently degrade the ``date`` facet downstream. ``date``/``datetime``/``time`` become their
    ISO form, which is the text the author actually wrote; sets and tuples become lists; anything
    else exotic becomes its ``str``. Mapping keys are stringified because JSON requires it.

    ``depth`` bounds the recursion so a self-referential YAML anchor cannot spin here; past the limit
    the value is stringified like any other object.
    """
    if depth > 12:
        return str(value)
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(key): jsonable(item, depth + 1) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [jsonable(item, depth + 1) for item in value]
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value)


def _one_line(text: object) -> str:
    """Collapse every whitespace run to one space. A stored quote is a sentence, not a layout."""
    return " ".join(str(text or "").split()).strip()


def clean_quote(text: object, *, limit: int = CITATION_LIMIT) -> str | None:
    """A citation stripped, collapsed and capped; ``None`` when there is nothing to store.

    Returning ``None`` (rather than ``""``) is what lets the caller record "no quote available"
    honestly: SQLite keeps NULL, so a later reader can tell absence from an empty sentence.
    """
    cleaned = _one_line(text)
    if not cleaned:
        return None
    return cleaned[:limit].rstrip() or None


def citation_quote(
    body: str, value: str, preferred: object = None
) -> tuple[str | None, int, int]:
    """The sentence supporting one accepted facet: ``(quoted, span_start, span_end)``.

    ``preferred`` is the agent's own quote, and it wins when present. If it does not occur in the
    chunk body the quote is still kept (it may come from a part of the document the chunker did not
    copy) but its offsets stay ``-1`` - a made-up span would make the UI jump to the wrong text.

    With no usable quote the *surrounding line* is used, but only when both the chunk body and the
    facet value exist and the value actually occurs in the body. If it does not, the answer is
    ``(None, -1, -1)``: storing an unrelated line would be fabricating evidence. The line is capped
    at :data:`CITATION_LIMIT` characters while keeping the value inside the window, and a non-negative
    offset pair always addresses an exact substring of ``body``.
    """
    body = str(body or "")
    given = clean_quote(preferred)
    if given:
        start = body.find(given)
        if start >= 0:
            return given, start, start + len(given)
        raw = str(preferred or "").strip()
        if raw and raw != given:
            start = body.find(raw)
            if start >= 0:
                snippet = raw[:CITATION_LIMIT]
                return snippet, start, start + len(snippet)
        return given, -1, -1

    needle = str(value or "").strip()
    if not body or not needle:
        return None, -1, -1
    index = body.find(needle)
    if index < 0:
        return None, -1, -1

    line_start = body.rfind("\n", 0, index) + 1
    line_end = body.find("\n", index)
    if line_end < 0:
        line_end = len(body)
    while line_start < index and body[line_start] in " \t":
        line_start += 1
    while line_end > index + len(needle) and body[line_end - 1] in " \t\r":
        line_end -= 1
    if line_end - line_start > CITATION_LIMIT:
        # Keep the matched value inside the window; slide the start, then clamp to the line.
        half = max((CITATION_LIMIT - len(needle)) // 2, 0)
        line_start = max(line_start, index - half)
        line_end = min(line_end, line_start + CITATION_LIMIT)
        line_start = max(line_start, line_end - CITATION_LIMIT)
    snippet = body[line_start:line_end].strip()
    if not snippet:
        return None, -1, -1
    offset = body.find(snippet, line_start, line_end)
    if offset < 0:
        offset = line_start
    return snippet, offset, offset + len(snippet)


def _parse_aliases(raw: object) -> list[str]:
    """Read ``facet_terms.aliases``. JSON is the write format; a plain comma list is tolerated."""
    if isinstance(raw, (list, tuple)):
        return [str(item).strip() for item in raw if str(item).strip()]
    text = str(raw or "").strip()
    if not text:
        return []
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        parsed = None
    if isinstance(parsed, list):
        return [str(item).strip() for item in parsed if str(item).strip()]
    return [item.strip() for item in text.split(",") if item.strip()]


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
    #: Which registered source folder this document came from - the knowledge tree groups by it,
    #: and having it on the row avoids a second query per document.
    source_id: int | None = None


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
        #: ``casefolded name -> canonical`` for :data:`facet_terms`; built lazily, dropped whenever
        #: a term is registered. The table is tiny, but analysis resolves one dimension per facet.
        self._facet_term_cache: dict[str, str] | None = None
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
            if stored < 3:
                # v2 -> v3 only adds tables (declared above with IF NOT EXISTS) plus one column
                # that older databases lack; nothing has to be copied, so the step is a no-op
                # apart from making sure the analysis markers exist.
                self._migrate_analysis_v3_locked()
            if stored < 5:
                self._migrate_analysis_state_v5_locked()
            if stored < 6:
                self._migrate_seed_kinds_v6_locked()
            if stored < 7:
                self._migrate_staging_v7_locked()
            if stored < 8:
                self._migrate_api_v8_locked()
            if stored < 9:
                self._migrate_facet_terms_v9_locked()
            if stored < 10:
                self._migrate_optimization_v10_locked()
            self._conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES('schema_version', ?)",
                (str(SCHEMA_VERSION),),
            )
            self._conn.commit()

    def _migrate_analysis_v3_locked(self) -> None:
        """v2 -> v3: the analysis tables are new and empty.

        Nothing needs copying: facets are recomputed from the documents, seeds are user input and
        suggestions are derived. The step exists so an old database is stamped with the new
        version only after its schema is in place.
        """
        self._conn.execute("DELETE FROM filing_suggestions WHERE status = 'stale'")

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

    def _migrate_analysis_state_v5_locked(self) -> None:
        """v4 -> v5: give ``chunk_analysis`` a row for every chunk an older version analysed.

        Backfill rule: a chunk counts as already analysed when it *has facet rows*, which is
        exactly the (wrong) inference the runtime used before. It is the best information a v4
        database holds, and it preserves the property that matters - upgrading does not throw
        away the work an existing database has already done, so the first analysis after the
        upgrade processes only the chunks that genuinely have no facets yet (the handful this
        table exists to fix) instead of all of them.

        ``facet_count`` is filled from the rows so diagnostics stay honest; ``engine_version`` is
        stamped with the version that produced them, so a later rule change re-analyses
        deliberately rather than by accident. Idempotent: ``INSERT OR IGNORE`` keyed by chunk id.
        """
        existing = self._conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='chunk_analysis'"
        ).fetchone()
        if existing is None:
            return
        self._conn.execute(
            """
            INSERT OR IGNORE INTO chunk_analysis(chunk_id, analyzed_at, facet_count, engine_version)
            SELECT f.chunk_id, MAX(f.analyzed_at), COUNT(*), ?
              FROM chunk_facets f
              JOIN chunks c ON c.id = f.chunk_id
             GROUP BY f.chunk_id
            """,
            (ENGINE_VERSION,),
        )

    def _migrate_seed_kinds_v6_locked(self) -> None:
        """v5 -> v6: give ``collection_seeds`` a ``kind`` column.

        The column is what separates an *example* snippet from a category *description*; both are
        prototype text, but only the description is unique per category and needs to be labelled
        as such in the UI. Nothing is copied: the ``DEFAULT 'sample'`` on the added column is what
        stamps every existing row, so an upgraded database keeps all of its seeds and keeps using
        them as samples.

        Guarded by ``PRAGMA table_info`` rather than by the version alone, because a database
        already stamped v6 (or one whose migration was interrupted right after the ALTER) must
        not fail the next open with "duplicate column name".
        """
        columns = {
            str(row["name"])
            for row in self._conn.execute("PRAGMA table_info(collection_seeds)").fetchall()
        }
        if "kind" not in columns:
            self._conn.execute(
                "ALTER TABLE collection_seeds ADD COLUMN kind TEXT NOT NULL DEFAULT 'sample'"
            )

    def _migrate_staging_v7_locked(self) -> None:
        """v6 -> v7: add the agent staging tables.

        The three tables are new and empty (``IF NOT EXISTS`` in :data:`_SCHEMA` already created
        them), so nothing is copied and **no existing facet is removed**: everything an older
        version absorbed directly stays exactly as it was. Only *future* agent output goes through
        staging, which is what keeps an upgrade from re-opening decisions the user already lived
        with.
        """
        # A cheap write that proves the tables are usable, so a broken schema fails here rather
        # than at the first absorption. Row count stays zero.
        self._conn.execute("SELECT COUNT(*) FROM staged_changes").fetchone()

    def _migrate_api_v8_locked(self) -> None:
        """v7 -> v8: add the API token and audit tables.

        Both tables are new and empty, and :data:`_SCHEMA` has already created them with
        ``IF NOT EXISTS``. There is **no data migration**: no existing row can become a token, and
        the access log has no history to backfill. The step is deliberately idempotent on both
        paths - a fresh database runs it with two empty tables, and an upgraded one runs it with
        two tables it has just gained - so an interrupted open can simply be retried.

        The token index is re-asserted here even though the schema script creates it: a database
        that was stamped v7 while a hand-edited schema lacked the index would otherwise never get
        it. ``IF NOT EXISTS`` makes the duplicate a no-op.
        """
        self._conn.execute("SELECT COUNT(*) FROM api_tokens").fetchone()
        self._conn.execute("SELECT COUNT(*) FROM api_audit").fetchone()
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_api_tokens_hash ON api_tokens(token_hash)"
        )

    def _migrate_facet_terms_v9_locked(self) -> None:
        """v8 -> v9: add the dimension vocabulary, the ``quoted`` column and the citation table.

        Three things happen, each idempotent on its own:

        * ``facet_terms`` is created by :data:`_SCHEMA` (``IF NOT EXISTS``) and then seeded from
          :data:`FACET_TERM_SEEDS` with ``INSERT OR IGNORE``. An upgraded database therefore keeps
          any term a user edited or added; only the missing starter rows are inserted.
        * ``staged_changes.quoted`` is added with ``ALTER TABLE`` when (and only when) an older
          database lacks it. Guarded by ``PRAGMA table_info`` rather than the version alone, so an
          interrupted migration that already altered the table cannot fail the next open.
        * ``facet_citations`` is created by :data:`_SCHEMA`; a cheap read proves it is usable.

        **No existing facet, staged row or rejection is rewritten.** Old facet dimensions are kept
        verbatim: rewriting history would turn a review decision the user already made into a
        different fact. Only new writes go through the vocabulary.
        """
        columns = {
            str(row["name"])
            for row in self._conn.execute("PRAGMA table_info(staged_changes)").fetchall()
        }
        if "quoted" not in columns:
            self._conn.execute("ALTER TABLE staged_changes ADD COLUMN quoted TEXT")
        self._conn.execute("SELECT COUNT(*) FROM facet_terms").fetchone()
        self._conn.execute("SELECT COUNT(*) FROM facet_citations").fetchone()
        self._seed_facet_terms_locked()

    def _seed_facet_terms_locked(self) -> None:
        """Insert the starter vocabulary, keeping every row that is already there."""
        stamp = utc_now()
        for canonical, aliases, language in FACET_TERM_SEEDS:
            self._conn.execute(
                """
                INSERT OR IGNORE INTO facet_terms(dimension, canonical, aliases, language, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    canonical,
                    canonical,
                    json.dumps(list(aliases), ensure_ascii=False),
                    language,
                    stamp,
                ),
            )
        self._facet_term_cache = None

    def _migrate_optimization_v10_locked(self) -> None:
        """v9 -> v10: let the staging area hold a suggestion, and add its accepted table.

        Why the rebuild: v9's ``staged_changes.doc_id`` declared
        ``REFERENCES documents(id) ON DELETE CASCADE``, so a suggestion - which is about the
        knowledge base, not about one document - could not be staged at all (``doc_id = 0`` fails
        the foreign key, and an empty library has no document to point at). SQLite cannot drop a
        foreign key with ``ALTER TABLE``, so the table is rebuilt: rename, recreate from
        :data:`_STAGED_CHANGES_TABLE_DDL`, copy every row, drop the old copy, recreate the indexes.

        What is preserved: every staged row, its state, its fingerprint, its quote and its
        ``already_present``/``stale`` decision. What changes: ``doc_id`` no longer cascades (an
        accepted item whose document vanished is reported ``stale`` by the accept path already),
        and ``payload`` exists for kinds whose fields do not fit the facet columns.

        Idempotent and interrupted-safe: the rebuild is driven by ``PRAGMA table_info`` rather
        than by the version alone, so a run that already rebuilt the table (or a fresh database
        that never had the old one) skips it. The new tables are created by :data:`_SCHEMA` before
        this method runs, so they only need a cheap read to prove they are usable.
        """
        columns = {
            str(row["name"])
            for row in self._conn.execute("PRAGMA table_info(staged_changes)").fetchall()
        }
        if "payload" not in columns:
            # ``quoted`` arrived in v9; a hand-edited or half-migrated database may lack it, so the
            # copy selects NULL instead of failing on a missing column.
            quoted = "quoted" if "quoted" in columns else "NULL"
            self._conn.execute("ALTER TABLE staged_changes RENAME TO staged_changes_v9")
            self._conn.executescript(_STAGED_CHANGES_TABLE_DDL)
            self._conn.execute(
                f"""
                INSERT INTO staged_changes
                    (id, batch_id, doc_id, chunk_id, kind, dimension, value, score, before,
                     quoted, payload, state, fingerprint, created_at)
                SELECT id, batch_id, doc_id, chunk_id, kind, dimension, value, score, before,
                       {quoted}, '', state, fingerprint, created_at
                  FROM staged_changes_v9
                """
            )
            self._conn.execute("DROP TABLE staged_changes_v9")
            self._conn.executescript(_STAGED_CHANGES_INDEX_DDL)
        self._conn.execute("SELECT COUNT(*) FROM optimization_suggestions").fetchone()

    # ------------------------------------------------------- facet vocabulary

    def _facet_term_index_locked(self) -> dict[str, str]:
        """``casefolded spelling -> canonical`` for every canonical name and alias in the table."""
        if self._facet_term_cache is not None:
            return self._facet_term_cache
        index: dict[str, str] = {}
        for row in self._conn.execute(
            "SELECT dimension, canonical, aliases FROM facet_terms ORDER BY dimension"
        ):
            canonical = str(row["canonical"] or row["dimension"])
            for spelling in (row["dimension"], canonical):
                text = str(spelling or "").strip()
                if text:
                    index.setdefault(text.casefold(), canonical)
            for alias in _parse_aliases(row["aliases"]):
                index.setdefault(alias.casefold(), canonical)
        self._facet_term_cache = index
        return index

    def resolve_facet_dimension(self, dimension: str, *, register: bool = True) -> str:
        """Map one incoming dimension to its canonical form, or keep it and register it.

        The rule, in order:

        1. an exact case-insensitive match on a canonical name or an alias wins
           (``版本`` / ``VERSION`` / ``version`` all resolve to ``version``);
        2. anything else is returned **unchanged** and, unless ``register`` is false, inserted into
           ``facet_terms`` with itself as canonical and no aliases. That is the "review later"
           record: a new dimension is never silently dropped, and never silently renamed either.

        A *composite* dimension such as ``entity:版本`` is deliberately left alone: its suffix is a
        label for one entity kind, not an alias of the ``version`` dimension, and rewriting it would
        rename facts that already have a meaning (and would change entity labels into rule names).
        """
        text = str(dimension or "").strip()
        if not text:
            return ""
        with self._lock:
            index = self._facet_term_index_locked()
            found = index.get(text.casefold())
            if found is not None:
                return found
            if register:
                self._conn.execute(
                    """
                    INSERT OR IGNORE INTO facet_terms(dimension, canonical, aliases, language, created_at)
                    VALUES (?, ?, '[]', '', ?)
                    """,
                    (text, text, utc_now()),
                )
                self._conn.commit()
                self._facet_term_cache = None
            return text

    def facet_terms(self) -> list[sqlite3.Row]:
        """Every registered term, canonical and reviewed-by-nobody alike (the review surface)."""
        return self.query(
            "SELECT dimension, canonical, aliases, language, created_at "
            "FROM facet_terms ORDER BY dimension"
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
            # A caller that edits the vocabulary through raw SQL must not be served a stale cache.
            if "facet_terms" in str(sql).lower():
                self._facet_term_cache = None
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

    def recently_touched_documents(
        self, source_id: int, *, since: str, limit: int = 5
    ) -> list[DocumentRow]:
        """Documents of one source whose ``last_seen`` is at or after ``since``, newest first.

        ``last_seen`` is only rewritten when a sync actually adds/updates/renames a document (a
        skipped file is never touched), so this is a cheap "what did the import just change" query.
        It is how the post-import task package is bounded to the documents that changed instead of
        re-exporting the whole source.
        """
        rows = self.query(
            "SELECT * FROM documents WHERE source_id = ? AND status = 'active' AND last_seen >= ? "
            "ORDER BY last_seen DESC, rel_path LIMIT ?",
            (int(source_id), str(since), int(limit)),
        )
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
            source_id=row["source_id"] if "source_id" in row.keys() else None,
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
                    json.dumps(jsonable(front_matter), ensure_ascii=False),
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
                    json.dumps(jsonable(front_matter), ensure_ascii=False),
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

    def chunk_body(self, chunk_id: int) -> str | None:
        """One chunk's text, or ``None`` when the chunk is gone.

        The citation path needs this: the supporting line can only be derived from the stored
        body, and a missing chunk must produce "no quote" rather than an exception.
        """
        rows = self.query("SELECT body FROM chunks WHERE id=?", (int(chunk_id),))
        return str(rows[0]["body"]) if rows else None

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

    # ---------------------------------------------------------------- analysis

    def replace_facets(self, chunk_id: int, doc_id: int, facets: Sequence[Sequence[object]]) -> int:
        """Swap in the facets of one chunk. ``facets`` rows are (dimension, value, score, source, start, end).

        The dimension is resolved through the vocabulary here as well as in the analysis pipeline:
        the store is the last writer, and a caller that reaches it directly must not be able to
        create a second spelling of a known dimension.
        """
        stamp = utc_now()
        rows = [
            (
                int(chunk_id),
                int(doc_id),
                self.resolve_facet_dimension(str(row[0])),
                str(row[1]),
                float(row[2]),
                str(row[3]),
                int(row[4]),
                int(row[5]),
                stamp,
            )
            for row in facets
        ]
        with self._lock:
            self._conn.execute("DELETE FROM chunk_facets WHERE chunk_id = ?", (int(chunk_id),))
            self._conn.executemany(
                """
                INSERT OR IGNORE INTO chunk_facets
                    (chunk_id, doc_id, dimension, value, score, source, span_start, span_end, analyzed_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
            self._conn.commit()
        return len(facets)

    def record_analysis(
        self,
        chunk_id: int,
        *,
        facet_count: int,
        engine_version: str = ENGINE_VERSION,
        analyzed_at: str | None = None,
    ) -> None:
        """Mark one chunk as analysed, **even when extraction produced nothing**.

        This row is the whole point of the ``chunk_analysis`` table: "already analysed" is a
        recorded fact rather than an inference from "has facet rows". A chunk whose text yields
        no facets (the evaluation's Cargo directory-tree fence) is analysed once and then skipped
        forever, instead of being re-extracted on every pass.
        """
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO chunk_analysis(chunk_id, analyzed_at, facet_count, engine_version)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(chunk_id) DO UPDATE SET
                    analyzed_at = excluded.analyzed_at,
                    facet_count = excluded.facet_count,
                    engine_version = excluded.engine_version
                """,
                (
                    int(chunk_id),
                    analyzed_at or utc_now(),
                    int(facet_count),
                    str(engine_version),
                ),
            )
            self._conn.commit()

    def analyzed_chunk_ids(self, engine_version: str = ENGINE_VERSION) -> set[int]:
        """Chunks already analysed **by the current extractor**.

        Reading ``chunk_analysis`` rather than ``chunk_facets`` is what makes the second analysis
        pass touch zero chunks. The ``engine_version`` filter is the deliberate-invalidation hook:
        bump :data:`ENGINE_VERSION` and every chunk is re-analysed exactly once.
        """
        if not engine_version:
            rows = self.query("SELECT chunk_id FROM chunk_analysis")
        else:
            rows = self.query(
                "SELECT chunk_id FROM chunk_analysis WHERE engine_version = ?",
                (str(engine_version),),
            )
        return {int(row["chunk_id"]) for row in rows}

    def analysis_state(self, chunk_id: int) -> sqlite3.Row | None:
        rows = self.query("SELECT * FROM chunk_analysis WHERE chunk_id = ?", (int(chunk_id),))
        return rows[0] if rows else None

    def analysis_counts(self) -> dict[str, int]:
        """``{engine_version: chunks}`` - how much of the corpus each extractor has covered."""
        rows = self.query(
            "SELECT engine_version, COUNT(*) AS total FROM chunk_analysis GROUP BY engine_version"
        )
        return {str(row["engine_version"]): int(row["total"]) for row in rows}

    def unanalyzed_chunk_count(self, engine_version: str = ENGINE_VERSION) -> int:
        row = self.query(
            """
            SELECT COUNT(*) AS total FROM chunks c
             WHERE NOT EXISTS (
                   SELECT 1 FROM chunk_analysis a
                    WHERE a.chunk_id = c.id AND a.engine_version = ?
             )
            """,
            (str(engine_version),),
        )[0]
        return int(row["total"])

    def facets_for_chunk(self, chunk_id: int) -> list[sqlite3.Row]:
        return self.query(
            "SELECT dimension, value, score, source, span_start, span_end "
            "FROM chunk_facets WHERE chunk_id = ? ORDER BY dimension, value",
            (int(chunk_id),),
        )

    def facets_for_document(self, doc_id: int, *, limit: int = 200) -> list[sqlite3.Row]:
        return self.query(
            """
            SELECT dimension, value, MAX(score) AS score, MIN(span_start) AS span_start, MIN(chunk_id) AS chunk_id
              FROM chunk_facets WHERE doc_id = ?
             GROUP BY dimension, value
             ORDER BY dimension, value
             LIMIT ?
            """,
            (int(doc_id), int(limit)),
        )

    def facets_with_chunks_for_document(self, doc_id: int, *, limit: int = 400) -> list[sqlite3.Row]:
        """The document's facets **plus** where each one sits: chunk id, ordinal and heading path.

        The document view needs this to show a section's topic next to that section instead of a
        flat list: ``topic`` facets are attached to the section's own chunk, so ``heading_path`` is
        what turns "一句话主题" into "某小节：一句话主题". ``facets_for_document`` cannot carry the
        heading because it groups by (dimension, value) across chunks.

        Three columns travel beyond what the view first needed, because the structured area cannot
        ask a second question per row: ``source`` (so a score can honestly be labelled 置信度 vs
        相似度), and the facet's citation (``quoted`` with its offsets). The citation join is
        ``LEFT``: a rule-extracted facet has no citation and must still be listed.
        """
        return self.query(
            """
            SELECT f.dimension, f.value, f.score, f.source, f.chunk_id,
                   c.ordinal AS ordinal, c.heading_path AS heading_path,
                   fc.quoted AS quoted, fc.span_start AS span_start, fc.span_end AS span_end
              FROM chunk_facets f
              JOIN chunks c ON c.id = f.chunk_id
              LEFT JOIN facet_citations fc ON fc.facet_id = f.id
             WHERE f.doc_id = ?
             ORDER BY c.ordinal, f.dimension, f.value
             LIMIT ?
            """,
            (int(doc_id), int(limit)),
        )

    def chunk_ids_for_document(self, doc_id: int) -> set[int]:
        """The chunk ids that genuinely belong to a document.

        Used to refuse an agent's ``sections`` entry that names a chunk id from another document:
        an id is just a number in JSON, and attributing a topic to the wrong section is a silent
        data-corruption bug rather than a visible failure.
        """
        rows = self.query("SELECT id FROM chunks WHERE doc_id = ?", (int(doc_id),))
        return {int(row["id"]) for row in rows}

    def facets_across_documents(
        self,
        *,
        collection_ids: list[int] | None = None,
        limit: int = 4000,
    ) -> list[sqlite3.Row]:
        """Every extracted value with how many documents it appears in, library-wide.

        This is what a tree of *the library* needs and :meth:`facets_for_document` cannot give: the
        same value found in twelve documents must be one node carrying ``docs=12``, not twelve nodes
        scattered under twelve documents. ``value`` is returned so a caller can expand it into the
        documents that carry it; ``score`` is the best score any of them gave it.
        """
        scope = [int(item) for item in (collection_ids or [])]
        if scope:
            placeholders = ",".join("?" for _ in scope)
            sql = f"""
                SELECT f.dimension,
                       f.value,
                       COUNT(DISTINCT f.doc_id) AS docs,
                       MAX(f.score)             AS score
                  FROM chunk_facets f
                  JOIN documents d ON d.id = f.doc_id AND d.status = 'active'
                 WHERE f.doc_id IN (
                       SELECT document_id FROM document_collections
                        WHERE collection_id IN ({placeholders}))
                 GROUP BY f.dimension, f.value
                 ORDER BY docs DESC, score DESC, f.value
                 LIMIT ?
            """
            params: tuple = tuple(scope) + (int(limit),)
        else:
            sql = """
                SELECT f.dimension,
                       f.value,
                       COUNT(DISTINCT f.doc_id) AS docs,
                       MAX(f.score)             AS score
                  FROM chunk_facets f
                  JOIN documents d ON d.id = f.doc_id AND d.status = 'active'
                 GROUP BY f.dimension, f.value
                 ORDER BY docs DESC, score DESC, f.value
                 LIMIT ?
            """
            params = (int(limit),)
        return self.query(sql, params)

    def documents_for_facet(
        self,
        dimension: str,
        value: str,
        *,
        collection_ids: list[int] | None = None,
        limit: int = 100,
    ) -> list[sqlite3.Row]:
        """Which documents carry one value - the expand step under a library-wide node."""
        scope = [int(item) for item in (collection_ids or [])]
        if scope:
            placeholders = ",".join("?" for _ in scope)
            sql = f"""
                SELECT d.id, d.title, d.rel_path, MAX(f.score) AS score
                  FROM chunk_facets f JOIN documents d ON d.id = f.doc_id
                 WHERE f.dimension = ? AND f.value = ? AND d.status = 'active'
                   AND d.id IN (
                       SELECT document_id FROM document_collections
                        WHERE collection_id IN ({placeholders}))
                 GROUP BY d.id
                 ORDER BY score DESC, d.title
                 LIMIT ?
            """
            params = (str(dimension), str(value)) + tuple(scope) + (int(limit),)
        else:
            sql = """
                SELECT d.id, d.title, d.rel_path, MAX(f.score) AS score
                  FROM chunk_facets f JOIN documents d ON d.id = f.doc_id
                 WHERE f.dimension = ? AND f.value = ? AND d.status = 'active'
                 GROUP BY d.id
                 ORDER BY score DESC, d.title
                 LIMIT ?
            """
            params = (str(dimension), str(value), int(limit))
        return self.query(sql, params)
    def facet_dimension_counts(self) -> list[tuple[str, int, int]]:
        """``(dimension, distinct values, documents)`` for the browsable dimension list."""
        rows = self.query(
            """
            SELECT dimension, COUNT(DISTINCT value) AS values_count, COUNT(DISTINCT doc_id) AS docs
              FROM chunk_facets GROUP BY dimension ORDER BY docs DESC, dimension
            """
        )
        return [(row["dimension"], row["values_count"], row["docs"]) for row in rows]

    def facet_value_counts(self, dimension: str, *, limit: int = 200) -> list[tuple[str, int]]:
        rows = self.query(
            """
            SELECT value, COUNT(DISTINCT doc_id) AS docs FROM chunk_facets
             WHERE dimension = ? GROUP BY value ORDER BY docs DESC, value LIMIT ?
            """,
            (str(dimension), int(limit)),
        )
        return [(row["value"], row["docs"]) for row in rows]

    def document_ids_with_facet(self, dimension: str, value: str | None = None) -> list[int]:
        if value:
            rows = self.query(
                "SELECT DISTINCT doc_id FROM chunk_facets WHERE dimension = ? AND value = ? ORDER BY doc_id",
                (str(dimension), str(value)),
            )
        else:
            rows = self.query(
                "SELECT DISTINCT doc_id FROM chunk_facets WHERE dimension = ? ORDER BY doc_id",
                (str(dimension),),
            )
        return [int(row["doc_id"]) for row in rows]

    def clear_facets(self) -> int:
        with self._lock:
            cursor = self._conn.execute("DELETE FROM chunk_facets")
            self._conn.commit()
        return cursor.rowcount or 0

    # seeds -----------------------------------------------------------------

    def add_seed(self, collection_id: int, text: str, kind: str = SEED_SAMPLE) -> None:
        """Register one prototype text for a collection.

        ``kind`` is ``sample`` for an example snippet and ``description`` for the one-line statement
        of what the category collects. Both live in the same table because the filing classifier
        treats both as prototype text - the distinction is for the user and the UI, not for the
        maths.
        """
        with self._lock:
            self._conn.execute(
                "INSERT OR IGNORE INTO collection_seeds(collection_id, text, kind, created_at) "
                "VALUES (?, ?, ?, ?)",
                (int(collection_id), str(text).strip(), str(kind or SEED_SAMPLE), utc_now()),
            )
            self._conn.commit()

    def set_description(self, collection_id: int, text: str) -> None:
        """Replace a collection's description (one per collection), keeping its samples.

        Replace rather than add: a description is a property of the category, and two of them would
        both become prototype text while the UI could only show one.
        """
        cleaned = str(text or "").strip()
        with self._lock:
            self._conn.execute(
                "DELETE FROM collection_seeds WHERE collection_id = ? AND kind = ?",
                (int(collection_id), SEED_DESCRIPTION),
            )
            if cleaned:
                self._conn.execute(
                    "INSERT OR IGNORE INTO collection_seeds(collection_id, text, kind, created_at) "
                    "VALUES (?, ?, ?, ?)",
                    (int(collection_id), cleaned, SEED_DESCRIPTION, utc_now()),
                )
            self._conn.commit()

    def remove_seed(self, seed_id: int) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM collection_seeds WHERE id = ?", (int(seed_id),))
            self._conn.commit()

    def seeds_for_collection(self, collection_id: int) -> list[sqlite3.Row]:
        return self.query(
            "SELECT id, text, kind, created_at FROM collection_seeds "
            "WHERE collection_id = ? ORDER BY kind DESC, id",
            (int(collection_id),),
        )

    def description_for_collection(self, collection_id: int) -> str:
        rows = self.query(
            "SELECT text FROM collection_seeds WHERE collection_id = ? AND kind = ? LIMIT 1",
            (int(collection_id), SEED_DESCRIPTION),
        )
        return str(rows[0]["text"]) if rows else ""

    def all_seeds(self) -> dict[int, list[str]]:
        """Every prototype text, samples and descriptions alike.

        Deliberately not filtered to ``kind='sample'``: the whole point of a description is that a
        fresh library with zero samples still has something to compare a document against.
        """
        rows = self.query("SELECT collection_id, text FROM collection_seeds ORDER BY collection_id, id")
        grouped: dict[int, list[str]] = {}
        for row in rows:
            grouped.setdefault(int(row["collection_id"]), []).append(str(row["text"]))
        return grouped

    def agent_labels_for_document(self, doc_id: int) -> list[tuple[str, float]]:
        """Classification the agent proposed for a document: ``[(label, score)]``.

        Current rows are ``("label", <name>, <score>)`` - the name in ``value``, the confidence in
        the numeric ``score`` column. The older shape (``dimension='label:<name>'`` with the score
        formatted into ``value``) is still read so a database absorbed before the fix keeps
        contributing its judgement instead of silently losing it.

        ``MAX(score)`` per label, not every row: section-level labels live on the section's own
        chunk, so one document can legitimately carry the same label on five sections. Summing
        those would let a long document outvote its own evidence and could push a fused score above
        1; the strongest single mention is the honest summary of "how strongly does the agent think
        this document belongs here".
        """
        rows = self.query(
            "SELECT dimension, value, score FROM chunk_facets "
            "WHERE doc_id = ? AND (dimension = 'label' OR dimension LIKE 'label:%')",
            (int(doc_id),),
        )
        best: dict[str, float] = {}
        for row in rows:
            dimension = str(row["dimension"])
            if dimension == "label":
                label = str(row["value"])
            else:  # legacy: the label name is the dimension suffix
                label = dimension[6:]
            if not label:
                continue
            best[label] = max(best.get(label, 0.0), float(row["score"]))
        return sorted(best.items(), key=lambda item: (-item[1], item[0]))

    def seed_counts(self) -> dict[int, int]:
        """Sample seeds per collection - descriptions are **not** samples.

        ``collection_seeds`` holds two kinds of prototype text: examples (``SEED_SAMPLE``) and the
        one-line category description (``SEED_DESCRIPTION``). They are separate counts everywhere
        else (``description_counts``, the tree label ``种子2`` / ``说明``), and the analysis report
        distinguishes ``seed_samples`` from ``seed_descriptions``; counting a description as a
        sample made a brand-new category claim a sample it never had.
        """
        rows = self.query(
            "SELECT collection_id, COUNT(*) AS total FROM collection_seeds "
            "WHERE kind = ? GROUP BY collection_id",
            (SEED_SAMPLE,),
        )
        return {int(row["collection_id"]): int(row["total"]) for row in rows}

    def description_counts(self) -> dict[int, int]:
        """How many descriptions each collection has (0 or 1 in practice) - the UI's "说明" mark."""
        rows = self.query(
            "SELECT collection_id, COUNT(*) AS total FROM collection_seeds "
            "WHERE kind = ? GROUP BY collection_id",
            (SEED_DESCRIPTION,),
        )
        return {int(row["collection_id"]): int(row["total"]) for row in rows}

    # suggestions -----------------------------------------------------------

    def record_suggestions(self, rows: Sequence[Sequence[object]], *, method: str = "prototype") -> int:
        """Store filing suggestions as ``(document_id, collection_id, score)`` triples."""
        stamp = utc_now()
        with self._lock:
            self._conn.executemany(
                """
                INSERT INTO filing_suggestions(document_id, collection_id, score, method, status, created_at)
                VALUES (?, ?, ?, ?, 'pending', ?)
                ON CONFLICT(document_id, collection_id) DO UPDATE SET
                    score = excluded.score, method = excluded.method, created_at = excluded.created_at,
                    status = CASE WHEN filing_suggestions.status = 'accepted' THEN 'accepted' ELSE 'pending' END
                """,
                [
                    (int(row[0]), int(row[1]), float(row[2]), str(method), stamp)
                    for row in rows
                ],
            )
            self._conn.commit()
        return len(rows)

    def list_suggestions(self, *, status: str = "pending", limit: int = 500) -> list[sqlite3.Row]:
        return self.query(
            """
            SELECT s.id, s.document_id, s.collection_id, s.score, s.method, s.status,
                   d.title, d.rel_path, c.name AS collection_name
              FROM filing_suggestions s
              JOIN documents d ON d.id = s.document_id
              JOIN collections c ON c.id = s.collection_id
             WHERE s.status = ?
             ORDER BY s.score DESC, d.title
             LIMIT ?
            """,
            (str(status), int(limit)),
        )

    def suggestions_for_document(self, doc_id: int, *, status: str = "pending") -> list[sqlite3.Row]:
        """This document's suggestions, best first - the document view's 「建议分类」 line."""
        return self.query(
            """
            SELECT s.id, s.document_id, s.collection_id, s.score, s.method,
                   c.name AS collection_name
              FROM filing_suggestions s
              JOIN collections c ON c.id = s.collection_id
             WHERE s.document_id = ? AND s.status = ?
             ORDER BY s.score DESC, c.name
             LIMIT 5
            """,
            (int(doc_id), str(status)),
        )

    def set_suggestion_status(self, suggestion_ids: Sequence[int], status: str) -> int:
        wanted = [int(item) for item in suggestion_ids]
        if not wanted:
            return 0
        placeholders = ",".join("?" for _ in wanted)
        with self._lock:
            cursor = self._conn.execute(
                f"UPDATE filing_suggestions SET status = ? WHERE id IN ({placeholders})",
                (str(status), *wanted),
            )
            self._conn.commit()
        return cursor.rowcount or 0

    def clear_suggestions(self, *, keep_accepted: bool = True) -> int:
        with self._lock:
            sql = "DELETE FROM filing_suggestions"
            if keep_accepted:
                sql += " WHERE status <> 'accepted'"
            cursor = self._conn.execute(sql)
            self._conn.commit()
        return cursor.rowcount or 0

    # staging (v7) ----------------------------------------------------------

    #: ``staged_changes.kind`` values. They are the vocabulary the review surface groups by.
    STAGED_KINDS = (
        "summary",
        "tag",
        "entity",
        "topic",
        "label",
        "new_label",
        "content",
    )

    def staged_batch(self, task_id: str, *, source: str = "agent") -> int:
        """The batch for one absorption: reused when the same task is staged twice.

        One batch per task makes re-absorbing a task (after a crash, or after fixing a result file)
        add to the same review group instead of creating a second one with the same items.
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT id FROM staged_batches WHERE task_id = ?", (str(task_id),)
            ).fetchone()
            if row is not None:
                return int(row["id"])
            cursor = self._conn.execute(
                "INSERT INTO staged_batches(task_id, source, created_at) VALUES (?, ?, ?)",
                (str(task_id), str(source), utc_now()),
            )
            self._conn.commit()
            return int(cursor.lastrowid)

    @staticmethod
    def staged_fingerprint(doc_id: int, chunk_id: int, kind: str, dimension: str, value: str) -> str:
        """Stable identity of one proposed change, independent of the batch it arrived in.

        This is what makes "I already rejected that" survive a second absorption of the same task,
        and it is deliberately *not* the row id or a task id.
        """
        return hashlib.sha256(
            f"{int(doc_id)}:{int(chunk_id)}:{kind}:{dimension}:{value}".encode("utf-8")
        ).hexdigest()

    def rejection_remembered(self, fingerprint: str) -> bool:
        rows = self.query(
            "SELECT 1 AS found FROM staged_rejections WHERE fingerprint = ?", (str(fingerprint),)
        )
        return bool(rows)

    def remember_rejection(self, fingerprint: str, *, reason: str = "") -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO staged_rejections(fingerprint, reason, created_at) "
                "VALUES (?, ?, ?)",
                (str(fingerprint), str(reason), utc_now()),
            )
            self._conn.commit()

    def clear_staged_rejections(self) -> int:
        """「重新考虑」: forget every refusal so the next absorption may propose them again."""
        with self._lock:
            cursor = self._conn.execute("DELETE FROM staged_rejections")
            self._conn.commit()
        return cursor.rowcount or 0

    def facet_exists(self, chunk_id: int, dimension: str, value: str) -> bool:
        rows = self.query(
            "SELECT 1 AS found FROM chunk_facets WHERE chunk_id = ? AND dimension = ? AND value = ?",
            (int(chunk_id), str(dimension), str(value)),
        )
        return bool(rows)

    def add_facet_if_missing(
        self,
        *,
        chunk_id: int,
        doc_id: int,
        dimension: str,
        value: str,
        score: float = 1.0,
        source: str = "agent",
    ) -> bool:
        """Write one accepted facet. Returns False when it was already there (a no-op)."""
        written, _facet_id = self.add_facet(
            chunk_id=chunk_id,
            doc_id=doc_id,
            dimension=dimension,
            value=value,
            score=score,
            source=source,
        )
        return written

    def add_facet(
        self,
        *,
        chunk_id: int,
        doc_id: int,
        dimension: str,
        value: str,
        score: float = 1.0,
        source: str = "agent",
    ) -> tuple[bool, int | None]:
        """Write one accepted facet and return ``(written, facet_id)``.

        Acceptance needs the row id to attach its citation, so the insert is kept in one place:
        resolving the dimension, checking whether it already existed and writing the row.
        """
        resolved = self.resolve_facet_dimension(dimension)
        if self.facet_exists(chunk_id, resolved, value):
            return False, None
        with self._lock:
            cursor = self._conn.execute(
                """
                INSERT OR IGNORE INTO chunk_facets
                    (chunk_id, doc_id, dimension, value, score, source, span_start, span_end, analyzed_at)
                VALUES (?, ?, ?, ?, ?, ?, -1, -1, ?)
                """,
                (int(chunk_id), int(doc_id), resolved, str(value), float(score), str(source), utc_now()),
            )
            self._conn.commit()
        facet_id = int(cursor.lastrowid) if cursor.rowcount else None
        return (facet_id is not None), facet_id

    def add_facet_citation(
        self,
        *,
        facet_id: int,
        doc_id: int,
        chunk_id: int,
        value: str = "",
        quoted: object = None,
    ) -> str | None:
        """Record the citation of one accepted facet; returns the stored quote (or ``None``).

        The quote from the staged item wins. Without one, :func:`citation_quote` derives the
        surrounding line from the chunk body - and returns NULL when the value does not occur
        there, because a citation that does not cite is worse than an empty one. The row is still
        written with ``quoted = NULL`` so "accepted, no quote available" is a recorded fact.
        """
        body = self.chunk_body(chunk_id) or ""
        stored, span_start, span_end = citation_quote(body, value, quoted)
        with self._lock:
            self._conn.execute(
                """
                INSERT OR IGNORE INTO facet_citations
                    (facet_id, doc_id, chunk_id, quoted, span_start, span_end, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (int(facet_id), int(doc_id), int(chunk_id), stored, int(span_start), int(span_end), utc_now()),
            )
            self._conn.commit()
        return stored

    def facet_citation(self, facet_id: int) -> sqlite3.Row | None:
        """The citation of one facet, for callers that verify what acceptance recorded."""
        rows = self.query(
            "SELECT facet_id, doc_id, chunk_id, quoted, span_start, span_end, created_at "
            "FROM facet_citations WHERE facet_id = ?",
            (int(facet_id),),
        )
        return rows[0] if rows else None

    def stage_change(
        self,
        *,
        batch_id: int,
        doc_id: int,
        chunk_id: int,
        kind: str,
        dimension: str,
        value: str,
        score: float = 1.0,
        before: str = "",
        already_present: bool = False,
        quoted: object = None,
        payload: object = None,
    ) -> str:
        """Stage one atomic change. Returns ``staged`` / ``already_present`` / ``remembered``.

        * ``already_present`` is passed by the caller, which is the only layer that knows how to
          look at the target (a facet row, an existing collection). It is recorded as a state, not
          dropped: the review surface shows it greyed so "the agent agreed with what is there" is
          visible instead of looking like the item vanished.
        * a fingerprint in ``staged_rejections`` is skipped entirely (``remembered``): the user
          already said no to exactly this change and must not be asked again.
        * the dimension is resolved through :meth:`resolve_facet_dimension` **before** the
          fingerprint is computed, so a remembered refusal of ``版本`` also covers ``version``.
          Only facets are vocabulary-controlled; ``content``, ``new_label`` and ``suggestion``
          carry their own dimension (a proposal id, the literal ``category``, an area name) and are
          left alone - registering ``retrieval`` as a facet dimension would be a fabricated fact.
        * ``quoted`` is the supporting sentence, when the payload offered one. It is stored now
          because the payload is gone by acceptance; a missing quote stays NULL and is derived
          from the chunk then.
        * ``payload`` is a JSON-able dict for a kind whose fields do not fit the three facet text
          columns (a suggestion has detail/evidence/severity/expected_effect). It is stored as
          JSON at staging time because the request body is gone by acceptance; an empty value
          means "this kind needs no extra fields".
        """
        resolved = str(dimension)
        if str(kind) not in ("content", "new_label", "suggestion"):
            resolved = self.resolve_facet_dimension(resolved)
        fingerprint = self.staged_fingerprint(doc_id, chunk_id, kind, resolved, value)
        if self.rejection_remembered(fingerprint):
            return "remembered"
        state = "already_present" if already_present else "pending"
        stored_quote = clean_quote(quoted)
        if payload in (None, ""):
            stored_payload = ""
        elif isinstance(payload, str):
            stored_payload = payload
        else:
            stored_payload = json.dumps(payload, ensure_ascii=False)
        with self._lock:
            self._conn.execute(
                """
                INSERT OR IGNORE INTO staged_changes
                    (batch_id, doc_id, chunk_id, kind, dimension, value, score, before, quoted,
                     payload, state, fingerprint, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(batch_id),
                    int(doc_id),
                    int(chunk_id),
                    str(kind),
                    resolved,
                    str(value),
                    float(score),
                    str(before),
                    stored_quote,
                    stored_payload,
                    state,
                    fingerprint,
                    utc_now(),
                ),
            )
            self._conn.commit()
        return "already_present" if already_present else "staged"

    def staged_items(
        self, *, batch_id: int | None = None, states: Sequence[str] | None = None
    ) -> list[sqlite3.Row]:
        """Staged changes joined with their document/chunk context, for the review surface.

        ``documents`` is a **left** join since v10: a suggestion is staged with ``doc_id = 0``
        because it is about the knowledge base, not about one document. ``task_id`` without a
        batch is a bug rather than a state, so that join stays inner.
        """
        wanted = [str(item) for item in (states or []) if str(item)]
        clauses = []
        params: list[object] = []
        if batch_id is not None:
            clauses.append("c.batch_id = ?")
            params.append(int(batch_id))
        if wanted:
            clauses.append(f"c.state IN ({','.join('?' for _ in wanted)})")
            params.extend(wanted)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        return self.query(
            f"""
            SELECT c.id, c.batch_id, c.doc_id, c.chunk_id, c.kind, c.dimension, c.value,
                   c.score, c.before, c.quoted, c.payload, c.state, c.fingerprint, c.created_at,
                   d.title AS document_title, d.rel_path,
                   ch.heading_path AS heading_path, ch.ordinal AS ordinal,
                   b.task_id AS task_id
              FROM staged_changes c
              LEFT JOIN documents d ON d.id = c.doc_id
              JOIN staged_batches b ON b.id = c.batch_id
              LEFT JOIN chunks ch ON ch.id = c.chunk_id
             {where}
             ORDER BY COALESCE(d.title, ''), c.doc_id, c.kind, c.dimension, c.value, c.id
            """,
            tuple(params),
        )

    def staged_state_counts(self) -> dict[str, int]:
        rows = self.query(
            "SELECT kind, state, COUNT(*) AS total FROM staged_changes GROUP BY kind, state"
        )
        result: dict[str, int] = {}
        for row in rows:
            key = f"{row['kind']}:{row['state']}"
            result[key] = int(row["total"])
        return result

    def set_staged_state(self, ids: Sequence[int], state: str) -> int:
        wanted = [int(item) for item in ids]
        if not wanted:
            return 0
        placeholders = ",".join("?" for _ in wanted)
        with self._lock:
            cursor = self._conn.execute(
                f"UPDATE staged_changes SET state = ? WHERE id IN ({placeholders})",
                (str(state), *wanted),
            )
            self._conn.commit()
        return cursor.rowcount or 0

    def close_batch_if_reviewed(self, batch_id: int) -> None:
        """Mark a batch ``reviewed`` once it has no pending item left (a display state only)."""
        rows = self.query(
            "SELECT COUNT(*) AS pending FROM staged_changes WHERE batch_id = ? AND state = 'pending'",
            (int(batch_id),),
        )
        if rows and int(rows[0]["pending"]) == 0:
            with self._lock:
                self._conn.execute(
                    "UPDATE staged_batches SET status = 'reviewed' WHERE id = ?", (int(batch_id),)
                )
                self._conn.commit()

    # ------------------------------------------------ optimisation suggestions (v10)

    def add_optimization_suggestion(
        self,
        *,
        area: str,
        title: str,
        detail: str = "",
        evidence: str = "",
        severity: str = "medium",
        source: str = "agent",
    ) -> int:
        """Write one **accepted** suggestion and return its id.

        Only the accept path calls this. Rejection writes no row at all - it is remembered by the
        staging fingerprint - so a row here always means "the user accepted this suggestion".
        ``created_at`` is the acceptance time on purpose: before acceptance the item is a staged
        proposal, not a suggestion of record.
        """
        stamp = utc_now()
        with self._lock:
            cursor = self._conn.execute(
                """
                INSERT INTO optimization_suggestions
                    (area, title, detail, evidence, severity, status, source, created_at, reviewed_at)
                VALUES (?, ?, ?, ?, ?, 'accepted', ?, ?, ?)
                """,
                (
                    str(area),
                    str(title),
                    str(detail or ""),
                    str(evidence or ""),
                    str(severity or "medium"),
                    str(source or "agent"),
                    stamp,
                    stamp,
                ),
            )
            self._conn.commit()
        return int(cursor.lastrowid)

    def optimization_suggestions(
        self, *, status: str | None = None, limit: int = 500
    ) -> list[sqlite3.Row]:
        """Accepted/implemented suggestions, newest first; ``status=None`` means every status."""
        clauses = []
        params: list[object] = []
        if status:
            clauses.append("status = ?")
            params.append(str(status))
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        return self.query(
            f"""
            SELECT id, area, title, detail, evidence, severity, status, source,
                   created_at, reviewed_at
              FROM optimization_suggestions
             {where}
             ORDER BY id DESC
             LIMIT ?
            """,
            (*params, int(max(1, limit))),
        )

    def optimization_suggestion_counts(self) -> dict[str, int]:
        """``{accepted, implemented}`` from the live table (rejected/pending live in staging)."""
        counts = {"accepted": 0, "implemented": 0}
        for row in self.query(
            "SELECT status, COUNT(*) AS total FROM optimization_suggestions GROUP BY status"
        ):
            counts[str(row["status"])] = int(row["total"])
        return counts

    def optimization_suggestion(self, suggestion_id: int) -> sqlite3.Row | None:
        rows = self.query(
            "SELECT id, area, title, detail, evidence, severity, status, source, "
            "created_at, reviewed_at FROM optimization_suggestions WHERE id = ?",
            (int(suggestion_id),),
        )
        return rows[0] if rows else None

    def set_optimization_status(self, suggestion_id: int, status: str) -> int:
        """Move one accepted suggestion to ``implemented`` (or back). Returns rows changed."""
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE optimization_suggestions SET status = ? WHERE id = ?",
                (str(status), int(suggestion_id)),
            )
            self._conn.commit()
        return int(cursor.rowcount or 0)

    # classifier heads ------------------------------------------------------

    def save_head(self, dimension: str, payload: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO classifier_heads(dimension, payload, updated_at) VALUES (?, ?, ?)",
                (str(dimension), str(payload), utc_now()),
            )
            self._conn.commit()

    def load_head(self, dimension: str) -> str | None:
        rows = self.query("SELECT payload FROM classifier_heads WHERE dimension = ?", (str(dimension),))
        return str(rows[0]["payload"]) if rows else None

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
