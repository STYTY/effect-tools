"""Tests for the file-inbox protocol: no CLI flags involved at all.

The point of this interface is that it cannot be broken by an agent changing its command line:
the program writes a folder, something writes JSON back, the program absorbs it. These tests
play the part of the agent by writing files, which is exactly what a human would do too.
"""

from __future__ import annotations

import json
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "knowledge_base"))

from knowledge_base import agent  # noqa: E402
from knowledge_base.service import BackendService  # noqa: E402

DOC = """---
title: {title}
tags: [alpha]
---

# {title}

正文内容，包含版本 v1.2.0 与路径 C:\\data\\file.md。
"""


def _corpus(root: Path, count: int = 3) -> None:
    root.mkdir(parents=True, exist_ok=True)
    for index in range(count):
        (root / f"doc-{index}.md").write_text(DOC.format(title=f"文档 {index}"), encoding="utf-8")


def _service(tmp_path: Path, queue: Path) -> BackendService:
    service = BackendService(str(tmp_path / "queue.db"))
    service.db.set_meta("agent_queue", str(queue))
    service.dispatch("import", {"roots": [str(tmp_path / "docs")], "no_embed": True}, lambda *_: None, threading.Event())
    service.dispatch("create_collection", {"name": "运维"}, lambda *_: None, threading.Event())
    return service


def test_export_writes_one_file_per_document_and_instructions(tmp_path: Path) -> None:
    _corpus(tmp_path / "docs")
    queue = tmp_path / "queue"
    service = _service(tmp_path, queue)
    try:
        result = service.dispatch("export_agent_tasks", {}, lambda *_: None, threading.Event())
        assert result["documents"] == 3
        folder = Path(result["tasks"][0]["folder"])
        assert (folder / "README.md").exists()
        assert (folder / "task.json").exists()
        assert len(list((folder / "documents").glob("*.md"))) == 3
        assert (folder / "out").is_dir()

        instructions = (folder / "README.md").read_text(encoding="utf-8")
        assert "result.json" in instructions
        # The instruction must name the absolute output path, or a fresh agent cannot comply.
        assert result["tasks"][0]["output"].replace("\\", "/") in instructions.replace("\\", "/")
        assert "候选列表" in instructions and "运维" in instructions

        metadata = json.loads((folder / "task.json").read_text(encoding="utf-8"))
        assert metadata["document_ids"], "the metadata must list the documents"
        # Importing also creates a source collection, so the label list is not just ours.
        assert "运维" in metadata["labels"]
    finally:
        service.close()


def test_collect_absorbs_an_agents_result_file(tmp_path: Path) -> None:
    _corpus(tmp_path / "docs")
    queue = tmp_path / "queue"
    service = _service(tmp_path, queue)
    try:
        export = service.dispatch("export_agent_tasks", {}, lambda *_: None, threading.Event())
        task = export["tasks"][0]
        ids = task["documents"]
        # Stand in for the agent: write the documented JSON to the documented path.
        Path(task["output"]).write_text(
            json.dumps(
                {
                    "documents": [
                        {
                            "id": ids[0],
                            "summary": "一句话摘要",
                            "tags": ["增量", "同步"],
                            "entities": [{"label": "版本", "value": "v1.2.0"}],
                            "labels": [{"label": "运维", "score": 0.88}],
                        }
                    ]
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        queue_info = service.dispatch("agent_queue", {}, lambda *_: None, threading.Event())
        assert queue_info["ready_count"] == 1

        collected = service.dispatch("collect_agent_results", {}, lambda *_: None, threading.Event())
        assert collected["documents"] == 1
        assert collected["staged"] >= 3, collected
        assert collected["written"] == 0, "absorption must not write live rows"
        assert collected["tasks"] == 1

        # Nothing is live until an item is accepted.
        dimensions = {item["dimension"] for item in service.dispatch("list_facets", {}, lambda *_: None, threading.Event())["dimensions"]}
        assert not ({"summary", "tag", "entity:版本"} & dimensions)

        accepted = service.dispatch("accept_staged_changes", {}, lambda *_: None, threading.Event())
        assert accepted["accepted"] >= 3
        dimensions = {item["dimension"] for item in service.dispatch("list_facets", {}, lambda *_: None, threading.Event())["dimensions"]}
        assert {"summary", "tag", "entity:版本"} <= dimensions
    finally:
        service.close()


def test_collect_is_idempotent_and_archives_the_task(tmp_path: Path) -> None:
    _corpus(tmp_path / "docs")
    queue = tmp_path / "queue"
    service = _service(tmp_path, queue)
    try:
        export = service.dispatch("export_agent_tasks", {}, lambda *_: None, threading.Event())
        task = export["tasks"][0]
        Path(task["output"]).write_text(
            json.dumps({"documents": [{"id": task["documents"][0], "tags": ["一次"]}]}, ensure_ascii=False),
            encoding="utf-8",
        )

        first = service.dispatch("collect_agent_results", {}, lambda *_: None, threading.Event())
        second = service.dispatch("collect_agent_results", {}, lambda *_: None, threading.Event())

        assert first["tasks"] == 1 and first["staged"] == 1
        assert second["tasks"] == 0, "an absorbed task must not be processed twice"
        assert (queue / agent.PROCESSED_DIRNAME / task["task"]).is_dir(), "the task should be archived"
    finally:
        service.close()


def test_per_document_json_files_are_accepted(tmp_path: Path) -> None:
    """An agent that processes files one by one writes <id>.json instead of result.json."""
    _corpus(tmp_path / "docs")
    queue = tmp_path / "queue"
    service = _service(tmp_path, queue)
    try:
        export = service.dispatch("export_agent_tasks", {}, lambda *_: None, threading.Event())
        task = export["tasks"][0]
        out = Path(task["output"]).parent
        for document_id in task["documents"]:
            (out / f"{document_id}.json").write_text(
                json.dumps({"id": document_id, "tags": [f"标签{document_id}"]}, ensure_ascii=False),
                encoding="utf-8",
            )

        collected = service.dispatch("collect_agent_results", {}, lambda *_: None, threading.Event())
        assert collected["documents"] == len(task["documents"])
    finally:
        service.close()


def test_broken_json_is_skipped_without_losing_the_task(tmp_path: Path) -> None:
    _corpus(tmp_path / "docs")
    queue = tmp_path / "queue"
    service = _service(tmp_path, queue)
    try:
        export = service.dispatch("export_agent_tasks", {}, lambda *_: None, threading.Event())
        task = export["tasks"][0]
        Path(task["output"]).write_text("not json at all", encoding="utf-8")

        collected = service.dispatch("collect_agent_results", {}, lambda *_: None, threading.Event())
        assert collected["tasks"] == 0
        assert collected["skipped"], "the reason should be reported"
        assert (queue / agent.PENDING_DIRNAME / task["task"]).is_dir(), "an unusable task stays for retry"

        # Fixing the file and collecting again must work.
        Path(task["output"]).write_text(
            json.dumps({"documents": [{"id": task["documents"][0], "tags": ["修好了"]}]}, ensure_ascii=False),
            encoding="utf-8",
        )
        again = service.dispatch("collect_agent_results", {}, lambda *_: None, threading.Event())
        assert again["tasks"] == 1
    finally:
        service.close()


def test_unknown_labels_from_an_agent_are_not_filed(tmp_path: Path) -> None:
    _corpus(tmp_path / "docs")
    queue = tmp_path / "queue"
    service = _service(tmp_path, queue)
    try:
        export = service.dispatch("export_agent_tasks", {}, lambda *_: None, threading.Event())
        task = export["tasks"][0]
        Path(task["output"]).write_text(
            json.dumps(
                {"documents": [{"id": task["documents"][0], "labels": [{"label": "并不存在的分类", "score": 1}]}]},
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        collected = service.dispatch("collect_agent_results", {}, lambda *_: None, threading.Event())
        assert collected["documents"] == 0, "a hallucinated label must not become a facet"
    finally:
        service.close()


def test_queue_info_explains_the_layout(tmp_path: Path) -> None:
    _corpus(tmp_path / "docs")
    service = _service(tmp_path, tmp_path / "queue")
    try:
        info = service.dispatch("agent_queue", {}, lambda *_: None, threading.Event())
        assert info["pending_count"] == 0
        assert agent.PENDING_DIRNAME in info["help"]
        assert agent.PROCESSED_DIRNAME in info["help"]
    finally:
        service.close()
