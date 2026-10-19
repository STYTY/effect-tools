"""Offline tests for the local HTTP API server.

The server is started for real on an ephemeral loopback port and driven over TCP with ``urllib``,
but the service behind it is a stub: no database, no model, no Qt.  The tests therefore prove the
HTTP/auth/dispatch seam itself, not the knowledge-base operations (those have their own tests).
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "knowledge_base"))

from knowledge_base.api_server import (  # noqa: E402
    API_VERSION,
    DISCOVERY_VERSION,
    ROUTES,
    ApiServer,
    read_discovery,
)
from knowledge_base.tokens import InMemoryTokenStore, hash_token  # noqa: E402

NOW = datetime.now(timezone.utc)
DB_PATH = r"C:\Users\home\AppData\Local\effect-tools\knowledge.db"


# --------------------------------------------------------------------------------- fake service


class FakeService:
    """A canned ``dispatch`` implementation recording every operation it is asked for."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.busy_ops: set[str] = set()
        self.crash_ops: set[str] = set()
        self.barrier: threading.Barrier | None = None
        self.db_path = DB_PATH

    def dispatch(self, op: str, payload: dict) -> object:
        recorded = dict(payload or {})
        self.calls.append((op, recorded))
        if op in self.busy_ops:
            raise RuntimeError("service is busy")
        if op in self.crash_ops:
            raise ZeroDivisionError("secret internals that must not reach the client")
        if self.barrier is not None and op == "stats":
            # If the HTTP server were single-threaded this would time out instead of releasing.
            self.barrier.wait(timeout=5)
        handler = getattr(self, f"_op_{op}", None)
        if handler is None:
            raise ValueError(f"unknown operation: {op}")
        return handler(recorded)

    # -- reads the server maps -------------------------------------------------

    def _op_stats(self, payload: dict) -> dict:
        del payload
        return {
            "sources": 1,
            "documents": 2,
            "deleted_documents": 0,
            "chunks": 12,
            "embeddings": 9,
            "db_path": DB_PATH,
            "db_bytes": 4096,
            "vectors": True,
            "model_id": "fake-model",
            "auto_analyze": True,
        }

    def _op_list_collections(self, payload: dict) -> list[dict]:
        del payload
        return [
            {
                "id": 1,
                "parent_id": None,
                "name": "运维",
                "kind": "manual",
                "rule": "",
                "sort_order": 0,
                "doc_count": 2,
            },
            {
                "id": 2,
                "parent_id": 1,
                "name": "回滚",
                "kind": "manual",
                "rule": "",
                "sort_order": 0,
                "doc_count": 1,
            },
        ]

    def _op_seed_counts(self, payload: dict) -> dict:
        del payload
        return {"seeds": {"1": 2, "2": 0}, "descriptions": {"1": 1, "2": 0}}

    def _op_list_seeds(self, payload: dict) -> dict:
        collection_id = int(payload.get("collection_id") or 0)
        if collection_id != 1:
            return {"collection_id": collection_id, "seeds": []}
        return {
            "collection_id": 1,
            "seeds": [
                {
                    "id": 1,
                    "text": "运维分类说明",
                    "kind": "description",
                    "kind_label": "分类说明",
                    "created_at": "2026-10-18T00:00:00+00:00",
                },
                {
                    "id": 2,
                    "text": "部署与回滚示例",
                    "kind": "sample",
                    "kind_label": "种子",
                    "created_at": "2026-10-18T00:00:00+00:00",
                },
            ],
        }

    def _op_browse_tags(self, payload: dict) -> list[dict]:
        del payload
        return [{"tag": "alpha", "count": 2}, {"tag": "beta", "count": 1}]

    def _op_list_facets(self, payload: dict) -> dict:
        dimension = str(payload.get("dimension") or "")
        dimensions = [
            {"dimension": "keyword", "values": 2, "documents": 2},
            {"dimension": "entity", "values": 1, "documents": 1},
            {"dimension": "topic", "values": 1, "documents": 2},
        ]
        if dimension:
            values = {
                "keyword": [
                    {"value": "deploy", "documents": 2},
                    {"value": "rollback", "documents": 1},
                ],
                "entity": [{"value": "effect-tools", "documents": 1}],
                "topic": [{"value": "回滚", "documents": 2}],
            }.get(dimension, [])
            return {"dimensions": dimensions, "values": values}
        return {"dimensions": dimensions}

    def _op_browse_documents(self, payload: dict) -> dict:
        del payload
        return {
            "documents": [
                {
                    "id": 1,
                    "abs_path": r"C:\notes\one.md",
                    "rel_path": "one.md",
                    "title": "Doc One",
                    "size": 100,
                    "mtime_ns": 1_700_000_000_000_000_000,
                    "chunk_count": 3,
                    "tags": ["alpha"],
                },
                {
                    "id": 2,
                    "abs_path": r"C:\notes\two.md",
                    "rel_path": "two.md",
                    "title": "Doc Two",
                    "size": 200,
                    "mtime_ns": 1_600_000_000_000_000_000,
                    "chunk_count": 2,
                    "tags": ["beta"],
                },
            ],
            "total": 2,
            "sort": "mtime",
            "scope": None,
        }

    def _op_document_detail(self, payload: dict) -> dict:
        document_id = int(payload.get("document_id") or 0)
        if document_id == 999:
            raise ValueError("document 999 not found")
        return {
            "id": document_id,
            "abs_path": rf"C:\notes\{document_id}.md",
            "rel_path": f"{document_id}.md",
            "title": "Doc One" if document_id == 1 else "Doc Two",
            "status": "active",
            "size": 100,
            "chunk_count": 3,
            "locked_count": 1,
            "tags": ["alpha"],
            "collections": [1],
        }

    def _op_document_facets(self, payload: dict) -> dict:
        del payload
        return {
            "facets": [
                {
                    "dimension": "topic",
                    "value": "deploy",
                    "score": 0.9,
                    "chunk_id": 10,
                    "ordinal": 1,
                    "heading_path": "Intro > Deploy",
                }
            ],
            "filing": {
                "state": "suggested",
                "collection_id": 1,
                "collection_name": "运维",
                "score": 0.8,
                "method": "prototype",
            },
        }

    def _op_search(self, payload: dict) -> dict:
        query = str(payload.get("query") or "")
        return {
            "query": query,
            "mode": str(payload.get("mode") or "hybrid"),
            "elapsed_ms": 1.5,
            "errors": [],
            "hits": [
                {
                    "chunk_id": 10,
                    "doc_id": 1,
                    "abs_path": r"C:\notes\one.md",
                    "rel_path": "one.md",
                    "title": "Doc One",
                    "heading_path": "Intro > Deploy",
                    "body": "x" * 2000,
                    "start_line": 1,
                    "end_line": 4,
                    "score": 0.9,
                    "origin": "fts",
                    "snippet": "deploy " + "y" * 2000,
                    "spans": [],
                    "heading_spans": [],
                },
                {
                    "chunk_id": 11,
                    "doc_id": 2,
                    "abs_path": r"C:\notes\two.md",
                    "rel_path": "two.md",
                    "title": "Doc Two",
                    "heading_path": "Rollback",
                    "body": "z" * 2000,
                    "start_line": 5,
                    "end_line": 8,
                    "score": 0.8,
                    "origin": "vector",
                    "snippet": "rollback " + "z" * 2000,
                    "spans": [],
                    "heading_spans": [],
                },
                {
                    "chunk_id": 12,
                    "doc_id": 2,
                    "abs_path": r"C:\notes\two.md",
                    "rel_path": "two.md",
                    "title": "Doc Two",
                    "heading_path": "Rollback",
                    "body": "second chunk",
                    "start_line": 9,
                    "end_line": 12,
                    "score": 0.7,
                    "origin": "fts",
                    "snippet": "rollback again",
                    "spans": [],
                    "heading_spans": [],
                },
            ],
        }


# ---------------------------------------------------------------------------------- fixtures


@pytest.fixture
def api(tmp_path: Path):
    fake = FakeService()
    store = InMemoryTokenStore()
    records: list[dict] = []
    discovery = tmp_path / "api.json"
    server = ApiServer(
        fake,
        store,
        discovery_path=discovery,
        audit=records.append,
    )
    url = server.start()
    context = SimpleNamespace(
        server=server,
        fake=fake,
        store=store,
        records=records,
        discovery=discovery,
        url=url,
    )
    try:
        yield context
    finally:
        server.stop()


def issue(
    store: InMemoryTokenStore,
    *,
    scope: str = "content",
    validity: str = "1h",
    now: datetime | None = None,
    name: str = "test",
) -> tuple[object, str]:
    return store.create(name, scope=scope, validity=validity, now=now)


def header(headers, name: str) -> str | None:
    for key, value in headers.items():
        if key.lower() == name.lower():
            return value
    return None


def call(
    url: str,
    path: str = "/v1/whoami",
    *,
    method: str = "GET",
    token: str | None = None,
    body: object | None = None,
    timeout: float = 5.0,
) -> tuple[int, dict, dict | None, str]:
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
    request = Request(url + path, data=data, method=method)
    if token is not None:
        request.add_header("Authorization", f"Bearer {token}")
    if data is not None:
        request.add_header("Content-Type", "application/json")
    try:
        with urlopen(request, timeout=timeout) as response:
            raw = response.read()
            status = response.status
            headers = dict(response.headers)
    except HTTPError as exc:
        raw = exc.read()
        status = exc.code
        headers = dict(exc.headers)
    text = raw.decode("utf-8", "replace")
    parsed = json.loads(text) if text else None
    return status, headers, parsed, text


# -------------------------------------------------------------------------- url & discovery


def test_url_is_loopback_with_a_real_ephemeral_port(api) -> None:
    parsed = urlparse(api.url)
    assert parsed.scheme == "http"
    assert parsed.hostname == "127.0.0.1"
    assert parsed.port is not None and parsed.port > 0
    # Prove it is a real socket server, not just a constructed URL.
    status, _headers, payload, _text = call(api.url)
    assert status == 401
    assert payload is not None


def test_discovery_file_is_published_with_staleness_fields(api) -> None:
    payload = read_discovery(api.discovery)
    assert payload["url"] == api.url
    assert payload["version"] == DISCOVERY_VERSION
    assert payload["pid"] == os.getpid()
    assert payload["instance"] == api.server.instance
    assert payload["started_at"]
    datetime.fromisoformat(payload["started_at"])
    assert "token" not in json.dumps(payload).lower(), "a discovery file must never contain a token"


def test_discovery_file_contains_no_plaintext_token(api) -> None:
    _token, plaintext = issue(api.store)
    raw = api.discovery.read_text(encoding="utf-8")
    assert plaintext not in raw
    assert hash_token(plaintext) not in raw


def test_whoami_reports_the_same_instance_as_the_discovery_file(api) -> None:
    _token, plaintext = issue(api.store)
    status, _headers, payload, _text = call(api.url, token=plaintext)
    assert status == 200
    assert payload["instance"] == read_discovery(api.discovery)["instance"]


def test_stop_removes_the_discovery_file_and_is_idempotent(api) -> None:
    assert api.discovery.exists()
    api.server.stop()
    assert not api.discovery.exists()
    api.server.stop()  # no exception, still gone
    assert not api.discovery.exists()


# ----------------------------------------------------------------------------------- auth


def test_missing_token_is_401_with_a_challenge(api) -> None:
    status, headers, payload, _text = call(api.url)
    assert status == 401
    challenge = header(headers, "WWW-Authenticate")
    assert challenge is not None
    assert 'Bearer error="invalid_token"' in challenge
    assert "error_description" in challenge
    assert payload["error"]["code"] == "invalid_token"
    assert payload["error"]["reason"] == "missing"


def test_unknown_token_is_401_with_a_challenge(api) -> None:
    status, headers, payload, _text = call(api.url, token="definitely-not-a-real-token")
    assert status == 401
    assert 'Bearer error="invalid_token"' in header(headers, "WWW-Authenticate")
    assert payload["error"]["reason"] == "unknown"


def test_expired_token_is_401(api) -> None:
    _token, plaintext = issue(
        api.store, validity="1h", now=datetime.now(timezone.utc) - timedelta(hours=2)
    )
    status, headers, payload, _text = call(api.url, token=plaintext)
    assert status == 401
    assert 'Bearer error="invalid_token"' in header(headers, "WWW-Authenticate")
    assert payload["error"]["reason"] == "expired"


def test_revoked_token_is_401(api) -> None:
    token, plaintext = issue(api.store)
    assert api.store.revoke(token.id) is True
    status, _headers, payload, _text = call(api.url, token=plaintext)
    assert status == 401
    assert payload["error"]["reason"] == "revoked"


def test_read_scope_cannot_reach_a_write_endpoint(api) -> None:
    _token, plaintext = issue(api.store, scope="read")
    status, headers, payload, _text = call(
        api.url, "/v1/annotations", method="POST", token=plaintext, body={}
    )
    assert status == 403
    assert payload["error"]["code"] == "insufficient_scope"
    assert payload["error"]["required_scope"] == "annotate"
    assert payload["error"]["token_scope"] == "read"
    challenge = header(headers, "WWW-Authenticate")
    assert challenge is not None and "insufficient_scope" in challenge
    # It must not have dispatched anything: authorisation happens before the handler.
    assert not any(op == "staged_changes" for op, _ in api.fake.calls)


# ---------------------------------------------------------------------------------- reads


def test_whoami_returns_scope_masked_path_version_and_counts(api) -> None:
    _token, plaintext = issue(api.store, scope="content")
    status, _headers, payload, _text = call(api.url, "/v1/whoami", token=plaintext)
    assert status == 200
    assert payload["scope"] == "content"
    assert payload["version"] == API_VERSION
    assert payload["instance"] == api.server.instance
    assert payload["counts"]["documents"] == 2
    assert payload["counts"]["chunks"] == 12
    assert payload["db"]["path"].endswith("knowledge.db")
    assert "Users" not in payload["db"]["path"]
    assert "…" in payload["db"]["path"]
    assert payload["token"]["prefix"] == plaintext[:8]
    assert "token_hash" not in payload["token"]
    assert plaintext not in json.dumps(payload)
    assert any(op == "stats" for op, _ in api.fake.calls)


def test_taxonomy_returns_a_tree_with_description_and_seeds(api) -> None:
    _token, plaintext = issue(api.store)
    status, _headers, payload, _text = call(api.url, "/v1/taxonomy", token=plaintext)
    assert status == 200
    assert payload["count"] == 2
    roots = payload["collections"]
    assert len(roots) == 1
    root = roots[0]
    assert root["name"] == "运维"
    assert root["description"] == "运维分类说明"
    assert root["seed_count"] == 2
    assert root["description_count"] == 1
    assert [child["name"] for child in root["children"]] == ["回滚"]
    assert any(op == "list_seeds" for op, _ in api.fake.calls)


def test_vocabulary_returns_tags_keywords_entities_and_sample_values(api) -> None:
    _token, plaintext = issue(api.store)
    status, _headers, payload, _text = call(
        api.url, "/v1/vocabulary?top=10", token=plaintext
    )
    assert status == 200
    assert payload["tags"][0] == {"value": "alpha", "count": 2}
    assert payload["keywords"][0]["value"] == "deploy"
    assert payload["entities"][0]["value"] == "effect-tools"
    keyword_dimension = next(
        item for item in payload["dimensions"] if item["dimension"] == "keyword"
    )
    assert keyword_dimension["sample_values"] == ["deploy", "rollback"]


def test_documents_supports_query_and_since_filters(api) -> None:
    _token, plaintext = issue(api.store)
    status, _headers, payload, _text = call(
        api.url, "/v1/documents?limit=10", token=plaintext
    )
    assert status == 200
    assert payload["count"] == 2
    first = payload["documents"][0]
    assert first["id"] == 1
    assert first["mtime"].startswith("2023-")
    assert "abs_path" not in first
    assert first["summary"] is None
    assert first["headings"] == []
    assert "summary" in payload["unsupported"]

    status, _headers, filtered, _text = call(
        api.url, "/v1/documents?query=Two&limit=10", token=plaintext
    )
    assert status == 200
    assert [item["id"] for item in filtered["documents"]] == [2]

    status, _headers, since, _text = call(
        api.url, "/v1/documents?since=2022-01-01&limit=10", token=plaintext
    )
    assert status == 200
    assert [item["id"] for item in since["documents"]] == [1]


def test_document_detail_includes_facets_and_labels(api) -> None:
    _token, plaintext = issue(api.store)
    status, _headers, payload, _text = call(
        api.url, "/v1/documents/1", token=plaintext
    )
    assert status == 200
    assert payload["id"] == 1
    assert payload["labels"] == [{"id": 1, "name": "运维"}]
    assert payload["facets"][0]["chunk_id"] == 10
    assert payload["filing"]["state"] == "suggested"
    assert payload["chunks"] == []
    assert payload["chunks_available"] is False
    assert "chunks" in payload["unsupported"]


def test_document_not_found_is_404_not_500(api) -> None:
    _token, plaintext = issue(api.store)
    status, _headers, payload, _text = call(
        api.url, "/v1/documents/999", token=plaintext
    )
    assert status == 404
    assert payload["error"]["code"] == "not_found"


def test_related_documents_excludes_self_and_deduplicates(api) -> None:
    _token, plaintext = issue(api.store)
    status, _headers, payload, _text = call(
        api.url, "/v1/documents/1/related?k=5", token=plaintext
    )
    assert status == 200
    assert [item["id"] for item in payload["related"]] == [2]
    assert payload["method"] == "search_title"


def test_search_returns_hits_with_chunk_ids_and_truncated_excerpts(api) -> None:
    _token, plaintext = issue(api.store)
    status, _headers, payload, _text = call(
        api.url, "/v1/search?q=deploy&mode=hybrid&limit=5", token=plaintext
    )
    assert status == 200
    assert [hit["chunk_id"] for hit in payload["hits"]] == [10, 11, 12]
    assert all(len(hit["excerpt"]) <= 400 for hit in payload["hits"])
    assert "body" not in payload["hits"][0]


def test_search_rejects_an_unknown_mode(api) -> None:
    _token, plaintext = issue(api.store)
    status, _headers, payload, _text = call(
        api.url, "/v1/search?q=deploy&mode=magic", token=plaintext
    )
    assert status == 400
    assert payload["error"]["code"] == "invalid_parameter"


def test_facets_returns_values_with_counts(api) -> None:
    _token, plaintext = issue(api.store)
    status, _headers, payload, _text = call(
        api.url, "/v1/facets?dimension=keyword", token=plaintext
    )
    assert status == 200
    assert payload["dimension"] == "keyword"
    assert payload["values"][0] == {"value": "deploy", "count": 2}
    assert any(item["dimension"] == "keyword" for item in payload["dimensions"])


# ---------------------------------------------------------------------- 404 / 405 / 501 / 503


def test_unknown_path_is_404(api) -> None:
    _token, plaintext = issue(api.store)
    status, _headers, payload, _text = call(api.url, "/v1/nope", token=plaintext)
    assert status == 404
    assert payload["error"]["code"] == "not_found"


def test_wrong_method_on_a_read_endpoint_is_405(api) -> None:
    _token, plaintext = issue(api.store)
    status, headers, payload, _text = call(
        api.url, "/v1/whoami", method="POST", token=plaintext, body={}
    )
    assert status == 405
    assert header(headers, "Allow") == "GET"
    assert payload["error"]["code"] == "method_not_allowed"


def test_wrong_method_on_a_write_endpoint_is_405(api) -> None:
    _token, plaintext = issue(api.store, scope="content")
    status, headers, payload, _text = call(
        api.url, "/v1/annotations", method="GET", token=plaintext
    )
    assert status == 405
    assert header(headers, "Allow") == "POST"


def test_annotations_write_returns_501_with_the_next_phase_message(api) -> None:
    _token, plaintext = issue(api.store, scope="annotate")
    status, _headers, payload, _text = call(
        api.url, "/v1/annotations", method="POST", token=plaintext, body={}
    )
    assert status == 501
    assert payload["error"]["code"] == "not_implemented"
    assert "annotations arrive in the next phase" in payload["error"]["message"]
    assert payload["error"]["phase"] == "next"


def test_document_annotation_write_returns_501(api) -> None:
    _token, plaintext = issue(api.store, scope="annotate")
    status, _headers, payload, _text = call(
        api.url, "/v1/documents/1/annotations", method="POST", token=plaintext, body={}
    )
    assert status == 501
    assert payload["error"]["document_id"] == 1


def test_busy_service_is_503_with_retry_after(api) -> None:
    _token, plaintext = issue(api.store)
    api.fake.busy_ops.add("stats")
    status, headers, payload, _text = call(api.url, "/v1/whoami", token=plaintext)
    assert status == 503
    assert header(headers, "Retry-After") == "1"
    assert payload["error"]["code"] == "busy"


def test_generic_exception_is_500_without_leaking_a_traceback(api) -> None:
    _token, plaintext = issue(api.store)
    api.fake.crash_ops.add("stats")
    status, _headers, payload, text = call(api.url, "/v1/whoami", token=plaintext)
    assert status == 500
    assert payload["error"]["type"] == "ZeroDivisionError"
    assert "Traceback" not in text
    assert "secret internals" not in text


# ----------------------------------------------------------------------------------- audit


def test_audit_records_success_and_failure(api) -> None:
    _token, plaintext = issue(api.store, scope="content")
    success, _headers, _payload, _text = call(api.url, "/v1/whoami", token=plaintext)
    failure, _headers, _payload, _text = call(api.url, "/v1/whoami")
    assert success == 200
    assert failure == 401

    assert len(api.records) >= 2
    expected_keys = {
        "at",
        "endpoint",
        "method",
        "status",
        "scope",
        "token_id",
        "bytes",
        "ms",
    }
    for record in api.records:
        assert set(record) == expected_keys
        datetime.fromisoformat(record["at"])
        assert record["bytes"] >= 0
        assert record["ms"] >= 0

    success_record = next(
        record for record in api.records if record["status"] == 200
    )
    assert success_record["endpoint"] == "/v1/whoami"
    assert success_record["method"] == "GET"
    assert success_record["scope"] == "content"
    assert success_record["token_id"]
    assert success_record["bytes"] > 0

    failure_record = next(
        record for record in api.records if record["status"] == 401
    )
    assert failure_record["scope"] is None
    assert failure_record["token_id"] is None
    assert failure_record["bytes"] > 0


def test_audit_record_exists_before_the_client_can_read_the_response(api, monkeypatch) -> None:
    """The audit row must be written before the response body becomes observable.

    ``_send`` is slowed down *after* it has written and flushed the body, which simulates the
    scheduling gap a slow/2-core runner exposes. When the record was appended in a ``finally``
    after ``_send``, the client could read the 200 and inspect the audit hook while the handler
    had not recorded anything yet; the assertion right after ``call`` returns is deliberately a
    one-shot ordering check, not an eventually-consistent poll.
    """
    import knowledge_base.api_server as api_module

    original_send = api_module._ApiRequestHandler._send

    def slow_send(self, response, body, *, head_only: bool = False) -> None:
        original_send(self, response, body, head_only=head_only)
        time.sleep(0.2)

    monkeypatch.setattr(api_module._ApiRequestHandler, "_send", slow_send)
    _token, plaintext = issue(api.store, scope="content")
    status, _headers, _payload, _text = call(api.url, "/v1/whoami", token=plaintext)
    assert status == 200
    assert len(api.records) == 1, "the response is visible but its audit row is not"
    assert api.records[0]["status"] == 200
    assert api.records[0]["endpoint"] == "/v1/whoami"


def test_500_is_audited_with_the_authenticated_token(api) -> None:
    token, plaintext = issue(api.store, scope="read")
    api.fake.crash_ops.add("stats")
    status, _headers, _payload, _text = call(api.url, "/v1/whoami", token=plaintext)
    assert status == 500
    record = next(record for record in api.records if record["status"] == 500)
    assert record["token_id"] == token.id
    assert record["scope"] == "read"


# ------------------------------------------------------------------------------ concurrency


def test_two_concurrent_requests_are_served_by_different_threads(api) -> None:
    """A barrier inside dispatch proves the second request enters while the first is waiting.

    On a single-threaded server the first call would hit the barrier timeout and return 500; the
    bounded ``result(timeout=10)`` also keeps a broken server from hanging the test run.
    """
    _token, plaintext = issue(api.store, scope="content")
    api.fake.barrier = threading.Barrier(2, timeout=5)

    def one() -> tuple[int, dict, dict | None, str]:
        return call(api.url, "/v1/whoami", token=plaintext, timeout=10)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(one) for _ in range(2)]
        results = [future.result(timeout=10) for future in futures]
    api.fake.barrier = None

    assert [result[0] for result in results] == [200, 200]
    assert all(result[2]["scope"] == "content" for result in results)


# ------------------------------------------------------------------ one-call lookups & schema


def test_answer_requires_a_query(api) -> None:
    _token, plaintext = issue(api.store, scope="read")
    status, _headers, error, _text = call(api.url, "/v1/answer", token=plaintext)
    assert status == 400
    assert error["error"]["code"] == "invalid_parameter"


def test_answer_returns_the_best_hit_and_the_ids_to_quote(api) -> None:
    """The whole point of the endpoint: one call, and the answer already cites its chunk."""
    _token, plaintext = issue(api.store, scope="read")
    status, _headers, payload, _text = call(
        api.url, "/v1/answer?q=deploy&mode=hybrid&limit=2", token=plaintext
    )
    assert status == 200
    assert payload["count"] == 2
    best = payload["best"]
    assert best["document_id"] == 1
    assert best["chunk_id"] == 10
    assert best["title"] == "Doc One"
    assert len(best["excerpt"]) <= 400, "the answer must stay an excerpt, not a body"
    assert "/v1/documents/1" in payload["next"]


def test_vocabulary_accepts_limit_as_the_uniform_parameter(api) -> None:
    """``top`` was the odd one out; ``limit`` now works and the old name still does."""
    _token, plaintext = issue(api.store, scope="read")
    status, _headers, payload, _text = call(api.url, "/v1/vocabulary?limit=7", token=plaintext)
    assert status == 200
    assert payload["top"] == 7
    status, _headers, legacy, _text = call(api.url, "/v1/vocabulary?top=3", token=plaintext)
    assert status == 200
    assert legacy["top"] == 3


def test_openapi_describes_every_route_the_server_serves(api) -> None:
    _token, plaintext = issue(api.store, scope="read")
    status, _headers, spec, _text = call(api.url, "/v1/openapi.json", token=plaintext)
    assert status == 200
    assert spec["openapi"].startswith("3.1")
    assert "bearerAuth" in spec["components"]["securitySchemes"]

    paths = spec["paths"]
    for route in ROUTES:
        assert route.template in paths, f"{route.template} missing from the schema"
        assert route.methods[0].lower() in paths[route.template]
        operation = paths[route.template][route.methods[0].lower()]
        assert operation["x-scope"] == route.scope
        assert operation["x-group"] in {"read", "write", "planned"}
        if not route.implemented:
            assert operation["deprecated"] is True
            assert "501" in operation["responses"]


def test_answer_and_openapi_are_absent_from_the_documented_workflow(api) -> None:
    """The contract workflow stays the deliberate 8-step path; the shortcuts are documented but
    must not renumber it (the order is a contract of its own, asserted elsewhere)."""
    _token, plaintext = issue(api.store, scope="read")
    status, _headers, payload, _text = call(api.url, "/v1/contract", token=plaintext)
    assert status == 200
    paths = [entry["path"] for entry in payload["workflow"]]
    assert "/v1/answer" not in paths
    assert "/v1/openapi.json" not in paths
