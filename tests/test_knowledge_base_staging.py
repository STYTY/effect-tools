"""The review gate: absorption stages, and only an accepted item becomes a row.

These tests pin the contract the staging layer exists for - "nothing an agent produced reaches the
live tables without item-by-item review" - from the service side, plus the review surface's grouping
and result line from the widget side. Every assertion here is model-free: the agent is a JSON file.

The five properties, in the order the tests cover them:

1. absorption writes **zero** live rows (facets, collection memberships, content locks);
2. one batch lists exactly the agent's items, with ``already_present`` classified and label value /
   score in the right columns;
3. accepting one item writes exactly one facet; accepting one field writes only that field's facets;
4. a rejection writes nothing and is remembered, so a second absorption does not re-propose it;
5. a target that changed under a staged item is reported ``stale`` instead of applied blindly.

Plus the v6 -> v7 migration: adding the staging tables must not disturb an existing library's facets.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "knowledge_base"))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from knowledge_base.service import BackendService  # noqa: E402
from knowledge_base.store import SCHEMA_VERSION, Database  # noqa: E402

DOC = """---
title: {title}
---

# {title}

## 部署

把镜像推上去，确认健康检查通过。

## 回滚

先摘流量，再回滚镜像，最后跑冒烟。
"""


def _run(service: BackendService, op: str, args: dict | None = None, **kwargs) -> object:
    return service.dispatch(op, kwargs if args is None else args, lambda *_: None, threading.Event())


def _write_corpus(root: Path, titles: tuple[str, ...] = ("网络变更",)) -> None:
    root.mkdir(parents=True, exist_ok=True)
    for index, title in enumerate(titles):
        (root / f"doc-{index}.md").write_text(DOC.format(title=title), encoding="utf-8")


def _service(tmp_path: Path, queue: Path) -> BackendService:
    service = BackendService(str(tmp_path / "staging.db"))
    service.db.set_meta("agent_queue", str(queue))
    return service


def _live_counts(db: Database) -> tuple[int, int, int]:
    """``(chunk_facets, document_collections, content_locks)`` - the tables absorption must not touch."""
    return tuple(
        int(db.query(f"SELECT COUNT(*) AS total FROM {table}")[0]["total"])
        for table in ("chunk_facets", "document_collections", "content_locks")
    )


def _result_payload(document_id: int, section_chunk_id: int) -> dict:
    return {
        "documents": [
            {
                "id": document_id,
                "summary": "一句话摘要",
                "tags": ["alpha", "beta"],
                "entities": [{"label": "版本", "value": "v1.2.0"}],
                "labels": [{"label": "运维", "score": 0.7}],
                "sections": [
                    {
                        "chunk_id": section_chunk_id,
                        "topic": "回滚步骤与校验点",
                        "labels": [{"label": "运维", "score": 0.9}],
                    }
                ],
                "suggested_categories": [{"name": "甲类", "reason": "讲部署与回滚"}],
                "enrich": [{"title": "补充说明", "text": "建议补充的正文内容"}],
            }
        ]
    }


def _stage(service: BackendService, tmp_path: Path) -> tuple[dict, dict]:
    """Import one document, export a task, write the stub result, absorb it.

    Returns the exported task and the ``collect_agent_results`` reply. Auto-analysis is off so the
    only facets in the library are the ones a test writes deliberately.
    """
    _write_corpus(tmp_path / "docs")
    _run(service, "import", roots=[str(tmp_path / "docs")], no_embed=True, auto_analyze=False)
    _run(service, "create_collection", name="运维")
    document = service.db.all_documents()[0]
    chunks = service.db.chunks_for_document(document.id)
    exported = _run(service, "export_agent_tasks", document_ids=[document.id])
    task = exported["tasks"][0]
    Path(task["output"]).write_text(
        json.dumps(_result_payload(document.id, chunks[1].id), ensure_ascii=False),
        encoding="utf-8",
    )
    collected = _run(service, "collect_agent_results")
    return task, collected


def _pending_items(service: BackendService) -> list[dict]:
    return _run(service, "staged_changes", states=["pending"])["items"]


def _by_kind(items: list[dict], kind: str) -> list[dict]:
    return [item for item in items if item["kind"] == kind]


# --------------------------------------------------------------- staged, not applied


def test_absorption_writes_zero_live_rows_and_lists_the_agents_items(tmp_path: Path) -> None:
    service = _service(tmp_path, tmp_path / "queue")
    try:
        _write_corpus(tmp_path / "docs")
        _run(service, "import", roots=[str(tmp_path / "docs")], no_embed=True, auto_analyze=False)
        _run(service, "create_collection", name="运维")
        document = service.db.all_documents()[0]
        chunks = service.db.chunks_for_document(document.id)
        # A facet the agent is about to agree with: it must be classified, not re-proposed.
        service.db.add_facet_if_missing(
            chunk_id=chunks[0].id, doc_id=document.id, dimension="tag", value="alpha"
        )
        before = _live_counts(service.db)

        exported = _run(service, "export_agent_tasks", document_ids=[document.id])
        task = exported["tasks"][0]
        Path(task["output"]).write_text(
            json.dumps(_result_payload(document.id, chunks[1].id), ensure_ascii=False), encoding="utf-8"
        )
        collected = _run(service, "collect_agent_results")

        # The promise, measured rather than inferred: absorption wrote nothing.
        assert collected["written"] == 0
        assert _live_counts(service.db) == before
        assert collected["documents"] == 1
        assert collected["tasks"] == 1
        assert collected["already_present"] == 1
        assert collected["staged"] == 8  # 9 items - the one that already exists

        items = _pending_items(service) + [
            item
            for item in _run(service, "staged_changes", states=["already_present"])["items"]
        ]
        assert len(items) == 9
        by_kind = {}
        for item in items:
            by_kind.setdefault(item["kind"], []).append(item)
        assert sorted(item["value"] for item in by_kind["tag"]) == ["alpha", "beta"]
        assert by_kind["summary"][0]["value"] == "一句话摘要"
        assert by_kind["entity"][0]["dimension"] == "entity:版本"
        assert by_kind["topic"][0]["chunk_id"] == chunks[1].id
        assert by_kind["new_label"][0]["value"] == "甲类"
        assert by_kind["new_label"][0]["marker"] == "+", "a new category is additive, not a change"
        assert by_kind["content"][0]["marker"] == "~", "a content proposal changes a body"
        assert by_kind["content"][0]["value"].isdigit()
        # The defect this shape had to fix: label *name* in value, score numeric.
        labels = by_kind["label"]
        assert sorted((item["value"], item["score"]) for item in labels) == [
            ("运维", 0.7),
            ("运维", 0.9),
        ]
        existing = [item for item in items if item["state"] == "already_present"]
        assert [item["value"] for item in existing] == ["alpha"]
        assert existing[0]["selectable"] is False

        # The batch groups by document -> field, which is what the review tree draws.
        grouped = _run(service, "staged_changes")["groups"]
        assert len(grouped) == 1 and grouped[0]["document_id"] == document.id
        kinds = [field["kind"] for field in grouped[0]["fields"]]
        assert set(kinds) == {"summary", "tag", "entity", "label", "topic", "new_label", "content"}
    finally:
        service.close()


def test_accepting_one_item_writes_exactly_one_facet(tmp_path: Path) -> None:
    service = _service(tmp_path, tmp_path / "queue")
    try:
        _stage(service, tmp_path)
        before = _live_counts(service.db)
        topic = _by_kind(_pending_items(service), "topic")[0]
        accepted = _run(service, "accept_staged_changes", ids=[topic["id"]])
        assert accepted["accepted"] == 1
        assert _live_counts(service.db) == (before[0] + 1, before[1], before[2])
        rows = service.db.facets_for_chunk(topic["chunk_id"])
        assert [row["value"] for row in rows if row["dimension"] == "topic"] == ["回滚步骤与校验点"]
        # The label items are still pending and still unwritten.
        assert not service.db.agent_labels_for_document(topic["document_id"])
    finally:
        service.close()


def test_accepting_one_field_writes_only_that_fields_facets(tmp_path: Path) -> None:
    service = _service(tmp_path, tmp_path / "queue")
    try:
        _stage(service, tmp_path)
        tags = _by_kind(_pending_items(service), "tag")
        before = _live_counts(service.db)
        accepted = _run(service, "accept_staged_changes", ids=[item["id"] for item in tags])
        assert accepted["accepted"] == 2
        # Exactly two tag rows appeared; no label / topic / summary row did.
        assert _live_counts(service.db)[0] == before[0] + 2
        for item in tags:
            rows = service.db.facets_for_chunk(item["chunk_id"])
            assert ("tag", item["value"]) in {(row["dimension"], row["value"]) for row in rows}
        assert not service.db.agent_labels_for_document(tags[0]["document_id"])
    finally:
        service.close()


def test_rejection_writes_nothing_and_is_not_proposed_again(tmp_path: Path) -> None:
    service = _service(tmp_path, tmp_path / "queue")
    try:
        task, _collected = _stage(service, tmp_path)
        before = _live_counts(service.db)
        rejected_item = _by_kind(_pending_items(service), "tag")[0]
        reply = _run(service, "reject_staged_changes", ids=[rejected_item["id"]])
        assert reply["rejected"] == 1
        assert _live_counts(service.db) == before, "a rejection must write nothing"
        rejected = _run(service, "staged_changes", states=["rejected"])["items"]
        assert [item["id"] for item in rejected] == [rejected_item["id"]]
        assert service.db.rejection_remembered(rejected_item["fingerprint"])

        # A fresh task package with the *same* answer: the refused item is remembered, not asked.
        document = service.db.all_documents()[0]
        chunks = service.db.chunks_for_document(document.id)
        again = _run(service, "export_agent_tasks", document_ids=[document.id])["tasks"][0]
        Path(again["output"]).write_text(
            json.dumps(_result_payload(document.id, chunks[1].id), ensure_ascii=False), encoding="utf-8"
        )
        collected = _run(service, "collect_agent_results")
        assert collected["remembered"] >= 1
        pending_values = {(item["kind"], item["value"], item["chunk_id"]) for item in _pending_items(service)}
        assert ("tag", rejected_item["value"], rejected_item["chunk_id"]) not in pending_values

        # 「重新考虑」 forgets it, and only then is it proposed again.
        cleared = _run(service, "clear_staged_rejections")
        assert cleared["cleared"] == 1
        third = _run(service, "export_agent_tasks", document_ids=[document.id])["tasks"][0]
        Path(third["output"]).write_text(
            json.dumps(_result_payload(document.id, chunks[1].id), ensure_ascii=False), encoding="utf-8"
        )
        _run(service, "collect_agent_results")
        assert ("tag", rejected_item["value"], rejected_item["chunk_id"]) in {
            (item["kind"], item["value"], item["chunk_id"]) for item in _pending_items(service)
        }
    finally:
        service.close()


def test_a_changed_target_is_reported_stale_instead_of_written(tmp_path: Path) -> None:
    service = _service(tmp_path, tmp_path / "queue")
    try:
        _write_corpus(tmp_path / "docs")
        _run(service, "import", roots=[str(tmp_path / "docs")], no_embed=True, auto_analyze=False)
        document = service.db.all_documents()[0]
        chunks = service.db.chunks_for_document(document.id)
        batch_id = service.db.staged_batch("task-stale")
        service.db.stage_change(
            batch_id=batch_id,
            doc_id=document.id,
            chunk_id=chunks[1].id,
            kind="topic",
            dimension="topic",
            value="一个已经过期的主题",
        )
        item = _pending_items(service)[0]
        # The document was re-imported/changed in the meantime: the target chunk no longer exists.
        with service.db._lock:
            service.db._conn.execute("DELETE FROM chunks WHERE id = ?", (chunks[1].id,))
            service.db._conn.commit()
        before = _live_counts(service.db)
        accepted = _run(service, "accept_staged_changes", ids=[item["id"]])
        assert accepted["accepted"] == 0
        assert accepted["stale"] == 1
        assert _live_counts(service.db) == before
        assert _run(service, "staged_changes", states=["stale"])["items"][0]["value"] == "一个已经过期的主题"
    finally:
        service.close()


# --------------------------------------------------------------------- migration


def test_a_v6_database_upgrades_without_losing_its_facets(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    database = Database(path)
    with database._lock:
        database._conn.execute(
            "INSERT INTO documents(source_id, rel_path, abs_path, sha256, title, mtime_ns, size, "
            "front_matter, status, first_seen, last_seen) "
            "VALUES (NULL, 'a.md', ?, 'x', 'a', 0, 1, '{}', 'active', 'now', 'now')",
            (str(tmp_path / "a.md"),),
        )
        document_id = int(database._conn.execute("SELECT last_insert_rowid() AS id").fetchone()["id"])
        database._conn.execute(
            "INSERT INTO chunks(doc_id, ordinal, heading_path, body, sha256, start_line, end_line) "
            "VALUES (?, 0, 'H', 'body', 'h', 1, 1)",
            (document_id,),
        )
        chunk_id = int(database._conn.execute("SELECT last_insert_rowid() AS id").fetchone()["id"])
        database._conn.commit()
    database.add_facet_if_missing(
        chunk_id=chunk_id, doc_id=document_id, dimension="tag", value="要留下的标签"
    )
    assert database.get_meta("schema_version") == str(SCHEMA_VERSION)
    database.close()

    # Simulate the database a previous version left behind: no staging tables, stamped v6.
    conn = sqlite3.connect(str(path))
    conn.execute("DROP TABLE staged_changes")
    conn.execute("DROP TABLE staged_batches")
    conn.execute("DROP TABLE staged_rejections")
    conn.execute("UPDATE meta SET value = '6' WHERE key = 'schema_version'")
    conn.commit()
    conn.close()

    upgraded = Database(path)
    try:
        assert upgraded.get_meta("schema_version") == str(SCHEMA_VERSION)
        assert SCHEMA_VERSION >= 7
        assert upgraded.facet_exists(chunk_id, "tag", "要留下的标签")
        tables = {
            str(row["name"])
            for row in upgraded.query("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert {"staged_batches", "staged_changes", "staged_rejections"} <= tables
        # And the new tables are usable immediately, without a second migration pass.
        batch = upgraded.staged_batch("task-after-upgrade")
        assert upgraded.stage_change(
            batch_id=batch, doc_id=document_id, chunk_id=chunk_id, kind="tag",
            dimension="tag", value="新标签",
        ) == "staged"
    finally:
        upgraded.close()


# --------------------------------------------------------------- the review surface


def _staged_payload() -> dict:
    def item(index, kind, value, score, *, state="pending", chunk_id=7, marker="+", before=""):
        return {
            "id": index,
            "batch_id": 1,
            "task_id": "task-1",
            "document_id": 3,
            "document_title": "网络变更",
            "rel_path": "docs/network.md",
            "chunk_id": chunk_id,
            "heading_path": "网络变更 > 回滚",
            "kind": kind,
            "dimension": kind,
            "value": value,
            "score": score,
            "before": before,
            "state": state,
            "state_label": {"pending": "待确认", "already_present": "已存在"}[state],
            "marker": marker,
            "selectable": state == "pending",
            "fingerprint": f"fp-{index}",
            "created_at": "2026-10-18T11:00:00",
        }

    items = [
        item(1, "tag", "alpha", 1.0),
        item(2, "topic", "回滚步骤与校验点", 1.0, chunk_id=7),
        item(3, "label", "运维", 0.9),
        item(4, "tag", "beta", 1.0, state="already_present"),
        item(5, "new_label", "甲类", 1.0, chunk_id=0, before="讲部署与回滚"),
    ]
    return {
        "items": items,
        "summary": {
            "pending": {"tag": 1, "topic": 1, "label": 1, "new_label": 1},
            "total": 4,
            "rejected": 2,
        },
        "groups": [
            {
                "document_id": 3,
                "title": "网络变更",
                "rel_path": "docs/network.md",
                "fields": [
                    {"kind": "tag", "kind_label": "标签", "items": [items[0], items[3]]},
                    {"kind": "topic", "kind_label": "主题", "items": [items[1]]},
                    {"kind": "label", "kind_label": "分类", "items": [items[2]]},
                    {"kind": "new_label", "kind_label": "新分类", "items": [items[4]]},
                ],
            }
        ],
    }


def test_the_review_surface_groups_checks_marks_and_reports_the_result() -> None:
    pytest.importorskip("PySide6")
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication, QCheckBox, QWidget

    from knowledge_base.ui.staged import StagedReviewMixin
    from knowledge_base.ui.constants import ROLE_ID

    class Host(QWidget, StagedReviewMixin):
        def __init__(self) -> None:
            QWidget.__init__(self)
            self.light: list[tuple[str, dict]] = []
            self.heavy: list[tuple[str, dict]] = []
            self._status = ""
            self.staged_dialog = None
            self.staged_tree = None
            self._staged_payload: dict = {}
            self._staged_counts: dict = {}
            self._current_document = {}

        def statusBar(self):  # noqa: N802 - mirrors QMainWindow
            host = self

            class _Bar:
                def showMessage(self, message, _timeout=0):  # noqa: N802
                    host._status = message

                def currentMessage(self):  # noqa: N802
                    return host._status

            return _Bar()

        def run_light(self, op: str, **args) -> None:
            self.light.append((op, args))

        def run_heavy(self, op: str, **args) -> None:
            self.heavy.append((op, args))

        def refresh_all(self) -> None:
            self.light.append(("refresh_all", {}))

        def _submit(self, *_args, **_kwargs) -> int:
            return 0

    _app = QApplication.instance() or QApplication([])
    host = Host()
    host._build_staged_dialog()
    host._render_staged(_staged_payload())

    tree = host.staged_tree
    # document -> field -> item, with a checkbox only on the pending rows.
    assert tree.topLevelItemCount() == 1
    document = tree.topLevelItem(0)
    assert document.text(0) == "网络变更"
    assert document.childCount() == 4
    field = document.child(0)
    assert field.text(0) == "标签  (2)"
    pending_tag = field.child(0)
    assert pending_tag.text(0) == "+ alpha"
    assert pending_tag.text(2) == "1.00"
    assert pending_tag.checkState(0) == Qt.CheckState.Unchecked  # review first
    existing = field.child(1)
    assert existing.text(3) == "已存在"
    assert existing.checkState(0) == Qt.CheckState.Unchecked
    assert not bool(existing.data(0, ROLE_ID + 1)), "an already-present item is not selectable"

    # Header counts and the marker the payload carries.
    assert host.staged_header_label.text() == (
        "待确认 4 项：标签 1 · 主题 1 · 分类 1 · 新分类 1；已拒绝 2 项（不会再提议，可「重新考虑」）"
    )
    new_label = document.child(3).child(0)
    assert new_label.text(0) == "+ 分类 甲类", "a new category renders as what it becomes, not a bare value"
    assert "讲部署与回滚" in new_label.toolTip(0)

    # 全选 then 接受所选 sends exactly the pending ids, and only those.
    host._set_staged_checks(True)
    assert _checked_ids(host, ROLE_ID) == [1, 2, 3, 5]
    host.staged_accept_selected()
    assert host.heavy[-1] == ("accept_staged_changes", {"ids": [1, 2, 3, 5]})

    # The result line names all three outcomes.
    host._finish_accept_staged(
        "accept_staged_changes",
        1,
        {"accepted": 3, "already": 1, "stale": 0, "failed": 0, **_staged_payload()},
    )
    assert host.staged_result_label.text() == "已接受 3 项，跳过 1 项（已存在），拒绝 0 项"

    # No auto-accept control exists - the rule is enforced by the surface, not just documented.
    assert host.staged_dialog.findChildren(QCheckBox) == []
    host.staged_dialog.close()


def _checked_ids(host, role_id: int) -> list[int]:
    from PySide6.QtCore import Qt

    found: list[int] = []

    def visit(item):
        if item.checkState(0) == Qt.CheckState.Checked:
            found.append(int(item.data(0, role_id)))
        for index in range(item.childCount()):
            visit(item.child(index))

    tree = host.staged_tree
    for index in range(tree.topLevelItemCount()):
        visit(tree.topLevelItem(index))
    return found

