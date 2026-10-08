"""Tests for model management: source ordering, preset deployment and offline packs.

No network is involved: the preset path is exercised with a fake model on disk, which is
exactly what the "with model" installer ships.
"""

from __future__ import annotations

import sys
import threading
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "knowledge_base"))

from knowledge_base import model_store  # noqa: E402

REPO = "Qdrant/bge-small-zh-v1.5"


def _fake_model(folder: Path, *, flat: bool = True) -> Path:
    """A minimal directory that looks like an ONNX model to the store."""
    folder.mkdir(parents=True, exist_ok=True)
    if flat:
        (folder / "model_optimized.onnx").write_bytes(b"onnx-bytes")
        (folder / "tokenizer.json").write_text("{}", encoding="utf-8")
        return folder
    snapshot = folder / "snapshots" / "deadbeef"
    snapshot.mkdir(parents=True)
    (snapshot / "model_optimized.onnx").write_bytes(b"onnx-bytes")
    (snapshot / "tokenizer.json").write_text("{}", encoding="utf-8")
    (folder / "refs").mkdir(parents=True, exist_ok=True)
    (folder / "refs" / "main").write_text("deadbeef", encoding="utf-8")
    return folder


def test_sources_put_the_configured_endpoint_first() -> None:
    sources = model_store.sources_for("https://mirror.example.com")
    assert sources[0][1] == "https://mirror.example.com"
    names = [name for name, _url in sources]
    assert "hf-mirror.com" in names
    # No duplicates when the user endpoint is one of the built-ins.
    again = model_store.sources_for("https://hf-mirror.com")
    assert len({url for _name, url in again}) == len(again)


def test_default_order_prefers_the_china_mirror() -> None:
    assert model_store.sources_for(None)[0][1] == "https://hf-mirror.com"


def test_find_preset_accepts_a_flat_folder(tmp_path: Path) -> None:
    app = tmp_path / "app"
    _fake_model(app / "models", flat=True)
    found = model_store.find_bundled_model(app, REPO)
    assert found is not None
    assert (found / "model_optimized.onnx").exists()


def test_find_preset_accepts_a_cache_tree(tmp_path: Path) -> None:
    app = tmp_path / "app"
    _fake_model(app / "models" / ("models--" + REPO.replace("/", "--")), flat=False)
    found = model_store.find_bundled_model(app, REPO)
    assert found is not None
    assert any(found.rglob("*.onnx"))


def test_find_preset_searches_the_install_root(tmp_path: Path) -> None:
    """The tool lives in tools/knowledge_base, so the install root is a valid location too."""
    app = tmp_path / "app" / "tools" / "knowledge_base"
    app.mkdir(parents=True)
    _fake_model(tmp_path / "app" / "models", flat=True)
    assert model_store.find_bundled_model(app, REPO) is not None


def test_no_preset_returns_none(tmp_path: Path) -> None:
    assert model_store.find_bundled_model(tmp_path / "nothing", REPO) is None


def test_deploy_copies_a_flat_preset_into_the_cache(tmp_path: Path) -> None:
    app = tmp_path / "app"
    _fake_model(app / "models", flat=True)
    cache = tmp_path / "cache"

    deployed = model_store.deploy_bundled_model(app, REPO, cache)

    assert deployed is True
    target = cache / ("models--" + REPO.replace("/", "--"))
    assert any(target.rglob("*.onnx"))
    assert (target / "refs" / "main").read_text(encoding="utf-8") == "preset"
    assert not (cache / (target.name + ".incoming")).exists()


def test_deploy_keeps_an_existing_cache_untouched(tmp_path: Path) -> None:
    app = tmp_path / "app"
    _fake_model(app / "models", flat=True)
    cache = tmp_path / "cache"
    existing = cache / ("models--" + REPO.replace("/", "--"))
    _fake_model(existing, flat=False)

    assert model_store.deploy_bundled_model(app, REPO, cache) is True
    # The already-deployed snapshot must win (no re-copy from the preset).
    assert (existing / "snapshots" / "deadbeef" / "model_optimized.onnx").exists()
    assert not (existing / "snapshots" / "preset").exists()


def test_deploy_without_a_preset_is_a_no_op(tmp_path: Path) -> None:
    assert model_store.deploy_bundled_model(tmp_path / "app", REPO, tmp_path / "cache") is False


def test_offline_pack_round_trip(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    _fake_model(cache / ("models--" + REPO.replace("/", "--")), flat=False)
    archive = tmp_path / "pack.zip"

    model_store.export_offline_pack(cache, REPO, archive)

    assert archive.exists()
    with zipfile.ZipFile(archive) as bundle:
        names = bundle.namelist()
    assert any(name.endswith("model_optimized.onnx") for name in names)
    assert any(name.endswith("tokenizer.json") for name in names)


def test_export_requires_a_downloaded_model(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        model_store.export_offline_pack(tmp_path / "cache", REPO, tmp_path / "pack.zip")


def test_environment_summary_lists_sources() -> None:
    summary = model_store.environment_summary()
    assert summary["sources"]
    assert summary["sources"][0]["endpoint"].startswith("https://")
    assert "bundled_root" in summary


# --------------------------------------------------------------- chunked transfer


class _FakeResponse:
    def __init__(self, status: int, body: bytes = b"", headers: dict | None = None) -> None:
        self.status_code = status
        self.content = body
        self.headers = headers or {}

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def __enter__(self):
        return self

    def __exit__(self, *_exc) -> bool:
        return False


class _FakeSession:
    """Serves a byte string, honouring Range, and can fail on request."""

    def __init__(self, payload: bytes, *, fail_first: int = 0) -> None:
        self.payload = payload
        self.fail_first = fail_first
        self.headers = {"User-Agent": "test"}
        self.requests: list[str] = []

    def head(self, _url, **_kwargs):
        return _FakeResponse(200, headers={"Content-Length": str(len(self.payload))})

    def get(self, _url, headers=None, **_kwargs):
        self.requests.append((headers or {}).get("Range", "full"))
        if self.fail_first > 0:
            self.fail_first -= 1
            raise ConnectionResetError(10054, "reset by peer")
        span = (headers or {}).get("Range")
        if not span:
            return _FakeResponse(200, self.payload)
        start_text, _, end_text = span.replace("bytes=", "").partition("-")
        start = int(start_text)
        end = int(end_text) if end_text else len(self.payload) - 1
        return _FakeResponse(206, self.payload[start : end + 1])


def test_remote_size_reads_content_length() -> None:
    session = _FakeSession(b"x" * 1234)
    assert model_store._remote_size(session, "http://example/model.onnx") == 1234


def test_chunked_download_writes_then_renames(tmp_path: Path) -> None:
    payload = bytes(range(256)) * 40  # 10 KiB
    session = _FakeSession(payload)
    target = tmp_path / "model.onnx"

    model_store._fetch_resumable(
        session,
        "http://example/model.onnx",
        target,
        "model.onnx",
        lambda *_args: None,
        threading.Event(),
        "test",
        chunk_size=1024,
    )

    assert target.read_bytes() == payload
    # The staged file must not survive: a half file that looks complete is worse than none.
    assert not (tmp_path / "model.onnx.part").exists()
    assert len(session.requests) > 1, "the transfer should be chunked"


def test_a_complete_cached_file_is_not_re_downloaded(tmp_path: Path) -> None:
    """A restored CI cache must be reused, not silently re-fetched from the network."""
    payload = bytes(range(256)) * 40
    target = tmp_path / "model.onnx"
    target.write_bytes(payload)
    session = _FakeSession(payload)

    model_store._fetch_resumable(
        session,
        "http://example/model.onnx",
        target,
        "model.onnx",
        lambda *_args: None,
        threading.Event(),
        "test",
        chunk_size=1024,
    )

    assert session.requests == [], "a complete file must not trigger a transfer"
    assert target.read_bytes() == payload


def test_an_oversized_cached_file_is_still_re_fetched(tmp_path: Path) -> None:
    """Only an exact size match proves completeness; anything else is rebuilt."""
    payload = bytes(range(256)) * 40
    target = tmp_path / "model.onnx"
    target.write_bytes(payload + b"trailing garbage")
    session = _FakeSession(payload)

    model_store._fetch_resumable(
        session,
        "http://example/model.onnx",
        target,
        "model.onnx",
        lambda *_args: None,
        threading.Event(),
        "test",
        chunk_size=1024,
    )

    assert session.requests, "a wrong-sized file must be fetched again"
    assert target.read_bytes() == payload


def test_chunked_download_resumes_from_the_partial_file(tmp_path: Path) -> None:
    payload = bytes(range(256)) * 40
    part = tmp_path / "model.onnx.part"
    part.write_bytes(payload[:4096])  # pretend an earlier run was interrupted

    session = _FakeSession(payload)
    model_store._fetch_resumable(
        session,
        "http://example/model.onnx",
        tmp_path / "model.onnx",
        "model.onnx",
        lambda *_args: None,
        threading.Event(),
        "test",
        chunk_size=1024,
    )

    assert (tmp_path / "model.onnx").read_bytes() == payload
    assert session.requests[0] == "bytes=4096-5119", "must continue where the part file ends"


def test_a_dropped_chunk_is_retried(tmp_path: Path) -> None:
    payload = b"z" * 4096
    session = _FakeSession(payload, fail_first=2)
    model_store._fetch_resumable(
        session,
        "http://example/model.onnx",
        tmp_path / "model.onnx",
        "model.onnx",
        lambda *_args: None,
        threading.Event(),
        "test",
        chunk_size=1024,
    )
    assert (tmp_path / "model.onnx").read_bytes() == payload


# ------------------------------------------------- cache validity (self-healing)


def _cached_embedder(tmp_path: Path):
    from knowledge_base.embed import Embedder

    return Embedder(cache_dir=tmp_path, model_id="BAAI/bge-small-zh-v1.5", allow_download=False)


def _place_onnx(embedder, size: int) -> Path:
    snapshot = embedder.model_folder / "snapshots" / "deadbeef"
    snapshot.mkdir(parents=True, exist_ok=True)
    onnx = snapshot / "model_optimized.onnx"
    with open(onnx, "wb") as handle:
        handle.truncate(size)  # sparse: the size is what matters, not the content
    return onnx


def test_a_truncated_onnx_is_not_treated_as_cached(tmp_path: Path) -> None:
    """A half-downloaded file must not make fastembed fail with "model unavailable"."""
    embedder = _cached_embedder(tmp_path)
    _place_onnx(embedder, 1024 * 1024)  # 1 MiB versus ~90 MiB expected

    assert embedder.is_cached() is False
    assert "不完整" in embedder.broken_cache_reason() or "过小" in embedder.broken_cache_reason()


def test_a_plausible_onnx_counts_as_cached(tmp_path: Path) -> None:
    embedder = _cached_embedder(tmp_path)
    _place_onnx(embedder, 60 * 1024 * 1024)
    assert embedder.is_cached() is True


def test_purging_removes_the_model_folder(tmp_path: Path) -> None:
    embedder = _cached_embedder(tmp_path)
    _place_onnx(embedder, 1024)
    assert embedder.model_folder.exists()

    embedder.purge_model_cache()

    assert not embedder.model_folder.exists()
    assert embedder.is_cached() is False
