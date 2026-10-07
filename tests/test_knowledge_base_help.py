"""Tests for the in-app help.

The help is a deliverable, so it gets the same treatment as code: it must cover the features it
claims to, every section must carry a usable example, and it must survive the Markdown renderer
the dialog uses.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "knowledge_base"))

from knowledge_base import help as help_module  # noqa: E402

#: Features a user must be able to learn about from inside the program.
REQUIRED_TOPICS = {
    "五分钟上手": ("添加文件夹", "取消"),
    "检索：三种模式怎么选": ("融合检索", "全文检索", "语义检索"),
    "分类树：一个文档可以属于多个分类": ("拖", "多"),
    "智能梳理：抽取维度 + 归档建议": ("智能梳理", "归档建议"),
    "种子：让分类建议变准": ("种子", "0.9"),
    "和智能体对接（OpenCode 等）": ("result.json", "pending", "processed"),
    "审阅门控：锁定与变更提案": ("锁定", "变更提案"),
    "模型：语义检索的动力": ("bge-small-zh-v1.5", "MIT", "断点续传"),
    "快捷链": (),
    "数据放在哪、怎么备份": ("knowledge.db", "备份"),
    "常见问题": ("--selftest", "哈希"),
}


def test_help_has_the_sections_that_matter() -> None:
    titles = help_module.section_titles()
    assert titles, "help must have sections"
    for expected in (
        "五分钟上手",
        "检索：三种模式怎么选",
        "分类树：一个文档可以属于多个分类",
        "智能梳理：抽取维度 + 归档建议",
        "种子：让分类建议变准",
        "和智能体对接（OpenCode 等）",
        "审阅门控：锁定与变更提案",
        "模型：语义检索的动力",
        "数据放在哪、怎么备份",
        "常见问题",
    ):
        assert expected in titles, f"missing help section: {expected}"


def test_every_section_carries_an_example() -> None:
    """A help page without examples is a table of contents, not help.

    A fenced block is the usual form; a section whose content *is* the example (the shortcut
    table, the paths table) counts when it uses inline code at least twice.
    """
    without = []
    for title, body in help_module.SECTIONS:
        has_block = "```" in body
        inline = body.count("`") >= 4
        if not (has_block or inline):
            without.append(title)
    assert without == [], f"sections with no example at all: {without}"


def test_examples_are_real_and_copyable() -> None:
    text = help_module.full_markdown()
    # Paths and commands a user can actually paste or navigate to.
    for needle in (
        "%LOCALAPPDATA%",
        "agent-queue",
        "result.json",
        "documents",
        "opencode",
        "--selftest",
        "hf-mirror.com",
        "bge-small-zh-v1.5",
    ):
        assert needle in text, f"help never mentions {needle}"


def test_agent_json_examples_are_valid_json() -> None:
    """The JSON blocks a user is told to produce must parse."""
    import json
    import re

    blocks = re.findall(r"```json\n(.*?)```", help_module.full_markdown(), re.DOTALL)
    assert blocks, "the agent section must show JSON"
    for block in blocks:
        payload = json.loads(block)
        assert isinstance(payload, dict)
        for entry in payload.get("documents") or []:
            assert "id" in entry


def test_shortcuts_section_lists_the_real_bindings() -> None:
    text = help_module.full_markdown()
    for key in ("Ctrl+F", "Esc", "F5", "Alt+"):
        assert key in text, f"shortcut {key} is not documented"


def test_help_renders_with_the_document_renderer() -> None:
    html = help_module.to_html()
    assert "<h1>" in html and "使用帮助" in html
    assert "<h2>" in html, "sections should become headings"
    assert "<pre>" in html, "code examples should survive rendering"
    assert "<table" in html, "the comparison tables should survive rendering"


def test_outline_matches_sections() -> None:
    assert help_module.outline() == help_module.section_titles()
