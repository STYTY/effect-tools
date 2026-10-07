"""Long-running library maintenance: import, index rebuilds, purge and vacuum.

Import is the operation the whole tool exists for, and it keeps one promise: the text index is
complete and searchable even when the embedding model is missing or broken, because embedding is
an accelerator and never a prerequisite.
"""

from __future__ import annotations

import threading
from pathlib import Path

from knowledge_base.diagnostics import debug_log
from knowledge_base.ops.registry import Progress, op
from knowledge_base.sync import embed_missing_chunks, purge_deleted, scan_markdown, sync_source


class MaintenanceOps:
    """Importing documents and rebuilding what the indexes hold."""

    @op("import", heavy=True)
    def _op_import(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        roots = [Path(str(item)) for item in args.get("roots", [])]
        if not roots:
            raise ValueError("没有指定要导入的目录")

        for root in roots:
            if not root.exists():
                raise ValueError(f"路径不存在：{root}")

        # ``proposed`` counts the locked chunks a sync refused to overwrite: the edits now waiting
        # for review. It is carried separately from ``updated`` so the import summary can say so.
        totals = {"added": 0, "updated": 0, "deleted": 0, "renamed": 0, "skipped": 0, "proposed": 0}
        summary: list[str] = []

        for root in roots:
            if cancel.is_set():
                return {"cancelled": True, "summary": summary, "totals": totals}
            source_id = self.db.add_source(root, kind="folder" if root.is_dir() else "file")
            run_id = self.db.start_run(source_id)
            files = scan_markdown(root)
            total = max(len(files), 1)

            def report(done: int, _total: int, text: str, _root=root, _total_files=total) -> None:
                progress(done, _total_files, f"{_root.name}: {text}")

            stats = sync_source(self.db, source_id, root, progress=report)
            self.db.commit()
            self.db.finish_run(run_id, status="ok", stats=stats.as_dict())
            debug_log(f"import: synced {root.name} -> {stats.summary()}")
            for key in totals:
                totals[key] += stats.as_dict().get(key, 0)
            summary.append(f"{root.name}: {stats.summary()}")

            # Automatic organisation: every imported source gets its own collection.
            collection_id = self.db.auto_collection_for_source(source_id)
            document_ids = [doc.id for doc in self.db.documents_for_source(source_id, status="active")]
            if document_ids:
                self.db.assign_documents(collection_id, document_ids)
            debug_log(f"import: organised {len(document_ids)} documents into collection {collection_id}")

        # Embedding is an accelerator, never a prerequisite. Two rules here:
        #  1. never start a 90 MB model download behind the user's back - if the model is not
        #     already loaded or cached, ingest text only and say how to finish the job;
        #  2. a model problem (unwritable cache, missing runtime) must not fail the import,
        #     because the text index is already complete and searchable.
        usable_model = self.embedder.loaded or self.embedder.is_cached()
        if args.get("no_embed"):
            summary.append("按请求跳过向量化")
        elif not usable_model:
            summary.append("向量化未执行（模型未加载）：点「一键加载模型」后再同步一次即可补齐")
        elif cancel.is_set():
            summary.append("向量化未执行（已取消）")
        else:
            self._sync_vector_dim()
            debug_log(f"import: embedding start (vec_enabled={self.db.vec_enabled} loaded={self.embedder.loaded})")
            try:
                embedded = embed_missing_chunks(
                    self.db,
                    self.embedder,
                    batch_size=8,
                    progress=lambda done, total, text: progress(done, total, f"向量化 {text}"),
                )
                debug_log(f"import: embedding done -> {embedded}")
                summary.append(f"新增向量 {embedded} 块")
                totals["embedded"] = embedded
            except Exception as exc:  # noqa: BLE001 - keep the text index usable
                debug_log(f"import: embedding failed -> {type(exc).__name__}: {exc}")
                totals["embedded"] = 0
                totals["embedding_error"] = f"{type(exc).__name__}: {exc}"
                summary.append(f"向量化失败（全文检索仍可用）：{exc}")

        return {"cancelled": cancel.is_set(), "summary": summary, "totals": totals}

    @op("rebuild_fts", heavy=True)
    def _op_rebuild_fts(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        """Rebuild the full-text index in batches so progress is real and cancelling works.

        Implemented here rather than as a single database call because the front end needs
        progress on a potentially large table, and because the store layer stays untouched.
        """
        from knowledge_base.textutil import to_grams

        rows = self.db.query("SELECT id, body, heading_path FROM chunks ORDER BY id")
        total = len(rows)
        batch_size = 500
        done = 0
        self.db.execute("DELETE FROM chunks_fts")
        self.db.commit()
        for start in range(0, total, batch_size):
            if cancel.is_set():
                return {"chunks": done, "cancelled": True}
            for row in rows[start : start + batch_size]:
                self.db.execute(
                    "INSERT INTO chunks_fts(rowid, body_grams, heading_grams) VALUES(?, ?, ?)",
                    (row["id"], to_grams(row["body"]), to_grams(row["heading_path"])),
                )
            self.db.commit()
            done = min(start + batch_size, total)
            progress(done, total, "重建全文索引")
        return {"chunks": done, "cancelled": False}

    @op("purge", heavy=True)
    def _op_purge(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        removed = purge_deleted(self.db)
        return {"removed": removed}

    @op("vacuum", heavy=True)
    def _op_vacuum(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        progress(0, 1, "整理数据库…")
        self.db.execute("VACUUM")
        self.db.commit()
        return {"ok": True}

    @op("reindex_vectors", heavy=True)
    def _op_reindex_vectors(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        """Re-embed everything (used after switching to a model with a different dimension)."""
        self.db.drop_vectors()
        total = len(self.db.missing_embeddings(self.model_id))
        embedded = embed_missing_chunks(
            self.db, self.embedder, batch_size=8, progress=progress
        )
        return {"embedded": embedded, "pending": total}
