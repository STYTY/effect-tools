"""API tokens for the local knowledge-base HTTP API.

This module is deliberately dependency-free (no Qt, no SQLite driver, no model): tokens are a
small, testable value layer, and the server imports only this module plus the standard library.
:class:`SqliteTokenStore` implements the same contract on top of the backend's existing
``Database`` (it calls ``query``/``execute``/``commit`` and never opens a connection itself), so
the worker can use it without this module importing ``store`` or ``sqlite3``;
:class:`InMemoryTokenStore` is the explicit test double.

Storage and hashing
-------------------
A token is 32 random bytes from :func:`secrets.token_urlsafe`, i.e. 256 bits of entropy.  It is
stored as a plain SHA-256 hex digest.  A slow password KDF (bcrypt/argon2/PBKDF2) exists to make
*guessing a low-entropy human password* expensive; there is no password here - the secret is
machine-generated and cannot be brute-forced at 256 bits - so stretching would only add latency to
every request without changing the attack cost.  Hashing at rest still matters: a copied database
or a log line must not contain a usable credential.  Only the first eight characters are kept in
``ApiToken.prefix`` for display, and the plaintext is returned by :meth:`TokenStore.create` exactly
once.

Scopes
------
``read`` < ``annotate`` < ``content``.  A higher scope covers every lower one.  **No scope may edit
document content directly**: ``content`` permits *proposing* a content change, and the review gate
in :mod:`knowledge_base.proposals` remains the only writer.  In this phase the HTTP write endpoints
return 501 regardless of scope.

Time
----
All comparisons normalise to UTC.  A naive ``datetime`` is interpreted as UTC (see
:func:`_as_utc`); :func:`parse_validity` preserves the awareness of the ``now`` it is given, so a
test can inject either a naive or an aware clock.
"""

from __future__ import annotations

import hashlib
import secrets
import threading
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Callable, Protocol, Sequence

#: How many random bytes a token carries (256 bits).  ``token_urlsafe`` encodes this as 43 chars.
TOKEN_BYTES = 32

#: How much of a token is stored in clear for display.  It is enough to tell two tokens apart in the
#: settings dialog and far too little to reconstruct the secret.
PREFIX_LENGTH = 8


# --------------------------------------------------------------------------- validities


@dataclass(frozen=True)
class ValidityOption:
    """One selectable token lifetime: a stable key, a Chinese UI label and a duration."""

    key: str
    label: str
    seconds: int | None


#: The five choices the settings dialog offers.  The keys are stable (they can be stored in a row and
#: parsed back); the labels are what a person reads.  ``None`` seconds means "never expires".
VALIDITIES: tuple[ValidityOption, ...] = (
    ValidityOption("1h", "1 小时", 60 * 60),
    ValidityOption("24h", "24 小时", 24 * 60 * 60),
    ValidityOption("7d", "7 天", 7 * 24 * 60 * 60),
    ValidityOption("30d", "30 天", 30 * 24 * 60 * 60),
    ValidityOption("never", "永不过期", None),
)

VALIDITY_BY_KEY: dict[str, ValidityOption] = {option.key: option for option in VALIDITIES}
VALIDITY_KEYS: tuple[str, ...] = tuple(option.key for option in VALIDITIES)


def parse_validity(key: str, now: datetime) -> datetime | None:
    """Return the expiry for a validity key, or ``None`` for the never-expires choice.

    ``now`` is injected rather than read from the clock so expiry maths is testable without
    sleeping.  The returned datetime keeps ``now``'s timezone: a naive ``now`` yields a naive
    expiry, which :func:`check` then treats as UTC.
    """
    option = VALIDITY_BY_KEY.get(str(key))
    if option is None:
        raise ValueError(f"unknown validity {key!r}; expected one of {', '.join(VALIDITY_KEYS)}")
    if option.seconds is None:
        return None
    return now + timedelta(seconds=option.seconds)


# ------------------------------------------------------------------------------- scopes


@dataclass(frozen=True)
class ScopeOption:
    """One scope, its Chinese UI label and its position in the ordering."""

    key: str
    label: str
    rank: int


#: Ordered from least to most powerful.  ``covers`` is the only place that should encode this order.
SCOPES: tuple[ScopeOption, ...] = (
    ScopeOption("read", "只读", 0),
    ScopeOption("annotate", "批注", 1),
    ScopeOption("content", "内容提案（仍需审阅）", 2),
)

SCOPE_RANK: dict[str, int] = {option.key: option.rank for option in SCOPES}
SCOPE_LABELS: dict[str, str] = {option.key: option.label for option in SCOPES}


def covers(scope: str, required: str) -> bool:
    """Whether a token carrying ``scope`` satisfies ``required``.

    Unknown values are refused rather than treated as "no requirement": a typo in a route's scope
    must fail closed, never grant access.
    """
    try:
        return SCOPE_RANK[str(scope)] >= SCOPE_RANK[str(required)]
    except KeyError:
        return False


# ------------------------------------------------------------------------------- tokens


def generate_token() -> str:
    """Return a fresh URL-safe token carrying 32 bytes (256 bits) of randomness."""
    return secrets.token_urlsafe(TOKEN_BYTES)


def hash_token(token: str) -> str:
    """Return the SHA-256 hex digest of ``token``.

    SHA-256 (not a password KDF) is correct here because the input is a 256-bit random value, not a
    human-memorable password: there is no dictionary to stretch against.  The digest is what the
    store keeps, so a database copy never yields a usable bearer token.
    """
    return hashlib.sha256(str(token).encode("utf-8")).hexdigest()


def token_prefix(token: str) -> str:
    """Return the display prefix (first eight characters) of a token."""
    return str(token)[:PREFIX_LENGTH]


@dataclass
class ApiToken:
    """One issued token.

    ``token_hash`` is the only credential material stored; :meth:`public_dict` is the safe shape for
    the UI and for ``/v1/whoami``.  The dataclass is mutable because a store updates ``touch``
    bookkeeping in place, but callers should treat returned instances as snapshots.
    """

    id: str
    name: str
    scope: str
    prefix: str
    token_hash: str
    created_at: datetime
    expires_at: datetime | None = None
    revoked_at: datetime | None = None
    bound_task_id: str | None = None
    last_used_at: datetime | None = None
    use_count: int = 0

    def public_dict(self) -> dict:
        """A JSON-friendly view with **no** hash and **no** plaintext.

        Timestamps are ISO strings so the API can serialise the object without a custom encoder.
        """
        return {
            "id": self.id,
            "name": self.name,
            "scope": self.scope,
            "prefix": self.prefix,
            "created_at": self.created_at.isoformat(),
            "expires_at": self.expires_at.isoformat() if self.expires_at else None,
            "revoked_at": self.revoked_at.isoformat() if self.revoked_at else None,
            "bound_task_id": self.bound_task_id,
            "last_used_at": self.last_used_at.isoformat() if self.last_used_at else None,
            "use_count": int(self.use_count),
        }


def _as_utc(value: datetime) -> datetime:
    """Normalise a datetime for comparison; a naive value is interpreted as UTC."""
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def check(
    token: ApiToken | None,
    *,
    required_scope: str,
    now: datetime,
    task_id: str | None = None,
    presented: bool = False,
) -> tuple[bool, str]:
    """Validate a token and return ``(ok, reason)``.

    ``reason`` is one of the machine-readable strings ``ok``, ``missing``, ``unknown``, ``expired``,
    ``revoked``, ``insufficient_scope`` or ``task_mismatch``.

    ``presented`` distinguishes the two ways ``token`` can be ``None``: no credential was sent at all
    (``missing``), or a credential was sent but its hash was not found (``unknown``).  The server
    passes ``presented=True`` when an ``Authorization`` header exists; keeping that fact here means
    the seven reasons all come from one pure function instead of being split across the HTTP layer.

    Precedence, pinned by the tests:

    1. ``missing`` / ``unknown`` (there is nothing else to say)
    2. ``revoked`` **outranks** ``expired`` - a revoked token stays revoked even after its expiry,
       so the operator's explicit action is the reason reported
    3. ``expired`` (``now >= expires_at``; the expiry instant itself is already expired)
    4. ``insufficient_scope`` (an unreadable/unknown scope fails closed)
    5. ``task_mismatch`` (a task-bound token used with another task, or with no task id)
    """
    if token is None:
        return (False, "unknown" if presented else "missing")
    if token.revoked_at is not None:
        return (False, "revoked")
    if token.expires_at is not None and _as_utc(now) >= _as_utc(token.expires_at):
        return (False, "expired")
    if not covers(token.scope, required_scope):
        return (False, "insufficient_scope")
    if token.bound_task_id is not None and str(task_id or "") != str(token.bound_task_id):
        return (False, "task_mismatch")
    return (True, "ok")


# -------------------------------------------------------------------------------- store


class TokenStore(Protocol):
    """Persistence boundary for tokens.

    The real implementation is :class:`SqliteTokenStore` (one table in the knowledge-base
    database); :class:`InMemoryTokenStore` below is the test double.  The server only depends on
    this protocol, so the two implementations are interchangeable.
    """

    def create(
        self,
        name: str,
        *,
        scope: str = "annotate",
        validity: str = "24h",
        now: datetime | None = None,
        bound_task_id: str | None = None,
    ) -> tuple[ApiToken, str]:
        """Create a token and return ``(record, plaintext)``; plaintext is never stored."""
        ...

    def find_by_hash(self, token_hash: str) -> ApiToken | None:
        """Return the record with this hash, including revoked/expired ones (so check can say why)."""
        ...

    def list_tokens(self) -> list[ApiToken]:
        """Return every record, newest first.  Never includes plaintext."""
        ...

    def revoke(self, token_id: str) -> bool:
        """Revoke by id.  Returns ``True`` only for the call that actually changed the record."""
        ...

    def touch(self, token: ApiToken) -> ApiToken:
        """Record one successful use (increment ``use_count``, set ``last_used_at``)."""
        ...


class InMemoryTokenStore:
    """Process-local :class:`TokenStore` used by the tests.

    This is **a test double, not a production store**: it loses every token on restart and is only
    visible to this process.  It still implements the full contract (hashed storage, plaintext
    returned exactly once, idempotent revoke, touch bookkeeping) so the server can be tested without
    a database file.

    A ``clock`` can be injected to make ``revoke``/``touch`` timestamps deterministic.  ``create``
    also accepts an explicit ``now`` for expiry maths.
    """

    def __init__(self, *, clock: Callable[[], datetime] | None = None) -> None:
        self._tokens: dict[str, ApiToken] = {}
        self._lock = threading.RLock()
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    def create(
        self,
        name: str,
        *,
        scope: str = "annotate",
        validity: str = "24h",
        now: datetime | None = None,
        bound_task_id: str | None = None,
    ) -> tuple[ApiToken, str]:
        cleaned_name = str(name).strip()
        if not cleaned_name:
            raise ValueError("token name must not be empty")
        if scope not in SCOPE_RANK:
            raise ValueError(
                f"unknown scope {scope!r}; expected one of {', '.join(SCOPE_RANK)}"
            )
        created_at = now if now is not None else self._clock()
        expires_at = parse_validity(validity, created_at)
        plaintext = generate_token()
        bound = str(bound_task_id).strip() if bound_task_id is not None else ""
        token = ApiToken(
            id=secrets.token_hex(8),
            name=cleaned_name,
            scope=scope,
            prefix=token_prefix(plaintext),
            token_hash=hash_token(plaintext),
            created_at=created_at,
            expires_at=expires_at,
            bound_task_id=bound or None,
        )
        with self._lock:
            while token.id in self._tokens:
                token.id = secrets.token_hex(8)
            # Store a copy: a caller mutating the returned snapshot must not silently rewrite the
            # store's record.  touch/revoke mutate the stored instance and return fresh copies.
            self._tokens[token.id] = replace(token)
        return replace(token), plaintext

    def find_by_hash(self, token_hash: str) -> ApiToken | None:
        wanted = str(token_hash)
        with self._lock:
            for token in self._tokens.values():
                if token.token_hash == wanted:
                    return replace(token)
        return None

    def list_tokens(self) -> list[ApiToken]:
        with self._lock:
            ordered = sorted(
                self._tokens.values(),
                key=lambda item: (item.created_at, item.id),
                reverse=True,
            )
            return [replace(token) for token in ordered]

    def revoke(self, token_id: str) -> bool:
        """Revoke once.  A second call is a no-op and keeps the original ``revoked_at``."""
        with self._lock:
            token = self._tokens.get(str(token_id))
            if token is None or token.revoked_at is not None:
                return False
            token.revoked_at = self._clock()
            return True

    def touch(self, token: ApiToken) -> ApiToken:
        with self._lock:
            current = self._tokens.get(str(token.id))
            if current is None:
                raise KeyError(f"unknown token id: {token.id}")
            current.use_count = int(current.use_count) + 1
            current.last_used_at = self._clock()
            return replace(current)

    def __len__(self) -> int:  # pragma: no cover - convenience for debugging/tests
        with self._lock:
            return len(self._tokens)


# ------------------------------------------------------------------ sqlite-backed store


class _TokenDatabase(Protocol):
    """The three methods :class:`SqliteTokenStore` needs from ``knowledge_base.store.Database``.

    Naming the dependency this narrowly is what lets ``tokens.py`` stay free of ``sqlite3`` (and of
    a circular import on ``store``): the worker passes its open ``Database``, a test can pass any
    object with the same three methods, and the module never opens a connection of its own.
    """

    def query(self, sql: str, params: Sequence[object] = ()) -> list: ...

    def execute(self, sql: str, params: Sequence[object] = ()) -> object: ...

    def commit(self) -> None: ...


def _row_value(row: object, name: str) -> object:
    """Read one field from a ``sqlite3.Row`` or a plain mapping; ``None`` when absent."""
    try:
        return row[name]  # type: ignore[index]
    except (KeyError, IndexError, TypeError):
        return None


def _row_datetime(value: object) -> datetime | None:
    """Parse one stored timestamp. ``None``/blank means "never"."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value))


def _row_token(row: object) -> ApiToken:
    """Build an :class:`ApiToken` snapshot from one ``api_tokens`` row."""
    return ApiToken(
        id=str(_row_value(row, "id") or ""),
        name=str(_row_value(row, "name") or ""),
        scope=str(_row_value(row, "scope") or ""),
        prefix=str(_row_value(row, "prefix") or ""),
        token_hash=str(_row_value(row, "token_hash") or ""),
        created_at=_row_datetime(_row_value(row, "created_at")) or datetime.now(timezone.utc),
        expires_at=_row_datetime(_row_value(row, "expires_at")),
        revoked_at=_row_datetime(_row_value(row, "revoked_at")),
        bound_task_id=(
            str(_row_value(row, "bound_task_id"))
            if _row_value(row, "bound_task_id") is not None
            else None
        ),
        last_used_at=_row_datetime(_row_value(row, "last_used_at")),
        use_count=int(_row_value(row, "use_count") or 0),
    )


class SqliteTokenStore:
    """:class:`TokenStore` persisted in the knowledge-base SQLite database.

    Differences from :class:`InMemoryTokenStore`, and why they matter:

    * **It survives a restart.** A token handed to an external agent keeps working after the window
      is closed and reopened; the plaintext is still only ever returned by :meth:`create`.
    * **It is the same file as the library.** The token rows and the documents live in one database,
      so a backup or a database switch carries the credentials with it (no second secret file to
      forget).
    * **Rows are snapshots.** Every read returns a fresh :class:`ApiToken`; a caller mutating a
      returned object cannot rewrite the stored row.

    The store takes an already-open ``Database``-shaped object rather than a path. That keeps the
    backend's single-connection design intact: every statement below goes through the same
    connection the rest of the service uses, so no second WAL writer is introduced and token reads
    see the committed state the service sees. For the same reason this class does not import
    ``sqlite3``.

    ``find_by_hash`` deliberately returns revoked and expired records - the caller in
    :func:`check` needs the row to answer *why* a token was refused. Nothing here decides validity.
    """

    def __init__(
        self,
        database: _TokenDatabase,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._db = database
        self._lock = threading.RLock()
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    def create(
        self,
        name: str,
        *,
        scope: str = "annotate",
        validity: str = "24h",
        now: datetime | None = None,
        bound_task_id: str | None = None,
    ) -> tuple[ApiToken, str]:
        """Insert one token row and return ``(record, plaintext)``; plaintext is never stored."""
        cleaned_name = str(name).strip()
        if not cleaned_name:
            raise ValueError("token name must not be empty")
        if scope not in SCOPE_RANK:
            raise ValueError(
                f"unknown scope {scope!r}; expected one of {', '.join(SCOPE_RANK)}"
            )
        created_at = now if now is not None else self._clock()
        expires_at = parse_validity(validity, created_at)
        plaintext = generate_token()
        bound = str(bound_task_id).strip() if bound_task_id is not None else ""
        token = ApiToken(
            id=secrets.token_hex(8),
            name=cleaned_name,
            scope=scope,
            prefix=token_prefix(plaintext),
            token_hash=hash_token(plaintext),
            created_at=created_at,
            expires_at=expires_at,
            bound_task_id=bound or None,
        )
        with self._lock:
            self._db.execute(
                """
                INSERT INTO api_tokens(id, name, scope, prefix, token_hash, created_at,
                                       expires_at, revoked_at, bound_task_id, last_used_at, use_count)
                VALUES(?, ?, ?, ?, ?, ?, ?, NULL, ?, NULL, 0)
                """,
                (
                    token.id,
                    token.name,
                    token.scope,
                    token.prefix,
                    token.token_hash,
                    token.created_at.isoformat(),
                    token.expires_at.isoformat() if token.expires_at else None,
                    token.bound_task_id,
                ),
            )
            self._db.commit()
        return replace(token), plaintext

    def find_by_hash(self, token_hash: str) -> ApiToken | None:
        """The row with this digest, **including** revoked/expired rows (the checker decides)."""
        with self._lock:
            rows = self._db.query(
                "SELECT * FROM api_tokens WHERE token_hash=?", (str(token_hash),)
            )
        return _row_token(rows[0]) if rows else None

    def list_tokens(self) -> list[ApiToken]:
        """Every record, newest first.  Never includes plaintext."""
        with self._lock:
            rows = self._db.query(
                "SELECT * FROM api_tokens ORDER BY created_at DESC, id DESC"
            )
        return [_row_token(row) for row in rows]

    def revoke(self, token_id: str) -> bool:
        """Revoke once.  A second call is a no-op and keeps the original ``revoked_at``."""
        moment = self._clock().isoformat()
        with self._lock:
            cursor = self._db.execute(
                "UPDATE api_tokens SET revoked_at=? WHERE id=? AND revoked_at IS NULL",
                (moment, str(token_id)),
            )
            changed = int(getattr(cursor, "rowcount", 0) or 0) > 0
            if changed:
                self._db.commit()
            return changed

    def touch(self, token: ApiToken) -> ApiToken:
        """Record one successful use, returning the updated snapshot."""
        moment = self._clock().isoformat()
        with self._lock:
            cursor = self._db.execute(
                "UPDATE api_tokens SET use_count = use_count + 1, last_used_at=? WHERE id=?",
                (moment, str(token.id)),
            )
            if int(getattr(cursor, "rowcount", 0) or 0) <= 0:
                raise KeyError(f"unknown token id: {token.id}")
            self._db.commit()
            rows = self._db.query("SELECT * FROM api_tokens WHERE id=?", (str(token.id),))
        if not rows:  # pragma: no cover - the UPDATE above proved the row exists
            raise KeyError(f"unknown token id: {token.id}")
        return _row_token(rows[0])

    def __len__(self) -> int:  # pragma: no cover - convenience for debugging/tests
        with self._lock:
            rows = self._db.query("SELECT COUNT(*) AS n FROM api_tokens")
        return int(_row_value(rows[0], "n") or 0) if rows else 0
