"""Knowledge tree: the library as headings, as folders, and as what the analysis extracted.

The tree is what makes an analysis run visible - without it, facet extraction produces rows nobody
can see. These tests pin all three shapes, including the empty case, which must say "nothing yet"
rather than look like a bug.
"""
from __future__ import annotations

import sys
import threading
from pathlib import Path
from typing import Iterator

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "knowledge_base"))

from knowledge_base.service import BackendService  # noqa: E402

NESTED = """# 网络配置

## 交换机

### 端口聚合

把两个千兆口聚合成一个逻辑链路。

### VLAN

按部门划分 VLAN。

## 路由器

静态路由与默认网关。
"""

FLAT = """# 会议纪要

## 2026-10-08 评审

确认增量同步方案。

## 2026-10-09 复盘

修复了归档重复的问题。
"""


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def _run(service: BackendService, op: str, **args) -> object:
    return service.dispatch(op, args, lambda *_: None, threading.Event())


@pytest.fixture()
def env(tmp_path: Path) -> Iterator[tuple[BackendService, Path]]:
    """A library with one source folder holding a nested doc and a flat doc."""
    docs = tmp_path / "docs"
    write(docs / "network" / "switch.md", NESTED)
    write(docs / "meetings" / "review.md", FLAT)
    service = BackendService(str(tmp_path / "tree.db"))
    service.db.set_meta("agent_queue", str(tmp_path / "queue"))
    _run(service, "import", roots=[str(docs)], no_embed=True)
    try:
        yield service, docs
    finally:
        service.close()


def _labels(node: dict) -> list[str]:
    return [child["label"] for child in node.get("children") or []]


def _find(node: dict, label: str) -> dict | None:
    if node.get("label") == label:
        return node
    for child in node.get("children") or []:
        found = _find(child, label)
        if found:
            return found
    return None


# ------------------------------------------------------------------ contract


def test_the_tree_answers_with_nodes_the_ui_can_walk(env) -> None:
    service, _docs = env
    result = _run(service, "knowledge_tree", mode="headings")

    assert isinstance(result, dict)
    assert result["mode"] == "headings"
    root = result["root"]
    assert root["kind"] == "root"
    assert root["children"], "the tree must contain something"
    for source in root["children"]:
        assert source["kind"] == "source"
        for document in source["children"]:
            assert document["kind"] == "document"
            assert "doc_id" in document, "a document node must be openable"


def test_an_unknown_mode_is_rejected(env) -> None:
    service, _docs = env
    with pytest.raises(ValueError):
        _run(service, "knowledge_tree", mode="nonsense")


# ------------------------------------------------------------------ headings


def test_headings_nest_three_levels_deep(env) -> None:
    service, _docs = env
    result = _run(service, "knowledge_tree", mode="headings")
    root = result["root"]

    assert "按标题层级" in root["label"]
    document = _find(root, "switch") or _find(root, "网络配置") or _find(root, "switch.md")
    assert document is not None, _labels(root)

    h1 = _find(root, "网络配置")
    assert h1 is not None, "the H1 must be present"
    h2 = _find(h1, "交换机")
    assert h2 is not None, "the H2 must nest under the H1"
    h3 = _find(h2, "端口聚合")
    assert h3 is not None, "the H3 must nest under the H2"
    assert h3["kind"] == "heading"


def test_heading_labels_have_no_stray_separator_whitespace(env) -> None:
    """``heading_path`` is " > "-joined; splitting on '>' alone leaves a leading space."""
    service, _docs = env
    result = _run(service, "knowledge_tree", mode="headings")

    def walk(node: dict):
        yield node
        for child in node.get("children") or []:
            yield from walk(child)

    for node in walk(result["root"]):
        assert node["label"] == node["label"].strip(), repr(node["label"])
        assert " > " not in node["label"], f"a separator leaked into a label: {node['label']!r}"


# ------------------------------------------------------------------ folders


def test_folder_mode_reflects_the_directory_structure(env) -> None:
    service, _docs = env
    result = _run(service, "knowledge_tree", mode="folders")
    root = result["root"]

    assert "按目录结构" in root["label"]
    assert _find(root, "network") is not None, _labels(root)
    assert _find(root, "meetings") is not None, _labels(root)


def test_a_document_at_the_source_root_has_no_folder_nodes(env, tmp_path: Path) -> None:
    docs = tmp_path / "flat"
    write(docs / "readme.md", NESTED)
    service = BackendService(str(tmp_path / "flat.db"))
    service.db.set_meta("agent_queue", str(tmp_path / "queue"))
    try:
        _run(service, "import", roots=[str(docs)], no_embed=True)
        result = _run(service, "knowledge_tree", mode="folders")
        document = result["root"]["children"][0]["children"][0]
        assert document["children"] == [], "no directories means no folder nodes"
    finally:
        service.close()


# ------------------------------------------------------------------ analysis


def test_analysis_mode_is_honest_when_nothing_was_extracted(env) -> None:
    """Before 智能梳理 runs there are no facets; the tree must be empty, not wrong."""
    service, _docs = env
    result = _run(service, "knowledge_tree", mode="analysis")
    root = result["root"]

    assert "按梳理结果" in root["label"]
    documents = [d for source in root["children"] for d in source["children"]]
    assert documents, "documents are still listed even with no facets"
    assert all(d["children"] == [] for d in documents), "no facets yet means no facet nodes"
    assert result["nodes"] > 0


def test_analysis_mode_shows_the_extracted_facets(env) -> None:
    """After an analysis run the facets must be visible as dimension → value."""
    service, _docs = env
    _run(service, "analyze", limit=24, use_agent=False)

    result = _run(service, "knowledge_tree", mode="analysis")
    root = result["root"]

    dimensions = [node for source in root["children"]
                  for document in source["children"]
                  for node in document["children"]]
    assert dimensions, "the analysis stored facets, so a dimension node must exist"
    for dimension in dimensions:
        assert dimension["kind"] == "dimension"
        assert dimension["children"], f"dimension {dimension['label']!r} carries no values"
        value = dimension["children"][0]
        assert value["kind"] == "facet"
        assert value["label"].strip()
        assert "score" in value
        assert "chunk_id" in value, "a facet must be traceable back to the chunk it came from"


# ------------------------------------------------------------------ shape


def test_the_counters_add_up(env) -> None:
    service, _docs = env
    result = _run(service, "knowledge_tree", mode="headings")
    assert result["documents"] == 2, result["documents"]
    assert result["nodes"] >= 2

    def walk(node: dict):
        yield node
        for child in node.get("children") or []:
            yield from walk(child)

    assert sum(1 for _ in walk(result["root"])) == result["nodes"]


def test_the_tree_scope_narrows_the_result(env) -> None:
    service, _docs = env
    collections = _run(service, "list_collections")
    assert collections, "the import should have created a source collection"
    collection_id = collections[0]["id"]

    result = _run(service, "knowledge_tree", mode="headings", collection_id=collection_id)
    assert result["documents"] >= 1


def test_the_limit_caps_the_document_count(env) -> None:
    service, _docs = env
    result = _run(service, "knowledge_tree", mode="headings", limit=1)
    assert result["documents"] == 1
