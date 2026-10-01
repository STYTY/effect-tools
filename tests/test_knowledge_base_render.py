"""Tests for the Notion-style Markdown renderer."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "knowledge_base"))

from knowledge_base.render import NOTION_STYLESHEET, markdown_to_html, plain_text_outline  # noqa: E402

DOC = """# 一级标题

普通段落，带 **加粗**、*斜体* 和 `行内代码`，还有一个 [链接](https://example.com)。

## 二级标题

- 列表项一
- 列表项二

```python
def sync(source):
    # 代码块要保持缩进与配色
    return source
```

| 字段 | 说明 |
| --- | --- |
| id | 文档编号 |
| status | active |

> 引用文字应该带左侧竖线。

> [!NOTE]
> 这是提示块，应该渲染成浅色卡片。

---

结尾段落。
"""


def test_headings_and_paragraphs_are_rendered() -> None:
    html = markdown_to_html(DOC)
    assert "<h1>" in html and "一级标题" in html
    assert "<h2>" in html and "二级标题" in html
    assert "<p>" in html


def test_inline_formatting_is_rendered() -> None:
    html = markdown_to_html(DOC)
    assert "<strong>" in html and "<em>" in html
    assert "<code>" in html
    assert 'href="https://example.com"' in html


def test_code_fence_keeps_content_and_gets_syntax_colours() -> None:
    import html as html_module
    import re

    rendered = markdown_to_html(DOC)
    assert "<pre>" in rendered
    # Pygments wraps each token in its own span, so compare the visible text, not the markup.
    visible = html_module.unescape(re.sub(r"<[^>]+>", "", rendered))
    assert "def sync(source):" in visible
    assert "# 代码块要保持缩进与配色" in visible
    assert "return source" in visible
    assert "color:" in rendered, "syntax highlighting must use inline styles for Qt"


def test_table_and_blockquote_are_rendered() -> None:
    html = markdown_to_html(DOC)
    assert "<table" in html and "<th>" in html and "<td>" in html
    assert "<blockquote>" in html
    assert "<hr" in html


def test_alert_blockquote_becomes_a_callout() -> None:
    html = markdown_to_html(DOC)
    assert "NOTE" in html
    assert "background-color:#e7f3fe" in html, "alert should become a tinted callout card"


def test_unknown_language_still_produces_a_code_block() -> None:
    html = markdown_to_html("```nosuchlang\nplain text here\n```\n")
    assert "plain text here" in html
    assert "<pre>" in html


def test_markup_in_code_is_escaped() -> None:
    html = markdown_to_html("```\n<script>alert(1)</script>\n```\n")
    assert "&lt;script&gt;" in html
    assert "<script>" not in html


def test_stylesheet_targets_qt_supported_properties() -> None:
    # Qt ignores unknown properties, but the reading feel depends on these being present.
    for needle in ("font-size", "color", "background-color", "margin", "border"):
        assert needle in NOTION_STYLESHEET


def test_outline_lists_headings_with_levels() -> None:
    outline = plain_text_outline(DOC)
    assert outline[0] == (1, "一级标题")
    assert (2, "二级标题") in outline


def test_empty_input_is_safe() -> None:
    assert markdown_to_html("") == ""
