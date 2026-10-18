"""Tests for the polling scanner (定时扫描): absorb, re-index, settle, switch.

These are model-free and Qt-free by construction: ``no_embed`` keeps ingestion text-only and the
scanner itself never touches the embedder, so the whole file runs without the embedding model and
without a window. The only clock involved is the filesystem's: a file's mtime is set explicitly with
``os.utime`` instead of sleeping for :data:`~knowledge_base.watch.SETTLE_SECONDS`, which is what makes
"just saved" and "settled" deterministic rather than slow.

What each test pins, and why it is worth pinning:

* the status dict's **exact** key set - the window and this module's callers read it by name;
* a no-change pass writes **nothing at all**, so a 20-second timer cannot churn the database;
* a dropped file, an edited paragraph, and a dropped agent result are all noticed by the next pass;
* a file modified seconds ago is left for the next pass (and the rest of the folder is not), because
  importing a half-written paragraph would index a body that never existed;
* a settling file that already has a document must not look *deleted* either - that is the failure
  mode hiding it from the scan would have produced;
* an agent ``enrich`` becomes a proposal, never a body edit, even when it arrives through the timer;
* switching the scanner off stops the work and the interval is clamped to the floor;
* a queue entry the collector cannot read is reported in ``last_error`` while the rest of the pass
  still runs.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Iterator

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "knowledge_base"))

from knowledge_base import agent  # noqa: E402
from knowledge_base.service import BackendService  # noqa: E402
from knowledge_base.watch import (  # noqa: E402
    DEFAULT_INTERVAL_SECONDS,
    MIN_INTERVAL_SECONDS,
    SETTLE_SECONDS,
    STATUS_KEYS,
    Watcher,
    clamp_interval,
    parse_timestamp,
)

#: The contract: ``scan_once()`` and ``status()`` answer with exactly these keys. The window reads
#: ``enabled``/``interval``/``last_scan_at``/``absorbed_documents``/``added``/``updated``/
#: ``last_error`` and the settings dialog reads the rest (and recognises a scanner reply by this
#: signature), so the set is written out again here rather than taken from the module - a renamed key
#: has to fail a test, not agree with itself.
STATUS_KEYS_SPEC = {
    "enabled",
    "interval",
    "scans",
    "last_scan_at",
    "absorbed_tasks",
    "absorbed_documents",
    "synced_sources",
    "added",
    "updated",
    "skipped_recent",
    "seconds",
    "last_error",
    # The watch folder (投递文件夹): its three settings plus the last pass's counters for it.
    # Written out here as well on purpose - a rename in the module must fail this test rather
    # than agree with itself.
    "ingest_folder",
    "ingest_extensions",
    "ingest_archive",
    "ingested",
    "ingest_archived",
    "ingest_errors",
    "ingest_collection",
}

DOC = """---
title: 知识库设计
tags: [kb]
---

# 知识库设计

## 增量更新

只处理发生变化的文档，未变的文件直接跳过，避免整库重建。

## 检索

全文检索与向量检索融合排序。
"""


def write(path: Path, text: str, *, age: float = 60.0) -> Path:
    """Write ``text`` and stamp the mtime ``age`` seconds into the past.

    Every scan test needs an explicit mtime: the settle guard compares the file's mtime against the
    wall clock, so a file written normally is "just saved" for the next few seconds. Stamping it
    instead of sleeping is what keeps these tests fast and deterministic.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    stamp = time.time() - age
    os.utime(path, (stamp, stamp))
    return path


def touch(path: Path, *, age: float) -> None:
    """Re-stamp an existing file's mtime; used to let a settling file "finish"."""
    stamp = time.time() - age
    os.utime(path, (stamp, stamp))


def _run(service: BackendService, op: str, **args) -> object:
    return service.dispatch(op, args, lambda *_: None, threading.Event())


@pytest.fixture()
def env(tmp_path: Path) -> Iterator[tuple[BackendService, Path, Path]]:
    """``(service, source folder, agent queue)`` with one document already imported.

    The queue is redirected into ``tmp_path`` before the first pass, exactly as the agent tests do:
    ``collect_agent_results`` would otherwise read the machine's real ``agent-queue`` and absorb a
    stranger's task into the test database.
    """
    docs = tmp_path / "docs"
    write(docs / "kb.md", DOC)
    service = BackendService(str(tmp_path / "watch.db"))
    service.db.set_meta("agent_queue", str(tmp_path / "queue"))
    _run(service, "import", roots=[str(docs)], no_embed=True)
    try:
        yield service, docs, tmp_path / "queue"
    finally:
        service.close()


# --------------------------------------------------------------------- contract


def test_the_status_dict_is_exactly_the_agreed_contract(env) -> None:
    # The module's declared contract and this file's independently written copy must agree first.
    assert set(STATUS_KEYS) == STATUS_KEYS_SPEC, "knowledge_base.watch.STATUS_KEYS drifted"
    service, _docs, _queue = env
    assert set(service.watcher.status()) == STATUS_KEYS_SPEC
    assert set(service.watcher.scan_once()) == STATUS_KEYS_SPEC
    # The front end reaches the scanner through the registry, so the ops must answer with the same
    # dict - all three of them.
    assert set(_run(service, "watch_status")) == STATUS_KEYS_SPEC
    assert set(_run(service, "set_watch", interval=9)) == STATUS_KEYS_SPEC
    assert set(_run(service, "watch_scan")) == STATUS_KEYS_SPEC


def test_the_defaults_are_the_documented_ones(env) -> None:
    service, _docs, _queue = env
    status = service.watcher.status()
    assert status["enabled"] is True, "the feature exists to notice changes without a click"
    assert status["interval"] == DEFAULT_INTERVAL_SECONDS
    assert status["scans"] == 0, "no pass has run yet"
    assert status["last_scan_at"] is None
    assert status["last_error"] == ""
    assert parse_timestamp(status["last_scan_at"]) is None, "nothing to render before the first pass"
    # The constructor's ``interval`` is only the default used while nothing is persisted.
    assert Watcher(service, interval=90).status()["interval"] == 90
    assert clamp_interval("nonsense") == DEFAULT_INTERVAL_SECONDS


# ------------------------------------------------------------------- one pass


def test_a_no_change_pass_reports_no_work_and_writes_nothing(env) -> None:
    service, _docs, _queue = env
    before = service.db.total_changes

    result = service.watcher.scan_once()

    assert (result["added"], result["updated"], result["skipped_recent"]) == (0, 0, 0)
    assert (result["absorbed_tasks"], result["absorbed_documents"]) == (0, 0)
    assert result["synced_sources"] == 1
    assert result["last_error"] == ""
    assert result["scans"] == 1
    assert isinstance(result["seconds"], float)
    assert parse_timestamp(result["last_scan_at"]) is not None
    assert service.db.total_changes == before, (
        "an unchanged pass must not write to the database - not even a last-synced stamp, or a "
        "20-second timer would churn the WAL forever"
    )


def test_a_dropped_markdown_file_is_picked_up_by_the_next_pass(env) -> None:
    service, docs, _queue = env
    # Older than the settle window on purpose: this test is about noticing a *finished* file, the
    # settle guard has its own test below.
    dropped = write(docs / "dropped.md", "# 新增文档\n\n刚放进来的内容。\n", age=SETTLE_SECONDS + 30)

    result = service.watcher.scan_once()

    assert result["added"] == 1
    assert result["updated"] == 0
    assert result["skipped_recent"] == 0
    stored = service.db.document_by_path(str(dropped.resolve()))
    assert stored is not None and stored.status == "active"


def test_editing_one_paragraph_replaces_exactly_one_chunk(env) -> None:
    service, docs, _queue = env
    document = service.db.document_by_path(str((docs / "kb.md").resolve()))
    assert document is not None
    before = Counter(chunk.body for chunk in service.db.chunks_for_document(document.id))
    edited = DOC.replace("只处理发生变化的文档", "只处理被修改的文档")
    write(docs / "kb.md", edited, age=SETTLE_SECONDS + 30)

    result = service.watcher.scan_once()

    assert result["updated"] == 1
    assert result["added"] == 0
    after = Counter(chunk.body for chunk in service.db.chunks_for_document(document.id))
    # "chunks +1/-1": one paragraph left the index and its rewritten version arrived.
    assert sum((before - after).values()) == 1, "exactly one chunk disappeared"
    assert sum((after - before).values()) == 1, "exactly one chunk was added"
    assert "只处理被修改的文档" in " ".join(after)


# ---------------------------------------------------------------- settle guard


def test_a_file_touched_less_than_settle_ago_waits_for_the_next_pass(env) -> None:
    service, docs, _queue = env
    fresh = write(docs / "fresh.md", "# 正在写\n\n编辑器还没保存完。\n", age=0)
    settled = write(docs / "settled.md", "# 写完了\n\n可以导入。\n", age=SETTLE_SECONDS + 30)

    first = service.watcher.scan_once()

    assert first["skipped_recent"] == 1
    assert first["added"] == 1, "the rest of the folder is still imported in the same pass"
    assert service.db.document_by_path(str(fresh.resolve())) is None, "a half-written file is not read"
    assert service.db.document_by_path(str(settled.resolve())) is not None

    # The editor finished; the very next pass picks the file up with no other work needed.
    touch(fresh, age=SETTLE_SECONDS + 30)
    second = service.watcher.scan_once()

    assert second["skipped_recent"] == 0
    assert second["added"] == 1
    assert service.db.document_by_path(str(fresh.resolve())) is not None


def test_a_settling_edit_neither_imports_nor_deletes_the_document(env) -> None:
    """The regression that decides how the guard is implemented.

    ``sync_source`` re-scans the folder itself and soft-deletes every stored document it does not
    see. A settling file must therefore *not* simply be filtered out of that scan: its document would
    look deleted, its chunks would be dropped and, with them, any review lock. Presenting it as
    "already stored" is what keeps an in-progress edit from being imported without also destroying
    what is stored.
    """
    service, docs, _queue = env
    document = service.db.document_by_path(str((docs / "kb.md").resolve()))
    assert document is not None
    bodies_before = [chunk.body for chunk in service.db.chunks_for_document(document.id)]
    write(docs / "kb.md", DOC.replace("避免整库重建", "避免整库重建（改过）"), age=0)

    result = service.watcher.scan_once()

    assert result["skipped_recent"] == 1
    assert result["updated"] == 0
    assert result["added"] == 0
    stored = service.db.document_by_path(str((docs / "kb.md").resolve()))
    assert stored is not None and stored.status == "active", "the document must not be soft-deleted"
    assert [chunk.body for chunk in service.db.chunks_for_document(document.id)] == bodies_before


# ------------------------------------------------------------- agent absorption


def test_an_agent_result_is_absorbed_on_the_next_pass(env) -> None:
    service, _docs, queue = env
    export = _run(service, "export_agent_tasks")
    task = export["tasks"][0]
    target = task["documents"][0]
    Path(task["output"]).write_text(
        json.dumps(
            {"documents": [{"id": target, "summary": "一句话摘要", "tags": ["自动吸收"]}]},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    result = service.watcher.scan_once()

    assert result["absorbed_tasks"] == 1
    assert result["absorbed_documents"] == 1
    assert result["last_error"] == ""
    # Absorption stages; the task is archived exactly as the button does. Nothing is live yet.
    assert (queue / agent.PROCESSED_DIRNAME / task["task"]).is_dir()
    dimensions = {item["dimension"] for item in _run(service, "list_facets")["dimensions"]}
    assert not ({"summary", "tag"} & dimensions), "a scan must not apply an agent's opinion"
    staged = _run(service, "staged_changes", states=["pending"])
    assert {"summary", "tag"} <= {item["kind"] for item in staged["items"]}

    accepted = _run(service, "accept_staged_changes")
    assert accepted["accepted"] == 2
    dimensions = {item["dimension"] for item in _run(service, "list_facets")["dimensions"]}
    assert {"summary", "tag"} <= dimensions


def test_an_enrich_entry_becomes_a_proposal_never_a_body_edit(env) -> None:
    service, docs, _queue = env
    document = service.db.document_by_path(str((docs / "kb.md").resolve()))
    assert document is not None
    bodies_before = [chunk.body for chunk in service.db.chunks_for_document(document.id)]
    suggestion = "这段补充必须先经过审阅。"
    export = _run(service, "export_agent_tasks")
    task = export["tasks"][0]
    Path(task["output"]).write_text(
        json.dumps(
            {
                "documents": [
                    {
                        "id": task["documents"][0],
                        "enrich": [{"title": "补充说明", "text": suggestion}],
                    }
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    result = service.watcher.scan_once()

    assert result["absorbed_tasks"] == 1
    proposals = _run(service, "list_proposals", status="pending")["proposals"]
    queued = [item for item in proposals if item["kind"] == "agent_enrich"]
    assert len(queued) == 1, proposals
    assert suggestion in queued[0]["proposed_text"]
    assert [chunk.body for chunk in service.db.chunks_for_document(document.id)] == bodies_before, (
        "an automatic pass must never rewrite a paragraph: the enrichment is a proposal"
    )


# ---------------------------------------------------------------- switch & clamp


def test_disabling_stops_all_work_and_the_interval_is_clamped(env, tmp_path: Path) -> None:
    service, docs, _queue = env
    status = _run(service, "set_watch", enabled=False, interval=1)

    assert status["enabled"] is False
    assert status["interval"] == MIN_INTERVAL_SECONDS
    assert clamp_interval(0) == MIN_INTERVAL_SECONDS
    # Persisted with the same mechanism as the agent-queue setting: two rows in ``meta``.
    assert service.db.get_meta("watch_enabled") == "0"
    assert service.db.get_meta("watch_interval") == str(MIN_INTERVAL_SECONDS)

    dropped = write(docs / "ignored.md", "# 不该被导入\n\n扫描已关闭。\n", age=SETTLE_SECONDS + 30)
    result = service.watcher.scan_once()

    assert result["enabled"] is False
    assert (result["scans"], result["added"], result["updated"]) == (0, 0, 0)
    assert result["absorbed_tasks"] == 0
    assert service.db.document_by_path(str(dropped.resolve())) is None

    # A restarted backend reads the same two rows, so the switch survives a restart.
    restarted = BackendService(str(service.db_path))
    try:
        assert restarted.watcher.status()["enabled"] is False
        assert restarted.watcher.status()["interval"] == MIN_INTERVAL_SECONDS
    finally:
        restarted.close()

    again = _run(service, "set_watch", enabled=True, interval=DEFAULT_INTERVAL_SECONDS)
    assert again["enabled"] is True and again["interval"] == DEFAULT_INTERVAL_SECONDS
    assert service.watcher.scan_once()["added"] == 1


# ------------------------------------------------------------- broken equipment


def test_a_broken_queue_entry_is_reported_without_stopping_the_pass(env) -> None:
    service, docs, queue = env
    # A queue entry the collector cannot even read: something wrote a *directory* where the result
    # file belongs. ``read_results`` raises an OSError, which must land in ``last_error``.
    (queue / agent.PENDING_DIRNAME / "task-broken" / agent.RESULT_DIRNAME / agent.RESULT_FILENAME).mkdir(
        parents=True
    )
    dropped = write(docs / "still-synced.md", "# 照常导入\n\n同步那一半必须跑完。\n", age=SETTLE_SECONDS + 30)

    result = service.watcher.scan_once()

    assert result["last_error"], "the failure must be reported, not swallowed"
    assert "吸收" in result["last_error"]
    assert result["added"] == 1, "the re-index half of the pass still ran"
    assert service.db.document_by_path(str(dropped.resolve())) is not None


def test_a_missing_source_folder_is_reported_and_does_not_stop_the_pass(env, tmp_path: Path) -> None:
    service, docs, _queue = env
    # A folder that was registered and whose path has since gone (renamed, unplugged, deleted).
    service.db.add_source(tmp_path / "vanished")

    result = service.watcher.scan_once()

    assert "源目录不存在" in result["last_error"]
    assert result["synced_sources"] == 1, "the healthy source is still synced"
    assert result["added"] == 0
    assert service.db.document_by_path(str((docs / "kb.md").resolve())) is not None
