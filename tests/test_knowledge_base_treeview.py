"""The 知识树 renderer: a tree reply must become readable Markdown, and an empty one must explain
itself rather than look broken.

The empty case is the reason these tests exist. "按梳理结果" is empty until 智能梳理 has run, and an
empty pane is indistinguishable from a bug - so the renderer has to say which button produces the
content.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "knowledge_base"))

from knowledge_base.ui.treeview import (  # noqa: E402
    MAX_CHILDREN_PER_LEVEL,
    MODE_HINTS,
    MODE_LABELS,
    render_tree,
)

HEADINGS_REPLY = {
    "mode": "headings",
    "mode_label": "按标题层级",
    "documents": 1,
    "nodes": 4,
    "root": {
        "id": "root",
        "label": "按标题层级",
        "kind": "root",
        "count": 1,
        "children": [
            {
                "id": "src:1",
                "label": "docs",
                "kind": "source",
                "count": 1,
                "children": [
                    {
                        "id": "doc:1",
                        "label": "网络配置",
                        "kind": "document",
                        "count": 3,
                        "doc_id": 1,
                        "children": [
                            {"id": "h:交换机", "label": "交换机", "kind": "heading", "count": 2,
                             "children": [
                                 {"id": "h:交换机 / 端口聚合", "label": "端口聚合",
                                  "kind": "heading", "count": 1, "children": []},
                             ]},
                        ],
                    }
                ],
            }
        ],
    },
}

ANALYSIS_REPLY = {
    "mode": "analysis",
    "mode_label": "按梳理结果",
    "documents": 1,
    "nodes": 4,
    "root": {
        "id": "root", "label": "按梳理结果", "kind": "root", "count": 1,
        "children": [
            {
                "id": "src:1", "label": "docs", "kind": "source", "count": 1,
                "children": [
                    {
                        "id": "doc:1", "label": "会议纪要", "kind": "document", "count": 0,
                        "doc_id": 1,
                        "children": [
                            {
                                "id": "d:1:关键词", "label": "关键词", "kind": "dimension",
                                "count": 2,
                                "children": [
                                    {"id": "x:1:关键词:增量同步", "label": "增量同步",
                                     "kind": "facet", "count": 1, "score": 0.9, "chunk_id": 5,
                                     "children": []},
                                    {"id": "x:1:关键词:审核门", "label": "审核门",
                                     "kind": "facet", "count": 1, "score": 0.7, "chunk_id": 6,
                                     "children": []},
                                ],
                            }
                        ],
                    }
                ],
            }
        ],
    },
}


def test_headings_render_as_nested_outline() -> None:
    text = render_tree(HEADINGS_REPLY)
    assert text.startswith("# 知识树 · 按标题层级")
    assert "## docs" in text
    assert "### 网络配置" in text
    # the nesting indents, so H2 sits under H1 in the outline
    assert "- 交换机" in text
    assert "  - 端口聚合" in text, "a nested heading must be indented"


def test_the_counts_are_reported() -> None:
    text = render_tree(HEADINGS_REPLY)
    assert "**1** 篇文档" in text
    assert "**4** 个节点" in text


def test_analysis_shows_dimensions_and_scores() -> None:
    text = render_tree(ANALYSIS_REPLY)
    assert "**关键词**" in text
    assert "增量同步（0.9）" in text, "a facet must render with its score"
    assert "审核门（0.7）" in text


def test_an_empty_analysis_tree_explains_which_button_produces_content() -> None:
    """The whole point: an empty 梳理结果 view must name 智能梳理."""
    reply = {
        "mode": "analysis", "mode_label": "按梳理结果", "documents": 0, "nodes": 1,
        "root": {"id": "root", "label": "按梳理结果", "kind": "root", "count": 0, "children": []},
    }
    text = render_tree(reply)
    assert "还没有可展示的内容" in text
    assert "智能梳理" in text, "the empty state must say which action fills it"
    assert "添加文件夹" in text, "and what to do if the library itself is empty"


def test_a_document_with_no_facets_says_so_per_document() -> None:
    """A document that was never analysed must not look like a rendering failure."""
    reply = {
        "mode": "analysis", "mode_label": "按梳理结果", "documents": 1, "nodes": 3,
        "root": {
            "id": "root", "label": "按梳理结果", "kind": "root", "count": 1,
            "children": [{
                "id": "src:1", "label": "docs", "kind": "source", "count": 1,
                "children": [{
                    "id": "doc:1", "label": "未分析", "kind": "document", "count": 0,
                    "doc_id": 1, "children": [],
                }],
            }],
        },
    }
    text = render_tree(reply)
    assert "还没有抽取结果" in text
    assert "智能梳理" in text


def test_a_cancelled_reply_says_cancelled() -> None:
    assert "已取消" in render_tree({"mode": "headings", "cancelled": True})


def test_a_missing_reply_is_handled() -> None:
    assert "知识树" in render_tree({})
    assert "知识树" in render_tree(None)  # type: ignore[arg-type]


def test_every_mode_has_a_hint_and_a_label() -> None:
    for mode, label in MODE_LABELS:
        assert label.strip()
        assert MODE_HINTS.get(mode, "").strip(), f"{mode} has no hint"


def test_wide_levels_are_summarised_not_dumped() -> None:
    many = [{"id": f"h:{i}", "label": f"标题{i}", "kind": "heading", "count": 1, "children": []}
            for i in range(MAX_CHILDREN_PER_LEVEL + 25)]
    reply = {
        "mode": "headings", "mode_label": "按标题层级", "documents": 1, "nodes": len(many) + 3,
        "root": {
            "id": "root", "label": "按标题层级", "kind": "root", "count": 1,
            "children": [{
                "id": "src:1", "label": "docs", "kind": "source", "count": 1,
                "children": [{
                    "id": "doc:1", "label": "大文档", "kind": "document", "count": len(many),
                    "doc_id": 1, "children": many,
                }],
            }],
        },
    }
    text = render_tree(reply)
    assert "还有 25 项未显示" in text, "a huge level must be truncated with a count"
    assert text.count("- 标题") == MAX_CHILDREN_PER_LEVEL


def test_the_rendered_tree_is_valid_markdown_for_the_preview() -> None:
    """It is shown through the same renderer the documents use, so it must not raise."""
    from knowledge_base.render import markdown_to_html

    for reply in (HEADINGS_REPLY, ANALYSIS_REPLY):
        html = markdown_to_html(render_tree(reply))
        assert "<" in html and len(html) > 100
