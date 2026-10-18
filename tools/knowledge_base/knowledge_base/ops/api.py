"""Agent access: the local HTTP API's lifecycle, tokens and access log.

This module is the operation half of the wiring.  :class:`~knowledge_base.api_server.ApiServer`
already speaks HTTP and enforces bearer tokens; :class:`~knowledge_base.tokens.SqliteTokenStore`
already persists them.  What was missing was a way for the *user* to turn the server on, create a
credential, see the URL and revoke a credential when it is no longer wanted - and for an
external agent's every request to leave a trace in the same database.  That is what these five
operations and the audit hook below provide.

Cost classes
------------
``api_status`` and ``api_token_list`` are **light**: they are two indexed reads plus a count, and
the settings dialog may ask for them while an import is running.

``api_token_create`` and ``api_token_revoke`` are **light** too: one INSERT/UPDATE on a small table,
no model, no scan.

``api_set_enabled`` is **heavy**, because it does not merely persist a flag - it starts or stops a
listening socket at runtime.  The worker's heavy thread is where lifecycle work belongs: a start
binds a port and writes a discovery file, and a stop has to join the server's thread.  The switch
therefore does what it says immediately instead of telling the user to restart the backend.

Audit
-----
``audit_api_call`` is not an operation.  The HTTP server calls it once per request, from a handler
thread, including for the 401s that never authenticated.  It must never raise into the request path:
the server already wraps the hook, and this method catches on its own as well, because a full disk
or a closing database must not turn a successful read into a 500.

The audit write is one short transaction on the service's existing connection.  That is deliberate:
no second connection (and no second WAL writer) is introduced, and the ``Database`` serialises each
statement.  It is best-effort bookkeeping, never part of the request's success condition.
"""

from __future__ import annotations

import threading
from datetime import datetime, timezone

from knowledge_base.diagnostics import debug_log
from knowledge_base.ops.registry import Progress, op

#: How many audit rows ``api_status`` returns by default and at most.  The settings panel shows a
#: short "最近访问" list; the full log stays queryable in SQL.
DEFAULT_AUDIT_LIMIT = 10
MAX_AUDIT_LIMIT = 50

#: How a stored ``meta["api_enabled"]`` value is read.  Anything else (including a missing row)
#: means enabled, which is what "on by default" has to mean for an upgraded database.
_DISABLED_VALUES = {"0", "false", "off", "no", "disabled"}


class ApiOps:
    """Manage the local HTTP API and its bearer tokens."""

    # ----------------------------------------------------------------- lifecycle helpers

    def api_enabled_setting(self) -> bool:
        """Whether the API *should* be running, from ``meta["api_enabled"]``.

        The row is absent on a fresh and on an upgraded database.  Absent means enabled: this is
        the same "on unless explicitly off" rule the settings switch relies on, and it is why an
        upgrade does not silently disable a feature the release notes announce.
        """
        raw = self.db.get_meta("api_enabled")
        if raw is None:
            return True
        return str(raw).strip().lower() not in _DISABLED_VALUES

    def start_api(self) -> None:
        """Start the injected server if it is not already running; record a failure, never raise.

        A bind failure (a firewall/AV hook on this machine, an exhausted port space) must leave the
        knowledge base itself usable.  The reason is kept for ``api_status`` so the settings panel
        can show it instead of a switch that silently does nothing.
        """
        try:
            if not self.api.running:
                self.api.start()
            self._api_error = None
        except Exception as exc:  # noqa: BLE001 - the library must work without the API
            self._api_error = f"{type(exc).__name__}: {exc}"
            debug_log(f"knowledge-base API failed to start: {self._api_error}")

    def stop_api(self) -> None:
        """Stop the injected server; best effort, never raise from shutdown."""
        try:
            self.api.stop()
        except Exception as exc:  # noqa: BLE001 - shutdown must not break close()
            self._api_error = f"{type(exc).__name__}: {exc}"
            debug_log(f"knowledge-base API failed to stop: {self._api_error}")

    # -------------------------------------------------------------------------- audit hook

    def audit_api_call(self, record: dict) -> None:
        """Persist one HTTP request's audit record.  Never raises into the request path.

        ``record`` is the dict built by :meth:`ApiServer._record_audit`: ``at``/``endpoint``/
        ``method``/``status``/``scope``/``token_id``/``bytes``/``ms``.  Missing fields are stored
        as ``NULL``/zero rather than rejected, so a future server field cannot break this write.
        """
        try:
            self.db.execute(
                """
                INSERT INTO api_audit(at, endpoint, method, status, scope, token_id, bytes, ms)
                VALUES(?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(record.get("at") or datetime.now(timezone.utc).isoformat()),
                    str(record.get("endpoint") or ""),
                    str(record.get("method") or ""),
                    int(record.get("status") or 0),
                    record.get("scope"),
                    record.get("token_id"),
                    int(record.get("bytes") or 0),
                    float(record.get("ms") or 0.0),
                ),
            )
            self.db.commit()
        except Exception as exc:  # noqa: BLE001 - an audit failure must not fail the request
            debug_log(f"knowledge-base API audit write failed: {type(exc).__name__}: {exc}")

    # -------------------------------------------------------------------------- status shape

    def _api_status_payload(self, *, audit_limit: int = DEFAULT_AUDIT_LIMIT) -> dict:
        """The single status dict every operation in this module returns."""
        limit = max(0, min(int(audit_limit), MAX_AUDIT_LIMIT))
        token_count = int(
            self.db.query("SELECT COUNT(*) AS n FROM api_tokens")[0]["n"] or 0
        )
        audit_count = int(
            self.db.query("SELECT COUNT(*) AS n FROM api_audit")[0]["n"] or 0
        )
        rows = self.db.query(
            """
            SELECT at, endpoint, method, status, scope, token_id, bytes, ms
              FROM api_audit ORDER BY id DESC LIMIT ?
            """,
            (limit,),
        )
        running = bool(self.api.running)
        return {
            "enabled": self.api_enabled_setting(),
            "running": running,
            "url": self.api.url if running else None,
            "discovery_path": str(self.api.discovery_path),
            "token_count": token_count,
            "audit_count": audit_count,
            "audit_limit": limit,
            # Newest first.  Shaped for a label, not for a full log viewer.
            "last_audit": [
                {
                    "at": str(row["at"]),
                    "endpoint": str(row["endpoint"]),
                    "method": str(row["method"]),
                    "status": int(row["status"]),
                    "scope": row["scope"],
                }
                for row in rows
            ],
            "error": getattr(self, "_api_error", None),
        }

    def _api_public_tokens(self) -> list[dict]:
        return [token.public_dict() for token in self.api_store.list_tokens()]

    def _api_url(self) -> str | None:
        """The live base URL, or ``None`` when the server is off.  Used for task metadata only.

        It is deliberately a *URL* helper: no token ever flows through this path, and the exported
        task package must stay usable by a person who was never given a credential.
        """
        try:
            return self.api.url if self.api.running else None
        except Exception:  # noqa: BLE001 - a stopped/corrupt server must not break an export
            return None

    # ------------------------------------------------------------------------- operations

    @op("api_status")
    def _op_api_status(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        """Whether the server is running, its URL, and the last few requests.

        Light: two indexed counts and a bounded audit read.  ``audit_limit`` may narrow the list;
        it is clamped in :meth:`_api_status_payload` so a front end cannot ask for the whole log in
        one reply.
        """
        raw = args.get("audit_limit")
        try:
            audit_limit = (
                DEFAULT_AUDIT_LIMIT if raw in (None, "") else int(raw)
            )
        except (TypeError, ValueError):
            audit_limit = DEFAULT_AUDIT_LIMIT
        return self._api_status_payload(audit_limit=audit_limit)

    @op("api_token_create")
    def _op_api_token_create(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        """Create one token and return its plaintext **exactly once**.

        The reply carries ``plaintext`` and the public record; every later reply (``api_token_list``,
        ``api_status``) carries the public record only.  The plaintext is never logged here and
        never written to the database - it exists in this dict and in the caller's memory, which is
        the one moment the user can copy it.
        """
        name = str(args.get("name") or "").strip()
        scope = str(args.get("scope") or "annotate").strip()
        validity = str(args.get("validity") or "24h").strip()
        token, plaintext = self.api_store.create(name, scope=scope, validity=validity)
        return {
            "plaintext": plaintext,
            "token": token.public_dict(),
            "tokens": self._api_public_tokens(),
            "status": self._api_status_payload(),
        }

    @op("api_token_list")
    def _op_api_token_list(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        """Every token as a public record.  There is no field that could carry the plaintext."""
        tokens = self._api_public_tokens()
        return {
            "tokens": tokens,
            "count": len(tokens),
            "status": self._api_status_payload(),
        }

    @op("api_token_revoke")
    def _op_api_token_revoke(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        """Revoke by id; idempotent, and it never deletes the row (the audit needs its id)."""
        token_id = str(args.get("token_id") or "").strip()
        revoked = self.api_store.revoke(token_id) if token_id else False
        return {
            "token_id": token_id,
            "revoked": bool(revoked),
            "tokens": self._api_public_tokens(),
            "status": self._api_status_payload(),
        }

    @op("api_set_enabled", heavy=True)
    def _op_api_set_enabled(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        """Persist the switch and start/stop the listener now, without a backend restart.

        Heavy because it owns the server's lifecycle (bind, discovery file, thread join), not
        because it is long.  It returns the same status dict as ``api_status`` plus ``changed`` so
        the settings panel can tell a real transition from a no-op.
        """
        raw = args.get("enabled", True)
        if isinstance(raw, str):
            enabled = raw.strip().lower() not in _DISABLED_VALUES
        else:
            enabled = bool(raw)
        self.db.set_meta("api_enabled", "1" if enabled else "0")
        changed = False
        if enabled and not self.api.running:
            self.start_api()
            changed = True
        elif not enabled and self.api.running:
            self.stop_api()
            changed = True
        payload = self._api_status_payload()
        payload["changed"] = changed
        return payload
