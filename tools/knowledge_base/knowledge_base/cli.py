"""Headless command line interface for the knowledge base.

It exists so the ingestion and retrieval logic can be driven and verified without the GUI
(used by the end-to-end checks), and it is genuinely handy for scripting bulk imports.

    python -m knowledge_base import D:\\docs --db D:\\kb\\knowledge.db
    python -m knowledge_base search "增量同步" --mode hybrid
    python -m knowledge_base stats
"""

from __future__ import annotations

import argparse
import itertools
import os
import sys
import time
from pathlib import Path

from knowledge_base.embed import DEFAULT_MODEL, MODEL_CATALOG, Embedder, spec_for
from knowledge_base.proposals import content_sha
from knowledge_base.search import hybrid_search
from knowledge_base.store import Database, default_db_path
from knowledge_base.sync import embed_missing_chunks, purge_deleted, sync_source


def _open_db(path: Path, *, with_vectors: bool, model_id: str) -> Database:
    dim = None
    if with_vectors:
        spec = spec_for(model_id)
        dim = spec.dim if spec else None
    return Database(path, dim=dim)


def _make_embedder(args: argparse.Namespace) -> Embedder:
    return Embedder(
        model_id=args.model,
        cache_dir=args.model_cache,
        allow_download=not args.offline,
    )


def cmd_import(args: argparse.Namespace) -> int:
    target = Path(args.path).resolve()
    if not target.exists():
        print(f"path does not exist: {target}", file=sys.stderr)
        return 2

    embedder = None if args.no_embed else _make_embedder(args)
    db = _open_db(Path(args.db), with_vectors=embedder is not None, model_id=args.model)

    try:
        source_id = db.add_source(target, kind="folder" if target.is_dir() else "file")
        run_id = db.start_run(source_id)

        started = time.time()
        stats = sync_source(db, source_id, target, force=args.force)
        db.commit()
        sync_seconds = time.time() - started

        embedded = 0
        embed_seconds = 0.0
        if embedder is not None:
            embed_started = time.time()
            try:
                embedded = embed_missing_chunks(db, embedder)
            except Exception as exc:  # noqa: BLE001 - keep the text index usable
                print(f"embedding skipped: {exc}", file=sys.stderr)
            embed_seconds = time.time() - embed_started

        db.finish_run(run_id, status="ok", stats=stats.as_dict())
        if args.purge:
            purge_deleted(db)

        totals = db.stats()
        print(f"source   : {target}")
        print(f"database : {db.path}")
        print(f"scan+db  : {sync_seconds:.2f}s   parse {stats.parsed_documents} docs, "
              f"read {stats.read_bytes / 1024:.0f} KiB")
        print(f"changes  : {stats.summary()}")
        if embedder is not None:
            print(f"embedding: {embedded} chunks in {embed_seconds:.2f}s (model {args.model})")
        print(f"database : {totals['documents']} documents, {totals['chunks']} chunks, "
              f"{totals['embeddings']} vectors")
        for error in stats.errors[:10]:
            print(f"  ! {error}", file=sys.stderr)
        return 0
    finally:
        db.close()


def cmd_search(args: argparse.Namespace) -> int:
    embedder = None
    if args.mode in ("hybrid", "vector"):
        embedder = _make_embedder(args)
        if not embedder.ensure_model():
            print(f"vector search unavailable: {embedder.reason}", file=sys.stderr)
            if args.mode == "vector":
                return 3

    db = _open_db(Path(args.db), with_vectors=embedder is not None, model_id=args.model)
    try:
        started = time.time()
        results = hybrid_search(db, args.query, embedder=embedder, limit=args.limit, mode=args.mode)
        elapsed = (time.time() - started) * 1000
        print(f"{len(results)} hit(s) for {args.query!r} in {elapsed:.0f} ms (mode={args.mode})\n")
        for index, hit in enumerate(results, start=1):
            print(f"{index:2}. [{hit.origin} {hit.score:.4f}] {hit.rel_path}:{hit.start_line}")
            if hit.heading_path:
                print(f"    {hit.heading_path}")
            print(f"    {hit.snippet}")
        return 0
    finally:
        db.close()


def cmd_stats(args: argparse.Namespace) -> int:
    db = Database(Path(args.db))
    try:
        totals = db.stats()
        print(f"database : {db.path}")
        print(f"vectors  : {'enabled' if db.vec_enabled else 'disabled'} (dim={db.dim})")
        for key, value in totals.items():
            print(f"  {key:18} {value}")
        for source in db.list_sources():
            print(f"  source: {source.path}  docs={source.doc_count}  last={source.last_sync_at}")
        return 0
    finally:
        db.close()


def cmd_maintain(args: argparse.Namespace) -> int:
    db = _open_db(Path(args.db), with_vectors=False, model_id=args.model)
    try:
        if args.rebuild_fts:
            count = db.rebuild_fts()
            print(f"rebuilt full-text index for {count} chunks")
        if args.drop_vectors:
            db.drop_vectors()
            print("dropped cached vectors")
        if args.purge:
            removed = purge_deleted(db)
            print(f"purged {removed} soft-deleted documents")
        if args.vacuum:
            db.execute("VACUUM")
            db.commit()
            print("vacuumed database")
        return 0
    finally:
        db.close()


def _selftest_worker_target(request_queue, response_queue, options) -> None:
    """Module-level spawn target for the selftest worker."""
    from knowledge_base.worker import worker_main

    worker_main(request_queue, response_queue, options)


def selftest(
    *,
    db_path: Path | None,
    corpus: Path | None,
    model_cache: str | None,
    report_path: Path,
) -> int:
    """Exercise the whole split pipeline and write a JSON report.

    The report is the only output: a packaged build is ``--windowed``, so there is no
    console to print to, and the point of this mode is to prove that the *shipped* artifact
    can spawn its worker process, load the model and answer requests.
    """
    import json
    import multiprocessing as mp
    import platform
    import queue as queue_module
    import threading

    report: dict[str, object] = {
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "frozen": bool(getattr(sys, "frozen", False)),
        "db_path": str(db_path or default_db_path()),
    }
    started = time.time()

    context = mp.get_context("spawn")
    request_queue = context.Queue()
    response_queue = context.Queue()
    worker_options: dict[str, object] = {"db_path": report["db_path"]}
    if model_cache:
        worker_options["model_cache"] = model_cache

    process = context.Process(
        target=_selftest_worker_target,
        args=(request_queue, response_queue, worker_options),
        daemon=True,
        name="selftest-worker",
    )
    process.start()
    report["parent_pid"] = os.getpid()
    report["worker_pid"] = process.pid

    counter = itertools.count(1)
    progress: list[list[object]] = []

    def pump(deadline: float, rid: int | None) -> dict:
        """Collect messages until the reply for ``rid`` arrives.

        With ``rid=None`` the very first non-progress message is returned, which is how the
        worker's startup handshake is consumed.
        """
        while time.monotonic() < deadline:
            try:
                message = response_queue.get(timeout=max(deadline - time.monotonic(), 0.1))
            except queue_module.Empty:
                continue
            kind = message.get("kind")
            if kind == "progress":
                progress.append([message.get("rid"), message.get("done"), message.get("total"), message.get("text")])
                continue
            if kind in ("cancelling", "bye"):
                continue
            if kind == "fatal":
                raise RuntimeError(str(message.get("error")))
            if rid is None or message.get("rid") == rid:
                return message
        raise TimeoutError(f"no reply for request {rid}")

    def call(op: str, timeout: float = 900.0, **args) -> object:
        rid = next(counter)
        request_queue.put({"op": op, "rid": rid, "args": args})
        reply = pump(time.monotonic() + timeout, rid)
        if reply.get("kind") == "error":
            raise RuntimeError(str(reply.get("error")))
        return reply.get("data")

    try:
        ready = pump(time.monotonic() + 120, None)  # the worker's ready message
        report["worker_ready"] = ready.get("kind") == "ready"
        report["worker_payload"] = (ready.get("data") or {}).get("pid")

        status = call("model_status")
        report["model"] = {
            "id": status.get("model_id"),
            "license": status.get("license"),
            "dim": status.get("dim"),
            "cached": status.get("cached"),
        }
        progress.clear()
        loaded = call("load_model", timeout=900)
        report["model_loaded"] = {
            "dim": loaded.get("dim"),
            "license": loaded.get("license"),
            "progress_messages": len(progress),
        }

        if corpus is not None:
            first = call("import", roots=[str(corpus)])
            report["first_import"] = first.get("totals")
            report["first_summary"] = first.get("summary")
            second = call("import", roots=[str(corpus)])
            report["second_import"] = second.get("totals")
            report["second_summary"] = second.get("summary")
            totals = second.get("totals") or {}
            report["idempotent"] = (
                not totals.get("added") and not totals.get("updated") and not totals.get("embedded", 0)
            )

            # The review gate, end to end and against real files: lock a chunk, change the
            # document on disk, re-import the *same* corpus and prove the approved body survived
            # while the edit became a proposal. Accepting it through the service operation must
            # then write the new text, re-lock the chunk at the new hash and leave a new marker
            # findable by search - which is the whole promise of review-gated content.
            corpus_root = Path(corpus)
            corpus_file = next(
                (item for item in sorted(corpus_root.rglob("*.md")) if item.is_file()), None
            )
            # A direct read-only connection to the same database: the worker is the writer, so
            # this exists only to look at what it actually stored.
            inspector = Database(Path(report["db_path"]))
            stored = None
            target_chunk = None
            if corpus_file is not None:
                stored = inspector.document_by_path(str(corpus_file.resolve()))
            if stored is not None:
                target_chunk = next(iter(inspector.chunks_for_document(stored.id)), None)
            if target_chunk is None:
                report["review_gate"] = {"skipped": "语料里没有可用的文本块"}
            else:
                call(
                    "lock_chunk",
                    chunk_id=target_chunk.id,
                    document_id=stored.id,
                    note="selftest",
                )
                locked_sha = target_chunk.sha256
                original_body = target_chunk.body
                new_body = "自检替换后的正文段落，用于验证审阅门控。"
                original_text = corpus_file.read_text(encoding="utf-8", errors="replace")
                corpus_file.write_text(
                    original_text.replace(original_body, new_body), encoding="utf-8"
                )
                try:
                    third = call("import", roots=[str(corpus)])
                    gate = (call("list_proposals").get("proposals")) or []
                    body_after_sync = inspector.query(
                        "SELECT body FROM chunks WHERE id = ?", (target_chunk.id,)
                    )[0]["body"]
                    locked_after_sync = inspector.query(
                        "SELECT content_sha256 FROM content_locks WHERE chunk_id = ?",
                        (target_chunk.id,),
                    )
                    accepted = call("accept_proposals", ids=[])
                    body_after_accept = inspector.query(
                        "SELECT body FROM chunks WHERE id = ?", (target_chunk.id,)
                    )[0]["body"]
                    lock_after_accept = inspector.query(
                        "SELECT content_sha256 FROM content_locks WHERE chunk_id = ?",
                        (target_chunk.id,),
                    )
                    found = call("search", query=new_body, mode="fts", limit=5)
                    report["review_gate"] = {
                        "chunk_id": target_chunk.id,
                        "proposed": (third.get("totals") or {}).get("proposed"),
                        "proposals": len(gate),
                        "proposal_kind": gate[0]["kind"] if gate else "",
                        "accepted": accepted.get("applied"),
                        "body_unchanged": body_after_sync == original_body,
                        "lock_unchanged": bool(locked_after_sync)
                        and locked_after_sync[0]["content_sha256"] == locked_sha,
                        "body_after_accept": body_after_accept == new_body,
                        "lock_after_accept": bool(lock_after_accept)
                        and lock_after_accept[0]["content_sha256"] == content_sha(new_body),
                        "searchable": any(
                            hit["chunk_id"] == target_chunk.id
                            for hit in (found.get("hits") or [])
                        ),
                    }
                finally:
                    # Put the corpus back, whatever happened: the rest of the selftest imports it
                    # again and must see the file it started with.
                    corpus_file.write_text(original_text, encoding="utf-8")
            inspector.close()

        report["collections"] = [
            {"name": row.get("name"), "kind": row.get("kind"), "doc_count": row.get("doc_count")}
            for row in call("list_collections")
        ]

        # Browsing must work without a query: that is how a user sees what the library holds.
        browse = call("browse_documents", limit=200)
        report["browse"] = {
            "documents": len(browse.get("documents") or []),
            "total": browse.get("total"),
            "fields": sorted((browse.get("documents") or [{}])[0].keys()),
        }
        tags = call("browse_tags")
        report["tags"] = [entry.get("tag") for entry in tags][:8]
        if browse.get("documents"):
            first_id = browse["documents"][0]["id"]
            call("mark_viewed", document_id=first_id)
            recent = call("recent_documents", limit=5)
            report["recent"] = [item["id"] for item in recent.get("documents") or []]

        # A/B layers inside the frozen build: extract facets, then round-trip one task through
        # the file inbox exactly as an agent (or a person) would.
        import json
        import shutil

        analysis = call("analyze", limit=24, use_agent=False)
        report["analyze"] = {
            "chunks": analysis.get("chunks"),
            "facets": analysis.get("facets"),
            "keywords": analysis.get("keywords"),
        }
        facets = call("list_facets")
        report["facet_dimensions"] = {
            item["dimension"]: item["documents"] for item in facets.get("dimensions") or []
        }

        queue = Path(sys.argv[0]).resolve().parent / "selftest-agent-queue"
        shutil.rmtree(queue, ignore_errors=True)
        call("set_agent_queue", path=str(queue))
        export = call("export_agent_tasks", batch=50)
        tasks = export.get("tasks") or []
        if tasks:
            task = Path(tasks[0]["folder"])
            document_ids = tasks[0]["documents"]
            Path(tasks[0]["output"]).write_text(
                json.dumps(
                    {
                        "documents": [
                            {
                                "id": document_ids[0],
                                "summary": "预置自检摘要",
                                "tags": ["自检", "收件箱"],
                                "labels": [],
                                # The agent's enrichment is the second producer into the review
                                # queue; it must land as a proposal, never as a write.
                                "enrich": [
                                    {"title": "自检补充", "text": "自检补充文本：审阅门控的提案来源。"}
                                ],
                            }
                        ]
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            collected = call("collect_agent_results")
            report["inbox"] = {
                "tasks": len(tasks),
                "archived": collected.get("tasks"),
                "facets": collected.get("facets"),
                "proposals": collected.get("proposals"),
                "moved": not task.exists(),
            }
        shutil.rmtree(queue, ignore_errors=True)

        # Rendering depends on pygments for code colours; a packaged build must carry it.
        from knowledge_base.render import markdown_to_html

        sample = "---\ntitle: t\n---\n\n# 标题\n\n```python\ndef f():\n    return 1\n```\n\n| a | b |\n| - | - |\n| 1 | 2 |\n"
        rendered = markdown_to_html(sample)
        report["render"] = {
            "headings": "<h1>" in rendered,
            "code_block": "<pre>" in rendered,
            "syntax_colours": "color:" in rendered,
            "table": "<table" in rendered,
            "front_matter_hidden": "title: t" not in rendered,
        }

        queries = ["增量", "向量检索", "cygwin1.dll"]
        hits: dict[str, object] = {}
        for query in queries:
            found = call("search", query=query, mode="hybrid", limit=3)
            hits[query] = {
                "count": len(found.get("hits") or []),
                "errors": found.get("errors"),
                "top": [
                    {"path": hit["rel_path"], "line": hit["start_line"], "origin": hit["origin"]}
                    for hit in (found.get("hits") or [])[:3]
                ],
            }
        report["search"] = hits
        report["stats"] = call("stats")

        # Prove the worker can be cancelled mid-flight and stays usable afterwards.
        cancel_rid = next(counter)
        request_queue.put({"op": "import", "rid": cancel_rid, "args": {"roots": [str(corpus)] if corpus else []}})
        threading.Event().wait(0.25)
        request_queue.put({"op": "cancel", "rid": cancel_rid})
        reply = pump(time.monotonic() + 300, cancel_rid)
        report["cancel_handled"] = reply.get("kind") in ("result", "error")
        report["worker_alive_after_cancel"] = bool(process.is_alive())

        review = report.get("review_gate") or {}
        report["review_gate_ok"] = bool(
            review.get("proposals")
            and review.get("body_unchanged")
            and review.get("lock_unchanged")
            and review.get("body_after_accept")
            and review.get("lock_after_accept")
            and review.get("searchable")
        ) or bool(review.get("skipped"))  # a corpus with no chunks cannot exercise the gate

        report["ok"] = (
            bool(report.get("worker_ready"))
            and bool(report.get("model_loaded", {}).get("dim"))
            and bool(report.get("idempotent", True))
            and all((report.get("render") or {}).values())
            and int((report.get("browse") or {}).get("documents") or 0) > 0
            and int((report.get("analyze") or {}).get("facets") or 0) > 0
            and bool((report.get("inbox") or {}).get("moved"))
            and bool(report.get("recent"))
            and bool(report.get("review_gate_ok"))
            and any(entry["count"] for entry in hits.values())  # type: ignore[union-attr]
        )
    except Exception as exc:  # noqa: BLE001 - the report must capture the failure
        import traceback

        report["ok"] = False
        report["error"] = f"{type(exc).__name__}: {exc}"
        report["traceback"] = traceback.format_exc()
    finally:
        try:
            request_queue.put({"op": "shutdown", "rid": 0})
            process.join(timeout=10)
        except Exception:  # noqa: BLE001
            pass
        if process.is_alive():
            process.terminate()
            process.join(timeout=5)
        report["worker_exited"] = not process.is_alive()

    report["seconds"] = round(time.time() - started, 2)
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0 if report.get("ok") else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="knowledge_base", description="Local markdown knowledge base")
    parser.add_argument("--db", default=str(default_db_path()), help="database file")
    parser.add_argument("--model", default=DEFAULT_MODEL, choices=[spec.model_id for spec in MODEL_CATALOG])
    parser.add_argument("--model-cache", default=None, help="directory holding downloaded models")
    parser.add_argument("--offline", action="store_true", help="never download a model")

    subparsers = parser.add_subparsers(dest="command", required=True)

    importer = subparsers.add_parser("import", help="incrementally ingest a file or folder")
    importer.add_argument("path")
    importer.add_argument("--force", action="store_true", help="re-verify every file hash")
    importer.add_argument("--no-embed", action="store_true", help="skip vector embeddings")
    importer.add_argument("--purge", action="store_true", help="hard delete soft-deleted documents")
    importer.set_defaults(func=cmd_import)

    searcher = subparsers.add_parser("search", help="query the knowledge base")
    searcher.add_argument("query")
    searcher.add_argument("--limit", type=int, default=10)
    searcher.add_argument("--mode", choices=("hybrid", "fts", "vector"), default="hybrid")
    searcher.set_defaults(func=cmd_search)

    stats = subparsers.add_parser("stats", help="show database contents")
    stats.set_defaults(func=cmd_stats)

    maintain = subparsers.add_parser("maintain", help="maintenance actions")
    maintain.add_argument("--rebuild-fts", action="store_true")
    maintain.add_argument("--drop-vectors", action="store_true")
    maintain.add_argument("--purge", action="store_true")
    maintain.add_argument("--vacuum", action="store_true")
    maintain.set_defaults(func=cmd_maintain)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
