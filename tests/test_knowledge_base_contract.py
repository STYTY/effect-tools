"""The self-description endpoint: ``GET /v1/contract`` over a real loopback socket.

The server runs for real on an ephemeral port with an ``InMemoryTokenStore``.  The service behind
it **refuses to dispatch**, which is the point of the first test: the contract must answer from the
static description plus the live server values (URL, instance, discovery path), not by reading the
database.

The route table is imported from :mod:`knowledge_base.api_server` instead of being copied here, so
adding or removing a route without updating the contract fails this file rather than drifting
silently.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "knowledge_base"))

from knowledge_base.api_server import (  # noqa: E402
    API_VERSION,
    MAX_BODY_BYTES,
    MAX_DOCUMENT_LIMIT,
    MAX_EXCERPT_CHARS,
    MAX_FACET_LIMIT,
    MAX_QUERY_CHARS,
    MAX_RELATED,
    MAX_RESPONSE_BYTES,
    MAX_SEARCH_LIMIT,
    MAX_TAXONOMY_LIMIT,
    MAX_TOP,
    ROUTES,
    WRITES_ENABLED,
    ApiServer,
    _match_route,
)
from knowledge_base.tokens import VALIDITY_KEYS, InMemoryTokenStore  # noqa: E402

#: The path placeholder used by the templated routes (``/v1/documents/{id}``).
PLACEHOLDER = re.compile(r"\{(\w+)\}")


class NoDatabase:
    """A service that fails the test if the contract ever dispatches an operation."""

    db_path = Path.home() / ".effect-tools" / "knowledge.db"

    def dispatch(self, op: str, payload: dict) -> object:
        raise AssertionError(
            f"GET /v1/contract must not run a database operation (asked for {op!r})"
        )


@pytest.fixture
def api(tmp_path: Path):
    store = InMemoryTokenStore()
    discovery = tmp_path / "api.json"
    server = ApiServer(NoDatabase(), store, discovery_path=discovery)
    url = server.start()
    context = SimpleNamespace(
        server=server, store=store, discovery=discovery, url=url
    )
    try:
        yield context
    finally:
        server.stop()


def read_token(store: InMemoryTokenStore) -> str:
    _token, plaintext = store.create("contract-test", scope="read", validity="1h")
    return plaintext


def header(headers: dict, name: str) -> str | None:
    for key, value in headers.items():
        if key.lower() == name.lower():
            return value
    return None


def call(
    url: str,
    path: str = "/v1/contract",
    *,
    method: str = "GET",
    token: str | None = None,
    timeout: float = 5.0,
) -> tuple[int, dict, dict | None, str]:
    request = Request(url + path, method=method)
    if token is not None:
        request.add_header("Authorization", f"Bearer {token}")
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
    parsed = json.loads(text) if text.lstrip().startswith(("{", "[")) else None
    return status, headers, parsed, text


def contract(api) -> dict:
    """The JSON contract as a ``read``-scoped token sees it."""
    status, _headers, payload, _text = call(api.url, token=read_token(api.store))
    assert status == 200
    assert payload is not None
    return payload


# ----------------------------------------------------------------------------------- auth


def test_contract_requires_a_token(api) -> None:
    status, headers, payload, _text = call(api.url)
    assert status == 401
    assert payload["error"]["code"] == "invalid_token"
    assert 'Bearer error="invalid_token"' in header(headers, "WWW-Authenticate")


def test_read_token_gets_the_contract_as_json(api) -> None:
    plaintext = read_token(api.store)
    status, headers, payload, text = call(api.url, token=plaintext)
    # 200 (not 500) also proves the handler dispatched nothing: ``NoDatabase.dispatch`` raises.
    assert status == 200
    assert header(headers, "Content-Type").startswith("application/json")
    assert payload is not None
    assert plaintext not in text, "the contract must never echo the credential"


# ---------------------------------------------------------------------------- top level


def test_contract_top_level_fields_have_the_expected_types(api) -> None:
    payload = contract(api)

    assert payload["api_version"] == API_VERSION
    assert isinstance(payload["api_version"], int)

    server = payload["server"]
    assert set(server) == {"url", "discovery_file", "instance"}
    assert server["url"] == api.url
    assert server["discovery_file"] == str(api.discovery)
    assert server["instance"] == api.server.instance

    assert isinstance(payload["writes"], dict)
    assert payload["writes"]["enabled"] == WRITES_ENABLED
    assert payload["writes"]["content"] == "proposals_only"

    assert isinstance(payload["agent_brief"], str)
    assert isinstance(payload["workflow"], list)
    assert isinstance(payload["endpoints"], list)
    assert isinstance(payload["payloads"], dict)
    assert isinstance(payload["errors"], list)
    assert isinstance(payload["limits"], dict)


def test_auth_describes_scheme_scopes_validities_and_where_to_get_a_token(api) -> None:
    auth = contract(api)["auth"]

    assert auth["scheme"] == "bearer"
    assert auth["header"] == "Authorization: Bearer <token>"

    assert [scope["key"] for scope in auth["scopes"]] == ["read", "annotate", "content"]
    for scope in auth["scopes"]:
        assert set(scope) == {"key", "label", "rank", "allows"}
        assert isinstance(scope["rank"], int)
        assert scope["label"] and scope["allows"]
    assert [scope["rank"] for scope in auth["scopes"]] == [0, 1, 2]

    assert [item["key"] for item in auth["validities"]] == list(VALIDITY_KEYS)
    for validity in auth["validities"]:
        assert set(validity) == {"key", "label", "seconds"}
        assert validity["label"]
        assert validity["seconds"] is None or (
            isinstance(validity["seconds"], int) and validity["seconds"] > 0
        )

    how_to_obtain = auth["how_to_obtain"]
    for needle in ("设置 → 智能体访问", "scope", "validity", "明文只显示一次", "吊销"):
        assert needle in how_to_obtain, f"how_to_obtain never mentions {needle!r}"


def test_agent_brief_is_a_bounded_prompt_block(api) -> None:
    brief = contract(api)["agent_brief"]

    assert brief.strip()
    lines = brief.splitlines()
    assert 15 <= len(lines) <= 25, f"agent_brief has {len(lines)} lines, expected roughly 15-25"
    assert 200 < len(brief) < 3000

    for needle in (
        "Bearer",
        "/v1/whoami",
        "/v1/contract",
        "/v1/taxonomy",
        "/v1/vocabulary",
        "/v1/documents",
        "/v1/annotations",
        "暂存",
        "提案",
        "512",
        "64",
        "以 GET /v1/contract 为准",
    ):
        assert needle in brief, f"agent_brief never mentions {needle!r}"


def test_workflow_is_the_agreed_order_with_a_reason_per_step(api) -> None:
    workflow = contract(api)["workflow"]

    assert [item["path"] for item in workflow] == [
        "/v1/whoami",
        "/v1/contract",
        "/v1/taxonomy",
        "/v1/vocabulary",
        "/v1/documents",
        "/v1/documents/{id}",
        "/v1/documents/{id}/related",
        "/v1/annotations",
    ]
    assert [item["step"] for item in workflow] == list(range(1, len(workflow) + 1))
    assert all(item["why"].strip() for item in workflow)


# ------------------------------------------------------------------------------- endpoints


def test_every_route_in_the_server_appears_exactly_once(api) -> None:
    endpoints = contract(api)["endpoints"]

    # One entry per (method, path): a path may legitimately carry two methods with different
    # scopes (GET/POST /v1/suggestions), and each of them needs its own documented entry.
    expected = {(route.methods[0], route.template): route for route in ROUTES}
    keys = [(entry["method"], entry["path"]) for entry in endpoints]
    assert len(ROUTES) == len(expected), "ROUTES must contain each (method, template) once"
    assert len(keys) == len(set(keys)), "one contract entry per (method, path)"
    assert set(keys) == set(expected)

    for route in ROUTES:
        # The path the contract publishes must be resolvable by the router, and resolve to *this*
        # route: a typo in the prose half cannot produce a documented-but-unroutable endpoint.
        concrete = route.template.replace("{id}", "1")
        matched, _params = _match_route(concrete, route.methods[0])
        assert matched is route

    for entry in endpoints:
        assert entry["method"] in expected[(entry["method"], entry["path"])].methods


def test_each_endpoint_entry_matches_the_route_it_documents(api) -> None:
    endpoints = contract(api)["endpoints"]
    by_key = {(entry["method"], entry["path"]): entry for entry in endpoints}

    for route in ROUTES:
        entry = by_key[(route.methods[0], route.template)]
        assert entry["method"] == route.methods[0]
        assert entry["scope_required"] == route.scope

        # Availability is the route's own ``implemented`` flag (WRITES_ENABLED for the annotation
        # seam), so the contract, the handler and a future readiness check cannot disagree.
        expected_availability = "live" if route.implemented else "not_implemented"
        assert entry["availability"] == expected_availability

        placeholders = set(PLACEHOLDER.findall(route.template))
        params = entry["params"]
        assert isinstance(params, list)
        for param in params:
            assert set(param) == {"name", "type", "required", "default"}
            assert isinstance(param["required"], bool)
        names = {param["name"] for param in params}
        assert placeholders <= names, f"{route.template} lacks a param for {placeholders - names}"
        for param in params:
            if param["name"] in placeholders:
                assert param["required"] is True

        reply = entry["reply"]
        assert set(reply) == {"description", "example"}
        assert reply["description"].strip()
        assert isinstance(reply["example"], dict) and reply["example"]


def test_scope_required_matches_what_the_route_actually_enforces(api) -> None:
    plaintext = read_token(api.store)
    endpoints = contract(api)["endpoints"]

    restricted = [entry for entry in endpoints if entry["scope_required"] != "read"]
    assert restricted, "there must be at least one annotate route to check against"

    for entry in restricted:
        path = entry["path"].replace("{id}", "1")
        status, _headers, error, _text = call(
            api.url, path, method=entry["method"], token=plaintext
        )
        assert status == 403
        assert error["error"]["code"] == "insufficient_scope"
        assert error["error"]["required_scope"] == entry["scope_required"]
        assert error["error"]["required_scope"] == "annotate"


# --------------------------------------------------------------------------- payloads etc.


def test_payloads_errors_and_limits_describe_the_real_contract(api) -> None:
    payload = contract(api)

    annotations = payload["payloads"]["annotations"]
    assert annotations["description"].strip()
    schema = json.dumps(annotations["schema"], ensure_ascii=False)
    for needle in ("chunk_id", "topic", "labels", "summary", "tags", "entities", "enrich"):
        assert needle in schema, f"annotation schema never mentions {needle!r}"
    assert isinstance(annotations["example"], dict)

    inbox = payload["payloads"]["file_inbox_result"]
    assert inbox["description"].strip()
    assert "documents" in inbox["schema"]
    assert isinstance(inbox["example"], dict)

    errors = {(item["status"], item["code"]) for item in payload["errors"]}
    for expected in (
        (401, "invalid_token"),
        (403, "insufficient_scope"),
        (404, "not_found"),
        (405, "method_not_allowed"),
        (501, "not_implemented"),
        (503, "busy"),
        (500, "internal_error"),
    ):
        assert expected in errors, f"errors never lists {expected}"

    limits = payload["limits"]["per_endpoint"]
    assert limits["documents"]["max"] == MAX_DOCUMENT_LIMIT
    assert limits["search"]["max"] == MAX_SEARCH_LIMIT
    assert limits["facets"]["max"] == MAX_FACET_LIMIT
    assert limits["taxonomy"]["max"] == MAX_TAXONOMY_LIMIT
    assert limits["vocabulary"]["max"] == MAX_TOP
    assert limits["related"]["max"] == MAX_RELATED
    assert payload["limits"]["max_excerpt_chars"] == MAX_EXCERPT_CHARS
    assert payload["limits"]["max_query_chars"] == MAX_QUERY_CHARS
    assert payload["limits"]["max_body_bytes"] == MAX_BODY_BYTES
    assert payload["limits"]["max_response_bytes"] == MAX_RESPONSE_BYTES


# ------------------------------------------------------------------------------ markdown


def test_markdown_renders_the_same_contract_as_text(api) -> None:
    plaintext = read_token(api.store)
    status, headers, payload, text = call(
        api.url, "/v1/contract?format=markdown", token=plaintext
    )
    assert status == 200
    assert payload is None, "the markdown form must not be JSON-quoted as a string"
    content_type = header(headers, "Content-Type")
    assert content_type is not None
    assert content_type.startswith("text/markdown")

    # One table for the endpoints, with a separator row, plus fenced JSON examples.
    assert "| 方法 | 路径 |" in text
    assert "| --- | --- |" in text
    assert "```json" in text
    assert "```text" in text
    assert text.count("```") % 2 == 0, "unbalanced code fences"

    first_fence = text.index("```json") + len("```json")
    example = json.loads(text[first_fence : text.index("```", first_fence)])
    assert isinstance(example, dict)

    # The same content: every endpoint path and the whole prompt block are present.
    for entry in contract(api)["endpoints"]:
        assert f"`{entry['path']}`" in text
    assert "agent_brief" in text
    assert contract(api)["agent_brief"].splitlines()[0] in text

    # JSON and Markdown are two renderings of one payload, not two hand-maintained documents.
    for needle in ("认证", "推荐调用顺序", "错误码", "限制"):
        assert needle in text


def test_unknown_format_is_rejected(api) -> None:
    status, _headers, payload, _text = call(
        api.url, "/v1/contract?format=yaml", token=read_token(api.store)
    )
    assert status == 400
    assert payload["error"]["code"] == "invalid_parameter"


# ------------------------------------------------------------------------------ discovery


def test_discovery_file_points_at_the_contract(api) -> None:
    payload = api.server.discovery_payload()
    assert payload["contract"] == "/v1/contract"
    on_disk = json.loads(api.discovery.read_text(encoding="utf-8"))
    assert on_disk["contract"] == "/v1/contract"


def test_contract_is_audited_like_every_other_route(api) -> None:
    plaintext = read_token(api.store)
    status, _headers, _payload, _text = call(api.url, token=plaintext)
    assert status == 200
    record = api.server.audit_records[-1]
    assert record["endpoint"] == "/v1/contract"
    assert record["method"] == "GET"
    assert record["status"] == 200
    assert record["scope"] == "read"
    assert record["bytes"] > 0
