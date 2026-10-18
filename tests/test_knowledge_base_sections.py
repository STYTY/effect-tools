"""Section-level agent results, category descriptions and analysis-after-import.

Everything here is model-free: the section/label contract is pure parsing and storage, the import
pass is rule-based, and the one test about description-based filing injects a deterministic fake
embedder instead of downloading the real model. The queue surface tests exercise the same listing
operation the dialog renders, so a broken contract fails here rather than in a GUI script.
"""

from __future__ import annotations

import json
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "knowledge_base"))

from knowledge_base import agent  # noqa: E402
from knowledge_base.service import BackendService  # noqa: E402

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
    # Some calls in this file pass the payload positionally (an empty dict meaning "no arguments")
    # while most pass keyword arguments; accept both so one style cannot fail as a TypeError.
    return service.dispatch(op, kwargs if args is None else args, lambda *_: None, threading.Event())


def _write_corpus(root: Path, titles: tuple[str, ...] = ("网络变更",)) -> None:
    root.mkdir(parents=True, exist_ok=True)
    for index, title in enumerate(titles):
        (root / f"doc-{index}.md").write_text(DOC.format(title=title), encoding="utf-8")


def _service(tmp_path: Path, queue: Path, *, command: str = "") -> BackendService:
    service = BackendService(str(tmp_path / "sections.db"))
    service.db.set_meta("agent_queue", str(queue))
    if command:
        service.db.set_meta("agent_command", command)
    return service


# ------------------------------------------------------------------ the contract


def test_label_facet_stores_the_name_in_value_and_the_score_numerically() -> None:
    """Defect pin: the old shape put the label in the dimension and the score in ``value``.

    Every consumer reads a facet as ``(dimension, value, score)``. A row like
    ``("label:运维", "0.9000", 0.9)`` forces each of them to parse a number out of a text column and
    makes "group by label" impossible; the fixed row is ``("label", "运维", 0.9)``. This test exists
    so the shape cannot regress silently.
    """
    normalized = agent.normalize(
        {
            "id": 1,
            "labels": [{"label": "运维", "score": 0.55}],
            "sections": [
                {
                    "chunk_id": 41,
                    "topic": "回滚步骤与校验点",
                    "labels": [{"label": "运维", "score": 0.92}],
                }
            ],
        },
        ["运维"],
    )
    document_labels = [row for row in normalized["facets"] if row[0] == "label"]
    assert document_labels == [("label", "运维", 0.55, "agent", -1, -1)]
    section = normalized["sections"][0]
    assert ("topic", "回滚步骤与校验点", 1.0, "agent", -1, -1) in section["facets"]
    assert ("label", "运维", 0.92, "agent", -1, -1) in section["facets"]
    # A label the user never defined is still dropped, at both levels.
    unknown = agent.normalize(
        {"id": 1, "labels": [{"label": "不存在", "score": 1}],
         "sections": [{"chunk_id": 3, "labels": [{"label": "也不存在", "score": 1}]}]},
        ["运维"],
    )
    assert unknown["facets"] == []
    assert unknown["sections"] == []


def test_sections_are_sent_with_their_chunk_ids_capped() -> None:
    chunks = [
        type("Chunk", (), {"id": index + 1, "heading_path": f"H{index}", "body": "x" * 5000})()
        for index in range(50)
    ]
    sections = agent.section_entries(chunks)
    assert len(sections) == agent.MAX_SECTIONS
    assert sections[0]["chunk_id"] == 1
    assert len(sections[0]["text"]) == agent.MAX_SECTION_CHARS
    prompt = agent.build_prompt([{"id": 7, "text": "body", "sections": sections[:2]}], labels=[])
    assert "#### SECTION chunk_id=1" in prompt
    assert "suggested_categories" in prompt  # no candidate labels => the free-form path
    request = agent.build_request([{"id": 7, "text": "body", "sections": sections[:1]}], labels=[])
    assert request["documents"][0]["sections"][0]["chunk_id"] == 1


def test_task_readme_teaches_the_section_contract(tmp_path: Path) -> None:
    exported = agent.export_task(
        tmp_path / "queue",
        documents=[
            {
                "id": 5,
                "text": "hello",
                "sections": [{"chunk_id": 456, "heading_path": "运维 > 回滚", "text": "回滚正文"}],
            }
        ],
        labels=["运维"],
    )
    folder = Path(exported["folder"])
    readme = (folder / "README.md").read_text(encoding="utf-8")
    assert "sections.json" in readme
    assert "chunk_id" in readme and "456" in readme
    assert "省略 `sections` 与旧格式完全一样" in readme
    assert "只能从下面这个候选列表里选" in readme  # labels were supplied
    sections_file = json.loads((folder / "sections.json").read_text(encoding="utf-8"))
    assert sections_file["documents"]["5"][0]["chunk_id"] == 456
    metadata = json.loads((folder / "task.json").read_text(encoding="utf-8"))
    assert metadata["sections"]["5"][0]["chunk_id"] == 456
    # The contract is prose in Chinese; the JSON field names are the one thing that must stay
    # English (the agent parses them). `"sections" contains "section"`, so the only coherent
    # assertion is that the section field is documented *and* explained in Chinese.
    contract = agent.describe_contract()
    assert "sections" in contract
    assert "小节" in contract
    assert "sections\":" in contract, "the contract has to show the field in its JSON shape"


def test_source_collections_are_not_candidate_labels(tmp_path: Path) -> None:
    """A fresh library must not tell an agent to choose from the import-mirror folder name."""
    _write_corpus(tmp_path / "corpus", titles=("唯一一篇",))
    service = _service(tmp_path, tmp_path / "queue")
    try:
        _run(service, "import", roots=[str(tmp_path / "corpus")], no_embed=True)
        exported = _run(service, "export_agent_tasks", {})
        task = exported["tasks"][0]
        metadata = json.loads((Path(task["folder"]) / "task.json").read_text(encoding="utf-8"))
        assert metadata["labels"] == [], "the automatic source collection is not a category"
        readme = (Path(task["folder"]) / "README.md").read_text(encoding="utf-8")
        assert "只能从下面这个候选列表里选" not in readme
        assert "suggested_categories" in readme
        assert "corpus" not in readme.split("suggested_categories")[0].split("labels")[-1]
    finally:
        service.close()


# ------------------------------------------------------------- sections absorbed


def test_collect_attributes_sections_to_the_right_chunks(tmp_path: Path) -> None:
    _write_corpus(tmp_path / "docs", titles=("网络变更", "另一篇"))
    service = _service(tmp_path, tmp_path / "queue")
    try:
        imported = _run(service, "import", roots=[str(tmp_path / "docs")], no_embed=True)
        assert imported["analysis"]["chunks"] > 0, "import must analyse automatically"
        documents = service.db.all_documents()
        first, second = documents[0], documents[1]
        first_chunks = service.db.chunks_for_document(first.id)
        second_chunks = service.db.chunks_for_document(second.id)
        assert len(first_chunks) >= 2 and len(second_chunks) >= 2

        exported = _run(service, "export_agent_tasks", document_ids=[first.id])
        task = exported["tasks"][0]
        target = first_chunks[1].id
        foreign = second_chunks[1].id
        Path(task["output"]).write_text(
            json.dumps(
                {
                    "documents": [
                        {
                            "id": first.id,
                            "summary": "一篇讲网络变更的文档",
                            "labels": [{"label": "运维", "score": 0.6}],
                            "sections": [
                                {
                                    "chunk_id": target,
                                    "topic": "回滚步骤与校验点",
                                    "labels": [{"label": "运维", "score": 0.9}],
                                },
                                {
                                    # A chunk id from *another* document: must be refused, not
                                    # written onto the wrong row.
                                    "chunk_id": foreign,
                                    "topic": "错挂的主题",
                                    "labels": [{"label": "运维", "score": 0.95}],
                                },
                            ],
                        }
                    ]
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        # The preview is computed with the same rules as the write: the foreign id is not counted.
        listing = _run(service, "agent_queue", {})
        assert [item["id"] for item in listing["inbox"]] == [task["task"]]
        preview = listing["inbox"][0]["preview"]
        assert preview["sections"] == 1
        assert preview["summaries"] == 1
        assert preview["labels"] == 2  # one document label + one section label
        assert preview["proposals"] == 0

        collected = _run(service, "collect_agent_results", {})
        assert collected["documents"] == 1
        assert collected["sections"] == 1
        assert [item["id"] for item in _run(service, "agent_queue", {})["inbox"]] == []

        # Absorption only stages: the topic is not on the chunk yet, and neither is the label.
        assert not [
            row for row in service.db.facets_for_chunk(target) if row["dimension"] in ("topic", "label")
        ]
        staged = _run(service, "staged_changes", states=["pending"])
        assert staged["summary"]["total"] == 4  # summary + document label + topic + section label
        accepted = _run(service, "accept_staged_changes", ids=[item["id"] for item in staged["items"]])
        assert accepted["accepted"] == 4

        rows = service.db.facets_for_chunk(target)
        by_pair = {(row["dimension"], row["value"]): row for row in rows}
        assert ("topic", "回滚步骤与校验点") in by_pair
        label_row = by_pair[("label", "运维")]
        assert label_row["dimension"] == "label"
        assert label_row["value"] == "运维"
        assert float(label_row["score"]) == pytest.approx(0.9, abs=1e-6)

        foreign_rows = service.db.facets_for_chunk(foreign)
        assert not [row for row in foreign_rows if row["dimension"] == "topic"]
        assert service.db.agent_labels_for_document(first.id) == [("运维", 0.9)]

        # The document view's operation carries the section's heading and the filing verdict.
        facets = _run(service, "document_facets", document_id=first.id)
        topics = [item for item in facets["facets"] if item["dimension"] == "topic"]
        assert topics and topics[0]["chunk_id"] == target
        assert topics[0]["heading_path"]
        assert facets["filing"]["state"] in ("suggested", "abstained", "unknown")

        # Idempotent: collecting again touches nothing (the task was archived).
        again = _run(service, "collect_agent_results", {})
        assert again["tasks"] == 0 and again["staged"] == 0
    finally:
        service.close()


def test_suggested_categories_are_recorded_and_created_only_on_confirmation(tmp_path: Path) -> None:
    _write_corpus(tmp_path / "docs", titles=("导入说明",))
    service = _service(tmp_path, tmp_path / "queue")
    try:
        _run(service, "import", roots=[str(tmp_path / "docs")], no_embed=True)
        document = service.db.all_documents()[0]
        exported = _run(service, "export_agent_tasks", document_ids=[document.id])
        task = exported["tasks"][0]
        Path(task["output"]).write_text(
            json.dumps(
                {
                    "documents": [
                        {
                            "id": document.id,
                            "sections": [],
                            "suggested_categories": [
                                {"name": "运维", "reason": "讲部署与回滚"},
                                {"name": "编码规范", "reason": "讲命名与测试"},
                            ],
                        }
                    ]
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        collected = _run(service, "collect_agent_results", {})
        # A suggestion is staged as a ``new_label`` item - a proposal, never a live category.
        assert collected["staged"] == 2
        pending = _run(service, "staged_changes", states=["pending"])["items"]
        assert {item["value"] for item in pending} == {"运维", "编码规范"}
        assert {item["kind"] for item in pending} == {"new_label"}
        assert "运维" not in {row.name for row in service.db.list_collections()}, (
            "a proposal must not create a category by itself"
        )

        # Accepting the two items is what creates the categories, with the reason as description.
        accepted = _run(service, "accept_staged_changes", ids=[item["id"] for item in pending])
        assert accepted["accepted"] == 2
        collections = {row.name: row.id for row in service.db.list_collections()}
        assert collections["运维"] in service.db.collections_for_document(document.id)
        assert service.db.description_for_collection(collections["运维"]) == "讲部署与回滚"
        assert _run(service, "staged_changes", states=["pending"])["items"] == []
    finally:
        service.close()


# --------------------------------------------------------- import analyses itself


def test_import_analyses_automatically_and_is_incremental(tmp_path: Path) -> None:
    _write_corpus(tmp_path / "docs", titles=("甲", "乙"))
    service = _service(tmp_path, tmp_path / "queue")
    try:
        first = _run(service, "import", roots=[str(tmp_path / "docs")], no_embed=True)
        assert first["analysis"], "a successful import must report its analysis pass"
        assert first["analysis"]["chunks"] > 0
        assert service.db.facet_dimension_counts(), "the library must not be left unanalysed"
        assert service.db.unanalyzed_chunk_count() == 0

        second = _run(service, "import", roots=[str(tmp_path / "docs")], no_embed=True)
        assert second["analysis"]["chunks"] == 0
        assert second["analysis"]["skipped_chunks"] > 0
    finally:
        service.close()


def test_import_can_opt_out_of_automatic_analysis(tmp_path: Path) -> None:
    _write_corpus(tmp_path / "docs", titles=("甲",))
    service = _service(tmp_path, tmp_path / "queue")
    try:
        result = _run(
            service, "import", roots=[str(tmp_path / "docs")], no_embed=True, auto_analyze=False
        )
        assert result["analysis"] == {}
        assert service.db.facet_dimension_counts() == []
        # The setting form is the same switch.
        _run(service, "set_auto_analyze", enabled=False)
        assert service.db.get_meta("auto_analyze") == "0"
        result = _run(service, "import", roots=[str(tmp_path / "docs")], no_embed=True)
        assert result["analysis"] == {}
    finally:
        service.close()


def test_import_queues_a_task_package_for_changed_documents_when_an_agent_is_configured(
    tmp_path: Path,
) -> None:
    _write_corpus(tmp_path / "docs", titles=("甲", "乙"))
    service = _service(tmp_path, tmp_path / "queue", command="dummy-agent -p {prompt}")
    try:
        first = _run(service, "import", roots=[str(tmp_path / "docs")], no_embed=True)
        assert len(first["agent_tasks"]) == 1
        task = first["agent_tasks"][0]
        folder = Path(task["folder"])
        assert (folder / "sections.json").is_file()
        assert (folder / "README.md").is_file()
        readme = (folder / "README.md").read_text(encoding="utf-8")
        assert "sections.json" in readme
        assert len(task["documents"]) == 2

        # Nothing changed: a re-import must not pile up another package.
        second = _run(service, "import", roots=[str(tmp_path / "docs")], no_embed=True)
        assert second["agent_tasks"] == []
    finally:
        service.close()


def test_import_skips_task_packages_silently_without_an_agent(tmp_path: Path) -> None:
    _write_corpus(tmp_path / "docs", titles=("甲",))
    service = _service(tmp_path, tmp_path / "queue")
    try:
        result = _run(service, "import", roots=[str(tmp_path / "docs")], no_embed=True)
        assert result["agent_tasks"] == []
        assert not any("智能体" in line for line in result["summary"])
        assert result["analysis"]["chunks"] > 0
    finally:
        service.close()


# ------------------------------------------------------- description fallback


class _KeywordEmbedder:
    """Deterministic 2-D embedder: operational words vs coding words.

    Model-free on purpose. The classifier only needs vectors that place the two descriptions and
    the two documents on the same two axes; the point of the test is that a category with *no
    samples* still takes part in filing because its description is prototype text.
    """

    model_id = "fake-keywords"
    dim = 2
    loaded = True

    def is_cached(self) -> bool:
        return True

    def ensure_model(self) -> bool:
        return True

    def embed_documents(self, texts):
        vectors = []
        for text in texts:
            ops = sum(1 for word in ("部署", "回滚", "值班", "故障") if word in text)
            code = sum(1 for word in ("代码", "命名", "单元测试", "风格") if word in text)
            vectors.append([1.0 + ops, 0.1] if ops >= code else [0.1, 1.0 + code])
        return vectors


def test_a_category_description_is_enough_for_a_filing_suggestion(tmp_path: Path) -> None:
    root = tmp_path / "docs"
    root.mkdir()
    (root / "ops.md").write_text("# 值班手册\n\n部署与回滚流程，值班与故障处理。\n", encoding="utf-8")
    (root / "code.md").write_text("# 编码约定\n\n代码风格与命名约定，单元测试要求。\n", encoding="utf-8")
    service = _service(tmp_path, tmp_path / "queue")
    try:
        _run(service, "import", roots=[str(root)], no_embed=True, auto_analyze=False)
        ops = _run(service, "create_collection", name="运维")["id"]
        code = _run(service, "create_collection", name="编码规范")["id"]
        _run(service, "set_collection_description", collection_id=ops, text="本类收：部署、回滚、值班、故障处理")
        _run(service, "set_collection_description", collection_id=code, text="本类收：代码风格、命名、单元测试")

        assert service.db.seed_counts() == {}, "descriptions are not samples"
        assert service.db.description_counts() == {ops: 1, code: 1}

        service.embedder = _KeywordEmbedder()  # type: ignore[assignment]
        analysis = _run(service, "analyze", use_agent=False)
        assert analysis["method"] == "prototype"
        assert analysis["suggestions"] > 0
        assert analysis["seed_descriptions"] == 2
        assert analysis["seed_samples"] == 0

        by_path = {document.rel_path: document for document in service.db.all_documents()}
        tops = {}
        for path, document in by_path.items():
            rows = service.db.suggestions_for_document(document.id)
            tops[path] = rows[0]["collection_name"]
        assert tops["ops.md"] == "运维"
        assert tops["code.md"] == "编码规范"
    finally:
        service.close()


# ------------------------------------------------------------- queue listing


def test_queue_listing_has_three_groups_previews_and_absorb_empties_the_inbox(
    tmp_path: Path,
) -> None:
    _write_corpus(tmp_path / "docs", titles=("甲", "乙", "丙"))
    queue = tmp_path / "queue"
    service = _service(tmp_path, queue)
    try:
        _run(service, "import", roots=[str(tmp_path / "docs")], no_embed=True, auto_analyze=False)
        exported = _run(service, "export_agent_tasks", batch=1)
        folders = [task["task"] for task in exported["tasks"]]
        assert len(folders) == 3
        pending_task, ready_task, archived_task = (exported["tasks"][0], exported["tasks"][1], exported["tasks"][2])
        document_id = ready_task["documents"][0]
        chunks = service.db.chunks_for_document(document_id)
        Path(ready_task["output"]).write_text(
            json.dumps(
                {
                    "documents": [
                        {
                            "id": document_id,
                            "summary": "摘要",
                            "labels": [{"label": "运维", "score": 0.9}],
                            "sections": [{"chunk_id": chunks[0].id, "topic": "主题"}],
                            "enrich": [{"title": "补充", "text": "建议补充的正文"}],
                        }
                    ]
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        archived = _run(service, "archive_agent_task", task=archived_task["task"])
        assert archived["archived"] == 1

        listing = _run(service, "agent_queue", {})
        states = {item["id"]: item["state"] for item in listing["tasks"]}
        assert states == {pending_task["task"]: "pending", ready_task["task"]: "ready"}
        assert [item["id"] for item in listing["inbox"]] == [ready_task["task"]]
        assert [item["id"] for item in listing["processed"]] == [archived_task["task"]]
        assert listing["agent"]["configured"] is False
        assert listing["pending_count"] == 2 and listing["ready_count"] == 1
        preview = listing["inbox"][0]["preview"]
        assert preview == {
            "sections": 1,
            "labels": 1,
            "summaries": 1,
            "proposals": 1,
            "new_labels": 0,
            "documents": 1,
            "total": 4,
        }

        absorbed = _run(service, "collect_agent_results", tasks=[ready_task["task"]])
        assert absorbed["tasks"] == 1

        after = _run(service, "agent_queue", {})
        assert after["inbox"] == []
        assert ready_task["task"] in {item["id"] for item in after["processed"]}
        assert (queue / agent.PROCESSED_DIRNAME / ready_task["task"]).is_dir()
        assert (queue / agent.PENDING_DIRNAME / pending_task["task"]).is_dir()
        assert after["processed"][0]["absorbed_at"]
    finally:
        service.close()
