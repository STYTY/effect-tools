"""Tests for the multi-membership classification tree (collections) in the store.

The tool package lives outside ``src``, so it is added to ``sys.path`` the same way
``tests/test_knowledge_base_core.py`` does for its tool.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "knowledge_base"))

from knowledge_base.store import SCHEMA_VERSION, Database
from knowledge_base.sync import sync_source

DOC_A = "# 甲\n\n关于增量同步的内容。\n"
DOC_B = "# 乙\n\n关于向量检索与融合排序的内容。\n"
DOC_C = "# 丙\n\n完全无关的主题。\n"


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


@pytest.fixture()
def db(tmp_path: Path):
    database = Database(tmp_path / "kb.db")
    yield database
    database.close()


@pytest.fixture()
def corpus(tmp_path: Path) -> Path:
    root = tmp_path / "notes"
    write(root / "a.md", DOC_A)
    write(root / "b.md", DOC_B)
    write(root / "c.md", DOC_C)
    return root


@pytest.fixture()
def imported(db: Database, corpus: Path) -> list[int]:
    """Import the three corpus documents and return their ids in path order."""
    source_id = db.add_source(corpus)
    sync_source(db, source_id, corpus, touch_source=False)
    return [doc.id for doc in db.all_documents()]


def parents_of(database: Database) -> dict[int, int | None]:
    return {row.id: row.parent_id for row in database.list_collections()}


# ----------------------------------------------------------------------- tree


def test_tree_is_nested_and_reports_per_collection_doc_counts(db: Database, imported: list[int]) -> None:
    root = db.create_collection("知识库")
    manual = db.create_collection("手册", root)
    deep = db.create_collection("深入", manual)
    other = db.create_collection("其它")

    assert db.assign_documents(deep, [imported[0]]) == 1
    assert db.assign_documents(manual, [imported[0], imported[1]]) == 2

    rows = {row.id: row for row in db.list_collections()}
    assert rows[root].parent_id is None
    assert rows[manual].parent_id == root
    assert rows[deep].parent_id == manual
    assert rows[other].parent_id is None
    assert rows[deep].name == "深入"
    assert rows[deep].kind == "manual"
    assert rows[deep].rule is None
    assert rows[deep].doc_count == 1
    assert rows[manual].doc_count == 2, "the same document counts once per collection"
    assert rows[root].doc_count == 0, "a parent does not count its children's documents"
    assert rows[other].doc_count == 0

    # Ordering: parent_id (NULLs first), then sort_order, then name.
    keys = [
        (-1 if row.parent_id is None else row.parent_id, row.sort_order, row.name)
        for row in db.list_collections()
    ]
    assert keys == sorted(keys)
    assert [row.id for row in db.list_collections()] == [other, root, manual, deep]


def test_a_document_can_belong_to_several_collections(db: Database, imported: list[int]) -> None:
    doc = imported[0]
    left = db.create_collection("左")
    right = db.create_collection("右")

    assert db.assign_documents(left, [doc]) == 1
    assert db.assign_documents(right, [doc]) == 1
    assert db.collections_for_document(doc) == sorted([left, right])
    assert db.collections_for_document(imported[1]) == []

    assert db.assign_documents(right, [doc]) == 0, "an existing membership is not counted again"
    assert db.assign_documents(right, [doc, imported[1]]) == 1
    assert db.document_ids_in_collections([left]) == [doc]
    assert sorted(db.document_ids_in_collections([left, right])) == sorted([doc, imported[1]])


def test_subtree_ids_cover_the_node_and_every_descendant(db: Database, imported: list[int]) -> None:
    root = db.create_collection("根")
    mid = db.create_collection("中", root)
    leaf = db.create_collection("叶", mid)
    outside = db.create_collection("外")

    db.assign_documents(leaf, [imported[0]])
    db.assign_documents(mid, [imported[1]])
    db.assign_documents(outside, [imported[2]])

    assert set(db.collection_subtree_ids(root)) == {root, mid, leaf}
    assert set(db.collection_subtree_ids(mid)) == {mid, leaf}
    assert db.collection_subtree_ids(leaf) == [leaf]

    subtree = db.collection_subtree_ids(root)
    assert sorted(db.document_ids_in_collections(subtree)) == sorted(imported[:2])
    assert db.document_ids_in_collections([]) == []
    assert db.document_ids_in_collections([outside]) == [imported[2]]

    db.mark_document_deleted(imported[0])
    db.commit()
    assert db.document_ids_in_collections([leaf]) == [], "a deleted document leaves the view"
    assert db.document_ids_in_collections(subtree) == [imported[1]]


def test_move_rejects_a_cycle_and_self_parenting(db: Database) -> None:
    a = db.create_collection("A")
    b = db.create_collection("B", a)
    c = db.create_collection("C", b)

    with pytest.raises(ValueError):
        db.move_collection(a, c)
    with pytest.raises(ValueError):
        db.move_collection(a, a)
    with pytest.raises(ValueError):
        db.move_collection(b, c)

    assert parents_of(db) == {a: None, b: a, c: b}, "a rejected move must not touch the tree"

    db.move_collection(c, a)
    assert parents_of(db) == {a: None, b: a, c: a}
    db.move_collection(c, None)
    assert parents_of(db)[c] is None


def test_delete_collection_keeps_documents_and_chunks(db: Database, imported: list[int]) -> None:
    before = db.stats()
    root = db.create_collection("根")
    child = db.create_collection("子", root)
    grand = db.create_collection("孙", child)
    keep = db.create_collection("保留")

    db.assign_documents(root, imported)
    db.assign_documents(child, imported[:2])
    db.assign_documents(grand, imported[:1])
    db.assign_documents(keep, imported[:1])

    db.delete_collection(root)

    assert [row.id for row in db.list_collections()] == [keep]
    assert db.collections_for_document(imported[0]) == [keep]
    assert db.collections_for_document(imported[1]) == []
    assert db.query("SELECT COUNT(*) AS n FROM document_collections")[0]["n"] == 1
    assert db.query("SELECT COUNT(*) AS n FROM collections")[0]["n"] == 1
    assert db.stats() == before, "deleting a collection must never delete documents or chunks"
    assert len(db.all_documents()) == 3


def test_delete_collection_of_an_empty_tree_is_a_no_op(db: Database, imported: list[int]) -> None:
    before = db.stats()
    stray = db.create_collection("空")
    db.delete_collection(stray)
    assert db.list_collections() == []
    assert db.stats() == before


# -------------------------------------------------------------------- identity


def test_create_collection_is_idempotent_for_the_same_parent(db: Database) -> None:
    first = db.create_collection("同名")
    assert db.create_collection("同名") == first
    assert len(db.list_collections()) == 1

    parent = db.create_collection("父")
    child = db.create_collection("同名", parent)
    assert child != first, "the same name under another parent is a distinct collection"
    assert db.create_collection("同名", parent) == child

    nested = db.create_collection("父", parent)
    grandchild = db.create_collection("同名", nested)
    assert grandchild not in (first, child)
    assert db.create_collection("同名", nested) == grandchild
    assert len(db.list_collections()) == 5


def test_rename_collection_keeps_its_subtree(db: Database) -> None:
    parent = db.create_collection("旧名")
    child = db.create_collection("子", parent)

    db.rename_collection(parent, "新名")

    rows = {row.id: row for row in db.list_collections()}
    assert rows[parent].name == "新名"
    assert rows[child].parent_id == parent


def test_unassign_removes_only_the_memberships(db: Database, imported: list[int]) -> None:
    left = db.create_collection("左")
    right = db.create_collection("右")
    db.assign_documents(left, imported)
    db.assign_documents(right, imported[:2])

    assert db.unassign_documents(left, imported) == 3
    assert db.unassign_documents(left, imported) == 0
    assert db.collections_for_document(imported[0]) == [right]
    assert db.collections_for_document(imported[2]) == []
    assert db.stats()["documents"] == 3

    assert db.unassign_documents(left, []) == 0
    assert db.assign_documents(left, []) == 0


def test_auto_collection_is_created_once_per_source(db: Database, corpus: Path) -> None:
    source_id = db.add_source(corpus)

    first = db.auto_collection_for_source(source_id)
    assert db.auto_collection_for_source(source_id) == first

    rows = db.list_collections()
    assert len(rows) == 1
    assert rows[0].id == first
    assert rows[0].name == "notes", "the name is the last segment of the source path"
    assert rows[0].kind == "source"
    assert rows[0].parent_id is None


# ------------------------------------------------------------------- migration


def make_v1_library(path: Path, root: Path) -> tuple[int, int]:
    """Build a database that looks like a v1 library, then close it.

    Returns ``(active_document_id, soft_deleted_document_id)``.
    """
    database = Database(path)
    source_id = database.add_source(root)
    sync_source(database, source_id, root, touch_source=False)
    active = database.all_documents()[0].id
    gone = database.insert_document(
        source_id=source_id,
        abs_path=str((root / "gone.md").resolve()),
        rel_path="gone.md",
        title="gone",
        sha256="0" * 64,
        size=1,
        mtime_ns=1,
        front_matter={},
    )
    database.mark_document_deleted(gone)
    database.commit()

    # A v1 library has no notion of collections at all.
    database.execute("DELETE FROM document_collections")
    database.execute("DELETE FROM collections")
    database.set_meta("schema_version", "1")
    database.close()
    return active, gone


def test_v1_library_is_migrated_to_source_collections(tmp_path: Path) -> None:
    path = tmp_path / "legacy.db"
    root = tmp_path / "notes"
    write(root / "a.md", DOC_A)
    write(root / "b.md", DOC_B)
    active, gone = make_v1_library(path, root)

    reopened = Database(path)
    try:
        assert reopened.get_meta("schema_version") == str(SCHEMA_VERSION)

        rows = reopened.list_collections()
        assert len(rows) == 1
        auto = rows[0]
        assert auto.name == "notes"
        assert auto.kind == "source"
        assert auto.parent_id is None
        assert auto.doc_count == 2, "only active documents are attached"

        document_ids = [doc.id for doc in reopened.all_documents()]
        assert len(document_ids) == 2
        for doc_id in document_ids:
            assert reopened.collections_for_document(doc_id) == [auto.id]
        assert reopened.collections_for_document(gone) == []
        assert reopened.collections_for_document(active) == [auto.id]

        totals = reopened.stats()
        assert totals["documents"] == 2
        assert totals["deleted_documents"] == 1
        assert totals["chunks"] > 0, "the migration must not lose chunks"
    finally:
        reopened.close()


def test_rerunning_the_migration_never_duplicates_rows(tmp_path: Path) -> None:
    path = tmp_path / "legacy.db"
    root = tmp_path / "notes"
    write(root / "a.md", DOC_A)
    make_v1_library(path, root)

    for _ in range(3):
        reopened = Database(path)
        try:
            assert reopened.get_meta("schema_version") == str(SCHEMA_VERSION)
            assert len(reopened.list_collections()) == 1
            assert reopened.query("SELECT COUNT(*) AS n FROM document_collections")[0]["n"] == 1
            # Force the upgrade path again; only the version guard normally stops it.
            reopened.set_meta("schema_version", "1")
        finally:
            reopened.close()

    final = Database(path)
    try:
        assert final.get_meta("schema_version") == str(SCHEMA_VERSION)
        assert len(final.list_collections()) == 1
        assert final.query("SELECT COUNT(*) AS n FROM document_collections")[0]["n"] == 1
        assert final.query("SELECT COUNT(*) AS n FROM collections")[0]["n"] == 1
        assert final.stats()["documents"] == 1
    finally:
        final.close()


def test_migration_on_a_fresh_database_creates_nothing(tmp_path: Path) -> None:
    database = Database(tmp_path / "fresh.db")
    try:
        assert database.get_meta("schema_version") == str(SCHEMA_VERSION)
        assert database.list_collections() == []
        assert database.document_ids_in_collections([]) == []
        assert database.stats()["sources"] == 0
    finally:
        database.close()
