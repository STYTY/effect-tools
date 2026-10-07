"""Local embedding models.

Rules this module follows
-------------------------
* **Everything runs locally.** The ONNX model is executed in-process by onnxruntime; no
  text ever leaves the machine and no inference API is involved.
* **Models must be free for commercial use.** The catalogue below only lists models whose
  published licence permits commercial use, and each entry carries its licence so the UI
  can show it. ``jinaai/jina-embeddings-v3`` is deliberately absent: it is CC-BY-NC-4.0.
* **huggingface.co is unreachable from mainland China**, so downloads default to the
  hf-mirror.com endpoint. Once the model is cached the tool works fully offline.
* fastembed is optional. When it (or the model) is unavailable the caller falls back to
  full-text search; ingestion keeps working.

One ordering rule, learned twice the hard way: the ``HF_*`` environment must be set before
huggingface_hub is imported *and* before an :class:`Embedder` is constructed. Both halves are
spelled out where they happen - :meth:`Embedder._configure_hub_environment` and
:func:`resolve_endpoint` - because getting either of them wrong looks like "the mirror does not
work", not like an ordering bug.
"""

from __future__ import annotations

import os
import shutil
import threading
from dataclasses import dataclass
from pathlib import Path

MIRROR_ENDPOINT = "https://hf-mirror.com"


@dataclass(frozen=True)
class ModelSpec:
    model_id: str
    label: str
    dim: int
    size_gb: float
    license: str
    note: str

    @property
    def commercial(self) -> bool:
        return True  # the catalogue only ever contains commercially usable models


# Only licences that allow commercial use are listed here.
MODEL_CATALOG: tuple[ModelSpec, ...] = (
    ModelSpec(
        model_id="BAAI/bge-small-zh-v1.5",
        label="BGE small zh v1.5 (Chinese, recommended)",
        dim=512,
        size_gb=0.09,
        license="MIT",
        note="Small, fast and strong on Chinese; cross-lingual for English queries.",
    ),
    ModelSpec(
        model_id="sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2",
        label="Multilingual MiniLM L12 (balanced)",
        dim=384,
        size_gb=0.22,
        license="Apache-2.0",
        note="Good multilingual coverage when the corpus mixes many languages.",
    ),
    ModelSpec(
        model_id="minishlab/potion-multilingual-128M",
        label="Potion multilingual 128M (static, fastest)",
        dim=256,
        size_gb=0.51,
        license="MIT",
        note="Static embeddings: by far the fastest CPU option, slightly weaker.",
    ),
)

DEFAULT_MODEL = MODEL_CATALOG[0].model_id


def spec_for(model_id: str) -> ModelSpec | None:
    for spec in MODEL_CATALOG:
        if spec.model_id == model_id:
            return spec
    return None


# fastembed publishes its own ONNX repacks in *different* Hugging Face repositories than the
# original research models. Downloading, cache detection and offline packs must all use the
# repack: measured, BAAI/bge-small-zh-v1.5 itself ships no ONNX file at all, while
# Qdrant/bge-small-zh-v1.5 does. Getting this wrong looks exactly like "the model is not
# cached" and then times out trying to download weights that do not exist.
_SOURCE_FALLBACK = {
    "BAAI/bge-small-zh-v1.5": "Qdrant/bge-small-zh-v1.5",
    "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2": (
        "qdrant/paraphrase-multilingual-MiniLM-L12-v2-onnx-Q"
    ),
    "minishlab/potion-multilingual-128M": "minishlab/potion-multilingual-128m-onnx",
}
_MODEL_FILE_FALLBACK = {
    "minishlab/potion-multilingual-128M": "model.onnx",
}
_registry_cache: dict[str, dict] | None = None


def _registry() -> dict[str, dict]:
    """fastembed's own model registry, keyed by the name callers pass in."""
    global _registry_cache
    if _registry_cache is None:
        entries: dict[str, dict] = {}
        try:
            from fastembed import TextEmbedding

            for entry in TextEmbedding.list_supported_models():
                name = entry.get("model")
                if name:
                    entries[str(name)] = entry
        except Exception:  # noqa: BLE001 - fall back to the static table below
            entries = {}
        _registry_cache = entries
    return _registry_cache


def model_sources(model_id: str) -> tuple[str, str]:
    """Return ``(huggingface repo holding the ONNX weights, onnx file name)``."""
    entry = _registry().get(model_id) or {}
    repo = (entry.get("sources") or {}).get("hf") or _SOURCE_FALLBACK.get(model_id, model_id)
    file = entry.get("model_file") or _MODEL_FILE_FALLBACK.get(model_id, "model_optimized.onnx")
    return str(repo), str(file)


def default_cache_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA")
    if base:
        return Path(base) / "effect-tools" / "models"
    return Path.home() / ".effect-tools" / "models"


def resolve_endpoint(explicit: str | None = None) -> str:
    """The Hugging Face endpoint to use: explicit, then ``HF_ENDPOINT``, then the mirror.

    This is read when an :class:`Embedder` is built, which is the *second* half of the ordering
    rule documented on :meth:`Embedder._configure_hub_environment`: changing ``HF_ENDPOINT`` after
    an embedder exists no longer affects that embedder.
    """
    return explicit or os.environ.get("HF_ENDPOINT") or MIRROR_ENDPOINT


class Embedder:
    """Lazily loaded local embedder with graceful degradation."""

    def __init__(
        self,
        model_id: str = DEFAULT_MODEL,
        *,
        cache_dir: str | Path | None = None,
        endpoint: str | None = None,
        allow_download: bool = True,
    ) -> None:
        spec = spec_for(model_id)
        self.model_id = model_id
        self.dim = spec.dim if spec else 0
        self.license = spec.license if spec else "unknown"
        self.cache_dir = Path(cache_dir) if cache_dir else default_cache_dir()
        self.endpoint = resolve_endpoint(endpoint)
        self.allow_download = allow_download
        self.available = True
        self.reason = ""
        self._model = None
        # Guards the one-time load so two callers can never download the same model twice.
        self._load_lock = threading.Lock()

    # ----------------------------------------------------------------- setup

    @property
    def loaded(self) -> bool:
        """True once the model is resident in memory. Never triggers a load."""
        return self._model is not None

    @property
    def hf_repo(self) -> str:
        """The repository that actually holds the ONNX weights for this model."""
        return model_sources(self.model_id)[0]

    @property
    def model_file(self) -> str:
        return model_sources(self.model_id)[1]

    @property
    def model_folder(self) -> Path:
        return self.cache_dir / ("models--" + self.hf_repo.replace("/", "--"))

    @property
    def expected_bytes(self) -> int:
        """Expected size of the ONNX file, from the model registry (0 when unknown)."""
        spec = spec_for(self.model_id)
        if spec is None or not spec.size_gb:
            return 0
        return int(spec.size_gb * (1 << 30))

    def cached_onnx(self) -> Path | None:
        """The largest ONNX file in the model folder, if any."""
        folder = self.model_folder
        if not folder.exists():
            return None
        candidates = [path for path in folder.rglob("*.onnx") if path.is_file()]
        if not candidates:
            return None
        return max(candidates, key=lambda path: path.stat().st_size)

    def cache_is_usable(self) -> bool:
        """True only when the cached ONNX looks complete.

        A truncated file used to count as "cached", after which fastembed was asked to load it
        and failed with "Could not load model ... from any source" - an error that blamed the
        model rather than the half-written file that caused it. Anything far smaller than the
        registry says it should be is treated as missing so it gets downloaded again.
        """
        onnx = self.cached_onnx()
        if onnx is None:
            return False
        size = onnx.stat().st_size
        expected = self.expected_bytes
        if size < 1024 * 1024:  # an ONNX model is never this small
            return False
        # Allow a wide margin: some repos ship a different artefact than the size hint implies.
        if expected and size < expected * 0.4:
            return False
        return True

    def broken_cache_reason(self) -> str:
        """Why the cached model is not usable, for the log and the error message."""
        onnx = self.cached_onnx()
        if onnx is None:
            return "缓存中没有 ONNX 文件"
        expected = self.expected_bytes
        if expected:
            return (
                f"缓存中的 {onnx.name} 只有 {onnx.stat().st_size / 1048576:.1f} MB，"
                f"而该模型约需 {expected / 1048576:.0f} MB（疑似下载不完整）"
            )
        return f"缓存中的 {onnx.name} 过小（{onnx.stat().st_size} 字节）"

    def purge_model_cache(self) -> None:
        """Remove the model folder so the next attempt downloads it cleanly."""
        folder = self.model_folder
        if folder.exists():
            shutil.rmtree(folder, ignore_errors=True)

    def is_cached(self) -> bool:
        return self.cache_is_usable()

    def _configure_hub_environment(self) -> None:
        """Set the environment huggingface_hub reads **before** it is imported.

        Order matters twice here, and both mistakes have already shipped once:

        * ``huggingface_hub`` freezes its endpoint into a module constant at import time, so
          writing ``HF_ENDPOINT`` after the first ``import fastembed`` is cosmetic - measured on
          huggingface_hub 1.33.0, the constant stayed at ``https://huggingface.co``. That is why
          this runs as the first statement of :meth:`_ensure_model_locked`, ahead of
          ``from fastembed import TextEmbedding``;
        * the other half of the rule is on :func:`resolve_endpoint`: ``HF_ENDPOINT`` is read when an
          embedder is *constructed*, so setting it afterwards changes the hub's default but not the
          endpoint an existing embedder asks for.

        ``setdefault`` is deliberate: an endpoint or flag the user (or ``model_store``, which sets
        its own flags at import time) already provided must win.
        """
        os.environ.setdefault("HF_ENDPOINT", self.endpoint)
        # Windows without Developer Mode cannot use HF's symlinked cache; the warning is noise.
        os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
        os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")

    def ensure_model(self) -> bool:
        """Load the model, downloading it on first use. Returns availability."""
        if self._model is not None:
            return True
        with self._load_lock:
            if self._model is not None:  # another thread finished while we waited
                return True
            return self._ensure_model_locked()

    def _ensure_model_locked(self) -> bool:
        self._configure_hub_environment()

        try:
            from fastembed import TextEmbedding
        except Exception as exc:  # noqa: BLE001 - optional dependency
            self.available = False
            self.reason = f"fastembed unavailable: {exc}"
            return False

        cached = self.is_cached()
        offline = cached or not self.allow_download

        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            probe = self.cache_dir / ".write-test"
            probe.write_bytes(b"")
            probe.unlink()
        except OSError as exc:
            # An unwritable model directory is the most common setup problem, and the raw
            # PermissionError is not actionable for a user.
            self.available = False
            self.reason = (
                f"模型缓存目录不可写：{self.cache_dir}（{exc}）。"
                "请在界面上点击“模型目录…”改到可写位置，或预先放好模型文件。"
            )
            return False

        attempts = []
        if offline:
            attempts.append({"local_files_only": True})
        attempts.append({})
        attempts.append({"local_files_only": True})

        last_error: Exception | None = None
        for extra in attempts:
            try:
                self._model = TextEmbedding(
                    model_name=self.model_id, cache_dir=str(self.cache_dir), **extra
                )
                if not self.dim:
                    probe = list(self._model.embed(["dimension probe"]))
                    self.dim = len(probe[0])
                self.available = True
                self.reason = ""
                return True
            except Exception as exc:  # noqa: BLE001
                last_error = exc

        self.available = False
        self.reason = f"model {self.model_id} unavailable: {last_error}"
        return False

    # -------------------------------------------------------------- inference

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        if not self.ensure_model():
            raise RuntimeError(self.reason or "embedder unavailable")
        assert self._model is not None
        return [list(map(float, vector)) for vector in self._model.embed(texts)]

    def embed_query(self, text: str) -> list[float]:
        # Reuse embed_documents: fastembed yields one array per input, so mapping float()
        # over the outer iterable would try to convert a whole vector at once.
        return self.embed_documents([text])[0]
