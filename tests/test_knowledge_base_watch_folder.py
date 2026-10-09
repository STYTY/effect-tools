"""Watch folder (投递文件夹): drop a file in, get an indexed document out.

The feature exists so a coding agent - or a person - can hand documents to the knowledge base
without opening the window: files land in ``<root>/inbox``, are converted to Markdown in
``<root>/documents`` and indexed, and the originals are moved to ``<root>/processed`` so the next
pass cannot pick them up twice.
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Iterator

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "knowledge_base"))

from knowledge_base.service import BackendService  # noqa: E402
from knowledge_base.watch import (  # noqa: E402
    INGEST_DOCUMENTS,
    INGEST_EXTENSIONS,
    INGEST_INBOX,
    INGEST_PROCESSED,
    convert_to_markdown,
    ingest_paths,
    read_ingest_settings,
    write_ingest_settings,
)

DOC = """---
title: 交换机配置
tags: [network]
---

# 交换机配置

## 端口聚合

把两个千兆口聚合成一个逻辑链路，提高上行带宽。
"""


def write(path: Path, text: str, *, age: float = 60.0) -> Path:
    """Write a file and backdate its mtime past the settle guard (see the scan tests)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    stamp = time.time() - age
    os.utime(path, (stamp, stamp))
    return path


def _run(service: BackendService, op: str, **args) -> object:
    return service.dispatch(op, args, lambda *_: None, threading.Event())


@pytest.fixture()
def env(tmp_path: Path) -> Iterator[tuple[BackendService, Path]]:
    """``(service, watch root)`` with the folder configured and nothing dropped yet."""
    service = BackendService(str(tmp_path / "ingest.db"))
    service.db.set_meta("agent_queue", str(tmp_path / "queue"))
    root = tmp_path / "watch"
    try:
        yield service, root
    finally:
        service.close()


def configure(service: BackendService, root: Path, *, extensions=None, archive=None) -> dict:
    return _run(  # type: ignore[return-value]
        service,
        "set_watch_folder",
        ingest_folder=str(root),
        ingest_extensions=extensions,
        ingest_archive=archive,
    )


# ------------------------------------------------------------------ settings


def test_the_watch_folder_has_its_own_operation() -> None:
    """``set_watch`` changes the scanner; this changes the folder.

    They are separate because ``None`` means different things: "leave it alone" for the scanner, and
    (for the folder) a blank value means "stop watching". Folding them together made 清除 a no-op.
    """
    from knowledge_base.ops import HEAVY_OPS, LIGHT_OPS

    assert "set_watch_folder" in LIGHT_OPS
    assert "set_watch_folder" not in HEAVY_OPS
    # and the scanner operation no longer accepts the folder arguments
    import inspect

    from knowledge_base.ops.watch import WatchOps

    parameters = inspect.signature(WatchOps._op_set_watch).parameters
    assert "args" in parameters
    source = inspect.getsource(WatchOps._op_set_watch)
    assert "ingest_folder" not in source, "the folder must not travel with the scanner settings"


def test_clearing_the_folder_stops_the_watching(env) -> None:
    """The regression this operation exists for: a blank folder must actually clear it."""
    service, root = env
    configure(service, root)
    assert service.watcher.status()["ingest_folder"] == str(root)

    cleared = _run(service, "set_watch_folder", ingest_folder="")

    assert cleared["ingest_folder"] == ""
    assert read_ingest_settings(service.db)["folder"] == ""


def test_the_folder_starts_unconfigured(env) -> None:
    service, _root = env
    status = service.watcher.status()
    assert status["ingest_folder"] == ""
    assert status["ingest_extensions"] == list(INGEST_EXTENSIONS)
    assert status["ingest_archive"] is True


def test_setting_the_folder_travels_with_its_options(env) -> None:
    service, root = env
    status = configure(service, root, extensions="md, txt", archive=False)

    assert status["ingest_folder"] == str(root)
    assert status["ingest_extensions"] == [".md", ".txt"]
    assert status["ingest_archive"] is False
    # and it survived a round trip through the meta row
    stored = read_ingest_settings(service.db)
    assert stored["folder"] == str(root)
    assert stored["extensions"] == [".md", ".txt"]


def test_an_extension_list_accepts_whatever_a_user_types(env) -> None:
    service, root = env
    configure(service, root, extensions=[".md", "md", " JSON ", "", "txt"])
    assert service.watcher.status()["ingest_extensions"] == [".md", ".json", ".txt"]


def test_a_damaged_settings_row_degrades_to_unconfigured(env) -> None:
    service, _root = env
    service.db.set_meta("watch_ingest", "{not json")
    status = service.watcher.status()
    assert status["ingest_folder"] == ""
    assert status["ingest_extensions"] == list(INGEST_EXTENSIONS)


def test_writing_one_option_leaves_the_others_alone(env) -> None:
    service, root = env
    write_ingest_settings(service.db, folder=root, archive=False)
    write_ingest_settings(service.db, extensions=[".txt"])
    stored = read_ingest_settings(service.db)
    assert stored["folder"] == str(root), "the folder must survive an extensions-only write"
    assert stored["archive"] is False, "the archive switch must survive too"
    assert stored["extensions"] == [".txt"]


# ------------------------------------------------------------------ ingestion


def test_a_dropped_markdown_file_becomes_an_indexed_document(env) -> None:
    service, root = env
    configure(service, root)
    write(root / INGEST_INBOX / "switch.md", DOC)

    result = service.watcher.ingest_once()

    assert result["ingested"] == 1, result
    assert result["added"] == 1, result
    assert result["ingest_errors"] == 0, result
    documents = service.db.all_documents()
    assert len(documents) == 1
    assert documents[0].rel_path.endswith("switch.md")


def test_a_dropped_file_is_filed_into_a_collection(env) -> None:
    """Without this the document exists but belongs nowhere - invisible in the left-hand tree.

    An ordinary import creates a collection per source; the watch folder has to do the same, or a
    working feature looks broken because nothing shows up in the category tree.
    """
    service, root = env
    configure(service, root)
    write(root / INGEST_INBOX / "switch.md", DOC)

    result = service.watcher.ingest_once()

    collection_id = result["ingest_collection"]
    assert collection_id, "the drops must be filed into a collection"
    collections = service.db.list_collections()
    filed = [c for c in collections if int(c.id) == int(collection_id)]
    assert filed, f"collection {collection_id} is not in {[c.name for c in collections]}"
    # and the document really is a member of it
    members = service.db.document_ids_in_collections(service.db.collection_subtree_ids(int(collection_id)))
    assert [d.id for d in service.db.all_documents()][0] in members


def test_the_filing_survives_a_second_pass(env) -> None:
    """A no-op pass must not create a second collection or move the documents."""
    service, root = env
    configure(service, root)
    write(root / INGEST_INBOX / "switch.md", DOC)
    first = service.watcher.ingest_once()
    before = len(service.db.list_collections())

    second = service.watcher.ingest_once()

    assert second["ingested"] == 0
    assert len(service.db.list_collections()) == before, "no duplicate collection on a no-op pass"
    assert first["ingest_collection"] is not None


def test_the_original_is_archived_so_it_is_never_picked_up_twice(env) -> None:
    service, root = env
    configure(service, root, archive=True)
    write(root / INGEST_INBOX / "switch.md", DOC)

    service.watcher.ingest_once()

    assert not (root / INGEST_INBOX / "switch.md").exists(), "the drop must leave the inbox"
    assert (root / INGEST_PROCESSED / "switch.md").exists(), "the original must be kept"
    assert (root / INGEST_DOCUMENTS / "switch.md").exists(), "the converted copy stays"


def test_a_second_pass_changes_nothing(env) -> None:
    service, root = env
    configure(service, root)
    write(root / INGEST_INBOX / "switch.md", DOC)
    service.watcher.ingest_once()

    before = service.db.total_changes
    second = service.watcher.ingest_once()

    assert second["ingested"] == 0, "the inbox is empty after archiving"
    assert service.db.total_changes == before, "a pass with nothing to do must not write"
    assert len(service.db.all_documents()) == 1


def test_archiving_can_be_switched_off(env) -> None:
    """``archive=false`` means "do not keep a copy of what I dropped", not "index it repeatedly".

    The original still leaves the inbox - that move is the marker that says the drop was handled -
    but nothing is kept in ``processed/``.
    """
    service, root = env
    configure(service, root, archive=False)
    write(root / INGEST_INBOX / "switch.md", DOC)

    first = service.watcher.ingest_once()

    assert first["ingested"] == 1, first
    assert first["ingest_archived"] == 0, "nothing is kept when archiving is off"
    assert not (root / INGEST_INBOX / "switch.md").exists(), "the drop still leaves the inbox"
    assert list((root / INGEST_PROCESSED).glob("*")) == [], "and is not kept"

    second = service.watcher.ingest_once()
    assert second["ingested"] == 0, second
    assert len(service.db.all_documents()) == 1, "no duplicate document"


def test_an_unconfigured_folder_does_nothing(env) -> None:
    service, _root = env
    result = service.watcher.ingest_once()
    assert result == {"ingested": 0, "ingest_archived": 0, "ingest_errors": 0,
                      "ingest_collection": None}


def test_a_missing_folder_is_reported_not_raised(env, tmp_path: Path) -> None:
    service, _root = env
    configure(service, tmp_path / "does-not-exist")
    result = service.watcher.ingest_once()
    assert result["ingested"] == 0
    assert result["ingest_errors"] == 1


def test_a_file_that_is_still_being_written_is_left_for_the_next_pass(env) -> None:
    service, root = env
    configure(service, root)
    write(root / INGEST_INBOX / "fresh.md", DOC, age=0.5)

    result = service.watcher.ingest_once()

    assert result["ingested"] == 0, "the settle guard must hold it back"
    assert (root / INGEST_INBOX / "fresh.md").exists()
    assert not service.db.all_documents()


def test_only_the_configured_extensions_are_taken(env) -> None:
    service, root = env
    configure(service, root, extensions=[".md"])
    write(root / INGEST_INBOX / "keep.md", DOC)
    write(root / INGEST_INBOX / "skip.json", '{"a": 1}')

    result = service.watcher.ingest_once()

    assert result["ingested"] == 1, result
    assert (root / INGEST_INBOX / "skip.json").exists(), "an unlisted extension stays untouched"


def test_two_drops_with_one_name_do_not_overwrite_each_other(env) -> None:
    """A second drop called ``note.md`` must not silently replace the first one's document."""
    service, root = env
    configure(service, root)
    write(root / INGEST_INBOX / "note.md", DOC)
    service.watcher.ingest_once()
    write(root / INGEST_INBOX / "note.md", DOC + "\n\n## 追加\n\n补充一段。\n")
    service.watcher.ingest_once()

    generated = sorted(p.name for p in (root / INGEST_DOCUMENTS).glob("*.md"))
    assert generated == ["note-2.md", "note.md"], generated
    assert len(service.db.all_documents()) == 2
    # both originals are kept, under distinct names
    archived = sorted(p.name for p in (root / INGEST_PROCESSED).glob("*.md"))
    assert archived == ["note-2.md", "note.md"], archived


# ------------------------------------------------------------------ conversion


def test_markdown_is_ingested_as_is() -> None:
    text = convert_to_markdown(Path("note.md"), "# 标题\n\n正文\n")
    assert "# 标题" in text
    assert "```" not in text, "markdown must not be fenced"


def test_text_gets_a_generated_title_and_keeps_its_body() -> None:
    text = convert_to_markdown(Path("日志.txt"), "第一行\n第二行\n")
    assert text.startswith("# 日志")
    assert "第一行" in text
    assert "来源" in text, "the provenance line should say where it came from"


def test_json_is_fenced_so_braces_cannot_become_structure() -> None:
    payload = json.dumps({"a": 1, "b": [2, 3]}, ensure_ascii=False)
    text = convert_to_markdown(Path("data.json"), payload)
    assert text.startswith("# data")
    assert "```json" in text, "JSON must be fenced"
    assert "```json" in text and text.rstrip().endswith("```")
    assert '"a": 1' in text


def test_an_empty_file_still_produces_a_valid_document() -> None:
    text = convert_to_markdown(Path("empty.txt"), "   \n")
    assert text.strip(), "an empty drop must not produce an empty document"
    assert "（空文件）" in text


def test_ingest_paths_layout(tmp_path: Path) -> None:
    inbox, documents, processed = ingest_paths(tmp_path)
    assert inbox == tmp_path / INGEST_INBOX
    assert documents == tmp_path / INGEST_DOCUMENTS
    assert processed == tmp_path / INGEST_PROCESSED


# ------------------------------------------------------------------ wired into a pass


def test_a_normal_scan_pass_ingests_the_folder(env) -> None:
    """The drop folder is picked up by the timer, not only by the manual button."""
    service, root = env
    configure(service, root)
    write(root / INGEST_INBOX / "auto.md", DOC)

    status = service.watcher.scan_once()

    assert status["ingested"] == 1, status
    assert status["scans"] == 1
    assert len(service.db.all_documents()) == 1


def test_the_manual_operation_reports_the_same_counters(env) -> None:
    service, root = env
    configure(service, root)
    write(root / INGEST_INBOX / "manual.md", DOC)

    status = _run(service, "watch_ingest")

    assert isinstance(status, dict)
    assert status["ingested"] == 1
    assert set(status) == set(service.watcher.status()), "must answer the status contract"
