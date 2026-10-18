"""Wiring tests for the local HTTP API: the SQLite token store, the operations and the README.

These are the seams the API author could not test before the wiring landed: a real ``Database``
behind the token store, a real ``BackendService`` starting/stopping the listener, an operation
that returns a plaintext exactly once, audit rows appearing after a real HTTP request, and the
task README pointing at the live API **without** carrying a credential.

No model, no Qt and no fixture database outside ``tmp_path``.  Each ``BackendService`` binds an
ephemeral loopback port and is closed in a ``finally`` block, so the listener cannot leak between
tests.
"""

from __future__ import annotations

import json
import re
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "knowledge_base"))

from knowledge_base import agent  # noqa: E402
from knowledge_base.api_server import read_discovery  # noqa: E402
from knowledge_base.service import BackendService  # noqa: E402
from knowledge_base.store import SCHEMA_VERSION, Database  # noqa: E402
from knowledge_base.tokens import (  # noqa: E402
    PREFIX_LENGTH,
    SqliteTokenStore,
    hash_token,
)

NOW = datetime(2026, 10, 18, 3, 0, 0, tzinfo=timezone.utc)


def wait_for(predicate, timeout: float = 3.0) -> bool:
    """Poll a cheap predicate; audit writes happen on the handler thread after the response."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


def call(
    url: str,
    path: str = "/v1/whoami",
    *,
    token: str | None = None,
    method: str = "GET",
    body: object | None = None,
) -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = Request(url + path, data=data, method=method)
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    if data is not None:
        request.add_header("Content-Type", "application/json")
    try:
        with urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


# ---------------------------------------------------------------- SqliteTokenStore contract


def test_sqlite_store_persists_and_returns_the_plaintext_exactly_once(tmp_path: Path) -> None:
    path = tmp_path / "tokens.db"
    database = Database(path)
    try:
        store = SqliteTokenStore(database)
        token, plaintext = store.create("持久化", scope="annotate", validity="24h", now=NOW)

        assert token.prefix == plaintext[:PREFIX_LENGTH]
        assert token.token_hash == hash_token(plaintext)
        assert token.expires_at == NOW + timedelta(hours=24)
        assert store.find_by_hash(hash_token(plaintext)) is not None
        # The plaintext itself is not a lookup key: only the digest is stored.
        assert store.find_by_hash(plaintext) is None

        listed = store.list_tokens()
        assert [item.id for item in listed] == [token.id]
        assert plaintext not in repr(listed)
        assert plaintext not in repr(token.public_dict())
        assert "token_hash" not in token.public_dict()
    finally:
        database.close()

    reopened = Database(path)
    try:
        again = SqliteTokenStore(reopened)
        found = again.find_by_hash(hash_token(plaintext))
        assert found is not None, "a token must survive a service restart"
        assert found.id == token.id
        assert found.name == "持久化"
        assert found.token_hash == hash_token(plaintext)
    finally:
        reopened.close()


def test_sqlite_store_find_returns_expired_rows_too(tmp_path: Path) -> None:
    database = Database(tmp_path / "expired.db")
    try:
        store = SqliteTokenStore(database)
        token, plaintext = store.create(
            "expired", scope="read", validity="1h", now=NOW - timedelta(hours=2)
        )
        found = store.find_by_hash(hash_token(plaintext))
        assert found is not None, "an expired token must still be findable so check() can say why"
        assert found.id == token.id
        assert found.expires_at is not None and found.expires_at < NOW
    finally:
        database.close()


def test_sqlite_store_revoke_is_idempotent_and_touch_counts(tmp_path: Path) -> None:
    clock = [NOW]
    database = Database(tmp_path / "tokens.db")
    try:
        store = SqliteTokenStore(database, clock=lambda: clock[0])
        token, _plaintext = store.create("used", now=NOW)

        first = store.touch(token)
        assert (first.use_count, first.last_used_at) == (1, NOW)
        clock[0] = NOW + timedelta(minutes=5)
        second = store.touch(first)
        assert (second.use_count, second.last_used_at) == (2, clock[0])

        clock[0] = NOW + timedelta(minutes=10)
        assert store.revoke(token.id) is True
        revoked = store.find_by_hash(token.token_hash)
        assert revoked is not None and revoked.revoked_at == clock[0]

        clock[0] = NOW + timedelta(hours=1)
        assert store.revoke(token.id) is False, "a second revoke must not rewrite the timestamp"
        again = store.find_by_hash(token.token_hash)
        assert again is not None and again.revoked_at == revoked.revoked_at
        assert store.revoke("does-not-exist") is False
    finally:
        database.close()


# ----------------------------------------------------------------------- schema migration


def test_a_v7_database_upgrades_to_v8_and_keeps_its_data(tmp_path: Path) -> None:
    path = tmp_path / "v7.db"
    database = Database(path)
    try:
        document_id = database.insert_document(
            source_id=None,
            abs_path=str(tmp_path / "a.md"),
            rel_path="a.md",
            title="a",
            sha256="a" * 64,
            size=1,
            mtime_ns=1,
            front_matter={"tags": ["keep"]},
        )
        chunk_id = database.insert_chunk(
            doc_id=document_id,
            ordinal=0,
            heading_path="H",
            body="正文",
            sha256="c" * 64,
            start_line=1,
            end_line=1,
        )
        database.add_facet_if_missing(
            chunk_id=chunk_id, doc_id=document_id, dimension="tag", value="要保留"
        )
        database.commit()
        assert database.get_meta("schema_version") == str(SCHEMA_VERSION)
    finally:
        database.close()

    # Simulate what a previous release left behind: stamped v7, no API tables.
    connection = sqlite3.connect(str(path))
    connection.execute("DROP TABLE api_tokens")
    connection.execute("DROP TABLE api_audit")
    connection.execute("UPDATE meta SET value = '7' WHERE key = 'schema_version'")
    connection.commit()
    connection.close()

    upgraded = Database(path)
    try:
        assert SCHEMA_VERSION == 10
        assert upgraded.get_meta("schema_version") == str(SCHEMA_VERSION)
        tables = {
            str(row["name"])
            for row in upgraded.query("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert {"api_tokens", "api_audit"} <= tables
        # The migration keeps existing knowledge data untouched.
        assert upgraded.facet_exists(chunk_id, "tag", "要保留")
        assert upgraded.query("SELECT COUNT(*) AS n FROM api_tokens")[0]["n"] == 0
        # And the new tables are usable immediately, without a second open.
        store = SqliteTokenStore(upgraded)
        token, plaintext = store.create("升级后", now=NOW)
        assert token.id
        assert store.find_by_hash(hash_token(plaintext)) is not None
    finally:
        upgraded.close()


def test_a_fresh_database_starts_at_the_current_schema_version_with_empty_api_tables(
    tmp_path: Path,
) -> None:
    database = Database(tmp_path / "fresh.db")
    try:
        assert database.get_meta("schema_version") == str(SCHEMA_VERSION)
        assert database.query("SELECT COUNT(*) AS n FROM api_tokens")[0]["n"] == 0
        assert database.query("SELECT COUNT(*) AS n FROM api_audit")[0]["n"] == 0
    finally:
        database.close()


# ------------------------------------------------------------------ service operations


def test_api_token_create_returns_plaintext_once_and_list_never_contains_it(
    tmp_path: Path,
) -> None:
    service = BackendService(tmp_path / "service.db")
    try:
        created = service.dispatch(
            "api_token_create",
            {"name": "外部智能体", "scope": "read", "validity": "24h"},
        )
        plaintext = created["plaintext"]
        assert plaintext and created["token"]["prefix"] == plaintext[:PREFIX_LENGTH]
        assert created["token"]["scope"] == "read"
        assert "token_hash" not in created["token"]
        # The create reply may carry it (that is the one moment), but the list/status siblings
        # must not - neither in their JSON nor in any nested token record.
        assert plaintext not in json.dumps(created["tokens"], ensure_ascii=False)
        assert plaintext not in json.dumps(created["status"], ensure_ascii=False)

        listed = service.dispatch("api_token_list", {})
        assert listed["count"] == 1
        assert listed["tokens"][0]["prefix"] == plaintext[:PREFIX_LENGTH]
        dumped = json.dumps(listed, ensure_ascii=False)
        assert plaintext not in dumped
        assert "token_hash" not in dumped

        status = service.dispatch("api_status", {})
        assert status["running"] is True
        assert status["enabled"] is True
        assert status["url"].startswith("http://127.0.0.1:")
        assert status["token_count"] == 1
        assert status["audit_count"] == 0
        discovery = Path(status["discovery_path"])
        assert discovery.name == "api.json"
        assert discovery.exists()
        assert read_discovery(discovery)["url"] == status["url"]
        assert plaintext not in discovery.read_text(encoding="utf-8")
    finally:
        service.close()


def test_an_http_request_is_persisted_in_api_audit(tmp_path: Path) -> None:
    service = BackendService(tmp_path / "audit.db")
    try:
        created = service.dispatch(
            "api_token_create", {"name": "audit", "scope": "read", "validity": "1h"}
        )
        token = created["plaintext"]
        url = service.api.url

        assert call(url, token=token)[0] == 200
        assert wait_for(
            lambda: service.dispatch("api_status", {})["audit_count"] >= 1
        ), "the 200 was not audited"

        status = service.dispatch("api_status", {"audit_limit": 10})
        row = status["last_audit"][0]
        assert row["endpoint"] == "/v1/whoami"
        assert row["status"] == 200
        assert row["scope"] == "read"
        stored = service.db.query(
            "SELECT endpoint, method, status, scope, token_id, bytes FROM api_audit "
            "ORDER BY id DESC LIMIT 1"
        )[0]
        assert stored["endpoint"] == "/v1/whoami"
        assert stored["method"] == "GET"
        assert stored["status"] == 200
        assert stored["token_id"]
        assert int(stored["bytes"]) > 0

        # An unauthenticated request is audited too, with no token id and no scope.
        assert call(url)[0] == 401
        assert wait_for(
            lambda: service.dispatch("api_status", {})["audit_count"] >= 2
        ), "the 401 was not audited"
        unauth = service.db.query(
            "SELECT status, scope, token_id FROM api_audit WHERE status=401 ORDER BY id DESC LIMIT 1"
        )[0]
        assert unauth["scope"] is None and unauth["token_id"] is None
    finally:
        service.close()


def test_api_set_enabled_stops_and_restarts_the_listener(tmp_path: Path) -> None:
    service = BackendService(tmp_path / "toggle.db")
    try:
        first_url = service.api.url
        discovery = Path(service.dispatch("api_status", {})["discovery_path"])
        assert discovery.exists()

        stopped = service.dispatch("api_set_enabled", {"enabled": False})
        assert stopped["enabled"] is False
        assert stopped["running"] is False
        assert stopped["changed"] is True
        assert not discovery.exists(), "stopping must remove the discovery file"
        with pytest.raises((URLError, OSError)):
            urlopen(first_url + "/v1/whoami", timeout=1)

        started = service.dispatch("api_set_enabled", {"enabled": True})
        assert started["enabled"] is True
        assert started["running"] is True
        assert started["changed"] is True
        assert started["url"].startswith("http://127.0.0.1:")
        assert discovery.exists()
        assert read_discovery(discovery)["url"] == started["url"]
    finally:
        service.close()


def test_api_starts_only_when_meta_says_it_is_enabled(tmp_path: Path) -> None:
    path = tmp_path / "disabled.db"
    # A user (or an older release) can leave the flag off before the service is built.
    database = Database(path)
    try:
        database.set_meta("api_enabled", "0")
    finally:
        database.close()

    service = BackendService(path)
    try:
        assert service.api.running is False
        status = service.dispatch("api_status", {})
        assert status["enabled"] is False
        assert status["running"] is False
        assert status["url"] is None
        assert not Path(status["discovery_path"]).exists()

        started = service.dispatch("api_set_enabled", {"enabled": True})
        assert started["changed"] is True
        assert started["enabled"] is True and started["running"] is True
    finally:
        service.close()


# ------------------------------------------------------------------------- task README


def test_task_readme_points_at_the_api_without_carrying_a_token(tmp_path: Path) -> None:
    service = BackendService(tmp_path / "readme.db")
    try:
        created = service.dispatch(
            "api_token_create", {"name": "交给外部智能体", "scope": "annotate", "validity": "24h"}
        )
        plaintext = created["plaintext"]

        exported = agent.export_task(
            tmp_path / "queue",
            documents=[{"id": 1, "text": "hello"}],
            labels=[],
            identifier="task-api",
            api_url=service.api.url,
        )
        folder = Path(exported["folder"])
        readme = (folder / "README.md").read_text(encoding="utf-8")

        assert "## 本机 API（可选）" in readme
        assert "api.json" in readme
        assert "Authorization: Bearer <token>" in readme
        # The README must send the agent to the self-description endpoint first, and the summary
        # here is only the fallback. This is the contract between the task package and the live API.
        assert "GET /v1/contract" in readme
        assert readme.index("GET /v1/contract") < readme.index("/v1/whoami")
        for endpoint in ("/v1/contract", "/v1/whoami", "/v1/taxonomy", "/v1/documents", "/v1/search"):
            assert endpoint in readme
        assert "501" in readme, "the write endpoint's phase must be stated"
        assert "待审核变更" in readme, "writes are staged for review, not applied"
        assert "urllib.request" in readme and "curl" in readme
        assert service.api.url in readme

        # No credential text anywhere: the only Bearer arguments are the placeholder.
        assert plaintext not in readme
        assert hash_token(plaintext) not in readme
        assert set(re.findall(r"Bearer\s+([^\s\"'`]+)", readme)) == {"<token>"}

        metadata = json.loads((folder / "task.json").read_text(encoding="utf-8"))
        assert metadata["api_url"] == service.api.url
        assert plaintext not in json.dumps(metadata, ensure_ascii=False)
    finally:
        service.close()
