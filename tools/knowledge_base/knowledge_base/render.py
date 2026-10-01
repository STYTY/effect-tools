"""Notion-flavoured Markdown rendering for Qt's rich text engine.

Qt's rich text engine only understands a subset of HTML 4 and CSS 2.1, so this module emits
semantic HTML (h1..h6, p, pre, code, blockquote, table, ul/ol, hr) and pairs it with a
stylesheet that Qt can actually apply. Pygments supplies inline-styled syntax highlighting for
fenced code blocks; when it cannot guess a language the code is escaped and shown plainly.

The styling aims at the Notion reading feel: a single content column with generous margins,
near-black text on white, grey tinted code blocks, quiet borders and no underlines on links.
"""

from __future__ import annotations

import html
import re

from markdown_it import MarkdownIt

# Qt applies this through QTextDocument.setDefaultStyleSheet. Only properties Qt's CSS subset
# honours are used; unsupported ones would simply be ignored, so the layout stays readable.
NOTION_STYLESHEET = """
body { color: #37352f; font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif; font-size: 15px; line-height: 160%; }
p { margin-top: 4px; margin-bottom: 13px; line-height: 160%; }
li { margin-bottom: 5px; line-height: 155%; }
h1 { font-size: 30px; font-weight: 700; color: #1f2328; margin-top: 26px; margin-bottom: 6px; }
h2 { font-size: 24px; font-weight: 650; color: #1f2328; margin-top: 24px; margin-bottom: 4px; }
h3 { font-size: 20px; font-weight: 600; color: #1f2328; margin-top: 20px; margin-bottom: 3px; }
h4 { font-size: 17px; font-weight: 600; color: #37352f; margin-top: 16px; margin-bottom: 2px; }
h5, h6 { font-size: 15px; font-weight: 600; color: #6b6b6b; margin-top: 14px; margin-bottom: 2px; }
ul, ol { margin-top: 2px; margin-bottom: 12px; }
li { margin-bottom: 4px; }
a { color: #0b6bcb; text-decoration: none; }
code { font-family: Consolas, "Cascadia Mono", monospace; font-size: 13px;
       background-color: #f1f1ef; color: #eb5757; }
pre { font-family: Consolas, "Cascadia Mono", monospace; font-size: 13px;
      background-color: #f7f6f3; color: #37352f; margin-top: 6px; margin-bottom: 14px; }
pre code { background-color: #f7f6f3; color: #37352f; }
blockquote { color: #6b6b6b; border-left: 3px solid #e3e2df; margin-left: 2px; padding-left: 14px;
             margin-top: 6px; margin-bottom: 14px; }
table { margin-top: 6px; margin-bottom: 14px; }
th { background-color: #f7f6f3; color: #37352f; font-weight: 600; border: 1px solid #e9e9e7; }
td { border: 1px solid #e9e9e7; }
hr { border: 1px solid #e9e9e7; }
strong { font-weight: 700; color: #1f2328; }
"""

_MD = MarkdownIt("commonmark", {"linkify": False, "typographer": False}).enable("table")

# Notion-style callouts written as GitHub alerts: "> [!NOTE] text".
_ALERT_RE = re.compile(
    r"<blockquote>\s*<p>\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\]\s*(.*?)</p>(.*?)</blockquote>",
    re.DOTALL | re.IGNORECASE,
)
_ALERT_STYLE = {
    "note": ("💡", "#e7f3fe"),
    "tip": ("✅", "#e6f6ec"),
    "important": ("❗", "#fdeee0"),
    "warning": ("⚠️", "#fdf3e0"),
    "caution": ("🛑", "#fdeaea"),
}


def _highlight_code(code: str, lang: str, _attrs: str) -> str:
    """Pygments with inline styles, because Qt's rich text ignores class-based CSS."""
    try:
        from pygments import highlight
        from pygments.formatters import HtmlFormatter
        from pygments.lexers import get_lexer_by_name, guess_lexer

        lexer = get_lexer_by_name(lang) if lang else guess_lexer(code)
        rendered = highlight(code, lexer, HtmlFormatter(nowrap=True, noclasses=True))
        return rendered.rstrip("\n")
    except Exception:  # noqa: BLE001 - unknown language, or pygments missing
        return html.escape(code).rstrip("\n")


_MD.options["highlight"] = _highlight_code


def markdown_to_html(text: str, *, drop_front_matter: bool = True) -> str:
    """Render Markdown to HTML that Qt can display.

    YAML front matter is removed rather than shown: Notion treats page properties as metadata,
    not as body text, and rendering the raw block would put "title: ... tags: [...]" at the top
    of every note together with a stray horizontal rule.

    Nothing else is sanitised on purpose: the input is the user's own document and Qt's rich
    text engine does not run scripts, so embedded HTML shows up as text rather than executing.
    """
    body = text or ""
    if drop_front_matter:
        body = strip_front_matter(body)
    rendered = _MD.render(body)
    return _apply_alerts(rendered)


def strip_front_matter(text: str) -> str:
    """Return the body with a leading ``---`` YAML block removed (when it parses as one)."""
    if not text.startswith("---"):
        return text
    lines = text.split("\n")
    if lines[0].strip() != "---":
        return text
    for index in range(1, min(len(lines), 200)):
        if lines[index].strip() in ("---", "..."):
            return "\n".join(lines[index + 1 :]).lstrip("\n")
    return text


def _apply_alerts(rendered: str) -> str:
    """Turn GitHub-style alert blockquotes into tinted callouts."""

    def replace(match: re.Match[str]) -> str:
        kind = match.group(1).lower()
        icon, background = _ALERT_STYLE.get(kind, ("ℹ️", "#f4f6f8"))
        first = match.group(2).strip()
        rest = match.group(3).strip()
        body = f"<p>{first}</p>{rest}" if rest else f"<p>{first}</p>"
        return (
            f'<table width="100%" cellspacing="0" cellpadding="8" style="background-color:{background};">'
            f'<tr><td style="background-color:{background}; border:none;">'
            f"<b>{icon} {kind.upper()}</b>{body}</td></tr></table>"
        )

    return _ALERT_RE.sub(replace, rendered)


def plain_text_outline(text: str) -> list[tuple[int, str]]:
    """Return ``(level, title)`` for every heading, used for a jump-to-section list."""
    outline: list[tuple[int, str]] = []
    for line in (text or "").split("\n"):
        match = re.match(r"^(#{1,6})\s+(.*)$", line.strip())
        if match:
            outline.append((len(match.group(1)), match.group(2).strip()))
    return outline
