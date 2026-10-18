"""Backend service: every database, embedding and filesystem operation lives here.

This module deliberately does **not** import Qt. It is executed inside a separate worker
process (see ``worker.py``), which keeps the UI process free of onnxruntime and of any
long-running work, and lets a stuck job be cancelled or killed without touching the window.

Contract with the front end
---------------------------
* The UI never opens the database, never loads the model and never reads a document file.
* Every operation is described by ``(op, args)`` and returns JSON/pickle friendly data.
* Heavy operations receive a ``progress(done, total, text)`` callback and a
  ``cancel`` :class:`threading.Event`; they poll it between work units.

Where the operations live
-------------------------
The methods that implement the operations are grouped by domain under :mod:`knowledge_base.ops`
and register themselves through ``@op``; this module owns the state they share (the database
connection, the embedder, the model choice) and the dispatcher that routes one request to its
handler. ``dispatch`` therefore reads the registry instead of guessing a method name, and the
heavy/light classification travels with each operation instead of living in two sets that have to
be kept in sync by hand.
"""

from __future__ import annotations

import sqlite3
import threading
import time
import traceback
from pathlib import Path

from knowledge_base.api_server import DISCOVERY_FILENAME, ApiServer
from knowledge_base.diagnostics import debug_log
from knowledge_base.embed import DEFAULT_MODEL, Embedder, spec_for
from knowledge_base.ops import (
    AgentOps,
    AnalysisOps,
    ApiOps,
    BrowseOps,
    ExportOps,
    LibraryOps,
    MaintenanceOps,
    ModelOps,
    OptimizationOps,
    ReviewOps,
    StagingOps,
    WatchOps,
)
from knowledge_base.ops.registry import HEAVY_OPS, LIGHT_OPS, OPS, Progress
from knowledge_base.store import Database, default_db_path
from knowledge_base.tokens import SqliteTokenStore
from knowledge_base.watch import Watcher

#: Re-exported for the worker, which asks this module what counts as heavy work.
__all__ = ["BackendService", "HEAVY_OPS", "LIGHT_OPS", "OPS", "Progress", "debug_log", "error_payload"]


def _noop(done: int, total: int, text: str) -> None:  # pragma: no cover - trivial
    return None


class BackendService(
    LibraryOps,
    BrowseOps,
    AnalysisOps,
    AgentOps,
    ModelOps,
    MaintenanceOps,
    ReviewOps,
    StagingOps,
    OptimizationOps,
    WatchOps,
    ExportOps,
    ApiOps,
):
    """Owns the database connection, the embedding model and the import pipeline."""

    # ------------------------------------------------------------------ state

    def __init__(
        self,
        db_path: str | Path | None = None,
        *,
        model_id: str | None = None,
        model_cache: str | Path | None = None,
        endpoint: str | None = None,
    ) -> None:
        self.db_path = Path(db_path) if db_path else default_db_path()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)

        # Read the persisted model choice first, then open the database *with that model's
        # dimension*: a vec0 table cannot be created without it, and without it
        # store_embedding silently skips the vector write, leaving a database whose vectors
        # exist as cache rows but are not searchable.
        stored_model = self._read_stored_model()
        self.model_id = model_id or stored_model or DEFAULT_MODEL
        spec = spec_for(self.model_id)
        self.db = Database(self.db_path, dim=spec.dim if spec else None)
        self._embed_lock = threading.Lock()

        stored_cache = self.db.get_meta("model_cache")
        self.model_cache = Path(model_cache or stored_cache) if (model_cache or stored_cache) else None
        self.endpoint = endpoint or self.db.get_meta("hf_endpoint")
        self.embedder = self._make_embedder()
        # The periodic scanner (定时扫描) is service state, like the database and the embedder: it is
        # constructed here, holds no connection of its own, and reads its enable flag and interval
        # from the ``meta`` table on every call so the settings dialog remains the only writer.
        self.watcher = Watcher(self)

        # The local HTTP API (智能体访问). It is wired here because this process owns the database:
        # the server calls back into ``dispatch`` for every endpoint and writes its audit rows
        # through the same connection, so an out-of-process API server could not see the live data.
        # It starts by default - the release announces it - unless ``meta["api_enabled"]`` says
        # otherwise; a bind failure is recorded in ``_api_error`` and never prevents the library
        # from opening. ``close()`` stops it *before* the database is closed, so an in-flight
        # request cannot reach a closed connection.
        self.api_store = SqliteTokenStore(self.db)
        self.api = ApiServer(
            self,
            self.api_store,
            discovery_path=self.db_path.parent / DISCOVERY_FILENAME,
            audit=self.audit_api_call,
        )
        self._api_error: str | None = None
        if self.api_enabled_setting():
            self.start_api()

    def _read_stored_model(self) -> str | None:
        """Peek at the persisted model id without opening a second pooled connection."""
        if not self.db_path.exists():
            return None
        try:
            connection = sqlite3.connect(str(self.db_path))
        except sqlite3.Error:
            return None
        try:
            row = connection.execute("SELECT value FROM meta WHERE key='model_id'").fetchone()
            return str(row[0]) if row and row[0] else None
        except sqlite3.Error:
            return None  # the table does not exist yet on a brand new file
        finally:
            connection.close()

    # ------------------------------------------------------------------ helpers

    def _make_embedder(self) -> Embedder:
        """Build an embedder whose vector dimension matches the stored vector table."""
        return Embedder(self.model_id, cache_dir=self.model_cache, endpoint=self.endpoint)

    def _sync_vector_dim(self) -> None:
        """Re-open the database when the active model dimension changed."""
        dim = self.embedder.dim or None
        if dim is not None and dim != self.db.dim:
            self.db.close()
            self.db = Database(self.db_path, dim=dim)

    def _progress_reporter(self, progress: Progress) -> Progress:
        """Coalesce progress updates so the IPC queue is not flooded."""
        state = {"last": 0.0, "last_done": -1}

        def report(done: int, total: int, text: str) -> None:
            now = time.monotonic()
            if done == state["last_done"]:
                return
            if now - state["last"] < 0.05 and done < total:
                return
            state["last"] = now
            state["last_done"] = done
            progress(done, total, text)

        return report

    # ---------------------------------------------------------------- dispatch

    def dispatch(self, op: str, args: dict, progress: Progress = _noop, cancel: threading.Event | None = None) -> object:
        """Route one request. Raises on failure; the worker turns that into an error reply.

        An unknown op is a clean ``ValueError`` (the worker reports it as an error reply) rather
        than an ``AttributeError`` from a failed attribute lookup, so a typo in the front end can
        never look like a crash inside the backend.
        """
        operation = OPS.get(op)
        if operation is None:
            raise ValueError(f"unknown operation: {op}")
        if cancel is None:
            cancel = threading.Event()
        if operation.heavy:
            debug_log(f"begin {op} args={ {k: v for k, v in (args or {}).items() if k != 'document_ids'} }")
        started = time.monotonic()
        try:
            result = operation.handler(self, args or {}, self._progress_reporter(progress), cancel)
        except Exception as exc:  # noqa: BLE001
            debug_log(f"fail  {op} after {time.monotonic() - started:.2f}s: {type(exc).__name__}: {exc}")
            raise
        if operation.heavy:
            debug_log(f"end   {op} after {time.monotonic() - started:.2f}s")
        return result

    # ----------------------------------------------------------------- close

    def close(self) -> None:
        # Order matters: the HTTP handlers call back into ``dispatch`` and write audit rows through
        # this connection. Stop (and join) the listener first; only then is it safe to close the
        # database. ``stop_api`` is best effort, like the close below.
        self.stop_api()
        try:
            self.db.close()
        except Exception:  # noqa: BLE001
            pass


def error_payload(exc: BaseException) -> dict:
    return {"error": f"{type(exc).__name__}: {exc}", "traceback": traceback.format_exc()}
