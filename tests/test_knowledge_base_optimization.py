"""The optimisation-suggestion loop: the agent can tell the tool how to improve it.

What this feature promises, and what these tests hold shut:

* ``GET /v1/implementation`` is a **factual** report. It must name the module behind every
  capability, carry the recorded measurements with their sources, and list this checkout's real
  gaps (``document_relations`` absent, ``/v1/annotations`` 501, no chunk bodies from
  ``document_facets``, title-search approximation for related documents). A capability that does
  not exist must not be claimed.
* ``POST /v1/suggestions`` only **stages**. Zero live ``optimization_suggestions`` rows exist until
  the user accepts; a ``read`` token cannot call it at all (403).
* accepting writes exactly one row and is idempotent; rejecting writes none and is remembered, so
  the same suggestion is never proposed again.
* the contract's endpoint table is generated from ``ROUTES`` - it lists ``GET``/``POST``
  ``/v1/suggestions`` and ``GET /v1/implementation`` and cannot drift from the route table;
* the help's endpoint table contains every route the server exposes (imported, not copied) and its
  quick-start sequence names the five minimal calls; the new fenced snippets are byte-exact copy
  payloads (the same ``section_parts`` text the copy card puts on the clipboard);
* the 优化建议 dialog renders the list, the three-field detail pane and the per-row actions.

Model-free: no embeddings are loaded and no corpus is imported.
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "knowledge_base"))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from knowledge_base import help as help_module  # noqa: E402
from knowledge_base.api_server import (  # noqa: E402
    ROUTES,
    ApiServer,
    _route_availability,
    build_contract,
)
from knowledge_base.implementation import build_implementation  # noqa: E402
from knowledge_base.ops.optimization import SUGGESTION_KIND  # noqa: E402
from knowledge_base.service import BackendService  # noqa: E402
from knowledge_base.store import SCHEMA_VERSION  # noqa: E402


# ----------------------------------------------------------------------------------- helpers


def _run(service: BackendService, op: str, **args) -> object:
    return service.dispatch(op, args, lambda *_: None, threading.Event())


def _live_rows(service: BackendService) -> int:
    return int(
        service.db.query("SELECT COUNT(*) AS n FROM optimization_suggestions")[0]["n"]
    )


def _staged_rows(service: BackendService, *, state: str | None = None) -> list:
    rows = [
        row
        for row in service.db.staged_items(states=None)
        if str(row["kind"]) == SUGGESTION_KIND
    ]
    if state is not None:
        rows = [row for row in rows if str(row["state"]) == state]
    return rows


@pytest.fixture()
def service(tmp_path: Path):
    """A real service on a scratch database with its own API listener stopped.

    The HTTP test below starts an explicit ``ApiServer`` pointing at this service, so the fixture
    stops the one ``BackendService`` creates for itself: two listeners on one service would make the
    audit/URL assertions ambiguous without adding coverage.
    """
    instance = BackendService(str(tmp_path / "optimization.db"))
    instance.stop_api()
    try:
        yield instance
    finally:
        instance.close()


def _token(service: BackendService, scope: str) -> str:
    _record, plaintext = service.api_store.create(
        f"optimization-{scope}", scope=scope, validity="1h"
    )
    return plaintext


class _Http:
    """A loopback server around one real service, plus a tiny urllib client."""

    def __init__(self, service: BackendService, tmp_path: Path) -> None:
        self.server = ApiServer(
            service,
            service.api_store,
            discovery_path=tmp_path / "api.json",
        )
        self.url = self.server.start()

    def stop(self) -> None:
        self.server.stop()

    def call(
        self,
        path: str,
        *,
        method: str = "GET",
        token: str | None = None,
        body: object | None = None,
    ) -> tuple[int, dict]:
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        request = Request(self.url + path, data=data, method=method)
        if token is not None:
            request.add_header("Authorization", f"Bearer {token}")
        if data is not None:
            request.add_header("Content-Type", "application/json")
        try:
            with urlopen(request, timeout=10) as response:
                raw, status = response.read(), response.status
        except HTTPError as exc:
            raw, status = exc.read(), exc.code
        text = raw.decode("utf-8", "replace")
        return status, (json.loads(text) if text else {})


@pytest.fixture()
def http(service: BackendService, tmp_path: Path):
    server = _Http(service, tmp_path)
    try:
        yield server
    finally:
        server.stop()


SUGGESTION = {
    "area": "retrieval",
    "title": "为相关文档建一个真正的相似度索引",
    "detail": "现在 related 只是用标题做检索，标题不相似的文档找不到。",
    "evidence": "GET /v1/documents/{id}/related 的回复里 method=search_title。",
    "severity": "medium",
    "expected_effect": "相关文档不再依赖标题用词。",
}


# --------------------------------------------------------------- GET /v1/implementation


def test_implementation_is_factual_about_capabilities_and_known_gaps(
    http: _Http, service: BackendService
) -> None:
    status, report = http.call("/v1/implementation", token=_token(service, "read"))
    assert status == 200

    assert report["kind"] == "implementation"
    assert report["schema_version"] == SCHEMA_VERSION
    # The live half is a real read of this library, not a canned number.
    assert report["live"]["status"] == "available"
    assert "documents" in report["live"]["counts"]

    areas = {entry["area"] for entry in report["capabilities"]}
    assert areas == {"import", "analysis", "retrieval", "categories", "review_gate", "api"}
    for entry in report["capabilities"]:
        assert entry["status"] == "available"
        assert entry["summary"].strip()
        assert entry["evidence"].strip(), f"{entry['area']} claims a capability without evidence"

    # Every recorded measurement names where the number comes from; nothing is invented here.
    assert report["measurements"]["items"]
    ids = {item["id"] for item in report["measurements"]["items"]}
    assert {"import_no_embed", "query_fts", "query_hybrid"} <= ids
    for item in report["measurements"]["items"]:
        assert item["source"].strip(), f"measurement {item['id']} has no recorded source"
    benchmarks = {item["id"] for item in report["measurements"]["benchmarks"]}
    assert {"zh_benchmark", "rust_benchmark"} <= benchmarks

    # The limitations the checkout really has. Each is factual and carries its evidence.
    limitations = {item["id"]: item for item in report["known_limitations"]}
    for required in (
        "no_document_relations",
        "annotations_501",
        "document_facets_without_chunk_bodies",
        "related_is_title_search",
    ):
        assert required in limitations, f"implementation does not admit {required}"
    for item in limitations.values():
        assert item["statement"].strip()
        assert item["evidence"].strip()
        assert item["status"] == "confirmed"

    cannot = " ".join(report["cannot"])
    for needle in ("正文", "501", "关系", "chunk"):
        assert needle in cannot or needle in " ".join(
            item["statement"] for item in limitations.values()
        )

    # It must not claim a relationship/entity graph: this checkout does not have one.
    assert not any("relation" in area for area in areas)
    assert "unknown" in report and report["unknown"]
    assert all(item["status"] == "unknown" for item in report["unknown"])
    assert report["how_to_suggest"]["endpoint"] == "POST /v1/suggestions"


def test_implementation_marks_live_data_unknown_when_stats_is_unavailable() -> None:
    payload = build_implementation(
        schema_version=SCHEMA_VERSION,
        endpoints=[
            {"method": route.methods[0], "path": route.template, "scope": route.scope}
            for route in ROUTES
        ],
        live=None,
    )
    assert payload["live"]["status"] == "unknown"
    assert "why" in payload["live"]
    # The static half is still there: unknown live data does not hide the documented facts.
    assert payload["capabilities"] and payload["known_limitations"]


def test_the_endpoint_rows_come_from_the_route_table() -> None:
    endpoints = [
        {"method": route.methods[0], "path": route.template, "scope": route.scope}
        for route in ROUTES
    ]
    payload = build_implementation(
        schema_version=SCHEMA_VERSION, endpoints=endpoints, live=None
    )
    api_area = next(item for item in payload["capabilities"] if item["area"] == "api")
    published = {(row["method"], row["path"]) for row in api_area["endpoints"]}
    assert published == {(route.methods[0], route.template) for route in ROUTES}


# ----------------------------------------------------- POST /v1/suggestions: staging only


def test_a_read_token_cannot_submit_a_suggestion(http: _Http, service: BackendService) -> None:
    status, error = http.call(
        "/v1/suggestions",
        method="POST",
        token=_token(service, "read"),
        body=SUGGESTION,
    )
    assert status == 403
    assert error["error"]["code"] == "insufficient_scope"
    assert error["error"]["required_scope"] == "annotate"
    # Authorisation happens before the handler: nothing was staged.
    assert _staged_rows(service) == []


def test_posting_a_suggestion_stages_it_and_writes_no_live_row(
    http: _Http, service: BackendService
) -> None:
    status, reply = http.call(
        "/v1/suggestions",
        method="POST",
        token=_token(service, "annotate"),
        body=SUGGESTION,
    )
    assert status == 201
    assert reply["staged"] is True
    assert reply["suggestion"]["status"] == "pending"
    assert reply["suggestion"]["area"] == "retrieval"
    # Exactly one staged row, zero live rows: acceptance is the user's decision.
    staged = _staged_rows(service)
    assert len(staged) == 1
    assert staged[0]["doc_id"] == 0, "a suggestion is about the knowledge base, not a document"
    assert staged[0]["state"] == "pending"
    assert json.loads(staged[0]["payload"])["evidence"] == SUGGESTION["evidence"]
    assert _live_rows(service) == 0
    # And it is readable through the suggestions endpoint, from the staging table.
    status, listing = http.call(
        "/v1/suggestions?status=pending", token=_token(service, "read")
    )
    assert status == 200
    assert listing["status"] == "pending"
    assert listing["count"] == 1
    assert listing["suggestions"][0]["title"] == SUGGESTION["title"]
    assert listing["suggestions"][0]["staged_id"] == reply["suggestion"]["id"]
    assert listing["counts"]["pending"] == 1


def test_a_malformed_suggestion_is_a_400_before_dispatch(
    http: _Http, service: BackendService
) -> None:
    token = _token(service, "annotate")
    for body, needle in (
        ({"title": "没有领域"}, "area is required"),
        ({"area": "api"}, "title is required"),
        ({**SUGGESTION, "severity": "critical"}, "severity"),
        ({**SUGGESTION, "title": "x" * 500}, "title"),
    ):
        status, error = http.call("/v1/suggestions", method="POST", token=token, body=body)
        assert status == 400, body
        assert error["error"]["code"] == "invalid_parameter"
        assert needle in error["error"]["message"]
    assert _staged_rows(service) == []


# ------------------------------------------- accept / reject / implement through operations


def test_accepting_writes_exactly_one_row_and_is_idempotent(service: BackendService) -> None:
    first = _run(service, "submit_optimization_suggestion", **SUGGESTION)
    assert first["staged"] is True and first["result"] == "staged"
    staged_id = first["suggestion"]["id"]

    accepted = _run(service, "optimization_accept", ids=[staged_id])
    assert accepted["accepted"] == 1
    assert _live_rows(service) == 1

    # Accepting the same staged item again is a no-op, not a second row.
    again = _run(service, "optimization_accept", ids=[staged_id])
    assert again["accepted"] == 0
    assert _live_rows(service) == 1

    row = service.db.optimization_suggestions()[0]
    assert row["area"] == SUGGESTION["area"]
    assert row["title"] == SUGGESTION["title"]
    assert row["evidence"] == SUGGESTION["evidence"]
    assert row["status"] == "accepted"
    assert row["source"] == "agent"
    assert row["reviewed_at"], "acceptance records when it was reviewed"

    listing = _run(service, "optimization_suggestions", status="accepted")
    assert listing["count"] == 1
    assert listing["suggestions"][0]["live_id"] == int(row["id"])
    assert listing["suggestions"][0]["actions"] == ["implement"]
    # The accept-time live row has no expected_effect column; the accepted staging row still does,
    # so the listing (and the dialog's detail pane) keeps the field instead of losing it.
    assert listing["suggestions"][0]["expected_effect"] == SUGGESTION["expected_effect"]


def test_rejecting_writes_nothing_and_the_suggestion_is_not_proposed_again(
    service: BackendService,
) -> None:
    first = _run(service, "submit_optimization_suggestion", **SUGGESTION)
    staged_id = first["suggestion"]["id"]
    rejected = _run(service, "optimization_reject", ids=[staged_id])
    assert rejected["rejected"] == 1
    assert _live_rows(service) == 0

    # Re-sending exactly the same suggestion is remembered, with no new staged row.
    second = _run(service, "submit_optimization_suggestion", **SUGGESTION)
    assert second["staged"] is False
    assert second["result"] == "remembered"
    assert second["suggestion"] is None
    assert len(_staged_rows(service)) == 1
    assert _staged_rows(service)[0]["state"] == "rejected"

    listing = _run(service, "optimization_suggestions", status="rejected")
    assert listing["count"] == 1
    assert listing["suggestions"][0]["status"] == "rejected"
    assert listing["counts"] == {
        "pending": 0,
        "accepted": 0,
        "rejected": 1,
        "implemented": 0,
    }


def test_implemented_is_a_later_state_of_an_accepted_row(service: BackendService) -> None:
    submitted = _run(service, "submit_optimization_suggestion", **SUGGESTION)
    _run(service, "optimization_accept", ids=[submitted["suggestion"]["id"]])
    live = service.db.optimization_suggestions()[0]

    reply = _run(service, "optimization_implement", id=int(live["id"]))
    assert reply["implemented"] is True
    assert service.db.optimization_suggestion(int(live["id"]))["status"] == "implemented"
    # A pending row cannot be marked implemented directly.
    pending = _run(service, "submit_optimization_suggestion", **{**SUGGESTION, "title": "另一条"})
    refused = _run(service, "optimization_implement", id=int(pending["suggestion"]["id"]))
    assert refused["implemented"] is False


def test_the_staged_review_is_the_same_gate_for_a_suggestion(service: BackendService) -> None:
    """Accepting from 待审核变更 must also write exactly one live row (one review path)."""
    submitted = _run(service, "submit_optimization_suggestion", **SUGGESTION)
    staged_id = submitted["suggestion"]["id"]

    pending = _run(service, "staged_changes", states=["pending"])
    item = next(entry for entry in pending["items"] if entry["id"] == staged_id)
    assert item["kind"] == SUGGESTION_KIND
    assert item["kind_label"] == "优化建议"
    assert item["document_id"] == 0
    assert item["document_title"] == "知识库"
    assert item["payload"]["severity"] == "medium"

    accepted = _run(service, "accept_staged_changes", ids=[staged_id])
    assert accepted["accepted"] == 1
    assert _live_rows(service) == 1
    assert service.db.optimization_suggestions()[0]["title"] == SUGGESTION["title"]


# ------------------------------------------------------------------- contract + help text


def test_contract_lists_the_three_new_endpoints_and_matches_the_route_table() -> None:
    contract = build_contract(
        url="http://127.0.0.1:53194", discovery_file="api.json", instance="a" * 16
    )
    published = {(entry["method"], entry["path"]) for entry in contract["endpoints"]}
    assert published == {(route.methods[0], route.template) for route in ROUTES}
    assert {
        ("GET", "/v1/implementation"),
        ("GET", "/v1/suggestions"),
        ("POST", "/v1/suggestions"),
    } <= published

    for entry in contract["endpoints"]:
        route = next(
            item
            for item in ROUTES
            if item.methods[0] == entry["method"] and item.template == entry["path"]
        )
        assert entry["scope_required"] == route.scope
        assert entry["availability"] == _route_availability(route)
        assert entry["reply"]["description"].strip()
        assert entry["reply"]["example"]

    assert "suggestions" in contract["payloads"]
    assert contract["payloads"]["suggestions"]["schema"]["severity"].startswith("string")
    brief = contract["agent_brief"]
    assert "/v1/implementation" in brief and "/v1/suggestions" in brief
    assert "建议" in brief


def _help_endpoint_rows() -> set[tuple[str, str]]:
    """``(method, path)`` parsed from the help's endpoint table (query strings stripped)."""
    rows: set[tuple[str, str]] = set()
    for line in help_module.full_markdown().splitlines():
        match = re.match(r"^\| `(GET|POST)` \| `([^`]+)` \|", line)
        if not match:
            continue
        rows.add((match.group(1), match.group(2).split("?")[0]))
    return rows


def test_help_table_contains_every_route_the_server_exposes() -> None:
    expected = {(route.methods[0], route.template) for route in ROUTES}
    published = _help_endpoint_rows()
    assert expected <= published, f"the help table omits {sorted(expected - published)}"
    # The two unimplemented annotation routes must say so where the table says availability.
    text = help_module.full_markdown()
    for route in ROUTES:
        if _route_availability(route) != "live":
            row = next(
                line
                for line in text.splitlines()
                if line.startswith(f"| `{route.methods[0]}` | `{route.template}`")
            )
            assert "501" in row


def test_help_quick_start_names_the_five_minimal_calls_in_order() -> None:
    text = help_module.full_markdown()
    calls = [
        "GET  /v1/contract",
        "GET  /v1/whoami",
        "GET  /v1/documents",
        "POST /v1/annotations",
        "POST /v1/suggestions",
    ]
    positions = [text.index(call) for call in calls]
    assert positions == sorted(positions), "the quick-start sequence is out of order"
    # The sequence must be a code block, so it gets its own copy card.
    section = dict(help_module.SECTIONS)["本机 HTTP API：智能体直接读库"]
    assert section.count("```") >= 16, "the new snippets are not fenced blocks"


def _fenced(markdown: str) -> list[str]:
    """Independent fence scan: the (language, code) pairs a plain Markdown reader would see."""
    blocks: list[str] = []
    lines = markdown.splitlines()
    index = 0
    while index < len(lines):
        stripped = lines[index].lstrip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            marker = stripped[:3]
            code: list[str] = []
            cursor = index + 1
            while cursor < len(lines) and not lines[cursor].lstrip().startswith(marker):
                code.append(lines[cursor])
                cursor += 1
            blocks.append("\n".join(code))
            index = cursor + 1
        else:
            index += 1
    return blocks


def test_the_new_snippets_are_byte_exact_copy_payloads() -> None:
    """The card copies ``HelpPart.text``; it must equal an independent reading of the fence."""
    section = dict(help_module.SECTIONS)["本机 HTTP API：智能体直接读库"]
    parsed = [
        part.text for part in help_module.section_parts(section) if part.kind == "code"
    ]
    assert parsed, "the API section lost its snippets"
    # The three newest blocks: quick start, curl suggestion, Python urllib suggestion.
    quick = next(text for text in parsed if "1. GET  /v1/contract" in text)
    assert "POST /v1/suggestions" in quick
    curl = next(text for text in parsed if "curl -s -X POST" in text)
    assert "/v1/suggestions" in curl and '"severity": "medium"' in curl
    python = next(text for text in parsed if "/v1/implementation" in text)
    assert "urllib.request.Request" in python and '"result"' in python
    assert "/v1/suggestions" in python
    # Every code part in the section is exactly a fenced block: no fence leaks into the payload,
    # and the clipboard text is the source text (the existing snippet test checks the UI cards).
    scanned = _fenced(section)
    for text in parsed:
        assert text in scanned, "a parsed snippet does not match the raw fenced block"
        assert not text.lstrip().startswith("```")


# ------------------------------------------------------------------------------- the dialog


def _optimization_payload() -> dict:
    return {
        "status": "all",
        "count": 2,
        "counts": {"pending": 1, "accepted": 1, "rejected": 0, "implemented": 0},
        "suggestions": [
            {
                "id": 11,
                "staged_id": 11,
                "live_id": None,
                "area": "retrieval",
                "title": "为相关文档建一个真正的相似度索引",
                "detail": "现在 related 只是标题检索。",
                "evidence": "related 的回复里 method=search_title。",
                "expected_effect": "相关文档不再依赖标题用词。",
                "severity": "high",
                "severity_label": "高",
                "status": "pending",
                "status_label": "待确认",
                "source": "agent",
                "created_at": "2026-10-18T12:00:00+00:00",
                "reviewed_at": "",
                "actions": ["accept", "reject"],
            },
            {
                "id": 3,
                "staged_id": None,
                "live_id": 3,
                "area": "api",
                "title": "让批注接口可用",
                "detail": "annotations 现在返回 501。",
                "evidence": "POST /v1/annotations 的回复。",
                "expected_effect": "智能体能提交批注。",
                "severity": "low",
                "severity_label": "低",
                "status": "accepted",
                "status_label": "已接受",
                "source": "agent",
                "created_at": "2026-10-18T11:00:00+00:00",
                "reviewed_at": "2026-10-18T11:30:00+00:00",
                "actions": ["implement"],
            },
        ],
    }


def _qt_host():
    from PySide6.QtWidgets import QApplication, QPushButton, QWidget

    from knowledge_base.ui.optimization import OptimizationMixin

    class _Host(QWidget, OptimizationMixin):
        def __init__(self) -> None:
            QWidget.__init__(self, None)
            self._status = None
            self.calls: list[tuple[str, dict]] = []
            self.optimization_button = QPushButton("优化建议")
            self.optimization_dialog = None
            self.optimization_tree = None
            self._optimization_payload: dict = {}
            self._optimization_items: list[dict] = []
            self._optimization_by_id: dict = {}
            self._optimization_counts: dict = {}

        def statusBar(self):  # noqa: N802 - mirrors QMainWindow
            if self._status is None:
                from PySide6.QtWidgets import QStatusBar

                self._status = QStatusBar(self)
            return self._status

        def run_light(self, op: str, **args) -> None:
            self.calls.append((op, args))

        def _submit(self, *_args, **_kwargs) -> int:
            return 0

    app = QApplication.instance() or QApplication([])
    host = _Host()
    host.open_optimization_suggestions()
    app.processEvents()
    return app, host


def test_the_dialog_lists_suggestions_and_offers_only_the_valid_verdicts() -> None:
    pytest.importorskip("PySide6")
    app, host = _qt_host()
    try:
        host._render_optimization(_optimization_payload())
        app.processEvents()
        tree = host.optimization_tree
        assert tree.topLevelItemCount() == 2
        first = tree.topLevelItem(0)
        assert first.text(0) == "retrieval"
        assert first.text(1) == "高"
        assert first.text(2) == "为相关文档建一个真正的相似度索引"
        assert first.text(3) == "待确认"
        assert host.optimization_button.text() == "优化建议 (1)"

        # Pending: accept/reject enabled, implement not.
        tree.setCurrentItem(first)
        app.processEvents()
        assert host.optimization_accept_button.isEnabled()
        assert host.optimization_reject_button.isEnabled()
        assert not host.optimization_implement_button.isEnabled()
        detail = host.optimization_detail.toPlainText()
        for needle in (
            "为相关文档建一个真正的相似度索引",
            "现在 related 只是标题检索。",
            "related 的回复里 method=search_title。",
            "相关文档不再依赖标题用词。",
            "严重程度：高",
        ):
            assert needle in detail, f"the detail pane never shows {needle!r}"

        # Accept asks the backend for exactly this staged row.
        host.optimization_accept_button.click()
        assert host.calls[-1] == ("optimization_accept", {"ids": [11]})
        # Reject likewise.
        host.optimization_reject_button.click()
        assert host.calls[-1] == ("optimization_reject", {"ids": [11]})

        # Accepted: only 标记已实现 is offered.
        tree.setCurrentItem(tree.topLevelItem(1))
        app.processEvents()
        assert not host.optimization_accept_button.isEnabled()
        assert not host.optimization_reject_button.isEnabled()
        assert host.optimization_implement_button.isEnabled()
        host.optimization_implement_button.click()
        assert host.calls[-1] == ("optimization_implement", {"id": 3})

        # 复制 copies the selected suggestion's identity and all three prose fields.
        from PySide6.QtWidgets import QApplication

        host.optimization_copy_button.click()
        text = QApplication.clipboard().text()
        assert "让批注接口可用" in text
        assert "annotations 现在返回 501。" in text
        assert "POST /v1/annotations 的回复。" in text
        assert "智能体能提交批注。" in text
        assert "状态：已接受" in text
    finally:
        host.optimization_dialog.close()
        host.close()
        app.processEvents()


def test_the_dialog_reports_a_verdict_and_refreshes_itself() -> None:
    pytest.importorskip("PySide6")
    app, host = _qt_host()
    try:
        host._render_optimization(_optimization_payload())
        host._finish_optimization_write(
            "optimization_accept",
            1,
            {"accepted": 1, "counts": {"pending": 0, "accepted": 2, "rejected": 0, "implemented": 0}},
        )
        app.processEvents()
        assert "已接受 1 条优化建议" in host.optimization_result.text()
        assert ("optimization_suggestions", {"status": "all"}) in host.calls
        assert host.optimization_button.text() == "优化建议"
    finally:
        host.optimization_dialog.close()
        host.close()
        app.processEvents()
