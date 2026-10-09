"""The Markdown export: one organised document out of the whole library.

What makes this worth testing rather than eyeballing is the hierarchy. An export that "looks fine"
can still have two competing heading trees, a document whose own title sits at the same level as the
export's entry for it, or a silently missing document. Each of those is asserted here.
"""
from __future__ import annotations

import os
import pathlib
import re
import sys
import threading
from pathlib import Path
from typing import Iterator

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tools" / "knowledge_base"))

from knowledge_base.export_md import (  # noqa: E402
    DEFAULT_SCHEME,
    DOCUMENT_LEVEL,
    SCHEMES,
    MarkdownExport,
    folder_for,
    min_heading_level,
    shift_headings,
    slug,
    strip_front_matter,
    summary_block,
)
from knowledge_base.service import BackendService  # noqa: E402


WITH_FRONT_MATTER = """---
title: 交换机配置
tags: [network, ops]
date: 2026-10-08
---

# 交换机配置

## 端口聚合

把两个千兆口聚合成一个逻辑链路。

```bash
# 这不是标题
echo hello
```

## VLAN

按部门划分。
"""

PLAIN = """# 测试计划

## 用例

| 编号 | 场景 |
|---|---|
| TC-01 | 二次导入 |
"""

NO_HEADINGS = "只有正文，没有任何标题。\n第二行。\n"


def _run(service: BackendService, op: str, **args):
    return service.dispatch(op, args, lambda *_: None, threading.Event())


# ------------------------------------------------------------------ unit: headings


def test_front_matter_is_stripped_and_its_scalars_are_kept() -> None:
    body, fields = strip_front_matter(WITH_FRONT_MATTER)

    assert body.startswith("\n# 交换机配置") or body.lstrip().startswith("# 交换机配置")
    assert "---" not in body.split("\n", 1)[0]
    assert fields["title"] == "交换机配置"
    assert "network" in fields["tags"]
    assert fields["date"] == "2026-10-08"


def test_a_document_without_front_matter_is_untouched() -> None:
    body, fields = strip_front_matter(PLAIN)
    assert body == PLAIN
    assert fields == {}


def test_the_shallowest_heading_is_found() -> None:
    assert min_heading_level(WITH_FRONT_MATTER.split("---\n", 2)[-1]) == 1
    assert min_heading_level("### 只有三级\n#### 更深\n") == 3
    assert min_heading_level("没有标题\n") == 0


def test_headings_inside_code_fences_are_not_headings() -> None:
    """A ``#`` comment in a shell block is code; rewriting it would corrupt the sample."""
    body = "# 标题\n\n```bash\n# 这是注释\necho x\n```\n\n## 二级\n"
    assert min_heading_level(body) == 1

    shifted = shift_headings(body, 2)
    assert "### 标题" in shifted
    assert "#### 二级" in shifted
    assert "# 这是注释" in shifted, "the code comment must be left exactly as it was"


def test_normalisation_puts_a_document_one_level_below_its_entry() -> None:
    """A document written entirely in ``##`` must move less than one that starts at ``#``.

    Otherwise the ``##`` document ends up with its own title at the same level as the export's
    heading for it, and the file reads as two documents instead of one.
    """
    from knowledge_base.export_md import normalise_for

    assert normalise_for("# 标题\n## 子\n").startswith(f"{'#' * (DOCUMENT_LEVEL + 1)} 标题")
    assert normalise_for("## 标题\n### 子\n").startswith(f"{'#' * (DOCUMENT_LEVEL + 1)} 标题")
    assert normalise_for("### 标题\n").startswith(f"{'#' * (DOCUMENT_LEVEL + 1)} 标题")
    # and a document with no headings is left alone rather than gaining a fake one
    assert normalise_for(NO_HEADINGS) == NO_HEADINGS


def test_shifting_never_goes_past_six_or_below_one() -> None:
    assert shift_headings("# 深\n", 10).startswith("###### 深")
    assert shift_headings("### 浅\n", -10).startswith("# 浅")


def test_slug_keeps_chinese_and_drops_punctuation() -> None:
    assert slug("1. 知识库增量同步设计") == "1-知识库增量同步设计"
    assert slug("测试计划：增量同步与审核门") == "测试计划增量同步与审核门"
    assert slug("生产网络变更记录 CHG-2026-0417") == "生产网络变更记录-chg-2026-0417"


def test_folder_for_labels_the_directory() -> None:
    assert folder_for("docs/net/a.md") == "docs/net"
    assert folder_for("a.md") == ""
    assert folder_for(r"docs\net\a.md") == "docs/net"


def test_summary_block_sorts_shared_values_first_and_folds_singletons() -> None:
    text = "\n".join(summary_block({
        "keyword": [
            {"value": "shared", "docs": 3, "score": 1.0},
            {"value": "lonely", "docs": 1, "score": 1.0},
        ]
    }))
    assert "**shared** —— 3 篇" in text
    assert "仅命中 1 篇的取值（1 个）：lonely" in text
    assert text.index("shared") < text.index("lonely")


# ------------------------------------------------------------------ unit: writer


def test_the_writer_reserves_two_levels_and_shifts_the_body(tmp_path: Path) -> None:
    source = tmp_path / "doc.md"
    source.write_text(WITH_FRONT_MATTER, encoding="utf-8")

    writer = MarkdownExport(include_summary=False)
    writer.add_section_heading(1, "网络")
    writer.add_document(
        document_id=1, title="交换机配置", rel_path="doc.md",
        abs_path=str(source), section_path=("网络",), tags=["network"],
    )
    markdown, result = writer.render(["> header", ""])
    lines = markdown.splitlines()

    assert "# 网络" in lines
    assert f"{'#' * DOCUMENT_LEVEL} 1. 交换机配置" in lines
    # the document's own title is one level below its entry, not beside it
    assert f"{'#' * (DOCUMENT_LEVEL + 1)} 交换机配置" in lines
    # and the body's own headings are all deeper than the export's entry for the document.
    # ``# `` (hash *and* space) is what Markdown calls a heading; ``# 这不是标题`` inside the code
    # fence is a shell comment and must not be counted here either.
    start = lines.index(f"{'#' * (DOCUMENT_LEVEL + 1)} 交换机配置")
    heading_re = re.compile(r"^(#{1,6}) (\S.*)$")
    body_levels = []
    fence = False
    for line in lines[start:]:
        if line.lstrip().startswith("```"):
            fence = not fence
            continue
        if fence:
            continue
        match = heading_re.match(line)
        if match:
            body_levels.append(len(match.group(1)))
    assert body_levels, lines[start:]
    assert min(body_levels) > DOCUMENT_LEVEL, f"body levels {body_levels} clash with the entry level"
    assert result.documents[0].bytes_out > 0


def test_a_missing_source_is_reported_not_omitted(tmp_path: Path) -> None:
    """An export that quietly drops three documents is worse than one that admits it."""
    writer = MarkdownExport(include_summary=False)
    entry = writer.add_document(
        document_id=7, title="已删除的文档", rel_path="gone.md",
        abs_path=str(tmp_path / "gone.md"), section_path=(),
    )
    markdown, result = writer.render([])

    assert entry.missing is True
    assert "内容缺失" in markdown
    assert "gone.md" in markdown
    assert result.missing == [entry]
    assert result.counts()["missing"] == 1


def test_the_table_of_contents_links_to_the_headings(tmp_path: Path) -> None:
    source = tmp_path / "a.md"
    source.write_text(PLAIN, encoding="utf-8")

    writer = MarkdownExport(include_summary=False, include_toc=True)
    writer.add_section_heading(1, "知识库设计")
    writer.add_document(
        document_id=1, title="测试计划", rel_path="a.md", abs_path=str(source),
        section_path=("知识库设计",),
    )
    markdown, _result = writer.render([])

    assert "## 目录" in markdown
    assert "- [知识库设计](#知识库设计)" in markdown
    assert "- [1. 测试计划](#1-测试计划)" in markdown


def test_the_toc_can_be_switched_off(tmp_path: Path) -> None:
    source = tmp_path / "a.md"
    source.write_text(PLAIN, encoding="utf-8")
    writer = MarkdownExport(include_summary=False, include_toc=False)
    writer.add_document(
        document_id=1, title="测试计划", rel_path="a.md", abs_path=str(source), section_path=(),
    )
    markdown, _ = writer.render([])
    assert "## 目录" not in markdown


def test_source_paths_can_be_left_out(tmp_path: Path) -> None:
    source = tmp_path / "internal-name.md"
    source.write_text(PLAIN, encoding="utf-8")
    writer = MarkdownExport(include_summary=False, include_paths=False)
    writer.add_document(
        document_id=1, title="计划", rel_path="internal-name.md", abs_path=str(source),
        section_path=(),
    )
    markdown, _ = writer.render([])
    assert "internal-name.md" not in markdown


# ------------------------------------------------------------------ integration


DOCS = {
    "01-设计.md": "# 增量同步设计\n\n## 方案\n\n内容寻址。\n",
    "02-纪要.md": "# 评审会纪要\n\n## 行动项\n\n张伟负责。\n",
    "03-计划.md": "# 测试计划\n\n## 用例\n\nTC-01。\n",
}


@pytest.fixture()
def library(tmp_path: Path) -> Iterator[tuple[BackendService, Path, Path]]:
    """``(service, source root, output path)`` for one imported library."""
    source = tmp_path / "docs"
    source.mkdir(parents=True)
    for name, text in DOCS.items():
        (source / name).write_text(text, encoding="utf-8", newline="\n")
    service = BackendService(str(tmp_path / "export.db"))
    service.db.set_meta("agent_queue", str(tmp_path / "queue"))
    _run(service, "import", roots=[str(source)], no_embed=True)
    assert service.db.all_documents()
    # Two collections, so the category grouping has something to group by.
    result = _run(service, "create_collection", name="知识库设计")
    collection_id = int(result["id"]) if isinstance(result, dict) else 0
    if collection_id:
        ids = [doc.id for doc in service.db.all_documents()]
        _run(service, "assign_documents", collection_id=collection_id, document_ids=ids)
    try:
        yield service, source, tmp_path / "out.md"
    finally:
        service.close()


def test_the_export_writes_one_file_containing_every_document(library) -> None:
    service, _source, out = library
    result = _run(service, "kb_export", out=str(out), scheme=DEFAULT_SCHEME)

    assert result["documents"] == 3, result
    assert result["missing"] == 0, result
    assert out.exists()
    markdown = out.read_text(encoding="utf-8")
    for name in ("增量同步设计", "评审会纪要", "测试计划"):
        assert name in markdown, f"{name} is missing from the export"


def test_the_export_scope_can_be_one_collection(library) -> None:
    service, _source, _out = library
    collections = _run(service, "list_collections")
    # keep only the second collection's documents to make the scope meaningful
    target = collections[-1]
    result = _run(
        service, "kb_export", out=str(_out.parent / "scoped.md"),
        scheme=DEFAULT_SCHEME, collection_id=target["id"],
    )
    assert result["documents"] >= 1
    assert result["scope"] == target["name"]


def test_every_scheme_produces_a_usable_document(library) -> None:
    from knowledge_base.render import markdown_to_html

    service, _source, out = library
    for scheme in SCHEMES:
        target = out.parent / f"{scheme}.md"
        result = _run(service, "kb_export", out=str(target), scheme=scheme)

        assert result["documents"] == 3, (scheme, result)
        markdown = target.read_text(encoding="utf-8")
        # it renders through the same pipeline the preview uses
        assert len(markdown_to_html(markdown)) > 500, scheme
        assert markdown.startswith("# "), scheme


def test_grouping_by_category_produces_section_headings(library) -> None:
    service, _source, out = library
    _run(service, "kb_export", out=str(out), scheme="category")
    lines = out.read_text(encoding="utf-8").splitlines()
    level_one = [line for line in lines if line.startswith("# ") and not line.startswith("## ")]
    # the title, plus at least one group
    assert len(level_one) >= 2, level_one


def test_ungrouped_export_has_no_section_headings(library) -> None:
    service, _source, out = library
    _run(service, "kb_export", out=str(out), scheme="flat")
    lines = out.read_text(encoding="utf-8").splitlines()
    level_one = [line for line in lines if line.startswith("# ") and not line.startswith("## ")]
    assert len(level_one) == 1, f"flat must have a single level-one heading: {level_one}"


def test_documents_are_numbered_the_way_the_toc_lists_them(library) -> None:
    """The numbers have to agree, or the table of contents points at the wrong entry."""
    import re

    service, _source, out = library
    _run(service, "kb_export", out=str(out), scheme="flat")
    markdown = out.read_text(encoding="utf-8")

    body = re.findall(rf"^{'#' * DOCUMENT_LEVEL} (\d+)\. (.+)$", markdown, re.M)
    # TOC entries are indented under their section, so leading whitespace is allowed here.
    toc = re.findall(r"^\s*- \[(\d+)\. (.+?)\]\(#", markdown, re.M)
    assert body, markdown[:400]
    assert body == toc, f"body {body} vs toc {toc}"


def test_the_export_does_not_modify_the_library(library) -> None:
    service, source, out = library
    before = [(doc.id, doc.sha256) for doc in service.db.all_documents()]
    chunk_count = service.db.count_chunks() if hasattr(service.db, "count_chunks") else None

    _run(service, "kb_export", out=str(out), scheme="category")

    after = [(doc.id, doc.sha256) for doc in service.db.all_documents()]
    assert before == after
    if chunk_count is not None:
        assert service.db.count_chunks() == chunk_count
    assert sorted(p.name for p in source.iterdir()) == sorted(DOCS)


def test_a_missing_source_file_is_named_in_the_reply_and_the_document(library) -> None:
    service, source, out = library
    (source / "02-纪要.md").unlink()

    result = _run(service, "kb_export", out=str(out), scheme="flat")

    assert result["documents"] == 3, result
    assert result["missing"] == 1, result
    assert "02-纪要.md" in result["missing_documents"]
    assert "内容缺失" in out.read_text(encoding="utf-8")


def test_an_unknown_scheme_is_refused(library) -> None:
    service, _source, out = library
    with pytest.raises(ValueError):
        _run(service, "kb_export", out=str(out), scheme="nonsense")


def test_without_a_path_the_file_lands_beside_the_database(library) -> None:
    service, _source, _out = library
    result = _run(service, "kb_export", scheme="flat")
    written = Path(result["path"])
    assert written.exists()
    assert written.parent == Path(service.db.path).parent
    assert written.name.startswith("知识库导出-")


def test_the_summary_can_be_switched_off(library) -> None:
    service, _source, out = library
    _run(service, "kb_export", out=str(out), scheme="flat", include_summary=False)
    assert "知识汇总" not in out.read_text(encoding="utf-8")

    _run(service, "kb_export", out=str(out), scheme="flat", include_summary=True)
    # no 智能梳理 has run, so the summary is present but empty rather than absent
    text = out.read_text(encoding="utf-8")
    assert "知识汇总" in text or "共 **0** 个维度" in text


def test_the_operation_is_registered_as_heavy() -> None:
    """Reading every document and building the string belongs on the worker thread."""
    from knowledge_base.ops import HEAVY_OPS, LIGHT_OPS

    assert "kb_export" in HEAVY_OPS
    assert "kb_export" not in LIGHT_OPS
