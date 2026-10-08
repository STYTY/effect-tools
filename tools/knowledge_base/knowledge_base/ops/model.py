"""The embedding model: status, selection, one-click load and offline packs.

Loading is the only place that downloads anything, and it is deliberately loud: every failure
carries an actionable reason, and a cache that looks truncated is thrown away and refetched rather
than reported as "model unavailable".
"""

from __future__ import annotations

import shutil
import threading
import zipfile
from pathlib import Path

from knowledge_base.diagnostics import debug_log
from knowledge_base.embed import MODEL_CATALOG, spec_for
from knowledge_base.ops.registry import Progress, op


#: The progress bar is driven on a fixed phase scale while the model loads, because loading is
#: a sequence of very different steps (deploy a preset, download ~91 MB, load into memory, warm
#: up) and only the download has a natural total of its own.
LOAD_PHASES = 4


def _phase_progress(progress: Progress, start: int, span: int = 1) -> Progress:
    """Map a nested reporter's own scale onto the load-model phase scale.

    ``model_store`` reports bytes while a file transfers and file counts while a repository
    walks, so a raw pass-through mixes two scales into one bar: the window received
    ``12000000/90400000`` mid-download and then snapped to 100% when the phase count reached
    ``4/4``. That is exactly the "progress only appears once the download has finished"
    behaviour, and it is a display bug rather than a download bug.

    Every nested report is therefore folded into the ``[start, start + span]`` band, and the
    text carries the real detail so nothing is lost.
    """
    state = {"order": -1}

    def report(done: int, total: int, text: str) -> None:
        try:
            done_i, total_i = int(done), int(total)
        except (TypeError, ValueError):
            done_i, total_i = 0, 0
        order = total_i if total_i > 0 else 0
        if order > state["order"]:
            state["order"] = order
        elif total_i > 0:
            total_i = state["order"]

        if total_i > 0:
            fraction = min(max(done_i / total_i, 0.0), 1.0)
            scaled = start + fraction * span
            detail = f"{fraction * 100:.0f}%"
        else:
            # A file-count report of N files is a step marker, not a byte total.
            scaled = float(start)
            detail = f"{max(done_i, 1)} 个文件"
        if text:
            detail = f"{detail}  {text}"
        # Never let a nested report land exactly on the next phase's mark: the phase
        # reporter owns that boundary.
        ceiling = start + span
        value = float(start) if ceiling <= start else min(scaled, ceiling - 0.01)
        progress(value, float(LOAD_PHASES), detail)

    return report


class ModelOps:
    """Which model is active, and how it gets onto the machine."""

    @op("model_status")
    def _op_model_status(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        from knowledge_base import model_store

        spec = spec_for(self.model_id)
        return {
            "model_id": self.model_id,
            "repo": self.embedder.hf_repo,
            "license": spec.license if spec else "unknown",
            "dim": self.embedder.dim,
            "catalog": [
                {
                    "model_id": item.model_id,
                    "label": item.label,
                    "dim": item.dim,
                    "size_gb": item.size_gb,
                    "license": item.license,
                    "note": item.note,
                }
                for item in MODEL_CATALOG
            ],
            "loaded": self.embedder.loaded,
            "available": self.embedder.available and self.embedder.loaded,
            "cached": self.embedder.is_cached(),
            "cache_dir": str(self.embedder.cache_dir),
            "model_folder": str(self.embedder.model_folder),
            "endpoint": self.embedder.endpoint,
            "reason": self.embedder.reason,
            "vector_index": bool(self.db.vec_enabled),
            # Model management view: where a preset would come from, and the download order.
            "preset": model_store.find_bundled_model(None, self.embedder.hf_repo) is not None,
            "sources": [
                {"name": name, "endpoint": url} for name, url in model_store.sources_for(self.endpoint)
            ],
        }

    @op("set_model")
    def _op_set_model(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        model_id = str(args.get("model_id") or self.model_id)
        if spec_for(model_id) is None:
            raise ValueError(f"model {model_id!r} is not in the commercial-use catalogue")
        cache = args.get("cache_dir")
        endpoint = args.get("endpoint")
        self.model_id = model_id
        if cache:
            self.model_cache = Path(str(cache))
        if endpoint is not None:
            self.endpoint = str(endpoint) or None
        self.db.set_meta("model_id", self.model_id)
        if self.model_cache is not None:
            self.db.set_meta("model_cache", str(self.model_cache))
        if self.endpoint:
            self.db.set_meta("hf_endpoint", self.endpoint)
        self.embedder = self._make_embedder()
        self._sync_vector_dim()
        return {"model_id": self.model_id, "cache_dir": str(self.embedder.cache_dir), "dim": self.embedder.dim}

    @op("load_model", heavy=True)
    def _op_load_model(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        """One-click model load: preset deploy, download if needed, load, then warm up."""
        from knowledge_base import model_store

        if args.get("model_id") and args["model_id"] != self.model_id:
            self._op_set_model(args, progress, cancel)

        offline_pack = args.get("offline_pack")
        if offline_pack:
            progress(0, LOAD_PHASES, "导入离线模型包…")
            self.import_offline_pack(Path(str(offline_pack)))
            progress(1, LOAD_PHASES, "离线包已就位")

        self._sync_vector_dim()
        progress(1, LOAD_PHASES, "准备模型…")
        if cancel.is_set():
            return {"cancelled": True}

        used_source = ""
        if not self.embedder.is_cached():
            # A preset model shipped in the installation beats any download.
            deployed = model_store.deploy_bundled_model(
                None,
                self.embedder.hf_repo,
                self.embedder.cache_dir,
                progress=progress,
            )
            if deployed:
                used_source = "安装包内预置模型"
                progress(2, LOAD_PHASES, "预置模型已就位")

        if not self.embedder.is_cached():
            progress(2, LOAD_PHASES, f"下载模型 {self.model_id}…")
            result = model_store.download_model(
                self.embedder.hf_repo,
                self.embedder.cache_dir,
                endpoint=self.endpoint,
                progress=_phase_progress(progress, 2, 1),
                cancel=cancel,
            )
            if cancel.is_set():
                return {"cancelled": True}
            if not result.ok:
                raise RuntimeError(
                    f"模型下载失败（{result.reason}）。可以：1) 设置里换一个下载源或镜像；"
                    "2) 用「导入离线模型包」选择已下载好的 zip；3) 使用带预置模型的安装包。"
                )
            used_source = f"{result.source}（{result.seconds:.1f}s）"

        progress(3, LOAD_PHASES, "加载模型到内存…")
        with self._embed_lock:
            loaded = self.embedder.ensure_model()
        if not loaded:
            # The cache may hold a truncated file (an interrupted earlier download). Throw it
            # away and fetch the model properly instead of reporting the model as unavailable.
            reason = self.embedder.reason or "模型加载失败"
            debug_log(f"load_model: first attempt failed -> {reason}")
            progress(3, LOAD_PHASES, "缓存中的模型疑似不完整，正在重新下载…")
            self.embedder.purge_model_cache()
            result = model_store.download_model(
                self.embedder.hf_repo,
                self.embedder.cache_dir,
                endpoint=self.endpoint,
                progress=_phase_progress(progress, 3, 1),
                cancel=cancel,
            )
            if cancel.is_set():
                return {"cancelled": True}
            if not result.ok:
                raise RuntimeError(
                    f"模型加载失败，且重新下载也失败（{result.reason}）。"
                    "可以：1) 设置里换一个下载源；2) 用「导入离线模型包」；3) 使用带预置模型的安装包。"
                )
            used_source = f"{result.source}（重下 {result.seconds:.1f}s）"
            with self._embed_lock:
                loaded = self.embedder.ensure_model()
            if not loaded:
                raise RuntimeError(
                    f"{reason}；重新下载后仍无法加载：{self.embedder.reason or '未知原因'}"
                )

        progress(4, LOAD_PHASES, "预热推理…")
        with self._embed_lock:
            self.embedder.embed_query("warmup")
        return {
            "model_id": self.model_id,
            "dim": self.embedder.dim,
            "license": self.embedder.license,
            "cache_dir": str(self.embedder.cache_dir),
            "source": used_source or "本地缓存",
            "repo": self.embedder.hf_repo,
        }

    @op("model_sources")
    def _op_model_sources(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        """Diagnostics for the settings dialog: sources, paths, preset availability."""
        from knowledge_base import model_store

        info = model_store.environment_summary()
        info["preset"] = model_store.find_bundled_model(None, self.embedder.hf_repo) is not None
        info["cached"] = self.embedder.is_cached()
        info["cache_dir"] = str(self.embedder.cache_dir)
        info["repo"] = self.embedder.hf_repo
        return info

    @op("export_model_pack", heavy=True)
    def _op_export_model_pack(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        """Zip the cached model so it can be carried to an offline machine."""
        from knowledge_base import model_store

        archive = Path(str(args["archive"]))
        progress(0, 1, "打包模型…")
        path = model_store.export_offline_pack(self.embedder.cache_dir, self.embedder.hf_repo, archive)
        progress(1, 1, "打包完成")
        return {"archive": str(path), "bytes": path.stat().st_size}

    def import_offline_pack(self, pack: Path) -> Path:
        """Install a model from a zip or a plain folder.

        Two layouts are accepted: an existing ``models--org--name`` cache tree (what this
        tool's own model directory looks like), or a flat folder holding the ONNX file plus
        tokenizer files, which is rewritten into the cache layout huggingface_hub expects.
        """
        cache = self.embedder.cache_dir
        cache.mkdir(parents=True, exist_ok=True)
        target = self.embedder.model_folder

        if pack.is_file() and pack.suffix.lower() == ".zip":
            staging = cache / "_offline_import"
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)
            staging.mkdir(parents=True)
            with zipfile.ZipFile(pack) as archive:
                archive.extractall(staging)
            source = self._locate_model_root(staging)
        elif pack.is_dir():
            source = self._locate_model_root(pack)
        else:
            raise ValueError(f"无法识别的离线包：{pack}")

        if source is None:
            raise ValueError("离线包里找不到 .onnx 模型文件或 tokenizer.json")

        if target.exists():
            shutil.rmtree(target, ignore_errors=True)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(source), str(target))

        # huggingface_hub needs refs/main -> snapshot directory to resolve local files.
        refs = target / "refs"
        snapshots = target / "snapshots"
        if snapshots.exists():
            entries = [entry for entry in snapshots.iterdir() if entry.is_dir()]
            if entries and not refs.exists():
                refs.mkdir(parents=True, exist_ok=True)
                (refs / "main").write_text(entries[0].name, encoding="utf-8")
        if not self.embedder.is_cached():
            raise ValueError("离线包安装后仍未找到 .onnx，请检查包内容")
        return target

    @staticmethod
    def _locate_model_root(root: Path) -> Path | None:
        """Find either a models-- cache tree or a flat directory holding the model files."""
        for candidate in root.rglob("models--*"):
            if candidate.is_dir() and any(candidate.rglob("*.onnx")):
                return candidate
        for candidate in [root, *(item for item in root.rglob("*") if item.is_dir())]:
            onnx = list(candidate.glob("*.onnx"))
            tokenizer = list(candidate.glob("tokenizer.json"))
            if onnx and tokenizer:
                snapshot = candidate / "snapshots" / "offline"
                snapshot.parent.mkdir(parents=True, exist_ok=True)
                snapshot.mkdir(exist_ok=True)
                for file in candidate.iterdir():
                    if file.is_file():
                        shutil.move(str(file), str(snapshot / file.name))
                (candidate / "refs").mkdir(parents=True, exist_ok=True)
                (candidate / "refs" / "main").write_text("offline", encoding="utf-8")
                return candidate
        return None
