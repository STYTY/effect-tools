"""Local HTTP API for the knowledge base (phase 1: read-only).

The server exists so an external agent can authenticate, read the *live* database and (in the next
phase) write annotations back, instead of receiving a static task-package snapshot.  It is enabled
by default but binds loopback only, and every endpoint still requires a bearer token, so "enabled"
is not "open".

Design boundaries
-----------------
* **Threading, not asyncio.**  ``ThreadingHTTPServer`` gives one thread per connection and reuses
  the existing synchronous operations; there is no event-loop dependency in the worker process.
* **Injected, not imported.**  ``service`` is any object with ``dispatch(op, payload)`` (the real
  ``BackendService`` from :mod:`knowledge_base.service` satisfies it).  ``token_store`` is any
  :class:`knowledge_base.tokens.TokenStore`.  Nothing here imports Qt or the model layer.
* **Read-only.**  Every GET endpoint maps to an existing registered operation; the POST endpoints
  are the announced annotation seam and answer **501** until phase 2.  No scope edits content
  directly - content changes are always proposals (see ``tokens.SCOPES``).
* **Small, bounded responses.**  Limits are clamped, excerpts truncated, bodies capped and the
  serialised response has a hard byte budget.  Endpoints call light operations only; no endpoint
  holds a database lock while doing a second query it could avoid.
* **Self-describing.**  ``GET /v1/contract`` returns the static description of this API (auth,
  scopes, workflow, endpoints, payloads, errors, limits) with the live URL and instance filled in,
  and ``?format=markdown`` renders the same content as text.  It reads no database rows, and its
  endpoint list is generated from :data:`ROUTES` - the route table itself - rather than from a
  second hand-written list.

Discovery file and staleness
----------------------------
``start()`` atomically writes (temp file + :func:`os.replace`) a JSON file, by default
``<database directory>/api.json``::

    {
      "url": "http://127.0.0.1:54321",
      "started_at": "2026-10-18T03:12:45+00:00",
      "version": 1,
      "pid": 12345,
      "instance": "9f2c...",
      "contract": "/v1/contract"
    }

It contains **no token text**.  The last fields are what make a stale file harmless; a reader
must treat the file as a hint, not as truth:

1. parse it and require ``url``/``started_at``/``version``/``pid``/``instance``;
2. if ``pid`` is not a running process on this host, the writer crashed - stale;
3. optionally ``GET {url}/v1/whoami`` and compare its ``instance`` with the file's; a different
   value (or a connection failure) means the file points at a dead/older server - stale;
4. only then trust ``url``.

``version`` is the discovery-format version (readers ignore unknown keys), ``pid`` catches the
crash case, and ``instance`` catches the "another server reused the path" case.  ``stop()`` removes
the file only when its ``instance`` is this server's, so a stopped old server can never delete a
new server's discovery file.  A crashed writer leaves the file behind, which is exactly why readers
must run steps 2-3 instead of assuming its presence means a live API.

Wiring seam
-----------
This module is self-contained so it can be added while other files are being edited.  The single
registration point, once the other writer is done, is::

    service.api = ApiServer(
        service,
        SqliteTokenStore(service.db),                 # the store.py wiring step
        discovery_path=service.db_path.parent / "api.json",
        audit=service.audit_api_call,                 # optional persistence hook
    )
    service.api.start()   # in BackendService.__init__ or worker startup
    service.api.stop()    # in BackendService.close()

No operation registration is needed for the read endpoints: they call the existing operations
through :meth:`BackendService.dispatch`.  The write seam maps to the staging operations that already
exist in ``ops/staging.py`` when phase 2 arrives.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import secrets
import socket
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable, Mapping, Protocol
from urllib.parse import parse_qs, unquote, urlsplit

from knowledge_base.implementation import build_implementation
from knowledge_base.ops.optimization import (
    MAX_AREA_CHARS as MAX_SUGGESTION_AREA_CHARS,
    MAX_TEXT_CHARS as MAX_SUGGESTION_TEXT_CHARS,
    MAX_TITLE_CHARS as MAX_SUGGESTION_TITLE_CHARS,
    SEVERITIES as SUGGESTION_SEVERITIES,
)
from knowledge_base.store import SCHEMA_VERSION
from knowledge_base.tokens import (
    SCOPES,
    VALIDITIES,
    ApiToken,
    TokenStore,
    check,
    covers,
    hash_token,
)

#: The API contract version.  Bump only for a breaking wire change, not for a new endpoint.
API_VERSION = 1

#: Whether the annotation POST routes are live.  They are the phase-2 seam: while this is ``False``
#: both answer 501, and ``GET /v1/contract`` reports them as ``not_implemented``.  It is a module
#: constant (not a per-server flag) so the route handlers, the contract and any future readiness
#: check cannot disagree about it.
WRITES_ENABLED = False

#: The discovery-file format version (unknown keys are ignored by readers).
DISCOVERY_VERSION = 1

DISCOVERY_FILENAME = "api.json"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 0

#: Response-size and query guards.  Values are deliberately conservative: an agent needs a page of
#: results, not the whole library in one 50 MB response.
MAX_DOCUMENT_LIMIT = 100
MAX_DOCUMENT_SCAN = 500
MAX_SEARCH_LIMIT = 50
MAX_FACET_LIMIT = 200
MAX_TAXONOMY_LIMIT = 200
MAX_TOP = 200
MAX_RELATED = 20
MAX_QUERY_CHARS = 500
MAX_EXCERPT_CHARS = 400
MAX_TEXT_CHARS = 2_000
MAX_BODY_BYTES = 64 * 1024
MAX_RESPONSE_BYTES = 512 * 1024
MAX_TOKEN_CHARS = 512
MAX_VOCAB_DIMENSIONS = 8
MAX_SEEDS_PER_COLLECTION = 5
MAX_SEED_TEXT_CHARS = 200

#: A client that stops sending mid-request must not pin a handler thread forever.
SOCKET_TIMEOUT_SECONDS = 15

#: Exception text/class hints that mean "the worker's single heavy slot is occupied".  The real
#: ``BackendService.dispatch`` currently raises whatever the operation raised, so the HTTP layer
#: recognises the wording as well as a ``busy`` attribute/class name.  Phase 2 can replace this with
#: a dedicated exception once the worker exports one.
BUSY_MARKERS = ("busy", "queue is full", "already running")

logger = logging.getLogger(__name__)


# ----------------------------------------------------------------------------- protocols


class DispatchService(Protocol):
    """The one dependency the API needs from the backend."""

    def dispatch(self, op: str, payload: dict) -> object:
        """Run a registered operation and return its reply."""
        ...


#: Persistence of audit records is a later wiring step; the server only calls this hook.
AuditHook = Callable[[dict], None]


# ------------------------------------------------------------------------------- responses


@dataclass
class _Response:
    status: int
    payload: object
    headers: dict[str, str] = field(default_factory=dict)
    #: Overridden only by ``GET /v1/contract?format=markdown``; everything else is JSON.
    content_type: str = "application/json; charset=utf-8"


class HttpError(Exception):
    """A handled HTTP failure; raised by validation/authorisation code."""

    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        *,
        reason: str | None = None,
        headers: Mapping[str, str] | None = None,
        extra: Mapping[str, object] | None = None,
    ) -> None:
        super().__init__(message)
        self.status = int(status)
        self.code = str(code)
        self.message = str(message)
        self.reason = reason
        self.headers = dict(headers or {})
        self.extra = dict(extra or {})

    def to_response(self) -> _Response:
        return _error(
            self.status,
            self.code,
            self.message,
            reason=self.reason,
            headers=self.headers,
            extra=self.extra,
        )


def _error(
    status: int,
    code: str,
    message: str,
    *,
    reason: str | None = None,
    headers: Mapping[str, str] | None = None,
    extra: Mapping[str, object] | None = None,
) -> _Response:
    """Build the one error shape every failure uses: ``{"error": {...}}``."""
    error: dict[str, object] = {"code": str(code), "message": str(message)}
    if reason is not None:
        error["reason"] = str(reason)
    error.update(dict(extra or {}))
    return _Response(int(status), {"error": error}, dict(headers or {}))


#: Short, non-secret descriptions for the four ways a bearer credential can be unusable.  A 401
#: never echoes the supplied token, not even a prefix.
_INVALID_TOKEN_DESCRIPTIONS = {
    "missing": "missing bearer token",
    "unknown": "unknown or malformed bearer token",
    "expired": "token has expired",
    "revoked": "token has been revoked",
}


def _invalid_token(reason: str) -> _Response:
    """Build the RFC 6750-style 401 used for missing/unknown/expired/revoked tokens."""
    description = _INVALID_TOKEN_DESCRIPTIONS.get(reason, "invalid token")
    return _error(
        401,
        "invalid_token",
        description,
        reason=reason,
        headers={
            "WWW-Authenticate": (
                f'Bearer error="invalid_token", error_description="{description}"'
            )
        },
    )


# --------------------------------------------------------------------------------- helpers


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime) -> str:
    return value.isoformat()


def _mtime_iso(value: object) -> str | None:
    """Convert stored ``mtime_ns`` to an ISO-8601 UTC string for the wire."""
    try:
        nanoseconds = int(value or 0)
    except (TypeError, ValueError):
        return None
    if nanoseconds <= 0:
        return None
    return datetime.fromtimestamp(nanoseconds / 1_000_000_000, tz=timezone.utc).isoformat(
        timespec="seconds"
    )


def _mask_path(value: object) -> str:
    """Keep the drive/root and the filename, hiding intermediate directories.

    ``/v1/whoami`` promises a *masked* database path: the API must be useful without publishing the
    user's directory layout.
    """
    text = str(value or "").strip()
    if not text:
        return ""
    parts = Path(text).parts
    if len(parts) <= 2:
        return text
    return os.path.join(parts[0], "…", parts[-1])


def _app_version() -> str:
    """Best-effort package version; never fail a health check over packaging metadata."""
    try:
        from importlib.metadata import PackageNotFoundError, version

        try:
            return version("effect-tools")
        except PackageNotFoundError:
            return "0.1.0"
    except Exception:  # noqa: BLE001 - metadata is optional
        return "0.1.0"


def _is_loopback(host: str) -> bool:
    candidate = str(host).strip().lower()
    if candidate == "localhost":
        return True
    try:
        return ipaddress.ip_address(candidate).is_loopback
    except ValueError:
        return False


def _format_url(host: str, port: int) -> str:
    if ":" in host and not host.startswith("["):
        return f"http://[{host}]:{int(port)}"
    return f"http://{host}:{int(port)}"


def _param(query: Mapping[str, list[str]], name: str, default: str = "") -> str:
    values = query.get(name) or []
    if not values:
        return default
    return str(values[-1]).strip()


def _clamp_int(
    raw: object,
    *,
    default: int,
    minimum: int,
    maximum: int,
    name: str,
) -> int:
    if raw is None or str(raw).strip() == "":
        return int(default)
    try:
        value = int(str(raw))
    except (TypeError, ValueError) as exc:
        raise HttpError(400, "invalid_parameter", f"{name} must be an integer") from exc
    return max(int(minimum), min(int(maximum), value))


def _as_dict(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _as_list(value: object) -> list:
    return value if isinstance(value, list) else []


def _safe_text(value: object, limit: int) -> str:
    """Collapse whitespace and truncate; excerpts must never carry a whole document."""
    return " ".join(str(value or "").split())[: int(limit)]


def _parse_since(raw: str) -> int | None:
    """Parse the ``since`` query parameter (ISO-8601 date/datetime) into epoch nanoseconds."""
    text = str(raw or "").strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise HttpError(
            400, "invalid_parameter", "since must be an ISO-8601 date or datetime"
        ) from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp() * 1_000_000_000)


def _parse_document_id(raw: object) -> int:
    try:
        value = int(str(raw))
    except (TypeError, ValueError) as exc:
        raise HttpError(400, "invalid_parameter", "document id must be an integer") from exc
    if value <= 0:
        raise HttpError(400, "invalid_parameter", "document id must be positive")
    return value


def _is_busy_error(exc: BaseException) -> bool:
    """Recognise the worker's "one heavy job at a time" refusal without importing the worker."""
    if getattr(exc, "busy", False):
        return True
    if "busy" in type(exc).__name__.casefold():
        return True
    text = str(exc).casefold()
    return any(marker in text for marker in BUSY_MARKERS)


def read_discovery(path: str | Path) -> dict:
    """Read a discovery file.  Raises ``OSError``/``ValueError`` for a missing/corrupt file."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("discovery file must contain a JSON object")
    return data


# ---------------------------------------------------------------------------------- routes


@dataclass(frozen=True)
class _Route:
    template: str
    methods: tuple[str, ...]
    scope: str
    handler: str
    #: ``False`` marks the phase-2 annotation seam: the route exists (and is documented) so the
    #: 501, the scope check and the contract can be tested before the write path lands. Every other
    #: route is live. The contract's ``availability`` is derived from this field, never re-guessed.
    implemented: bool = True


#: Every static route, keyed by path. The value is a **tuple** because one path may carry more than
#: one method with a different scope: ``/v1/suggestions`` is a ``read`` GET and an ``annotate``
#: POST. Each ``_Route`` still names exactly one method, so ``route.methods[0]`` is unambiguous and
#: a contract entry can carry one (method, scope, availability) triple.
_STATIC_ROUTES: dict[str, tuple[_Route, ...]] = {
    # No operation behind it: the description is static, only the URL/instance/writes flag are live.
    # Listed first because it is the entry point an agent without a prompt should call.
    "/v1/contract": (_Route("/v1/contract", ("GET",), "read", "_read_contract"),),
    # The agent's feedback loop: what this checkout can/cannot do, with recorded measurements.
    # No database write and no model; the live counts come from the ``stats`` operation.
    "/v1/implementation": (
        _Route("/v1/implementation", ("GET",), "read", "_read_implementation"),
    ),
    # op: stats (ops/library.py) -> sources/documents/chunks/embeddings + db_path/db_bytes/
    #     model_id/vectors.  Version comes from this module, not from an operation.
    "/v1/whoami": (_Route("/v1/whoami", ("GET",), "read", "_read_whoami"),),
    # ops: list_collections (ops/library.py) + seed_counts/list_seeds (ops/analysis.py).
    "/v1/taxonomy": (_Route("/v1/taxonomy", ("GET",), "read", "_read_taxonomy"),),
    # ops: browse_tags (ops/browse.py) + list_facets (ops/analysis.py).
    "/v1/vocabulary": (_Route("/v1/vocabulary", ("GET",), "read", "_read_vocabulary"),),
    # op: browse_documents (ops/browse.py).
    "/v1/documents": (_Route("/v1/documents", ("GET",), "read", "_read_documents"),),
    # op: search (ops/browse.py).
    "/v1/search": (_Route("/v1/search", ("GET",), "read", "_read_search"),),
    # The one-call path for "look this up": search plus a best hit, so an agent that only wants an
    # answer does not have to walk documents -> detail first.  A composition, not a second index.
    "/v1/answer": (_Route("/v1/answer", ("GET",), "read", "_read_answer"),),
    # The same route table as OpenAPI 3.1, for clients that ship their own tool schema.
    "/v1/openapi.json": (
        _Route("/v1/openapi.json", ("GET",), "read", "_read_openapi"),
    ),
    # op: list_facets (ops/analysis.py).
    "/v1/facets": (_Route("/v1/facets", ("GET",), "read", "_read_facets"),),
    # The suggestion round trip. The GET is ``read`` (accepted suggestions are ordinary library
    # data); the POST is ``annotate`` and only ever stages - the same gate as every agent output.
    "/v1/suggestions": (
        _Route("/v1/suggestions", ("GET",), "read", "_read_suggestions"),
        _Route("/v1/suggestions", ("POST",), "annotate", "_write_suggestion"),
    ),
    # Phase 2 seam.  The staging operations already exist (ops/staging.py); this phase returns 501.
    "/v1/annotations": (
        _Route(
            "/v1/annotations",
            ("POST",),
            "annotate",
            "_write_annotations",
            implemented=WRITES_ENABLED,
        ),
    ),
}

_DOCUMENT_ROUTE = _Route(
    "/v1/documents/{id}", ("GET",), "read", "_read_document_detail"
)
_RELATED_ROUTE = _Route(
    "/v1/documents/{id}/related", ("GET",), "read", "_read_related"
)
_DOCUMENT_ANNOTATIONS_ROUTE = _Route(
    "/v1/documents/{id}/annotations",
    ("POST",),
    "annotate",
    "_write_annotations",
    implemented=WRITES_ENABLED,
)

#: Every route this server serves, in the order ``GET /v1/contract`` lists them.  The contract is
#: generated from this tuple, *not* from a second hand-written list, so a route added to (or
#: removed from) the tables above cannot silently disappear from the self-description.  A path may
#: appear twice when it carries two methods (``/v1/suggestions``), once per method.
ROUTES: tuple[_Route, ...] = (
    *(route for routes in _STATIC_ROUTES.values() for route in routes),
    _DOCUMENT_ROUTE,
    _RELATED_ROUTE,
    _DOCUMENT_ANNOTATIONS_ROUTE,
)


def _routes_for(path: str) -> tuple[_Route, ...]:
    """Every route that serves ``path`` (one per method; empty when the path is unknown)."""
    normalized = path.rstrip("/") or "/"
    static = _STATIC_ROUTES.get(normalized)
    if static is not None:
        return static
    segments = [segment for segment in normalized.split("/") if segment]
    if len(segments) == 3 and segments[0] == "v1" and segments[1] == "documents":
        return (_DOCUMENT_ROUTE,)
    if (
        len(segments) == 4
        and segments[0] == "v1"
        and segments[1] == "documents"
        and segments[3] == "related"
    ):
        return (_RELATED_ROUTE,)
    if (
        len(segments) == 4
        and segments[0] == "v1"
        and segments[1] == "documents"
        and segments[3] == "annotations"
    ):
        return (_DOCUMENT_ANNOTATIONS_ROUTE,)
    return ()


def _path_params(route: _Route, path: str) -> dict[str, str]:
    """The path parameters for a templated route; static routes have none."""
    normalized = path.rstrip("/") or "/"
    if route is _DOCUMENT_ROUTE or route is _RELATED_ROUTE or route is _DOCUMENT_ANNOTATIONS_ROUTE:
        segments = [segment for segment in normalized.split("/") if segment]
        if len(segments) >= 3:
            return {"document_id": segments[2]}
    return {}


def _match_route(path: str, method: str | None = None) -> tuple[_Route | None, dict[str, str]]:
    """Resolve a URL path (and optionally a method) to a route template plus path parameters.

    With no ``method`` the first route for the path is returned, which is what a router-identity
    test wants; the request path always passes the method so ``GET`` and ``POST`` on one path can
    carry different scopes.
    """
    routes = _routes_for(path)
    if not routes:
        return None, {}
    for route in routes:
        if method is None or method in route.methods:
            return route, _path_params(route, path)
    return None, {}


# ---------------------------------------------------------------------------------- contract


#: One line per scope explaining what it unlocks.  Prose for an agent, not enforcement: the ordering
#: itself lives in ``tokens.covers`` and the ranks/labels come from ``tokens.SCOPES``.
_SCOPE_ALLOWS = {
    "read": "读取全部只读端点：whoami、contract、implementation、taxonomy、vocabulary、documents、search、facets、suggestions",
    "annotate": "在 read 之上提交优化建议（POST /v1/suggestions）与批注：整篇摘要、标签、实体、按小节的主题",
    "content": "在 annotate 之上提交正文补充与变更提案；仍需用户在「待审核变更」里接受，永不直接写库",
}


@dataclass(frozen=True)
class _EndpointSpec:
    """The hand-written half of one contract entry: what it returns, and an example reply."""

    description: str
    params: tuple[dict, ...] = ()
    example: Mapping[str, object] = field(default_factory=dict)


def _param_spec(
    name: str,
    type_: str,
    *,
    required: bool = False,
    default: object = None,
) -> dict:
    """One parameter row; the four keys are the stable contract shape.

    Named ``_param_spec`` (not ``_param``) because :func:`_param` above parses the query string.
    """
    return {"name": name, "type": type_, "required": bool(required), "default": default}


#: The prose half of the contract, keyed by ``(method, path)``.  ``_endpoint_entry`` combines each
#: entry with the *live* route table (method, path, scope, availability), so only the parts that
#: cannot be read from code are written by hand here.  The compound key is what lets one path carry
#: two documented methods (``GET`` and ``POST /v1/suggestions``).
_ENDPOINT_SPECS: dict[tuple[str, str], _EndpointSpec] = {
    ("GET", "/v1/contract"): _EndpointSpec(
        "本份契约：鉴权、调用顺序、全部端点、请求体、错误码与限制；加 ?format=markdown 返回可读文本。",
        (_param_spec("format", "string", default="json"),),
        {
            "api_version": API_VERSION,
            "server": {
                "url": "http://127.0.0.1:53194",
                "discovery_file": "C:/…/api.json",
                "instance": "9f2c1a7b8c9d0e1f",
            },
            "auth": {"scheme": "bearer", "header": "Authorization: Bearer <token>"},
            "workflow": [{"step": 1, "path": "/v1/whoami"}],
        },
    ),
    ("GET", "/v1/implementation"): _EndpointSpec(
        "本检出的实现报告：按领域的能力（附模块）、已记录的实测数字、已知限制、API 做不到的事，以及无法确认的未知项。",
        (),
        {
            "schema_version": SCHEMA_VERSION,
            "live": {"status": "available", "counts": {"documents": 128, "chunks": 2048}},
            "capabilities": [
                {
                    "area": "import",
                    "status": "available",
                    "summary": "把 Markdown 导入本机 SQLite……",
                    "evidence": "ops/maintenance.py（_op_import）· sync.py",
                }
            ],
            "measurements": {
                "items": [
                    {"id": "query_hybrid", "value": 6.4, "unit": "ms", "source": "…"}
                ]
            },
            "known_limitations": [{"id": "annotations_501", "status": "confirmed"}],
            "cannot": ["直接写入或修改文档正文……"],
            "unknown": [{"id": "current_machine_latency", "status": "unknown"}],
            "how_to_suggest": {"endpoint": "POST /v1/suggestions", "scope": "annotate"},
        },
    ),
    ("GET", "/v1/whoami"): _EndpointSpec(
        "令牌范围、API/程序版本、实例 id、打码后的数据库路径与库的计数。",
        (),
        {
            "scope": "read",
            "version": API_VERSION,
            "api_version": API_VERSION,
            "instance": "9f2c1a7b8c9d0e1f",
            "counts": {"documents": 128, "chunks": 2048, "embeddings": 2048},
            "db": {"path": "C:/…/knowledge.db", "bytes": 1048576},
        },
    ),
    ("GET", "/v1/taxonomy"): _EndpointSpec(
        "分类树，含说明、种子数、文档数与子分类。",
        (_param_spec("limit", "integer", default=MAX_TAXONOMY_LIMIT),),
        {
            "count": 2,
            "limit": MAX_TAXONOMY_LIMIT,
            "collections": [
                {
                    "id": 1,
                    "name": "运维",
                    "description": "部署、回滚与值班",
                    "seed_count": 3,
                    "doc_count": 12,
                    "children": [{"id": 2, "name": "回滚", "doc_count": 4, "children": []}],
                }
            ],
        },
    ),
    ("GET", "/v1/vocabulary"): _EndpointSpec(
        "已有标签，以及 keyword/entity/label 等维度的取值与文档数；limit 与 top 等价（top 保留兼容）。",
        (
            _param_spec("limit", "integer", default=60),
            _param_spec("top", "integer", default=60),
        ),
        {
            "top": 60,
            "tags": [{"value": "部署", "count": 8}],
            "keywords": [{"value": "回滚", "count": 5}],
            "entities": [{"value": "effect-tools", "count": 3}],
            "labels": [{"value": "运维", "count": 12}],
            "dimensions": [
                {
                    "dimension": "keyword",
                    "documents": 128,
                    "distinct_values": 40,
                    "sample_values": ["回滚", "部署"],
                }
            ],
        },
    ),
    ("GET", "/v1/documents"): _EndpointSpec(
        "文档分页列表（标题、相对路径、mtime、块数、标签）；summary 与 headings 暂不可用。",
        (
            _param_spec("limit", "integer", default=50),
            _param_spec("query", "string"),
            _param_spec("since", "string"),
        ),
        {
            "count": 1,
            "limit": 50,
            "query": "",
            "documents": [
                {
                    "id": 12,
                    "title": "回滚手册",
                    "rel_path": "ops/rollback.md",
                    "mtime": "2026-10-01T08:00:00+00:00",
                    "chunk_count": 9,
                    "tags": ["运维"],
                    "summary": None,
                    "headings": [],
                }
            ],
            "unsupported": ["summary", "headings"],
        },
    ),
    ("GET", "/v1/search"): _EndpointSpec(
        "按关键词/向量检索块，返回 chunk_id、文档、标题路径、分数与截断后的摘录。",
        (
            _param_spec("q", "string", required=True),
            _param_spec("mode", "string", default="hybrid"),
            _param_spec("limit", "integer", default=20),
        ),
        {
            "query": "回滚",
            "mode": "hybrid",
            "count": 1,
            "hits": [
                {
                    "chunk_id": 456,
                    "document_id": 12,
                    "title": "回滚手册",
                    "heading_path": "回滚 > 校验点",
                    "score": 0.82,
                    "excerpt": "先摘流量，再执行回滚……",
                    "start_line": 40,
                    "end_line": 58,
                }
            ],
            "errors": [],
        },
    ),
    ("GET", "/v1/answer"): _EndpointSpec(
        "一次调用拿到可引用的答案片段：最佳命中与命中列表（标题、摘录、chunk_id、document_id），"
        "适合只想知道「答案在哪一段」、不想先列文档再读详情的调用方。",
        (
            _param_spec("q", "string", required=True),
            _param_spec("mode", "string", default="hybrid"),
            _param_spec("limit", "integer", default=3),
        ),
        {
            "query": "回滚前要确认什么",
            "mode": "hybrid",
            "count": 1,
            "best": {
                "document_id": 12,
                "chunk_id": 456,
                "title": "回滚手册",
                "heading_path": "回滚 > 校验点",
                "score": 0.82,
                "excerpt": "先摘流量，再执行回滚……",
            },
            "hits": [
                {
                    "document_id": 12,
                    "chunk_id": 456,
                    "title": "回滚手册",
                    "heading_path": "回滚 > 校验点",
                    "score": 0.82,
                    "excerpt": "先摘流量，再执行回滚……",
                }
            ],
            "next": "需要完整小节时 GET /v1/documents/12；引用时带上 document_id 与 chunk_id。",
        },
    ),
    ("GET", "/v1/openapi.json"): _EndpointSpec(
        "本服务全部端点、参数与鉴权方式的 OpenAPI 3.1 描述，供 function calling / MCP 客户端直接消费。",
        (),
        {
            "openapi": "3.1.0",
            "info": {"title": "effect-tools knowledge base", "version": API_VERSION},
            "paths": {"/v1/whoami": {"get": {"summary": "令牌范围与库规模"}}},
        },
    ),
    ("GET", "/v1/facets"): _EndpointSpec(
        "维度摘要，或某个维度的取值与文档数。",
        (
            _param_spec("dimension", "string"),
            _param_spec("limit", "integer", default=MAX_FACET_LIMIT),
        ),
        {
            "dimension": "keyword",
            "dimensions": [
                {"dimension": "keyword", "distinct_values": 40, "documents": 128}
            ],
            "values": [{"value": "回滚", "count": 5}],
            "limit": MAX_FACET_LIMIT,
        },
    ),
    ("GET", "/v1/suggestions"): _EndpointSpec(
        "按状态列出优化建议：pending/rejected 来自暂存区，accepted/implemented 来自 optimization_suggestions。",
        (_param_spec("status", "string", default="pending"),),
        {
            "status": "pending",
            "count": 1,
            "counts": {
                "pending": 1,
                "accepted": 0,
                "rejected": 0,
                "implemented": 0,
            },
            "suggestions": [
                {
                    "id": 7,
                    "staged_id": 7,
                    "live_id": None,
                    "area": "retrieval",
                    "title": "为相关文档建一个真正的相似度索引",
                    "detail": "现在 related 只是标题检索。",
                    "evidence": "GET /v1/documents/{id}/related 的 method=search_title",
                    "expected_effect": "相关文档不再依赖标题用词。",
                    "severity": "medium",
                    "severity_label": "中",
                    "status": "pending",
                    "status_label": "待确认",
                    "source": "agent",
                    "created_at": "2026-10-18T12:00:00+00:00",
                    "reviewed_at": "",
                    "actions": ["accept", "reject"],
                }
            ],
            "severities": [{"key": "medium", "label": "中"}],
            "statuses": [{"key": "pending", "label": "待确认"}],
        },
    ),
    ("POST", "/v1/suggestions"): _EndpointSpec(
        "提交一条优化建议（scope=annotate）：只进暂存区，不写库；用户接受后才写入 optimization_suggestions。",
        (),
        {
            "staged": True,
            "result": "staged",
            "state": "pending",
            "suggestion": {
                "id": 7,
                "area": "retrieval",
                "title": "为相关文档建一个真正的相似度索引",
                "severity": "medium",
                "status": "pending",
            },
            "counts": {"pending": 1, "accepted": 0, "rejected": 0, "implemented": 0},
            "review": "先进「待审核变更」/「优化建议」；接受后才记录，拒绝会被记住且不再提议。",
        },
    ),
    ("GET", "/v1/documents/{id}"): _EndpointSpec(
        "单篇详情：元数据、当前分类、facets（含 chunk_id 与标题路径）与归档建议。",
        (_param_spec("id", "integer", required=True),),
        {
            "id": 12,
            "title": "回滚手册",
            "status": "ready",
            "chunk_count": 9,
            "tags": ["运维"],
            "labels": [{"id": 1, "name": "运维"}],
            "facets": [
                {
                    "dimension": "keyword",
                    "value": "回滚",
                    "score": 1.0,
                    "chunk_id": 456,
                    "ordinal": 3,
                    "heading_path": "回滚 > 校验点",
                }
            ],
            "chunks": [],
            "chunks_available": False,
            "filing": {"state": "suggested"},
            "unsupported": ["mtime", "chunks"],
        },
    ),
    ("GET", "/v1/documents/{id}/related"): _EndpointSpec(
        "按标题检索找相似文档（不含自己）；method 字段说明这是标题检索的近似。",
        (
            _param_spec("id", "integer", required=True),
            _param_spec("k", "integer", default=5),
        ),
        {
            "document_id": 12,
            "k": 5,
            "method": "search_title",
            "related": [
                {"id": 13, "title": "发布检查单", "chunk_id": 512, "score": 0.61}
            ],
            "notes": ["related documents come from a title search"],
        },
    ),
    ("POST", "/v1/annotations"): _EndpointSpec(
        "提交批注（先暂存待审）；本版本返回 501 not_implemented，请求体见 payloads.annotations。",
        (),
        {
            "error": {
                "code": "not_implemented",
                "message": "annotations arrive in the next phase",
                "phase": "next",
                "accepted": False,
            }
        },
    ),
    ("POST", "/v1/documents/{id}/annotations"): _EndpointSpec(
        "给单篇文档提交批注（先暂存待审）；本版本返回 501 not_implemented。",
        (_param_spec("id", "integer", required=True),),
        {
            "error": {
                "code": "not_implemented",
                "message": "annotations arrive in the next phase",
                "document_id": 12,
                "accepted": False,
            }
        },
    ),
}


def _route_availability(route: _Route) -> str:
    """``live`` unless the route is the not-yet-enabled annotation seam.

    Derived from the route's own ``implemented`` flag, which is ``WRITES_ENABLED`` for the two
    annotation routes: the handlers, the contract and any readiness check therefore cannot disagree
    about whether writes are open.
    """
    return "live" if route.implemented else "not_implemented"


def _route_group(route: _Route) -> str:
    """``read`` / ``write`` / ``planned``: the only grouping a caller has to think about.

    Derived from the route itself (scope + availability), so a route cannot land in the wrong
    bucket: the annotation stubs are ``planned`` and never look like something to call today,
    while ``annotate`` routes that do work (the suggestion POST) are ``write``.
    """
    if not route.implemented:
        return "planned"
    return "read" if route.scope == "read" else "write"


def _route_row(route: _Route) -> dict:
    """The route's identity: what ``/v1/implementation`` and the contract both publish."""
    return {
        "method": route.methods[0],
        "path": route.template,
        "scope_required": route.scope,
        "availability": _route_availability(route),
        "group": _route_group(route),
    }


def _endpoint_entry(route: _Route) -> dict:
    """One contract entry, combining the live route table with its hand-written prose."""
    # Keyed by (method, path): one path can carry two methods with different scopes, and each one
    # needs its own description and example. A missing spec would make the self-description lie by
    # omission, so it fails loudly instead of emitting a half-written entry.
    spec = _ENDPOINT_SPECS.get((route.methods[0], route.template))
    if spec is None:
        raise RuntimeError(
            f"no contract description for route {route.methods[0]} {route.template}"
        )
    return {
        **_route_row(route),
        "params": [dict(param) for param in spec.params],
        "reply": {
            "description": spec.description,
            "example": dict(spec.example),
        },
    }


def _agent_brief(url: str, instance: str) -> str:
    """The paste-into-a-prompt block: what this service is and how to call it.

    Kept as explicit lines (one per behaviour) so it stays readable in a text box and its length is
    obvious in review.  The live URL/instance are appended rather than hard-coded.
    """
    return "\n".join(
        (
            "你在使用本机「效应工具」的知识库 HTTP API，直接读写用户的实时资料库，不是静态快照。",
            "鉴权：每个请求都带请求头 Authorization: Bearer <token>；没有、过期或已吊销一律返回 401。",
            "令牌由用户在「设置 → 智能体访问」创建（选范围与有效期），明文只显示一次，不要写进文件、README 或日志。",
            "推荐顺序：先 GET /v1/whoami 确认令牌范围和库规模，再 GET /v1/contract 读本份契约。",
            "然后 GET /v1/taxonomy 看已有分类树，GET /v1/vocabulary 复用已有标签/关键词/实体，避免造同义新词。",
            "接着 GET /v1/documents（用 query / since / limit 缩小范围）拿文档 id，再 GET /v1/documents/{id} 看详情与 facets。",
            "只想查资料时用 GET /v1/answer?q=…：一次返回最佳命中（标题、摘录、document_id、chunk_id），不必先列文档。",
            "GET /v1/documents/{id}/related 找相邻文档补充上下文；最后把结果 POST 到 /v1/annotations。",
            "写入是「暂存待审」：批注先进「待审核变更」，用户逐条接受后才落库；本版本两个批注接口返回 501，重试无用。",
            "想改进这个工具本身时：先 GET /v1/implementation 读能力清单、已记录的实测数字与已知限制，再用 POST /v1/suggestions 提交建议；建议同样先进暂存区，用户接受后才记录。",
            "任何范围都不能直接改正文；content 范围能做的也只是变更提案，同样要人工审阅。",
            "批注请求体：documents[] 里放 id、summary、tags、entities、enrich，以及按小节给的 sections（chunk_id + topic + labels）。",
            "chunk_id 只能取自 GET /v1/documents/{id} 返回的 facets；labels 只能取自 GET /v1/vocabulary 的分类。",
            "分页上限：documents limit≤100、search limit≤50、facets/taxonomy limit≤200、vocabulary top≤200、related k≤20。",
            "单次响应不超过 512 KiB，请求体不超过 64 KiB；query 最长 500 字符，摘录最长 400 字符，不要一次拉全库。",
            "时间用 ISO-8601（UTC）；since 只接受日期或带时区的时间。",
            "文档标题、标签和正文用中文原样保留，不要翻译或改写。",
            "出错先看 HTTP 状态码和 error.code：401 换令牌，403 换更大范围，404 换 id，503 稍后重试，501 表示功能未开放。",
            f"本服务地址：{url}（instance {instance[:8]}），说明文件是数据库同目录的 api.json。",
            "如果本段文字与 GET /v1/contract 的任何字段不一致，以 GET /v1/contract 为准；它才是唯一的事实来源。",
            "需要机器可读的接口描述（function calling / MCP）时用 GET /v1/openapi.json；它是 OpenAPI 3.1。",
            "回复尽量紧凑：先结论，再依据，不要复述整篇文档。",
            "开始前先调用 GET /v1/contract（或加 ?format=markdown 看可读版）。",
        )
    )


def _documents_payload_schema() -> dict:
    """The annotation/file-inbox document shape, with the type of each field in its value."""
    return {
        "documents": [
            {
                "id": "integer（文档 id）",
                "summary": "string（整篇摘要，可选）",
                "tags": ["string"],
                "entities": [{"label": "string", "value": "string"}],
                "labels": [{"label": "string（取自 /v1/vocabulary）", "score": "number 0–1"}],
                "sections": [
                    {
                        "chunk_id": "integer（取自 GET /v1/documents/{id} 的 facets）",
                        "topic": "string（一句话主题）",
                        "labels": [{"label": "string", "score": "number 0–1"}],
                    }
                ],
                "enrich": [{"title": "string", "text": "string"}],
            }
        ],
        "suggested_categories": [{"name": "string", "reason": "string"}],
    }


#: The write payloads.  Both the HTTP annotation body and the file-inbox ``out/result.json`` use the
#: same document shape, so they are described together and absorbed through the same review gate.
_WRITE_PAYLOADS = {
    "annotations": {
        "description": "POST /v1/annotations 与 POST /v1/documents/{id}/annotations 的请求体"
        "（scope=annotate，当前返回 501）。",
        "schema": _documents_payload_schema(),
        "example": {
            "documents": [
                {
                    "id": 12,
                    "summary": "回滚步骤、校验点与失败处理。",
                    "tags": ["回滚", "发布"],
                    "entities": [{"label": "工具", "value": "effect-tools"}],
                    "labels": [{"label": "运维", "score": 0.95}],
                    "sections": [
                        {
                            "chunk_id": 456,
                            "topic": "回滚步骤",
                            "labels": [{"label": "运维", "score": 0.9}],
                        }
                    ],
                    "enrich": [{"title": "补充说明", "text": "执行前先摘流量。"}],
                }
            ]
        },
    },
    "suggestions": {
        "description": "POST /v1/suggestions 的请求体（scope=annotate）；只进暂存区，"
        "接受后才写入 optimization_suggestions。severity 取 low / medium / high（默认 medium）。",
        "schema": {
            "area": "string（建议的方向，例如 import / analysis / retrieval / categories / review_gate / api）",
            "title": "string（一句话建议，必填）",
            "detail": "string（具体怎么做，可选）",
            "evidence": "string（你在库或接口里看到的依据，可选）",
            "severity": "string（low | medium | high，默认 medium）",
            "expected_effect": "string（预期改善什么，可选）",
        },
        "example": {
            "area": "retrieval",
            "title": "为相关文档建一个真正的相似度索引",
            "detail": "现在 /v1/documents/{id}/related 只是用标题做检索，标题不相似的文档找不到。",
            "evidence": "GET /v1/documents/{id}/related 的回复里 method=search_title。",
            "severity": "medium",
            "expected_effect": "相关文档不再依赖标题用词。",
        },
    },
    "file_inbox_result": {
        "description": "文件收件箱：任务目录下 out/result.json 的格式；吸收后同样进入「待审核变更」。",
        "schema": _documents_payload_schema(),
        "example": {
            "documents": [
                {
                    "id": 12,
                    "summary": "回滚步骤、校验点与失败处理。",
                    "tags": ["回滚"],
                    "sections": [{"chunk_id": 456, "topic": "回滚步骤"}],
                    "enrich": [{"title": "补充说明", "text": "执行前先摘流量。"}],
                }
            ],
            "suggested_categories": [{"name": "发布", "reason": "讲发布与回滚的检查单"}],
        },
    },
}

#: The failures this server really emits, with the ``error.code`` string each carries.  One dict per
#: code so a client can match on the code rather than on the wording.
_ERROR_CODES: tuple[dict, ...] = (
    {
        "status": 400,
        "code": "invalid_parameter",
        "meaning": "参数不合法：未知 mode/format/status/severity、无法解析的 since 或 document id，"
        "或建议字段缺失/超长。",
    },
    {"status": 400, "code": "invalid_json", "meaning": "POST 体不是 JSON 对象。"},
    {
        "status": 400,
        "code": "invalid_content_length",
        "meaning": "Content-Length 不是非负整数。",
    },
    {
        "status": 401,
        "code": "invalid_token",
        "meaning": "缺少、未知、过期或已吊销的令牌；响应带 WWW-Authenticate 说明原因。",
    },
    {
        "status": 403,
        "code": "insufficient_scope",
        "meaning": "令牌 scope 不够；error.required_scope 给出所需范围。",
    },
    {"status": 403, "code": "task_mismatch", "meaning": "任务绑定令牌被用于另一个任务。"},
    {"status": 404, "code": "not_found", "meaning": "未知路径，或 document id 不存在。"},
    {
        "status": 405,
        "code": "method_not_allowed",
        "meaning": "该方法不适用于此路径；Allow 头给出允许的方法。",
    },
    {"status": 413, "code": "request_too_large", "meaning": "请求体超过 max_body_bytes。"},
    {
        "status": 500,
        "code": "internal_error",
        "meaning": "服务内部错误；error.type 给出异常类名，不含堆栈。",
    },
    {"status": 501, "code": "not_implemented", "meaning": "批注写入尚未开放（本版本）。"},
    {"status": 503, "code": "busy", "meaning": "后台正忙；按 Retry-After 秒数重试。"},
)


def build_contract(*, url: str, discovery_file: str, instance: str) -> dict:
    """The contract: static prose plus this server's live values.  Reads no database rows."""
    return {
        "api_version": API_VERSION,
        "server": {
            "url": str(url),
            "discovery_file": str(discovery_file),
            "instance": str(instance),
        },
        "auth": {
            "scheme": "bearer",
            "header": "Authorization: Bearer <token>",
            "scopes": [
                {
                    "key": option.key,
                    "label": option.label,
                    "rank": option.rank,
                    "allows": _SCOPE_ALLOWS.get(option.key, ""),
                }
                for option in SCOPES
            ],
            "validities": [
                {"key": option.key, "label": option.label, "seconds": option.seconds}
                for option in VALIDITIES
            ],
            "how_to_obtain": (
                "在「设置 → 智能体访问」里创建令牌：选择范围（scope：只读 / 批注 / 内容提案）和"
                "有效期（validity：1 小时到永不过期），点「创建令牌」；明文只显示一次，关闭窗口后"
                "只能吊销重建；不再需要时在同一处点「吊销」，吊销立即生效。"
            ),
        },
        "writes": {
            "enabled": WRITES_ENABLED,
            "annotations": "live" if WRITES_ENABLED else "not_implemented",
            "suggestions": "staged_until_accepted",
            "content": "proposals_only",
        },
        "agent_brief": _agent_brief(url, instance),
        "workflow": [
            {
                "step": 1,
                "path": "/v1/whoami",
                "why": "先确认令牌范围和库的规模，后面的分页才有依据。",
            },
            {
                "step": 2,
                "path": "/v1/contract",
                "why": "读本份契约；任何提示词或旧说明与它冲突时以它为准。",
            },
            {
                "step": 3,
                "path": "/v1/taxonomy",
                "why": "看已有分类树和说明，再决定把文档归到哪里。",
            },
            {
                "step": 4,
                "path": "/v1/vocabulary",
                "why": "复用库里已有的标签、关键词和实体，避免同义新词。",
            },
            {
                "step": 5,
                "path": "/v1/documents",
                "why": "用 query/since/limit 缩小范围，拿到要处理的文档 id。",
            },
            {
                "step": 6,
                "path": "/v1/documents/{id}",
                "why": "读单篇详情与 facets，记下每个小节的 chunk_id。",
            },
            {
                "step": 7,
                "path": "/v1/documents/{id}/related",
                "why": "按标题找相邻文档，补充上下文后再标注。",
            },
            {
                "step": 8,
                "path": "/v1/annotations",
                "why": "提交批注；结果先进「待审核变更」，本版本返回 501。",
            },
        ],
        "endpoints": [_endpoint_entry(route) for route in ROUTES],
        "payloads": _WRITE_PAYLOADS,
        "errors": [dict(error) for error in _ERROR_CODES],
        "limits": {
            "per_endpoint": {
                "documents": {"param": "limit", "default": 50, "max": MAX_DOCUMENT_LIMIT},
                "search": {"param": "limit", "default": 20, "max": MAX_SEARCH_LIMIT},
                "facets": {
                    "param": "limit",
                    "default": MAX_FACET_LIMIT,
                    "max": MAX_FACET_LIMIT,
                },
                "taxonomy": {
                    "param": "limit",
                    "default": MAX_TAXONOMY_LIMIT,
                    "max": MAX_TAXONOMY_LIMIT,
                },
                "vocabulary": {"param": "limit", "alias": "top", "default": 60, "max": MAX_TOP},
                "related": {"param": "k", "default": 5, "max": MAX_RELATED},
            },
            "max_query_chars": MAX_QUERY_CHARS,
            "max_excerpt_chars": MAX_EXCERPT_CHARS,
            "max_text_chars": MAX_TEXT_CHARS,
            "max_body_bytes": MAX_BODY_BYTES,
            "max_response_bytes": MAX_RESPONSE_BYTES,
            "request_timeout_seconds": SOCKET_TIMEOUT_SECONDS,
        },
    }


def _openapi_type(type_: str) -> str:
    """Map the contract's parameter type words onto OpenAPI schema types."""
    return {"integer": "integer", "number": "number", "boolean": "boolean"}.get(
        str(type_).strip().lower(), "string"
    )


def _openapi_operation(route: _Route) -> dict:
    """One OpenAPI operation, built from the same spec the contract publishes."""
    spec = _ENDPOINT_SPECS[(route.methods[0], route.template)]
    parameters = []
    for param in spec.params:
        name = str(param["name"])
        in_path = "{" + name + "}" in route.template
        entry = {
            "name": name,
            "in": "path" if in_path else "query",
            "required": bool(param["required"] or in_path),
            "schema": {"type": _openapi_type(str(param["type"]))},
        }
        if param.get("default") is not None:
            entry["schema"]["default"] = param["default"]
        parameters.append(entry)
    operation: dict = {
        "operationId": f"{route.methods[0].lower()}_{route.template.strip('/').replace('/', '_').replace('{', '').replace('}', '')}",
        "summary": spec.description.split("。")[0] or spec.description,
        "description": spec.description,
        "parameters": parameters,
        "responses": {
            "200": {
                "description": "成功",
                "content": {"application/json": {"example": dict(spec.example)}},
            }
        },
        "security": [{"bearerAuth": []}],
        "x-scope": route.scope,
        "x-group": _route_group(route),
    }
    if route.methods[0] == "POST":
        payload_key = "suggestions" if route.template == "/v1/suggestions" else "annotations"
        payload = _WRITE_PAYLOADS[payload_key]
        operation["requestBody"] = {
            "required": True,
            "content": {"application/json": {"schema": payload["schema"]}},
        }
    if not route.implemented:
        operation["deprecated"] = True
        operation["responses"]["501"] = {"description": "本版本未开放（not_implemented）"}
    return operation


def build_openapi(*, url: str, instance: str) -> dict:
    """OpenAPI 3.1 generated from the live route table - never a second hand-written document.

    Paths, methods, parameters and examples come from ``ROUTES`` and ``_ENDPOINT_SPECS``, the same
    sources ``/v1/contract`` uses, so the machine-readable description cannot drift from the prose
    one.  ``x-scope`` / ``x-group`` carry the two facts a tool schema has no field for.
    """
    paths: dict[str, dict] = {}
    for route in ROUTES:
        paths.setdefault(route.template, {})[route.methods[0].lower()] = _openapi_operation(route)
    return {
        "openapi": "3.1.0",
        "info": {
            "title": "effect-tools 知识库 API",
            "version": API_VERSION,
            "description": "本机只读优先的知识库 HTTP API；写入只进暂存区，由用户审阅后落库。",
            "x-instance": instance,
        },
        "servers": [{"url": str(url), "description": "本机回环地址（端口随启动变化）"}],
        "components": {
            "securitySchemes": {
                "bearerAuth": {"type": "http", "scheme": "bearer", "description": "设置 → 智能体访问里创建的令牌"},
            }
        },
        "paths": paths,
    }


def _markdown_param(param: object) -> str:
    """One table cell for an endpoint parameter."""
    data = _as_dict(param)
    name = str(data.get("name") or "")
    if data.get("required"):
        return f"`{name}`（必填）"
    default = data.get("default")
    return f"`{name}`" if default is None else f"`{name}`={default}"


def contract_markdown(contract: Mapping[str, object]) -> str:
    """Render a contract dict as Markdown: headings, one endpoint table and fenced JSON examples."""
    server = _as_dict(contract.get("server"))
    auth = _as_dict(contract.get("auth"))
    writes = _as_dict(contract.get("writes"))
    endpoints = [_as_dict(item) for item in _as_list(contract.get("endpoints"))]
    lines: list[str] = [
        f"# 知识库本机 API 契约（api_version {contract.get('api_version')}）",
        "",
        f"- 服务地址：{server.get('url')}",
        f"- 发现文件：{server.get('discovery_file')}",
        f"- 实例：{server.get('instance')}",
        "- 写入："
        + ("已开放" if writes.get("enabled") else "未开放；批注先暂存待审，正文只收变更提案"),
        "",
        "## 认证",
        "",
        f"- 方案：`{auth.get('scheme')}`",
        f"- 请求头：`{auth.get('header')}`",
        f"- 获取方式：{auth.get('how_to_obtain')}",
        "",
        "### 范围（scope）",
        "",
    ]
    for scope in _as_list(auth.get("scopes")):
        scope = _as_dict(scope)
        lines.append(
            f"- `{scope.get('key')}`（{scope.get('label')}，rank {scope.get('rank')}）："
            f"{scope.get('allows')}"
        )
    lines.extend(("", "### 有效期（validity）", ""))
    for validity in _as_list(auth.get("validities")):
        validity = _as_dict(validity)
        seconds = validity.get("seconds")
        duration = "永不过期" if seconds is None else f"{seconds} 秒"
        lines.append(f"- `{validity.get('key')}`：{validity.get('label')}（{duration}）")
    lines.extend(("", "## 推荐调用顺序", ""))
    for item in _as_list(contract.get("workflow")):
        item = _as_dict(item)
        lines.append(f"{item.get('step')}. `{item.get('path')}` —— {item.get('why')}")
    lines.extend(
        (
            "",
            "## 端点",
            "",
            "| 方法 | 路径 | 参数 | 作用域 | 可用性 | 说明 |",
            "| --- | --- | --- | --- | --- | --- |",
        )
    )
    for endpoint in endpoints:
        reply = _as_dict(endpoint.get("reply"))
        params = ", ".join(
            _markdown_param(param) for param in _as_list(endpoint.get("params"))
        )
        lines.append(
            f"| {endpoint.get('method')} | `{endpoint.get('path')}` | {params or '—'} | "
            f"{endpoint.get('scope_required')} | {endpoint.get('availability')} | "
            f"{reply.get('description')} |"
        )
    lines.extend(("", "### 端点示例", ""))
    for endpoint in endpoints:
        reply = _as_dict(endpoint.get("reply"))
        lines.extend(
            (
                f"#### {endpoint.get('method')} {endpoint.get('path')}",
                "",
                f"可用性 `{endpoint.get('availability')}`，所需范围 `{endpoint.get('scope_required')}`。",
                "",
                "```json",
                json.dumps(reply.get("example") or {}, ensure_ascii=False, indent=2),
                "```",
                "",
            )
        )
    lines.extend(("## 请求体", ""))
    for name, payload in _as_dict(contract.get("payloads")).items():
        payload = _as_dict(payload)
        lines.extend(
            (
                f"### {name}",
                "",
                str(payload.get("description") or ""),
                "",
                "```json",
                json.dumps(payload.get("example") or {}, ensure_ascii=False, indent=2),
                "```",
                "",
            )
        )
        if payload.get("schema"):
            lines.extend(
                (
                    "字段（值为类型说明）：",
                    "",
                    "```json",
                    json.dumps(payload.get("schema"), ensure_ascii=False, indent=2),
                    "```",
                    "",
                )
            )
    lines.extend(("## 错误码", ""))
    for error in _as_list(contract.get("errors")):
        error = _as_dict(error)
        lines.append(
            f"- `{error.get('status')}` `{error.get('code')}`：{error.get('meaning')}"
        )
    lines.extend(("", "## 限制", ""))
    limits = _as_dict(contract.get("limits"))
    for name, limit in _as_dict(limits.get("per_endpoint")).items():
        limit = _as_dict(limit)
        lines.append(
            f"- `{name}`：`{limit.get('param')}` 默认 {limit.get('default')}，"
            f"最多 {limit.get('max')}"
        )
    for key in (
        "max_query_chars",
        "max_excerpt_chars",
        "max_text_chars",
        "max_body_bytes",
        "max_response_bytes",
        "request_timeout_seconds",
    ):
        lines.append(f"- `{key}`：{limits.get(key)}")
    lines.extend(
        (
            "",
            "## agent_brief（可直接粘贴给 LLM）",
            "",
            "```text",
            str(contract.get("agent_brief") or ""),
            "```",
            "",
        )
    )
    return "\n".join(lines)


# ---------------------------------------------------------------------------------- server


class ApiServer:
    """A loopback-only HTTP server in front of ``service.dispatch``.

    ``start()`` binds and returns the real URL (port 0 means the OS chooses); ``stop()`` shuts the
    listener down and removes this instance's discovery file.  Both are idempotent.
    """

    def __init__(
        self,
        service: DispatchService,
        token_store: TokenStore,
        *,
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        discovery_path: Path | None = None,
        audit: AuditHook | None = None,
    ) -> None:
        if not _is_loopback(host):
            raise ValueError(
                f"the API may only bind to a loopback address, not {host!r}"
            )
        try:
            port_number = int(port)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"port must be an integer, not {port!r}") from exc
        if not (0 <= port_number <= 65535):
            raise ValueError(f"port must be between 0 and 65535, not {port_number}")

        self.service = service
        self.token_store = token_store
        self.host = str(host)
        self.port = port_number
        self.discovery_path = (
            Path(discovery_path)
            if discovery_path is not None
            else self._default_discovery_path(service)
        )

        #: Unique per ApiServer instance; published in the discovery file and in /v1/whoami so a
        #: reader can prove the file and the live server are the same incarnation.
        self.instance = secrets.token_hex(8)

        self.audit_records: list[dict] = []
        self.audit: AuditHook = audit if audit is not None else self.audit_records.append

        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._url: str | None = None
        self._started_at: str | None = None

    @staticmethod
    def _default_discovery_path(service: object) -> Path:
        db_path = getattr(service, "db_path", None)
        if db_path:
            return Path(db_path).parent / DISCOVERY_FILENAME
        return Path.home() / ".effect-tools" / DISCOVERY_FILENAME

    # ------------------------------------------------------------------ lifecycle

    @property
    def url(self) -> str:
        """The bound base URL, e.g. ``http://127.0.0.1:53194``.  Raises before ``start()``."""
        if not self._url:
            raise RuntimeError("API server is not running")
        return self._url

    @property
    def running(self) -> bool:
        return self._server is not None

    def start(self) -> str:
        """Bind, serve in a daemon thread, write the discovery file, and return the URL."""
        if self._server is not None:
            return self.url

        handler = type("_BoundApiHandler", (_ApiRequestHandler,), {"api": self})
        server_type: type[ThreadingHTTPServer] = _ThreadingServer
        if ":" in self.host:
            server_type = type(
                "_ThreadingServerV6", (_ThreadingServer,), {"address_family": socket.AF_INET6}
            )
        try:
            server = server_type((self.host, self.port), handler)
        except OSError as exc:
            raise RuntimeError(
                f"cannot bind the knowledge-base API to {self.host}:{self.port}: {exc}"
            ) from exc

        bound_host, bound_port = str(server.server_address[0]), int(server.server_address[1])
        if not _is_loopback(bound_host):
            server.server_close()
            raise RuntimeError(f"refusing to serve on non-loopback address {bound_host!r}")

        self._server = server
        self._url = _format_url(bound_host, bound_port)
        self._started_at = _iso(_utcnow())
        thread = threading.Thread(
            target=server.serve_forever,
            name="knowledge-base-api",
            kwargs={"poll_interval": 0.1},
            daemon=True,
        )
        self._thread = thread
        thread.start()
        try:
            self._write_discovery()
        except Exception:
            self.stop()
            raise
        logger.info("knowledge-base API listening on %s", self._url)
        return self._url

    def stop(self) -> None:
        """Stop the listener, join its thread and remove this instance's discovery file."""
        server, thread, url = self._server, self._thread, self._url
        self._server = None
        self._thread = None
        if server is not None:
            try:
                server.shutdown()
            except Exception:  # noqa: BLE001 - shutdown is best effort
                logger.debug("API server shutdown failed", exc_info=True)
            try:
                server.server_close()
            except Exception:  # noqa: BLE001
                logger.debug("API server close failed", exc_info=True)
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5)
        self._remove_discovery(url)
        self._url = None
        self._started_at = None

    def __enter__(self) -> "ApiServer":
        self.start()
        return self

    def __exit__(self, *_exc: object) -> bool:
        self.stop()
        return False

    # --------------------------------------------------------------- discovery file

    def discovery_payload(self) -> dict:
        """The JSON written by ``start()``; also useful in tests and diagnostics."""
        if not self._url or not self._started_at:
            raise RuntimeError("API server is not running")
        return {
            "url": self._url,
            "started_at": self._started_at,
            "version": DISCOVERY_VERSION,
            "pid": os.getpid(),
            "instance": self.instance,
            # A caller holding only this file can find the self-description without guessing.
            "contract": "/v1/contract",
        }

    def _write_discovery(self) -> None:
        path = self.discovery_path
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = self.discovery_payload()
        temporary = path.with_name(
            f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        )
        try:
            temporary.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            os.replace(temporary, path)
        finally:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:  # pragma: no cover - cleanup race
                pass
        if os.name != "nt":  # Windows has no useful mode bits; POSIX is narrowed defensively.
            try:
                os.chmod(path, 0o600)
            except OSError:  # pragma: no cover - best effort
                pass

    def _remove_discovery(self, url: str | None) -> None:
        path = self.discovery_path
        try:
            payload = read_discovery(path)
        except (OSError, ValueError):
            return
        # Remove only our own file.  A second server may have replaced it after a crash; deleting
        # that file because *we* are stopping would strand the live server.  The ``url`` fallback
        # covers a file written by an older build that predates ``instance``.
        if payload.get("instance") != self.instance:
            if payload.get("instance") is not None or not url or payload.get("url") != url:
                return
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        except OSError:  # pragma: no cover - best effort
            logger.debug("could not remove discovery file %s", path, exc_info=True)

    # ------------------------------------------------------------------- dispatch

    def _dispatch(self, op: str, payload: dict) -> object:
        """Call the injected service, mapping its "busy" refusal to HTTP 503."""
        try:
            return self.service.dispatch(op, payload)
        except HttpError:
            raise
        except Exception as exc:  # noqa: BLE001 - classified below
            if _is_busy_error(exc):
                raise HttpError(
                    503,
                    "busy",
                    "service is busy; retry shortly",
                    headers={"Retry-After": "1"},
                ) from exc
            raise

    def _document_detail(self, document_id: int) -> dict:
        """``document_detail`` maps a missing document to a 404, not a 500."""
        try:
            return _as_dict(
                self._dispatch("document_detail", {"document_id": document_id})
            )
        except ValueError as exc:
            if "not found" in str(exc).casefold():
                raise HttpError(
                    404, "not_found", f"document {document_id} not found"
                ) from exc
            raise

    # --------------------------------------------------------------------- audit

    def _record_audit(
        self,
        started: float,
        endpoint: str,
        method: str,
        status: int,
        token: ApiToken | None,
        size: int,
    ) -> None:
        record = {
            "at": _iso(_utcnow()),
            "endpoint": endpoint,
            "method": method,
            "status": int(status),
            "scope": token.scope if token is not None else None,
            "token_id": token.id if token is not None else None,
            "bytes": int(size),
            "ms": round((time.monotonic() - started) * 1000, 3),
        }
        try:
            self.audit(record)
        except Exception:  # noqa: BLE001 - an audit failure must not fail the request
            logger.exception("API audit hook failed")

    # -------------------------------------------------------------------- request

    def _handle_request(
        self,
        method: str,
        target: str,
        headers: Mapping[str, str],
        body: bytes,
    ) -> tuple[_Response, str, ApiToken | None]:
        parsed = urlsplit(target)
        path = unquote(parsed.path) or "/"
        query = parse_qs(parsed.query, keep_blank_values=True)
        routes = _routes_for(path)
        if not routes:
            return (
                _error(404, "not_found", f"unknown endpoint: {path}"),
                path,
                None,
            )
        allowed = tuple(method for route in routes for method in route.methods)
        route = next((item for item in routes if method in item.methods), None)

        token, failure = self._authenticate(headers, query)
        if failure is not None:
            return failure, routes[0].template, token

        if route is None:
            return (
                _error(
                    405,
                    "method_not_allowed",
                    f"{method} is not allowed on {routes[0].template}",
                    headers={"Allow": ", ".join(allowed)},
                ),
                routes[0].template,
                token,
            )
        params = _path_params(route, path)

        if not covers(token.scope, route.scope):
            return (
                _error(
                    403,
                    "insufficient_scope",
                    f"scope {route.scope!r} is required",
                    reason="insufficient_scope",
                    headers={
                        "WWW-Authenticate": (
                            'Bearer error="insufficient_scope", '
                            f'error_description="scope {route.scope} is required", '
                            f'scope="{route.scope}"'
                        )
                    },
                    extra={
                        "required_scope": route.scope,
                        "token_scope": token.scope,
                    },
                ),
                route.template,
                token,
            )

        # Counting a use is best-effort bookkeeping, never a reason to fail the request.
        try:
            updated = self.token_store.touch(token)
            if isinstance(updated, ApiToken):
                token = updated
        except Exception:  # noqa: BLE001
            logger.warning("could not record token use", exc_info=True)

        request_body: dict = {}
        if method in ("POST", "PUT", "PATCH") and body:
            try:
                parsed_body = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                return (
                    _error(400, "invalid_json", "request body must be valid JSON"),
                    route.template,
                    token,
                )
            if not isinstance(parsed_body, dict):
                return (
                    _error(400, "invalid_json", "request body must be a JSON object"),
                    route.template,
                    token,
                )
            request_body = parsed_body

        try:
            handler = getattr(self, route.handler)
            response = handler(query, params, token, request_body)
        except HttpError as exc:
            response = exc.to_response()
        except Exception as exc:  # noqa: BLE001 - the client gets the type, never a traceback
            logger.exception("operation failed on %s %s", method, route.template)
            response = _error(
                500,
                "internal_error",
                "internal server error",
                extra={"type": type(exc).__name__},
            )
        return response, route.template, token

    def _authenticate(
        self,
        headers: Mapping[str, str],
        query: Mapping[str, list[str]],
    ) -> tuple[ApiToken | None, _Response | None]:
        """Validate the bearer token; returns ``(token, failure_response)``.

        Route scope is checked later so a wrong method answers 405 even for a read-scoped token;
        this stage only answers "is this credential usable at all?".
        """
        header = headers.get("Authorization")
        now = _utcnow()
        task_id = (
            str(headers.get("X-Task-Id") or _param(query, "task_id")).strip() or None
        )
        if not header or not str(header).strip():
            _ok, reason = check(
                None, required_scope="read", now=now, task_id=task_id, presented=False
            )
            return None, _invalid_token(reason)

        parts = str(header).split()
        if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1]:
            return None, _invalid_token("unknown")
        secret = parts[1]
        if len(secret) > MAX_TOKEN_CHARS:
            return None, _invalid_token("unknown")

        token: ApiToken | None = self.token_store.find_by_hash(hash_token(secret))
        if token is None:
            _ok, reason = check(
                None, required_scope="read", now=now, task_id=task_id, presented=True
            )
            return None, _invalid_token(reason)

        _ok, reason = check(
            token,
            required_scope="read",
            now=now,
            task_id=task_id,
            presented=True,
        )
        if reason == "ok":
            return token, None
        if reason == "task_mismatch":
            return token, _error(
                403,
                "task_mismatch",
                "token is bound to a different task",
                reason="task_mismatch",
            )
        if reason == "insufficient_scope":
            return token, _error(
                403,
                "insufficient_scope",
                "token scope is not readable",
                reason="insufficient_scope",
                extra={"required_scope": "read", "token_scope": token.scope},
            )
        return token, _invalid_token(reason)

    # ---------------------------------------------------------------------- reads

    def _read_whoami(
        self, query: Mapping[str, list[str]], params: dict, token: ApiToken, body: dict
    ) -> _Response:
        """Scope, masked database path, version and counts.

        op mapping: ``stats`` (``ops/library.py``) returns sources/documents/deleted_documents/
        chunks/embeddings plus db_path, db_bytes, vectors and model_id.  There is no version
        operation, so the API/app versions are supplied here.  The token is already checked.
        """
        del query, params, body
        stats = _as_dict(self._dispatch("stats", {}))
        db_path = stats.get("db_path") or getattr(self.service, "db_path", None)
        counts = {
            key: int(stats.get(key) or 0)
            for key in (
                "sources",
                "documents",
                "deleted_documents",
                "chunks",
                "embeddings",
            )
        }
        return _Response(
            200,
            {
                "scope": token.scope,
                "token": token.public_dict(),
                "version": API_VERSION,
                "api_version": API_VERSION,
                "app_version": _app_version(),
                "instance": self.instance,
                "db": {
                    "path": _mask_path(db_path),
                    "bytes": int(stats.get("db_bytes") or 0),
                },
                "counts": counts,
                "model": {
                    "id": stats.get("model_id"),
                    "vectors": bool(stats.get("vectors")),
                },
                "capabilities": {
                    "read": True,
                    # Phase 2: annotation writes will be accepted here; content edits are always
                    # proposals and never a direct write at any scope.
                    "annotate": False,
                    "content": "proposals_only",
                },
                "writes": {
                    "annotations": "arrive in the next phase",
                    "content": "proposals only (review gate)",
                },
            },
        )

    def _read_implementation(
        self, query: Mapping[str, list[str]], params: dict, token: ApiToken, body: dict
    ) -> _Response:
        """The factual implementation report: capabilities, measurements, limitations, unknowns.

        The static half lives in :mod:`knowledge_base.implementation` (so a test can assert what it
        claims without an HTTP request); this handler adds the two things only the live server
        knows: the route rows generated from :data:`ROUTES`, and the optional library counts from
        the ``stats`` operation.  A failing/absent ``stats`` is rendered as ``status: unknown``
        rather than a 500: the report is still useful without it, and a zero would read as an
        empty library.
        """
        del query, params, token, body
        live: dict | None = None
        try:
            stats = _as_dict(self._dispatch("stats", {}))
            live = {
                "counts": {
                    key: int(stats.get(key) or 0)
                    for key in (
                        "sources",
                        "documents",
                        "deleted_documents",
                        "chunks",
                        "embeddings",
                    )
                },
                "model": {
                    "id": stats.get("model_id"),
                    "vectors": bool(stats.get("vectors")),
                },
                "db_bytes": int(stats.get("db_bytes") or 0),
            }
        except Exception:  # noqa: BLE001 - unknown is a valid answer, a 500 is not
            logger.debug("implementation: stats unavailable", exc_info=True)
            live = None
        return _Response(
            200,
            build_implementation(
                schema_version=SCHEMA_VERSION,
                endpoints=[_route_row(route) for route in ROUTES],
                live=live,
            ),
        )

    def _read_contract(
        self, query: Mapping[str, list[str]], params: dict, token: ApiToken, body: dict
    ) -> _Response:
        """The self-description: what this service is and how to call it.

        No operation is dispatched and no database row is read: the prose and the route list are
        static, and the only live values are the bound URL, this instance's id and the discovery
        path.  ``?format=markdown`` returns the same contract rendered as text, with the same
        ``text/markdown`` content type - useful for a human and for a model that reads prose better
        than JSON.  Authentication and the ``read`` scope are enforced by the shared request path.
        """
        del params, token, body
        contract = build_contract(
            url=self._url or "",
            discovery_file=str(self.discovery_path),
            instance=self.instance,
        )
        requested = _param(query, "format", "json").lower()
        if requested in ("", "json"):
            return _Response(200, contract)
        if requested in ("markdown", "md", "text"):
            return _Response(
                200,
                contract_markdown(contract),
                content_type="text/markdown; charset=utf-8",
            )
        raise HttpError(400, "invalid_parameter", "format must be json or markdown")

    def _read_openapi(
        self, query: Mapping[str, list[str]], params: dict, token: ApiToken, body: dict
    ) -> _Response:
        """The same route table as OpenAPI 3.1, for clients that bring their own tool schema.

        Generated from ``ROUTES`` / ``_ENDPOINT_SPECS`` at request time, so it describes this
        server's live URLs and cannot drift from ``/v1/contract``.  It reads no database rows and
        needs only the ``read`` scope enforced by the shared request path.
        """
        del query, params, token, body
        return _Response(200, build_openapi(url=self._url or "", instance=self.instance))

    def _read_taxonomy(
        self, query: Mapping[str, list[str]], params: dict, token: ApiToken, body: dict
    ) -> _Response:
        """The collection tree with description, seed counts and per-category counts.

        op mapping: ``list_collections`` (``ops/library.py``) supplies id/parent_id/name/kind/rule/
        sort_order/doc_count; ``seed_counts`` (``ops/analysis.py``) supplies sample and description
        counts; ``list_seeds`` (same module) supplies the description text and sample seed texts.
        The tree is assembled here because no operation returns the hierarchy as a tree.
        """
        del params, token, body
        limit = _clamp_int(
            _param(query, "limit", str(MAX_TAXONOMY_LIMIT)),
            default=MAX_TAXONOMY_LIMIT,
            minimum=1,
            maximum=MAX_TAXONOMY_LIMIT,
            name="limit",
        )
        rows = _as_list(self._dispatch("list_collections", {}))[:limit]
        seed_counts = _as_dict(self._dispatch("seed_counts", {}))
        seed_map = _as_dict(seed_counts.get("seeds"))
        description_map = _as_dict(seed_counts.get("descriptions"))

        nodes: dict[int, dict] = {}
        order: list[int] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            try:
                collection_id = int(row.get("id"))
            except (TypeError, ValueError):
                continue
            parent_raw = row.get("parent_id")
            try:
                parent_id = (
                    int(parent_raw) if parent_raw not in (None, 0, "", "0") else None
                )
            except (TypeError, ValueError):
                parent_id = None
            node = {
                "id": collection_id,
                "parent_id": parent_id,
                "name": _safe_text(row.get("name"), 200),
                "kind": str(row.get("kind") or ""),
                "rule": _safe_text(row.get("rule"), 300),
                "sort_order": row.get("sort_order"),
                "doc_count": int(row.get("doc_count") or 0),
                "description": None,
                "seed_count": int(seed_map.get(str(collection_id)) or 0),
                "description_count": int(description_map.get(str(collection_id)) or 0),
                "seeds": [],
                "children": [],
            }
            nodes[collection_id] = node
            order.append(collection_id)

        for collection_id in order:
            node = nodes[collection_id]
            if not node["seed_count"] and not node["description_count"]:
                continue
            reply = _as_dict(
                self._dispatch("list_seeds", {"collection_id": collection_id})
            )
            seeds = _as_list(reply.get("seeds"))
            node["description"] = next(
                (
                    _safe_text(seed.get("text"), MAX_TEXT_CHARS)
                    for seed in seeds
                    if isinstance(seed, dict) and str(seed.get("kind")) == "description"
                ),
                None,
            )
            node["seeds"] = [
                {
                    "id": seed.get("id"),
                    "text": _safe_text(seed.get("text"), MAX_SEED_TEXT_CHARS),
                    "kind": str(seed.get("kind") or ""),
                    "created_at": seed.get("created_at"),
                }
                for seed in seeds[:MAX_SEEDS_PER_COLLECTION]
                if isinstance(seed, dict) and str(seed.get("kind")) != "description"
            ]

        # A corrupt parent cycle would otherwise produce a forest with no roots.  Detect and treat
        # the cycle members as roots rather than recursing forever.
        def _in_cycle(start: int) -> bool:
            seen: set[int] = set()
            current: int | None = start
            while current is not None:
                if current in seen:
                    return True
                seen.add(current)
                parent = nodes[current]["parent_id"]
                current = parent if parent in nodes else None
            return False

        roots: list[dict] = []
        for collection_id in order:
            node = nodes[collection_id]
            parent = node["parent_id"]
            if parent in nodes and parent != collection_id and not _in_cycle(collection_id):
                nodes[parent]["children"].append(node)
            else:
                roots.append(node)

        def _sort_key(node: dict) -> tuple:
            return (
                node.get("sort_order") if isinstance(node.get("sort_order"), int) else 0,
                str(node.get("name") or ""),
            )

        for node in nodes.values():
            node["children"].sort(key=_sort_key)
        roots.sort(key=_sort_key)
        return _Response(
            200,
            {"collections": roots, "count": len(nodes), "limit": limit},
        )

    def _read_vocabulary(
        self, query: Mapping[str, list[str]], params: dict, token: ApiToken, body: dict
    ) -> _Response:
        """Used tags/keywords with frequencies plus entity/label values and samples.

        op mapping: ``browse_tags`` (``ops/browse.py``) gives front-matter tags with document
        counts.  ``list_facets`` (``ops/analysis.py``) without a dimension gives the dimension
        summary, and with ``{"dimension": name}`` gives that dimension's values with document
        counts.  Values are counted in *documents*, matching what the operation returns; the field
        is named ``count`` on the wire.
        """
        del params, token, body
        # ``top`` was the original name; ``limit`` is the uniform one. Both work, limit wins when
        # both are present, and the reply keeps ``top`` so existing clients do not break.
        top = _clamp_int(
            _param(query, "limit") or _param(query, "top", "60"),
            default=60,
            minimum=1,
            maximum=MAX_TOP,
            name="limit",
        )
        tags = [
            {
                "value": _safe_text(item.get("tag"), 100),
                "count": int(item.get("count") or 0),
            }
            for item in _as_list(self._dispatch("browse_tags", {}))[:top]
            if isinstance(item, dict)
        ]
        dimensions_reply = _as_dict(self._dispatch("list_facets", {}))
        dimensions_summary = _as_list(dimensions_reply.get("dimensions"))

        keywords: list[dict] = []
        entities: list[dict] = []
        labels: list[dict] = []
        dimensions: list[dict] = []
        for summary in dimensions_summary[:MAX_VOCAB_DIMENSIONS]:
            if not isinstance(summary, dict):
                continue
            name = str(summary.get("dimension") or "").strip()
            if not name:
                continue
            values_reply = _as_dict(
                self._dispatch("list_facets", {"dimension": name})
            )
            values = [
                {
                    "value": _safe_text(item.get("value"), 200),
                    "count": int(item.get("documents") or 0),
                }
                for item in _as_list(values_reply.get("values"))[:top]
                if isinstance(item, dict)
            ]
            dimensions.append(
                {
                    "dimension": name,
                    "documents": int(summary.get("documents") or 0),
                    "distinct_values": int(summary.get("values") or 0),
                    "values": values,
                    "sample_values": [item["value"] for item in values[:3]],
                }
            )
            if name == "keyword":
                keywords = values
            elif name == "entity":
                entities = values
            elif name == "label":
                labels = values

        return _Response(
            200,
            {
                "top": top,
                "tags": tags,
                "keywords": keywords,
                "entities": entities,
                "labels": labels,
                "dimensions": dimensions,
            },
        )

    def _read_documents(
        self, query: Mapping[str, list[str]], params: dict, token: ApiToken, body: dict
    ) -> _Response:
        """Browse documents, optionally filtered by a title/path substring and mtime.

        op mapping: ``browse_documents`` (``ops/browse.py``) returns id/abs_path/rel_path/title/
        size/mtime_ns/chunk_count/tags.  It has no ``query`` or ``since`` argument, so this endpoint
        applies both in the server over a bounded page; that is a filter, not a second query path.
        The operation reply has **no summary and no heading skeleton** - no registered operation
        exposes chunks for a list of documents - so those fields are empty and named in
        ``unsupported`` rather than invented here.  ``abs_path`` is omitted on purpose.
        """
        del params, token, body
        limit = _clamp_int(
            _param(query, "limit", "50"),
            default=50,
            minimum=1,
            maximum=MAX_DOCUMENT_LIMIT,
            name="limit",
        )
        search_text = _param(query, "query")[:MAX_QUERY_CHARS]
        since_ns = _parse_since(_param(query, "since"))
        page_limit = min(MAX_DOCUMENT_SCAN, max(limit * 5, 100))

        reply = _as_dict(
            self._dispatch(
                "browse_documents",
                {"limit": page_limit, "sort": "mtime"},
            )
        )
        documents: list[dict] = []
        for row in _as_list(reply.get("documents")):
            if not isinstance(row, dict):
                continue
            title = str(row.get("title") or "")
            rel_path = str(row.get("rel_path") or "")
            haystack = f"{title}\n{rel_path}".casefold()
            if search_text and search_text.casefold() not in haystack:
                continue
            mtime_ns = int(row.get("mtime_ns") or 0)
            if since_ns is not None and mtime_ns < since_ns:
                continue
            documents.append(
                {
                    "id": row.get("id"),
                    "title": title,
                    "rel_path": rel_path,
                    "mtime": _mtime_iso(mtime_ns),
                    "mtime_ns": mtime_ns,
                    "size": int(row.get("size") or 0),
                    "chunk_count": int(row.get("chunk_count") or 0),
                    "tags": list(row.get("tags") or []),
                    # Promised by the endpoint but unavailable from the existing operation.
                    "summary": None,
                    "headings": [],
                }
            )
            if len(documents) >= limit:
                break
        return _Response(
            200,
            {
                "documents": documents,
                "count": len(documents),
                "limit": limit,
                "query": search_text,
                "scanned": len(_as_list(reply.get("documents"))),
                "unsupported": ["summary", "headings"],
            },
        )

    def _read_document_detail(
        self, query: Mapping[str, list[str]], params: dict, token: ApiToken, body: dict
    ) -> _Response:
        """Metadata, facets, current labels and whatever chunk data the operations expose.

        op mapping: ``document_detail`` (``ops/library.py``) gives id/abs_path/rel_path/title/
        status/size/chunk_count/locked_count/tags/collections - but **no mtime and no chunks**.
        ``document_facets`` (``ops/analysis.py``) gives facets with chunk_id/ordinal/heading_path
        and the filing verdict.  ``list_collections`` maps collection ids to names for the current
        labels.  No registered operation lists all chunks of one document, so ``chunks`` is empty
        and ``chunks_available`` is false; adding ``chunks_for_document`` as an operation is the
        clean wiring step, not a second query path inside the server.
        """
        del query, token, body
        document_id = _parse_document_id(params.get("document_id"))
        detail = self._document_detail(document_id)
        facets_reply = _as_dict(
            self._dispatch("document_facets", {"document_id": document_id})
        )
        collections_by_id = {
            int(row.get("id")): str(row.get("name") or "")
            for row in _as_list(self._dispatch("list_collections", {}))
            if isinstance(row, dict) and row.get("id") is not None
        }
        raw_collections = _as_list(detail.get("collections"))
        labels: list[dict] = []
        for item in raw_collections:
            if isinstance(item, dict):
                labels.append(
                    {
                        "id": item.get("id"),
                        "name": str(item.get("name") or ""),
                    }
                )
                continue
            try:
                collection_id = int(item)
            except (TypeError, ValueError):
                continue
            labels.append(
                {
                    "id": collection_id,
                    "name": collections_by_id.get(collection_id, ""),
                }
            )

        facets = [
            {
                "dimension": str(item.get("dimension") or ""),
                "value": _safe_text(item.get("value"), MAX_TEXT_CHARS),
                "score": float(item.get("score") or 0.0),
                "chunk_id": item.get("chunk_id"),
                "ordinal": item.get("ordinal"),
                "heading_path": str(item.get("heading_path") or ""),
            }
            for item in _as_list(facets_reply.get("facets"))
            if isinstance(item, dict)
        ]
        payload = {
            "id": detail.get("id"),
            "title": str(detail.get("title") or ""),
            "rel_path": str(detail.get("rel_path") or ""),
            "status": str(detail.get("status") or ""),
            "size": int(detail.get("size") or 0),
            "chunk_count": int(detail.get("chunk_count") or 0),
            "locked_count": int(detail.get("locked_count") or 0),
            "tags": list(detail.get("tags") or []),
            "labels": labels,
            "mtime": None,
            "chunks": [],
            "chunks_available": False,
            "facets": facets,
            "filing": _as_dict(facets_reply.get("filing")),
            "unsupported": ["mtime", "chunks"],
        }
        return _Response(200, payload)

    def _read_related(
        self, query: Mapping[str, list[str]], params: dict, token: ApiToken, body: dict
    ) -> _Response:
        """Documents similar to one document.

        There is **no document-to-document similarity operation** in the registry.  The closest
        existing primitive is ``search`` (``ops/browse.py``), so this endpoint searches with the
        document's title (falling back to its filename), excludes the document itself, and
        de-duplicates by document id.  That is an honest approximation, not a dedicated relation
        index; see the ``method`` field in the reply and the report.
        """
        del token, body
        document_id = _parse_document_id(params.get("document_id"))
        k = _clamp_int(
            _param(query, "k", "5"),
            default=5,
            minimum=1,
            maximum=MAX_RELATED,
            name="k",
        )
        detail = self._document_detail(document_id)
        title = str(detail.get("title") or "").strip()
        rel_path = str(detail.get("rel_path") or "").strip()
        search_text = title or Path(rel_path).stem or f"document {document_id}"
        reply = _as_dict(
            self._dispatch(
                "search",
                {
                    "query": search_text[:MAX_QUERY_CHARS],
                    "mode": "hybrid",
                    "limit": min(MAX_SEARCH_LIMIT, max(k * 4, 10)),
                },
            )
        )
        related: list[dict] = []
        seen: set[int] = set()
        for hit in _as_list(reply.get("hits")):
            if not isinstance(hit, dict):
                continue
            try:
                candidate_id = int(hit.get("doc_id"))
            except (TypeError, ValueError):
                continue
            if candidate_id == document_id or candidate_id in seen:
                continue
            seen.add(candidate_id)
            related.append(
                {
                    "id": candidate_id,
                    "title": str(hit.get("title") or ""),
                    "rel_path": str(hit.get("rel_path") or ""),
                    "chunk_id": hit.get("chunk_id"),
                    "heading_path": str(hit.get("heading_path") or ""),
                    "score": hit.get("score"),
                }
            )
            if len(related) >= k:
                break
        return _Response(
            200,
            {
                "document_id": document_id,
                "k": k,
                "related": related,
                "method": "search_title",
                "notes": [
                    "no document-to-document similarity operation exists; "
                    "related documents come from a title search"
                ],
            },
        )

    def _read_search(
        self, query: Mapping[str, list[str]], params: dict, token: ApiToken, body: dict
    ) -> _Response:
        """Retrieval over chunks with chunk ids.

        op mapping: ``search`` (``ops/browse.py``) returns query/mode/elapsed_ms/errors/hits, and
        each hit already carries chunk_id/doc_id/title/rel_path/heading_path/score/origin/snippet/
        start_line/end_line.  Bodies are truncated to an excerpt; full chunk text stays out of the
        HTTP payload.  Invalid modes are rejected before dispatch.
        """
        del params, token, body
        search_text = _param(query, "q") or _param(query, "query")
        if not search_text:
            raise HttpError(400, "invalid_parameter", "q is required")
        search_text = search_text[:MAX_QUERY_CHARS]
        mode = _param(query, "mode", "hybrid").lower()
        if mode not in ("hybrid", "fts", "vector"):
            raise HttpError(
                400, "invalid_parameter", "mode must be hybrid, fts or vector"
            )
        limit = _clamp_int(
            _param(query, "limit", "20"),
            default=20,
            minimum=1,
            maximum=MAX_SEARCH_LIMIT,
            name="limit",
        )
        reply = _as_dict(
            self._dispatch(
                "search", {"query": search_text, "mode": mode, "limit": limit}
            )
        )
        hits = []
        for hit in _as_list(reply.get("hits")):
            if not isinstance(hit, dict):
                continue
            excerpt = _safe_text(
                hit.get("snippet") or hit.get("body"), MAX_EXCERPT_CHARS
            )
            hits.append(
                {
                    "chunk_id": hit.get("chunk_id"),
                    "document_id": hit.get("doc_id"),
                    "title": str(hit.get("title") or ""),
                    "rel_path": str(hit.get("rel_path") or ""),
                    "heading_path": str(hit.get("heading_path") or ""),
                    "score": hit.get("score"),
                    "origin": hit.get("origin"),
                    "excerpt": excerpt,
                    "start_line": hit.get("start_line"),
                    "end_line": hit.get("end_line"),
                }
            )
        return _Response(
            200,
            {
                "query": str(reply.get("query") or search_text),
                "mode": str(reply.get("mode") or mode),
                "elapsed_ms": reply.get("elapsed_ms"),
                "errors": _as_list(reply.get("errors"))[:10],
                "hits": hits,
                "count": len(hits),
                "limit": limit,
            },
        )

    def _read_answer(
        self, query: Mapping[str, list[str]], params: dict, token: ApiToken, body: dict
    ) -> _Response:
        """The shortest path from a question to quotable context: search plus a best hit.

        A composition, not a second index: it calls ``_read_search`` with a smaller default limit
        and adds ``best`` (the first hit) and a ``next`` hint.  The excerpt is still the retrieval
        snippet, so citing it cannot invent text, and ``document_id`` / ``chunk_id`` are the ids to
        quote.  Agents that only want "where is this answered" stop here instead of walking
        documents -> detail first.
        """
        del params
        limit = _clamp_int(
            _param(query, "limit", "3"),
            default=3,
            minimum=1,
            maximum=MAX_SEARCH_LIMIT,
            name="limit",
        )
        merged = {key: list(value) for key, value in query.items()}
        merged["limit"] = [str(limit)]
        data = _as_dict(self._read_search(merged, {}, token, body).payload)
        # Sliced here as well as in the operation: the endpoint promises ``limit`` hits, and an
        # operation that returns more must not turn the answer into a dump.
        hits = _as_list(data.get("hits"))[:limit]
        best = dict(hits[0]) if hits and isinstance(hits[0], dict) else None
        document_id = best.get("document_id") if best else None
        next_hint = (
            f"需要完整小节时 GET /v1/documents/{document_id}；引用时带上 document_id 与 chunk_id。"
            if best
            else "没有命中：换关键词，或改用 mode=vector 让语义检索兜底。"
        )
        return _Response(
            200,
            {
                "query": data.get("query"),
                "mode": data.get("mode"),
                "elapsed_ms": data.get("elapsed_ms"),
                "count": len(hits),
                "best": best,
                "hits": hits,
                "next": next_hint,
            },
        )

    def _read_facets(
        self, query: Mapping[str, list[str]], params: dict, token: ApiToken, body: dict
    ) -> _Response:
        """Facet dimensions, or the values of one dimension with document counts.

        op mapping: ``list_facets`` (``ops/analysis.py``).  Without ``dimension`` its reply has
        ``dimensions`` as ``{dimension, values, documents}``; with a dimension it adds ``values`` as
        ``{value, documents}``.  The wire names are ``distinct_values`` and ``count`` so they are
        not confused with a list of value strings.
        """
        del params, token, body
        dimension = _param(query, "dimension")
        limit = _clamp_int(
            _param(query, "limit", str(MAX_FACET_LIMIT)),
            default=MAX_FACET_LIMIT,
            minimum=1,
            maximum=MAX_FACET_LIMIT,
            name="limit",
        )
        payload = {"dimension": dimension} if dimension else {}
        reply = _as_dict(self._dispatch("list_facets", payload))
        dimensions = [
            {
                "dimension": str(item.get("dimension") or ""),
                "distinct_values": int(item.get("values") or 0),
                "documents": int(item.get("documents") or 0),
            }
            for item in _as_list(reply.get("dimensions"))[:limit]
            if isinstance(item, dict)
        ]
        values = [
            {
                "value": _safe_text(item.get("value"), 200),
                "count": int(item.get("documents") or 0),
            }
            for item in _as_list(reply.get("values"))[:limit]
            if isinstance(item, dict)
        ]
        return _Response(
            200,
            {
                "dimension": dimension or None,
                "dimensions": dimensions,
                "values": values,
                "limit": limit,
            },
        )

    def _read_suggestions(
        self, query: Mapping[str, list[str]], params: dict, token: ApiToken, body: dict
    ) -> _Response:
        """List optimisation suggestions by status.

        op mapping: ``optimization_suggestions`` (``ops/optimization.py``).  ``pending`` and
        ``rejected`` are read from the staging table (no live row exists for either), ``accepted``
        and ``implemented`` from ``optimization_suggestions``.  ``all`` merges the two sources;
        each item names its ``staged_id`` or ``live_id`` so a client knows which row it holds.
        """
        del params, token, body
        status = _param(query, "status", "pending").strip().lower()
        if status not in ("pending", "accepted", "rejected", "implemented", "all"):
            raise HttpError(
                400,
                "invalid_parameter",
                "status must be pending, accepted, rejected, implemented or all",
            )
        reply = _as_dict(self._dispatch("optimization_suggestions", {"status": status}))
        return _Response(
            200,
            {
                "status": status,
                "count": int(reply.get("count") or 0),
                "counts": _as_dict(reply.get("counts")),
                "suggestions": _as_list(reply.get("suggestions")),
                "severities": _as_list(reply.get("severities")),
                "statuses": _as_list(reply.get("statuses")),
            },
        )

    def _write_suggestion(
        self, query: Mapping[str, list[str]], params: dict, token: ApiToken, body: dict
    ) -> _Response:
        """Stage one optimisation suggestion. **No live row is written here.**

        op mapping: ``submit_optimization_suggestion`` (``ops/optimization.py``), which creates the
        staged row and its batch; acceptance is a separate, user-driven step.  Validation happens
        before dispatch so a missing/oversized field is a 400 with the field's name, not a 500 from
        inside an operation.  201 means "a new staged item was created"; 200 means the same
        suggestion was already staged, or was rejected earlier and is remembered (``remembered``).
        """
        del query, params, token
        area = str(body.get("area") or "").strip()
        title = str(body.get("title") or "").strip()
        if not area:
            raise HttpError(400, "invalid_parameter", "area is required")
        if not title:
            raise HttpError(400, "invalid_parameter", "title is required")
        severity = str(body.get("severity") or "medium").strip().lower()
        if severity not in SUGGESTION_SEVERITIES:
            raise HttpError(
                400, "invalid_parameter", "severity must be low, medium or high"
            )
        limits = {
            "area": MAX_SUGGESTION_AREA_CHARS,
            "title": MAX_SUGGESTION_TITLE_CHARS,
            "detail": MAX_SUGGESTION_TEXT_CHARS,
            "evidence": MAX_SUGGESTION_TEXT_CHARS,
            "expected_effect": MAX_SUGGESTION_TEXT_CHARS,
        }
        for field, limit in limits.items():
            value = body.get(field)
            if value is None:
                continue
            if not isinstance(value, str):
                raise HttpError(400, "invalid_parameter", f"{field} must be a string")
            if len(value) > limit:
                raise HttpError(
                    400,
                    "invalid_parameter",
                    f"{field} exceeds {limit} characters",
                )
        reply = _as_dict(
            self._dispatch(
                "submit_optimization_suggestion",
                {
                    "area": area,
                    "title": title,
                    "detail": body.get("detail") or "",
                    "evidence": body.get("evidence") or "",
                    "severity": severity,
                    "expected_effect": body.get("expected_effect") or "",
                },
            )
        )
        staged = bool(reply.get("staged"))
        return _Response(
            201 if staged else 200,
            {
                "staged": staged,
                "result": str(reply.get("result") or ""),
                "state": "pending",
                "suggestion": reply.get("suggestion"),
                "counts": _as_dict(reply.get("counts")),
                "review": (
                    "先进「待审核变更」/「优化建议」；用户接受后才写入 optimization_suggestions，"
                    "拒绝会被记住且同一建议不再被提议。"
                ),
            },
        )

    def _write_annotations(
        self, query: Mapping[str, list[str]], params: dict, token: ApiToken, body: dict
    ) -> _Response:
        """The phase-2 seam: annotation writes are not accepted yet.

        No operation is called.  The endpoint exists now so authentication, scope enforcement and
        the 501 contract are testable before the write path lands; phase 2 will map it to the
        staging operations in ``ops/staging.py`` (``staged_changes`` and its accept/reject
        siblings), preserving the review gate.
        """
        del query, body
        extra: dict[str, object] = {"phase": "next", "accepted": False}
        raw_id = params.get("document_id")
        if raw_id is not None:
            extra["document_id"] = _parse_document_id(raw_id)
        return _error(
            501,
            "not_implemented",
            "annotations arrive in the next phase",
            extra=extra,
        )


# --------------------------------------------------------------------------- HTTP handler


class _ThreadingServer(ThreadingHTTPServer):
    """Thread-per-connection server with explicit daemon/close behaviour."""

    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 16


class _ApiRequestHandler(BaseHTTPRequestHandler):
    """Translate one HTTP request into an ``ApiServer._handle_request`` call."""

    api: ApiServer
    protocol_version = "HTTP/1.1"
    server_version = f"KnowledgeBaseAPI/{API_VERSION}"
    sys_version = ""
    timeout = SOCKET_TIMEOUT_SECONDS

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - stdlib signature
        logger.debug("%s - %s", self.address_string(), format % args)

    def do_GET(self) -> None:  # noqa: N802 - stdlib naming
        self._handle("GET")

    def do_HEAD(self) -> None:  # noqa: N802
        self._handle("HEAD")

    def do_POST(self) -> None:  # noqa: N802
        self._handle("POST")

    def do_PUT(self) -> None:  # noqa: N802
        self._handle("PUT")

    def do_PATCH(self) -> None:  # noqa: N802
        self._handle("PATCH")

    def do_DELETE(self) -> None:  # noqa: N802
        self._handle("DELETE")

    def do_OPTIONS(self) -> None:  # noqa: N802
        self._handle("OPTIONS")

    # ----------------------------------------------------------------- internals

    def _read_body(self) -> bytes:
        raw_length = self.headers.get("Content-Length")
        if not raw_length:
            return b""
        try:
            length = int(raw_length)
        except (TypeError, ValueError) as exc:
            raise HttpError(
                400, "invalid_content_length", "Content-Length must be an integer"
            ) from exc
        if length < 0:
            raise HttpError(400, "invalid_content_length", "Content-Length must be positive")
        if length > MAX_BODY_BYTES:
            raise HttpError(
                413,
                "request_too_large",
                f"request body exceeds {MAX_BODY_BYTES} bytes",
            )
        if not length:
            return b""
        return self.rfile.read(length)

    def _encode(
        self,
        payload: object,
        content_type: str = "application/json; charset=utf-8",
    ) -> bytes:
        """Serialise and enforce the response byte budget.

        A Markdown body is already text: JSON-encoding it would wrap the whole document in quotes.
        The byte budget is the same, but the last-resort list trimming in :func:`_trim_to_budget`
        does not apply, so an oversized document is cut at a UTF-8 boundary and says so.
        """
        if content_type.startswith("text/markdown"):
            data = str(payload or "").encode("utf-8")
            if len(data) <= MAX_RESPONSE_BYTES:
                return data
            cut = data[:MAX_RESPONSE_BYTES].decode("utf-8", "ignore").encode("utf-8")
            note = "\n\n（响应超过字节上限，已截断；请改用 format=json 或缩小查询。）\n"
            return cut + note.encode("utf-8")
        data = json.dumps(
            payload, ensure_ascii=False, separators=(",", ":"), default=str
        ).encode("utf-8")
        if len(data) <= MAX_RESPONSE_BYTES:
            return data
        trimmed = _trim_to_budget(payload, MAX_RESPONSE_BYTES)
        return json.dumps(
            trimmed, ensure_ascii=False, separators=(",", ":"), default=str
        ).encode("utf-8")

    def _send(self, response: _Response, body: bytes, *, head_only: bool = False) -> None:
        self.send_response(response.status)
        self.send_header("Content-Type", response.content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        for key, value in response.headers.items():
            if str(key).lower() == "content-type":
                continue  # already sent above; never emit the header twice
            self.send_header(str(key), str(value))
        self.end_headers()
        self.close_connection = True
        if not head_only:
            self.wfile.write(body)
            self.wfile.flush()

    def _handle(self, method: str) -> None:
        started = time.monotonic()
        path = unquote(urlsplit(self.path).path) or "/"
        endpoint = path
        token: ApiToken | None = None
        response = _error(500, "internal_error", "internal server error")
        body = b""
        try:
            request_body = (
                self._read_body() if method in ("POST", "PUT", "PATCH") else b""
            )
            response, endpoint, token = self.api._handle_request(
                method, self.path, self.headers, request_body
            )
            body = self._encode(response.payload, response.content_type)
        except HttpError as exc:
            response = exc.to_response()
            body = self._encode(response.payload, response.content_type)
        except Exception as exc:  # noqa: BLE001 - never leak a traceback to the client
            logger.exception("unhandled API error on %s %s", method, path)
            response = _error(
                500,
                "internal_error",
                "internal server error",
                extra={"type": type(exc).__name__},
            )
            body = self._encode(response.payload, response.content_type)
        # Record the call *before* the response body becomes visible. In a ``finally`` the client
        # could read the completed response and check the audit hook before this thread was
        # scheduled again - a real race on a slow (2-core) runner, and the reason a test could see
        # only one record for two calls. A disconnect during the write still keeps the record: it
        # describes the attempt and the status it was answering with.
        self.api._record_audit(
            started, endpoint, method, response.status, token, len(body)
        )
        try:
            self._send(response, body, head_only=(method == "HEAD"))
        except (BrokenPipeError, ConnectionResetError, OSError):
            logger.debug("client disconnected before the response was sent")


def _iter_lists(value: object):
    """Yield every list reachable in a JSON-like value (used only by the size guard)."""
    if isinstance(value, list):
        yield value
        for item in value:
            yield from _iter_lists(item)
    elif isinstance(value, dict):
        for item in value.values():
            yield from _iter_lists(item)


def _trim_to_budget(payload: object, budget: int) -> object:
    """Last-resort guard: shrink lists and long strings until the serialised size fits.

    Endpoint-level caps normally keep a response well under the budget; this exists so a future
    endpoint or an unexpectedly large operation reply cannot turn into an unbounded write.  It is
    deliberately generic and lossy: the alternative is failing a read that has already succeeded.
    """
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)
    if len(data.encode("utf-8")) <= budget:
        return payload
    for _ in range(32):
        lists = [item for item in _iter_lists(payload) if len(item) > 1]
        if not lists:
            break
        largest = max(lists, key=len)
        del largest[len(largest) // 2 :]
        data = json.dumps(
            payload, ensure_ascii=False, separators=(",", ":"), default=str
        )
        if len(data.encode("utf-8")) <= budget:
            return payload

    # A list can contain one enormous string (a facet value or an error message).  Truncate text
    # progressively rather than returning a body that would be cut off mid-stream.
    for string_limit in (2000, 500, 200, 80):
        trimmed = _truncate_strings(payload, string_limit)
        data = json.dumps(
            trimmed, ensure_ascii=False, separators=(",", ":"), default=str
        )
        if len(data.encode("utf-8")) <= budget:
            return trimmed
    return {
        "error": {
            "code": "response_too_large",
            "message": "response exceeded the byte budget; narrow the query",
        },
        "truncated": True,
    }


def _truncate_strings(value: object, limit: int) -> object:
    """Recursively cap string values; used only by :func:`_trim_to_budget`."""
    if isinstance(value, str):
        return value[:limit]
    if isinstance(value, list):
        return [_truncate_strings(item, limit) for item in value]
    if isinstance(value, dict):
        return {key: _truncate_strings(item, limit) for key, item in value.items()}
    return value
