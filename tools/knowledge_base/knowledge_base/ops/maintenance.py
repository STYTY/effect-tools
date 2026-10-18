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
from knowledge_base.store import utc_now
from knowledge_base.sync import embed_missing_chunks, purge_deleted, scan_markdown, sync_source

#: How many newly imported/updated documents one import may hand to the agent automatically. The
#: cap is the point: an agent call is slow and a first import of a thousand files must not try to
#: write a thousand-document task in one go. The user can always export more from the queue surface.
AUTO_TASK_DOCUMENT_LIMIT = 5

#: ``meta`` key for the "analyse after import" switch. Absent means on, which is the behaviour this
#: feature was added for; "0" turns it off for a corpus where the user prefers to control the cost.
AUTO_ANALYZE_META = "auto_analyze"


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
        #: Documents this run actually added/updated/renamed, newest first, capped by each source.
        #: ``last_seen`` is only rewritten for those, which is what makes the post-import task
        #: package about *what changed* instead of the whole source.
        changed_documents = []
        started_at = utc_now()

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

            if stats.added or stats.updated or stats.renamed:
                changed_documents.extend(
                    self.db.recently_touched_documents(
                        source_id, since=started_at, limit=AUTO_TASK_DOCUMENT_LIMIT
                    )
                )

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

        # Import must never leave a library unanalysed. The pass is the same incremental one the
        # 智能梳理 button runs (only new/changed chunks are touched; measured 1.43 s for 1826
        # chunks), so doing it here costs little and removes the "I imported, why is everything
        # empty?" state entirely. ``use_agent=False`` is deliberate: an agent call per import would
        # be slow and surprising; the task package below is the agent path.
        analysis: dict = {}
        agent_tasks: list[dict] = []
        if cancel.is_set():
            summary.append("已取消：自动梳理未执行")
        elif self._auto_analyze_enabled(args):
            try:
                analysis = self._op_analyze(
                    {
                        "use_agent": False,
                        "suggest": not args.get("no_embed"),
                        "auto": True,
                    },
                    progress,
                    cancel,
                )
                summary.append(
                    "自动梳理：{chunks} 个文本块（跳过 {skipped} 个未变化，{seconds}s）".format(
                        chunks=analysis.get("chunks", 0),
                        skipped=analysis.get("skipped_chunks", 0),
                        seconds=analysis.get("seconds", 0),
                    )
                )
                if analysis.get("suggestions"):
                    summary.append(f"归档建议 {analysis.get('suggestions')} 条（在「归档建议」里审阅）")
                elif analysis.get("filing_abstained"):
                    summary.append("归档建议：置信度不足，未给出建议")
            except Exception as exc:  # noqa: BLE001 - local facets are already written
                debug_log(f"import: auto analyze failed -> {type(exc).__name__}: {exc}")
                summary.append(f"自动梳理失败（文档已入库）：{type(exc).__name__}: {exc}")
        # The agent task package is independent of the analysis switch: a user who turned the
        # automatic analysis off still wants newly imported documents queued for the agent.
        if not cancel.is_set():
            agent_tasks = self._auto_export_agent_tasks(changed_documents, progress, cancel, summary)

        return {
            "cancelled": cancel.is_set(),
            "summary": summary,
            "totals": totals,
            "analysis": analysis,
            "agent_tasks": agent_tasks,
        }

    def _auto_analyze_enabled(self, args: dict) -> bool:
        """Whether this import should run the cheap analysis pass.

        On by default (the defect was a library left unanalysed); off when the caller passes
        ``auto_analyze: False`` or when the setting stored in ``meta`` says "0". The switch exists
        because the cost is linear in the number of *new* chunks: ~1.4 s for 1826 chunks is a good
        trade on a normal import and a needless wait if someone is bulk-loading a very large corpus
        and intends to run 智能梳理 themselves once afterwards.
        """
        explicit = args.get("auto_analyze")
        if explicit is not None:
            return bool(explicit)
        stored = self.db.get_meta(AUTO_ANALYZE_META)
        if stored is None:
            return True
        return str(stored).strip().lower() not in ("0", "false", "off", "no")

    def _auto_export_agent_tasks(
        self, changed_documents, progress: Progress, cancel: threading.Event, summary: list[str]
    ) -> list[dict]:
        """Queue a task package for what the import just changed, when an agent is configured.

        Silently skipped when no agent is configured: the file protocol is optional, and an import
        that printed "no agent" every time would be noise. Bounded to
        :data:`AUTO_TASK_DOCUMENT_LIMIT` documents, and skipped entirely when nothing changed - so a
        re-import of an unchanged folder writes no package, which is what makes the automatic path
        safe to leave on.
        """
        from knowledge_base import agent

        if not changed_documents:
            return []
        command = self._agent_command()
        if not agent.is_configured(command):
            return []
        documents = changed_documents[:AUTO_TASK_DOCUMENT_LIMIT]
        try:
            created = self._export_tasks_for(
                documents,
                batch=AUTO_TASK_DOCUMENT_LIMIT,
                progress=progress,
                cancel=cancel,
            )["tasks"]
        except Exception as exc:  # noqa: BLE001 - the import itself already succeeded
            debug_log(f"import: auto export failed -> {type(exc).__name__}: {exc}")
            summary.append(f"智能体任务包生成失败：{type(exc).__name__}: {exc}")
            return []
        if created:
            summary.append(
                f"已为 {len(documents)} 篇新文档生成 {len(created)} 个智能体任务包"
                "（工具栏「智能体队列」可见，等结果写回后吸收）"
            )
        return created

    @op("set_auto_analyze")
    def _op_set_auto_analyze(self, args: dict, progress: Progress, cancel: threading.Event) -> dict:
        """Turn the post-import analysis pass on or off; returns the effective state.

        Light: one ``meta`` row, no work - the setting is read by the next import.
        """
        enabled = bool(args.get("enabled", True))
        self.db.set_meta(AUTO_ANALYZE_META, "1" if enabled else "0")
        return {"auto_analyze": enabled}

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
