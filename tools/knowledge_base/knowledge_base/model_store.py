"""Model acquisition and management.

Why this module exists
----------------------
``huggingface_hub`` freezes its endpoint into ``constants.ENDPOINT`` **at import time**, so
writing ``os.environ["HF_ENDPOINT"]`` afterwards is cosmetic - measured on huggingface_hub
1.33.0, the constant and ``HfApi().endpoint`` both stayed at ``https://huggingface.co``. That
is why the earlier "try each mirror" loop always ended up talking to the blocked main site and
the download appeared to fail. The endpoint has to be passed to ``snapshot_download`` itself
(which does accept ``endpoint=``).

Sources are tried in order, progress is reported through ``tqdm_class``, and every failure
carries an actionable reason. A preset model can also be shipped inside the installation and
is deployed into the user cache on first use, which makes the "with model" installer work with
no network at all.
"""

from __future__ import annotations

import os
import shutil
import threading
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

Progress = Callable[[int, int, str], None]

#: Ordered download sources. The mirror first: huggingface.co is unreachable from mainland
#: China, and hf-mirror measured ~7 MB/s here (a 90 MB model in about 14 seconds).
DEFAULT_SOURCES: tuple[tuple[str, str], ...] = (
    ("hf-mirror.com", "https://hf-mirror.com"),
    ("huggingface.co", "https://huggingface.co"),
)

#: Seconds to wait for metadata before moving on to the next source.
ETAG_TIMEOUT = 12

#: Name of the directory a preset model is shipped in, relative to the application folder.
BUNDLED_MODEL_DIRNAME = "models"


class SourceProgress:
    """Adapter that turns huggingface_hub's tqdm into our progress callback.

    It must be a *real* tqdm subclass: huggingface_hub reads attributes such as ``.total`` and
    ``.n`` on the object it creates, and a hand-rolled stand-in made the mirror attempt die
    with ``AttributeError: '_Tqdm' object has no attribute 'total'`` - which then silently fell
    through to the blocked main site and looked like "the mirror does not work".
    """

    def __init__(self, progress: Progress, label: str) -> None:
        self.progress = progress
        self.label = label
        self.total = 0
        self.done = 0

    def __call__(self, *args, **kwargs):
        from tqdm import tqdm as _tqdm

        outer = self

        class _Progress(_tqdm):
            def __init__(self, *inner_args, **inner_kwargs) -> None:
                # A GUI must not receive progress bars on stdout.
                inner_kwargs["disable"] = True
                super().__init__(*inner_args, **inner_kwargs)
                outer.total = max(outer.total, int(getattr(self, "total", 0) or 0))

            def update(self, n=1):  # noqa: D102 - Qt-facing, kept minimal
                super().update(n)
                outer.done += int(n or 0)
                total = max(outer.total, 1)
                outer.progress(min(outer.done, total), total, outer.label)

            def close(self) -> None:  # noqa: D102
                outer.progress(max(outer.total, 1), max(outer.total, 1), outer.label)
                super().close()

            def set_description(self, *_a, **_k) -> None:  # noqa: D102
                return None

            def set_postfix(self, *_a, **_k) -> None:  # noqa: D102
                return None

            def refresh(self) -> None:  # noqa: D102
                return None

        return _Progress(*args, **kwargs)


@dataclass(frozen=True)
class DownloadResult:
    ok: bool
    source: str
    endpoint: str
    seconds: float
    reason: str = ""


def _prepare_hub_environment(cache_dir: Path | None = None) -> None:
    """Configure huggingface_hub before it is imported.

    Two measured problems are handled here:

    * huggingface_hub freezes its endpoint into ``constants.ENDPOINT`` at import time, so the
      endpoint must be passed per call (see :func:`_snapshot_with_endpoint`);
    * its default Xet backend keeps a *second* cache under
      ``%USERPROFILE%\\.cache\\huggingface\\xet``. When that directory is not writable the
      transfer dies with ``OSError: I/O error: 拒绝访问 (os error 5)`` - measured while
      retrying an interrupted download, which made a 90 MB model un-downloadable even though
      the mirror answered fine. These flags must be set *before* the import to take effect.
    """
    os.environ.setdefault("HF_HUB_DISABLE_XET", "1")
    os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
    os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
    os.environ.setdefault("HF_HUB_DOWNLOAD_TIMEOUT", "30")
    if cache_dir is not None:
        os.environ.setdefault("HF_XET_CACHE", str(Path(cache_dir) / "xet"))


# Runs at import time so any later `import huggingface_hub` already sees the flags.
_prepare_hub_environment()


def sources_for(endpoint: str | None) -> list[tuple[str, str]]:
    """User endpoint first when configured, then the built-in order, without duplicates."""
    ordered: list[tuple[str, str]] = []
    if endpoint:
        ordered.append((endpoint.replace("https://", "").rstrip("/"), endpoint))
    for name, url in DEFAULT_SOURCES:
        if all(url != existing for _name, existing in ordered):
            ordered.append((name, url))
    return ordered


def download_model(
    repo_id: str,
    cache_dir: Path,
    *,
    endpoint: str | None = None,
    progress: Progress = lambda *_args: None,
    cancel: threading.Event | None = None,
    sources: list[tuple[str, str]] | None = None,
    use_http: bool = True,
) -> DownloadResult:
    """Fetch ``repo_id`` into ``cache_dir``, trying each source until one works.

    The default path is this module's own HTTP downloader rather than huggingface_hub: it
    resumes from a partial file, reports exact byte progress, and writes nothing outside the
    cache directory we were given. huggingface_hub is used instead when ``use_http=False`` or
    when the mirror does not expose the model API.
    """
    import time

    _prepare_hub_environment(cache_dir)

    cache_dir.mkdir(parents=True, exist_ok=True)
    cancel = cancel or threading.Event()
    attempts = sources or sources_for(endpoint)
    reasons: list[str] = []

    # An empty or whitespace HF_ENDPOINT in the environment leaves hf_hub with a broken base
    # URL (measured: every request fails, including ones with an explicit endpoint). Neutralise
    # it for the duration of the download and restore it afterwards.
    poisoned = os.environ.get("HF_ENDPOINT")
    if poisoned is not None and not poisoned.strip():
        os.environ.pop("HF_ENDPOINT", None)

    try:
        for index, (name, url) in enumerate(attempts, start=1):
            if cancel.is_set():
                return DownloadResult(False, name, url, 0.0, "已取消")
            label = f"从 {name} 下载模型（{index}/{len(attempts)}）"
            progress(0, 1, label)
            started = time.monotonic()
            try:
                if use_http:
                    _download_over_http(repo_id, cache_dir, url, progress, cancel, label)
                else:
                    from huggingface_hub import snapshot_download

                    _snapshot_with_endpoint(snapshot_download, repo_id, cache_dir, url, progress, label)
                return DownloadResult(True, name, url, time.monotonic() - started)
            except _Cancelled:
                return DownloadResult(False, name, url, time.monotonic() - started, "已取消")
            except Exception as exc:  # noqa: BLE001 - try the next source, keep every reason
                reasons.append(f"{name}: {type(exc).__name__}: {str(exc).splitlines()[0][:200]}")
                progress(0, 1, f"{name} 失败，换下一个源…")
    finally:
        if poisoned is not None and not poisoned.strip():
            os.environ["HF_ENDPOINT"] = poisoned

    return DownloadResult(False, "", "", 0.0, "；".join(reasons) or "所有下载源都失败")


class _Cancelled(RuntimeError):
    """Raised internally so a cancelled transfer is not reported as a source failure."""


def _download_over_http(
    repo_id: str,
    cache_dir: Path,
    endpoint: str,
    progress: Progress,
    cancel: threading.Event,
    label: str,
) -> None:
    """Download every file of ``repo_id`` straight from ``endpoint``.

    Resulting layout is the one huggingface_hub expects
    (``models--org--name/{refs/main,snapshots/<sha>/…}``), which is the same layout the preset
    model deployment writes, so fastembed loads it without any hub bookkeeping.
    """
    import requests

    endpoint = endpoint.rstrip("/")
    session = requests.Session()
    session.headers["User-Agent"] = "effect-tools-knowledge-base"

    response = session.get(f"{endpoint}/api/models/{repo_id}", timeout=ETAG_TIMEOUT)
    response.raise_for_status()
    payload = response.json()
    revision = payload.get("sha") or "main"
    files = [item["rfilename"] for item in payload.get("siblings") or [] if item.get("rfilename")]
    if not files:
        raise RuntimeError("模型仓库没有返回文件列表")

    folder = cache_dir / ("models--" + repo_id.replace("/", "--"))
    snapshot = folder / "snapshots" / revision
    snapshot.mkdir(parents=True, exist_ok=True)

    for index, name in enumerate(files, start=1):
        if cancel.is_set():
            raise _Cancelled("已取消")
        target = snapshot / name
        target.parent.mkdir(parents=True, exist_ok=True)
        url = f"{endpoint}/{repo_id}/resolve/{revision}/{name}"
        _fetch_resumable(session, url, target, name, progress, cancel, label)
        progress(index, len(files), f"{label} · {name}")

    # Point the ref at this revision only after every file is in place, so a half-finished
    # download is never mistaken for a usable model.
    refs = folder / "refs"
    refs.mkdir(parents=True, exist_ok=True)
    (refs / "main").write_text(revision, encoding="utf-8")


def _fetch_resumable(
    session,
    url: str,
    target: Path,
    name: str,
    progress: Progress,
    cancel: threading.Event,
    label: str,
    *,
    chunk_size: int = 8 << 20,
    attempts: int = 4,
) -> None:
    """Fetch one file in short ranged requests, keeping whatever already arrived.

    Measured on this network: an unbounded ``GET`` of the 90 MB ONNX file is reset by the
    connection the moment it starts, while a ranged request for part of the same file returns
    206 with data. Downloading in explicit chunks therefore both works and makes interruption
    harmless - a dropped chunk is simply requested again, and the next run continues from the
    bytes already on disk.
    """
    import time

    size = _remote_size(session, url)
    # A complete file from an earlier download (or a restored cache) is the whole point of keeping
    # the cache around, so stop here instead of re-fetching it. The size has to be known and match
    # exactly: an unknown size cannot prove completeness, and a partly written file is rebuilt the
    # usual way below. Without this the CI release re-downloaded all ~91 MB of a model that the
    # restored cache had just put on disk.
    if size and target.exists() and target.stat().st_size == size:
        progress(size, size, f"{label} · {name}（已缓存）")
        return
    # Bytes land in "<name>.part" and are only renamed once the file is complete: a half-written
    # "model_optimized.onnx" would satisfy is_cached() and then fail to load.
    part = target.with_name(target.name + ".part")
    existing = part.stat().st_size if part.exists() else 0
    if existing > size:
        existing = 0  # a stale, longer file cannot be trusted

    mode = "r+b" if existing else "wb"
    with open(part, mode) as handle:
        done = existing
        if size:
            progress(done, size, f"{label} · {name}")
        while True:
            if cancel.is_set():
                raise _Cancelled("已取消")
            if not size and done:
                break
            if size and done >= size:
                break
            end = min(done + chunk_size, size) - 1 if size else None
            headers = {"Range": f"bytes={done}-{end}"} if end is not None else (
                {"Range": f"bytes={done}-"} if done else {}
            )

            last_error: Exception | None = None
            for attempt in range(1, attempts + 1):
                try:
                    with session.get(url, headers=headers, stream=True, timeout=60, allow_redirects=True) as response:
                        if response.status_code == 416:  # nothing left to fetch
                            if not size:
                                return
                            done = size
                            break
                        response.raise_for_status()
                        block = response.content
                        if not block:
                            raise RuntimeError("服务器返回了 0 字节")
                        handle.seek(done)
                        handle.write(block)
                        handle.flush()
                        done += len(block)
                        last_error = None
                        break
                except _Cancelled:
                    raise
                except Exception as exc:  # noqa: BLE001 - retry this chunk
                    last_error = exc
                    if cancel.is_set():
                        raise _Cancelled("已取消") from exc
                    if attempt < attempts:
                        progress(done, size or done, f"{name} 第 {attempt} 次中断，重试中…")
                        time.sleep(min(2 ** attempt, 5))
            if last_error is not None:
                raise last_error
            if not size:
                break

    final = part.stat().st_size if part.exists() else 0
    if size and final < size:
        raise RuntimeError(f"{name} 下载不完整（{final}/{size} 字节）")
    os.replace(part, target)


def _remote_size(session, url: str) -> int:
    """Total size of the remote file, or 0 when the server will not say."""
    try:
        head = session.head(url, allow_redirects=True, timeout=ETAG_TIMEOUT)
        length = int(head.headers.get("Content-Length") or 0)
        if head.status_code < 400 and length:
            return length
    except Exception:  # noqa: BLE001 - fall through to the ranged probe
        pass
    try:
        probe = session.get(url, headers={"Range": "bytes=0-0"}, timeout=ETAG_TIMEOUT, allow_redirects=True)
        content_range = probe.headers.get("Content-Range") or ""
        if "/" in content_range:
            return int(content_range.rsplit("/", 1)[1])
        return int(probe.headers.get("Content-Length") or 0)
    except Exception:  # noqa: BLE001 - unknown size is acceptable
        return 0


def _snapshot_with_endpoint(
    snapshot_download,
    repo_id: str,
    cache_dir: Path,
    url: str,
    progress: Progress,
    label: str,
) -> None:
    """Call snapshot_download with the endpoint, tolerating hub versions without that kwarg."""
    kwargs = dict(
        repo_id=repo_id,
        cache_dir=str(cache_dir),
        endpoint=url,
        etag_timeout=ETAG_TIMEOUT,
        max_workers=4,
        tqdm_class=SourceProgress(progress, label),
    )
    try:
        snapshot_download(**kwargs)
        return
    except TypeError as exc:
        if "endpoint" not in str(exc):
            raise
    # Older huggingface_hub: the endpoint only exists as a module constant.
    from huggingface_hub import constants

    previous = constants.ENDPOINT
    constants.ENDPOINT = url
    try:
        kwargs.pop("endpoint")
        snapshot_download(**kwargs)
    finally:
        constants.ENDPOINT = previous


# --------------------------------------------------------------- preset models


def bundled_model_root(app_dir: Path) -> Path:
    return app_dir / BUNDLED_MODEL_DIRNAME


def candidate_roots(app_dir: Path | None = None) -> list[Path]:
    """Every place a preset model may live, nearest first.

    The knowledge base tool sits in ``tools/knowledge_base``, so a preset shipped by the
    installer can reasonably be next to the tool or next to the main executable.
    """
    base = Path(app_dir) if app_dir else globals()["app_dir"]()
    roots = [base / BUNDLED_MODEL_DIRNAME]
    for parent in list(base.parents)[:2]:
        candidate = parent / BUNDLED_MODEL_DIRNAME
        if candidate not in roots:
            roots.append(candidate)
    return roots


def _looks_like_model(folder: Path) -> bool:
    return any(folder.glob("*.onnx")) and any(folder.glob("tokenizer.json"))


def find_bundled_model(app_dir: Path | None = None, repo_id: str = "") -> Path | None:
    """Locate a preset model shipped with the installation.

    Accepts either an HF cache tree (``models/models--org--name``) or a flat folder holding the
    ONNX file, which is what a hand-prepared preset looks like.
    """
    cache_name = "models--" + repo_id.replace("/", "--") if repo_id else ""

    for root in candidate_roots(app_dir):
        if not root.exists():
            continue
        if cache_name:
            cache_style = root / cache_name
            if cache_style.exists() and any(cache_style.rglob("*.onnx")):
                return cache_style
        if _looks_like_model(root):
            return root
        for candidate in (item for item in root.rglob("*") if item.is_dir()):
            if cache_name and candidate.name == cache_name and any(candidate.rglob("*.onnx")):
                return candidate
            if _looks_like_model(candidate):
                return candidate
    return None


def deploy_bundled_model(
    app_dir: Path | None,
    repo_id: str,
    cache_dir: Path,
    *,
    progress: Progress = lambda *_args: None,
) -> bool:
    """Copy a preset model into the writable user cache so it behaves like a download.

    The installation directory is typically ``Program Files`` and read-only for the user, and
    huggingface_hub needs to write lock and ref files inside its cache, so copying once is the
    reliable option. A 90 MB copy takes about a second.
    """
    source = find_bundled_model(app_dir, repo_id)
    if source is None:
        return False

    target = cache_dir / ("models--" + repo_id.replace("/", "--"))
    if target.exists() and any(target.rglob("*.onnx")):
        return True  # already deployed

    progress(0, 1, "部署安装包内的预置模型…")
    cache_dir.mkdir(parents=True, exist_ok=True)
    staging = cache_dir / (target.name + ".incoming")
    if staging.exists():
        shutil.rmtree(staging, ignore_errors=True)

    if source.name.startswith("models--"):
        shutil.copytree(source, staging)
        if not (staging / "refs").exists():
            snapshots = staging / "snapshots"
            entries = [item for item in snapshots.iterdir() if item.is_dir()] if snapshots.exists() else []
            if entries:
                (staging / "refs").mkdir(parents=True, exist_ok=True)
                (staging / "refs" / "main").write_text(entries[0].name, encoding="utf-8")
    else:
        snapshot = staging / "snapshots" / "preset"
        snapshot.mkdir(parents=True)
        for item in source.iterdir():
            if item.is_file():
                shutil.copy2(item, snapshot / item.name)
        (staging / "refs").mkdir(parents=True, exist_ok=True)
        (staging / "refs" / "main").write_text("preset", encoding="utf-8")

    if target.exists():
        shutil.rmtree(target, ignore_errors=True)
    shutil.move(str(staging), str(target))
    progress(1, 1, "预置模型已部署")
    return True


def export_offline_pack(cache_dir: Path, repo_id: str, archive: Path) -> Path:
    """Zip the cached model so it can be carried to a machine without internet access."""
    folder = cache_dir / ("models--" + repo_id.replace("/", "--"))
    if not folder.exists():
        raise FileNotFoundError(f"模型尚未下载：{folder}")
    archive.parent.mkdir(parents=True, exist_ok=True)
    if archive.exists():
        archive.unlink()
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as bundle:
        for path in folder.rglob("*"):
            if path.is_file():
                bundle.write(path, path.relative_to(cache_dir.parent))
    return archive


def app_dir() -> Path:
    """Where the application (and therefore a preset model) lives."""
    import sys

    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[3]  # tools/knowledge_base/knowledge_base -> repo root


def environment_summary() -> dict:
    """Diagnostics for the settings dialog: which sources exist and where things are."""
    return {
        "app_dir": str(app_dir()),
        "bundled_root": str(bundled_model_root(app_dir())),
        "sources": [{"name": name, "endpoint": url} for name, url in sources_for(None)],
        "hf_endpoint_env": os.environ.get("HF_ENDPOINT", ""),
    }
