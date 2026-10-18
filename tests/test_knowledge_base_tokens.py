"""Offline tests for the API token layer.

Nothing here starts Qt or the model, and nothing reads the real database: the token layer is pure
stdlib, which is exactly what makes it safe to add while the rest of the service is being edited.
"""

from __future__ import annotations

import hashlib
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "knowledge_base"))

from knowledge_base.tokens import (  # noqa: E402
    PREFIX_LENGTH,
    SCOPES,
    VALIDITIES,
    VALIDITY_KEYS,
    ApiToken,
    InMemoryTokenStore,
    check,
    covers,
    generate_token,
    hash_token,
    parse_validity,
    token_prefix,
)

NOW = datetime(2026, 10, 18, 3, 0, 0, tzinfo=timezone.utc)
URL_SAFE = re.compile(r"^[A-Za-z0-9_-]+$")


def make_token(
    *,
    scope: str = "read",
    expires_at: datetime | None = None,
    revoked_at: datetime | None = None,
    bound_task_id: str | None = None,
) -> ApiToken:
    return ApiToken(
        id="token-1",
        name="test token",
        scope=scope,
        prefix="AbCdEf12",
        token_hash="a" * 64,
        created_at=NOW,
        expires_at=expires_at,
        revoked_at=revoked_at,
        bound_task_id=bound_task_id,
    )


# --------------------------------------------------------------------- generation & hashing


def test_generate_token_is_url_safe_and_has_256_bits() -> None:
    tokens = {generate_token() for _ in range(200)}
    assert len(tokens) == 200, "a repeated token means the generator is not random"
    for token in tokens:
        assert len(token) >= 43, token
        assert URL_SAFE.match(token), token
    # token_urlsafe(32) encodes 32 bytes; the decode must round-trip to exactly 32 bytes.
    import base64

    for token in list(tokens)[:5]:
        padded = token + "=" * (-len(token) % 4)
        assert len(base64.urlsafe_b64decode(padded)) == 32


def test_token_prefix_is_the_first_eight_characters() -> None:
    token = generate_token()
    assert token_prefix(token) == token[:PREFIX_LENGTH]
    assert len(token_prefix(token)) == 8
    assert token_prefix("short") == "short"


def test_hash_token_is_stable_sha256_hex() -> None:
    token = "a-token-with-enough-entropy"
    expected = hashlib.sha256(token.encode("utf-8")).hexdigest()
    assert hash_token(token) == expected
    assert hash_token(token) == hash_token(token)
    assert hash_token(token) != hash_token(token + "x")
    assert len(hash_token(token)) == 64
    int(hash_token(token), 16)  # hex, not base64


# --------------------------------------------------------------------------- validity choices


def test_validity_choices_have_stable_keys_and_chinese_labels() -> None:
    assert VALIDITY_KEYS == ("1h", "24h", "7d", "30d", "never")
    assert [option.key for option in VALIDITIES] == list(VALIDITY_KEYS)
    assert all(option.label for option in VALIDITIES)
    assert [option.seconds for option in VALIDITIES] == [
        3600,
        86400,
        7 * 86400,
        30 * 86400,
        None,
    ]


@pytest.mark.parametrize(
    ("key", "delta"),
    [
        ("1h", timedelta(hours=1)),
        ("24h", timedelta(hours=24)),
        ("7d", timedelta(days=7)),
        ("30d", timedelta(days=30)),
    ],
)
def test_parse_validity_returns_an_expiry(key: str, delta: timedelta) -> None:
    assert parse_validity(key, NOW) == NOW + delta


def test_parse_validity_never_returns_none() -> None:
    assert parse_validity("never", NOW) is None


def test_parse_validity_rejects_an_unknown_key() -> None:
    with pytest.raises(ValueError) as info:
        parse_validity("2h", NOW)
    assert "unknown validity" in str(info.value)
    assert "1h" in str(info.value)


# ------------------------------------------------------------------------------ scope order


def test_covers_orders_read_annotate_content() -> None:
    assert [option.key for option in SCOPES] == ["read", "annotate", "content"]
    assert covers("read", "read")
    assert covers("annotate", "read")
    assert covers("content", "read")
    assert covers("annotate", "annotate")
    assert covers("content", "annotate")
    assert covers("content", "content")
    assert not covers("read", "annotate")
    assert not covers("read", "content")
    assert not covers("annotate", "content")


def test_covers_unknown_values_fail_closed() -> None:
    assert not covers("annotate", "admin")
    assert not covers("admin", "read")
    assert not covers("", "read")


# ----------------------------------------------------------------------------------- check


def test_check_missing_token() -> None:
    assert check(None, required_scope="read", now=NOW) == (False, "missing")


def test_check_unknown_token_is_distinguished_from_missing() -> None:
    assert check(None, required_scope="read", now=NOW, presented=True) == (
        False,
        "unknown",
    )


def test_check_expired_token() -> None:
    token = make_token(expires_at=NOW - timedelta(seconds=1))
    assert check(token, required_scope="read", now=NOW) == (False, "expired")


def test_check_revoked_token() -> None:
    token = make_token(revoked_at=NOW - timedelta(minutes=1))
    assert check(token, required_scope="read", now=NOW) == (False, "revoked")


def test_check_insufficient_scope() -> None:
    token = make_token(scope="read")
    assert check(token, required_scope="annotate", now=NOW) == (
        False,
        "insufficient_scope",
    )


def test_check_task_mismatch_and_match() -> None:
    token = make_token(scope="read", bound_task_id="task-a")
    assert check(token, required_scope="read", now=NOW, task_id="task-b") == (
        False,
        "task_mismatch",
    )
    assert check(token, required_scope="read", now=NOW) == (False, "task_mismatch")
    assert check(token, required_scope="read", now=NOW, task_id="task-a") == (
        True,
        "ok",
    )


def test_check_ok_for_a_valid_read_token() -> None:
    assert check(make_token(), required_scope="read", now=NOW) == (True, "ok")


def test_revoked_outranks_expired() -> None:
    """Pinned precedence: an explicit revoke is the reason reported, even after expiry."""
    token = make_token(
        revoked_at=NOW - timedelta(minutes=5),
        expires_at=NOW - timedelta(days=1),
    )
    assert check(token, required_scope="read", now=NOW) == (False, "revoked")


def test_insufficient_scope_outranks_task_mismatch() -> None:
    """Pinned precedence: the mode/scope failure is reported before the binding failure."""
    token = make_token(scope="read", bound_task_id="task-a")
    assert check(
        token, required_scope="annotate", now=NOW, task_id="task-b"
    ) == (False, "insufficient_scope")


def test_expiry_instant_itself_is_expired() -> None:
    token = make_token(expires_at=NOW)
    assert check(token, required_scope="read", now=NOW) == (False, "expired")


def test_naive_now_is_interpreted_as_utc() -> None:
    token = make_token(expires_at=NOW + timedelta(hours=1))
    naive_now = NOW.replace(tzinfo=None)
    assert check(token, required_scope="read", now=naive_now) == (True, "ok")


# --------------------------------------------------------------------------- token store


def test_create_returns_plaintext_once_and_stores_only_the_hash() -> None:
    store = InMemoryTokenStore()
    token, plaintext = store.create("agent", scope="annotate", validity="1h", now=NOW)

    assert token.token_hash == hash_token(plaintext)
    assert token.prefix == plaintext[:PREFIX_LENGTH]
    assert token.scope == "annotate"
    assert token.expires_at == NOW + timedelta(hours=1)
    assert store.find_by_hash(hash_token(plaintext)) is not None
    # The plaintext is not a lookup key: only the digest is stored.
    assert store.find_by_hash(plaintext) is None

    # The only way to get the plaintext is the return value of create; no read path exposes it.
    listed = store.list_tokens()
    assert len(listed) == 1
    assert plaintext not in repr(listed)
    assert plaintext not in repr(token)
    assert "token_hash" not in token.public_dict()
    assert plaintext not in repr(token.public_dict())


def test_create_defaults_to_annotate_and_24h() -> None:
    store = InMemoryTokenStore()
    token, _plaintext = store.create("default", now=NOW)
    assert token.scope == "annotate"
    assert token.expires_at == NOW + timedelta(hours=24)
    assert token.bound_task_id is None
    assert token.use_count == 0
    assert token.last_used_at is None
    assert token.revoked_at is None


def test_create_supports_never_and_a_bound_task() -> None:
    store = InMemoryTokenStore()
    token, _plaintext = store.create(
        "bound", scope="content", validity="never", now=NOW, bound_task_id="task-7"
    )
    assert token.expires_at is None
    assert token.bound_task_id == "task-7"
    assert token.scope == "content"


def test_create_rejects_unknown_scope_and_validity() -> None:
    store = InMemoryTokenStore()
    with pytest.raises(ValueError):
        store.create("bad-scope", scope="admin", now=NOW)
    with pytest.raises(ValueError):
        store.create("bad-validity", validity="2h", now=NOW)
    with pytest.raises(ValueError):
        store.create("", now=NOW)


def test_touch_increments_use_count_and_records_time() -> None:
    clock = [NOW]
    store = InMemoryTokenStore(clock=lambda: clock[0])
    token, _plaintext = store.create("used", now=NOW)

    first = store.touch(token)
    assert first.use_count == 1
    assert first.last_used_at == NOW

    clock[0] = NOW + timedelta(minutes=5)
    second = store.touch(first)
    assert second.use_count == 2
    assert second.last_used_at == clock[0]

    stored = store.find_by_hash(token.token_hash)
    assert stored is not None
    assert stored.use_count == 2
    assert stored.last_used_at == clock[0]
    # touch returns a snapshot, not the stored object itself.
    assert second is not stored


def test_revoke_is_idempotent_and_keeps_the_first_timestamp() -> None:
    clock = [NOW]
    store = InMemoryTokenStore(clock=lambda: clock[0])
    token, _plaintext = store.create("revoked", now=NOW)

    assert store.revoke(token.id) is True
    first = store.find_by_hash(token.token_hash)
    assert first is not None and first.revoked_at == NOW

    clock[0] = NOW + timedelta(hours=1)
    assert store.revoke(token.id) is False, "a second revoke must not rewrite the timestamp"
    second = store.find_by_hash(token.token_hash)
    assert second is not None and second.revoked_at == NOW

    assert store.revoke("does-not-exist") is False
    # A revoked token is still findable, which is what lets check() answer "revoked" rather than
    # pretending the token never existed.
    assert store.find_by_hash(token.token_hash) is not None


def test_list_tokens_is_newest_first_and_returns_snapshots() -> None:
    store = InMemoryTokenStore()
    older, _ = store.create("older", now=NOW - timedelta(hours=2))
    newer, _ = store.create("newer", now=NOW)
    listed = store.list_tokens()
    assert [token.id for token in listed] == [newer.id, older.id]

    listed[0].name = "mutated"
    assert store.list_tokens()[0].name == "newer", "list_tokens must not leak the stored object"


def test_public_dict_is_safe_and_json_friendly() -> None:
    store = InMemoryTokenStore()
    token, plaintext = store.create("visible", now=NOW)
    data = token.public_dict()
    assert data["prefix"] == plaintext[:PREFIX_LENGTH]
    assert data["name"] == "visible"
    assert data["created_at"] == NOW.isoformat()
    assert data["expires_at"] is not None
    assert "token_hash" not in data
    assert "plaintext" not in data
    assert plaintext not in str(data)
