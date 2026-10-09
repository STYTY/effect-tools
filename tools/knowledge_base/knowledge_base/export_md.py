"""Write the library out as one organised Markdown document.

The knowledge tree answers "what is in here" on screen; this answers it on paper - a single file
with a table of contents, a summary of the aggregate facts, and every document placed under the
heading its organisation scheme gives it.

Three design decisions worth stating, because each one is a place where the obvious choice is wrong:

**Two heading levels are reserved, and documents are shifted to fit.** ``#`` is the collection or
source, ``##`` is one document. A document's own headings therefore move *down* one level
(``#`` -> ``##`` -> ``###``) so the file has exactly one hierarchy instead of two competing ones. A
ten-page manual pasted in unreleveled flattens the whole export.

**Front-matter is not re-emitted.** A "document" section that opens with a second YAML block
containing its own title, tags and dates would nest metadata inside metadata and confuse every
Markdown tool that reads the top of the file. What is kept is the *content*; what is recovered from
the fence (title, tags, date) is written as a plain blockquote line, where it reads as a caption
rather than as machine data.

**Unreadable content is reported, never silently dropped.** A document whose file has been deleted
or moved still exists in the index. Its section says so, and the reply counts it, because an export
that quietly omits three documents is worse than one that admits it.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

#: The ``##`` used for one document, and the level its own headings are pushed down to.
DOCUMENT_LEVEL = 2
#: How many aggregate values a summary section lists before it summarises the rest.
MAX_SUMMARY_VALUES = 40
#: Documents above this size are still included; the caller warns instead of truncating.
LARGE_EXPORT_BYTES = 8 * 1024 * 1024

#: The three ways to organise an export. ``category`` is the default because a knowledge base exists
#: to be read section by section, and the collections are what the reader built deliberately.
SCHEMES = {
    "category": "按归档分类",
    "source": "按来源目录",
    "flat": "不分组（单层列表）",
}
DEFAULT_SCHEME = "category"

_FRONT_MATTER = re.compile(r"\A---\r?\n(.*?)\r?\n---[ \t]*\r?\n", re.S)
_HEADING = re.compile(r"^(#{1,6})(\s+)(.*)$")


@dataclass
class ExportedDocument:
    """One document's contribution, so the caller can report it rather than only count it."""

    document_id: int
    title: str
    rel_path: str
    section: int
    section_path: tuple[str, ...]
    bytes_out: int = 0
    missing: bool = False
    reason: str = ""


@dataclass
class ExportResult:
    path: str
    scheme: str
    documents: list[ExportedDocument] = field(default_factory=list)
    sections: int = 0
    bytes_out: int = 0

    @property
    def missing(self) -> list[ExportedDocument]:
        return [item for item in self.documents if item.missing]

    def counts(self) -> dict:
        return {
            "path": self.path,
            "scheme": self.scheme,
            "documents": len(self.documents),
            "sections": self.sections,
            "bytes": self.bytes_out,
            "missing": len(self.missing),
        }


def strip_front_matter(text: str) -> tuple[str, dict[str, str]]:
    """``(body, fields)`` - the content without its YAML fence, plus the few fields worth keeping.

    Only ``title``, ``tags`` and ``date`` are picked up. Parsing YAML properly would add a
    dependency to a module that otherwise needs none, and a blockquote caption only wants scalars.
    """
    match = _FRONT_MATTER.match(text)
    if not match:
        return text, {}
    fields: dict[str, str] = {}
    for line in match.group(1).splitlines():
        if ":" not in line or line.lstrip().startswith("#"):
            continue
        key, _, value = line.partition(":")
        key = key.strip().lower()
        if key in ("title", "tags", "date"):
            fields[key] = value.strip().strip("\"'")
    return text[match.end():], fields


def _headings_outside_fences(body: str):
    """``(line, level)`` for every heading, skipping fenced code blocks.

    A ``#`` comment inside a shell block is not a heading, and rewriting it would corrupt the code
    the reader came for. Every heading pass goes through here so they all agree on what a heading is.
    """
    fence: str | None = None
    for line in body.splitlines():
        stripped = line.lstrip()
        if fence is None and stripped.startswith("```"):
            fence = stripped[:3]
            yield line, 0
            continue
        if fence is not None:
            if stripped.startswith(fence):
                fence = None
            yield line, 0
            continue
        match = _HEADING.match(line)
        yield (line, len(match.group(1))) if match else (line, 0)


def min_heading_level(body: str) -> int:
    """The shallowest heading in the body, or 0 when it has none.

    Used to normalise: a document written entirely in ``##`` has to be moved *less* than one that
    starts at ``#``, or the ``##`` one ends up with its content at the same level as its own title.
    """
    levels = [level for _line, level in _headings_outside_fences(body) if level]
    return min(levels) if levels else 0


def shift_headings(body: str, levels: int) -> str:
    """Move every heading by ``levels`` (clamped to the six Markdown levels).

    Negative values move headings *up*, which is what normalising a document that starts at ``###``
    needs. Fenced code blocks are left alone.
    """
    if levels == 0:
        return body
    out: list[str] = []
    for line, level in _headings_outside_fences(body):
        if not level:
            out.append(line)
            continue
        match = _HEADING.match(line)
        assert match is not None
        hashes, space, text = match.groups()
        new = max(1, min(len(hashes) + levels, 6))
        out.append(f"{'#' * new}{space}{text}")
    return "\n".join(out)


def normalise_for(body: str, target: int = DOCUMENT_LEVEL + 1) -> str:
    """Shift a document's body so its shallowest heading lands exactly on ``target``.

    ``target`` defaults to one level below the document heading, so a document's own title sits
    *under* the export's entry for it instead of beside it. Two headings at the same level would
    read as two documents, which is exactly the confusion this avoids.
    """
    current = min_heading_level(body)
    if not current:
        return body
    return shift_headings(body, target - current)


def slug(text: str) -> str:
    """A GitHub-style anchor for a heading, so the table of contents actually links.

    Only the part GitHub itself does: lower-case, punctuation dropped, spaces to hyphens. CJK is
    preserved because GitHub preserves it, and dropping it would break every Chinese heading.
    """
    cleaned = re.sub(r"[^\w\u4e00-\u9fff\s-]", "", text.strip().lower())
    return re.sub(r"\s+", "-", cleaned)


class MarkdownExport:
    """Builds the document. Stateful only to keep the numbering and the table of contents in step."""

    def __init__(
        self,
        *,
        scheme: str = DEFAULT_SCHEME,
        title: str = "知识库",
        include_toc: bool = True,
        include_summary: bool = True,
        include_paths: bool = True,
        generated_at: str = "",
        include_tags: bool = True,
    ) -> None:
        self.scheme = scheme if scheme in SCHEMES else DEFAULT_SCHEME
        self.title = title
        self.include_toc = include_toc
        self.include_summary = include_summary
        self.include_paths = include_paths
        self.include_tags = include_tags
        self.generated_at = generated_at

        self._lines: list[str] = []
        self._toc: list[tuple[int, str, str]] = []
        self.result = ExportResult(path="", scheme=self.scheme)

    # ------------------------------------------------------------------ public

    def add_document(
        self,
        *,
        document_id: int,
        title: str,
        rel_path: str,
        abs_path: str,
        section_path: Iterable[str],
        tags: Iterable[str] = (),
        body: str | None = None,
        missing_reason: str = "",
    ) -> ExportedDocument:
        """Append one document. ``body`` is read from ``abs_path`` when not supplied."""
        path = tuple(str(part) for part in section_path)
        heading = title or Path(rel_path).stem
        entry = ExportedDocument(
            document_id=int(document_id),
            title=heading,
            rel_path=str(rel_path),
            section=len(self.result.documents) + 1,
            section_path=path,
        )

        text = body
        if text is None:
            try:
                text = Path(abs_path).read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                entry.missing = True
                entry.reason = missing_reason or f"读取失败：{exc}"
                text = None

        self._lines.append(f"{'#' * DOCUMENT_LEVEL} {entry.section}. {heading}")
        self._lines.append("")
        self._toc.append((DOCUMENT_LEVEL, f"{entry.section}. {heading}", slug(f"{entry.section}-{heading}")))

        if entry.missing:
            # Named, not omitted: a reader who knows the file should be here needs to be told why
            # it is not.
            self._lines.append(f"> ⚠ 内容缺失：{entry.reason}")
            if self.include_paths:
                self._lines.append(f"> 源文件：`{rel_path}`")
            self._lines.append("")
            self.result.documents.append(entry)
            return entry

        assert text is not None
        body_text, fields = strip_front_matter(text)
        meta: list[str] = []
        if self.include_paths:
            meta.append(f"`{rel_path}`")
        tags_text = ", ".join(str(tag) for tag in tags) or fields.get("tags", "")
        if self.include_tags and tags_text:
            meta.append(f"标签：{tags_text}")
        if fields.get("date"):
            meta.append(f"日期：{fields['date']}")
        if meta:
            self._lines.append(f"> {'  ·  '.join(meta)}")
            self._lines.append("")

        shifted = normalise_for(body_text.strip("\n"))
        self._lines.append(shifted)
        self._lines.append("")
        self._lines.append("---")
        self._lines.append("")
        entry.bytes_out = len(shifted.encode("utf-8"))
        self.result.documents.append(entry)
        return entry

    def add_section_heading(self, depth: int, text: str) -> None:
        line = f"{'#' * depth} {text}"
        self._lines.append(line)
        self._lines.append("")
        self._toc.append((depth, text, slug(text)))
        if depth == 1:
            self.result.sections += 1

    def add_raw(self, markdown: str) -> None:
        self._lines.append(markdown.rstrip("\n"))
        self._lines.append("")

    def render(self, header_lines: list[str]) -> tuple[str, ExportResult]:
        """``(markdown, result)``. ``header_lines`` is prose placed before the contents."""
        toc: list[str] = []
        if self.include_toc and self._toc:
            toc = ["## 目录", ""]
            for depth, text, anchor in self._toc:
                # Depth 1 is a section and belongs in the contents; the export's own title is not in
                # ``_toc`` at all, so there is nothing to exclude here. Indentation follows depth so
                # a section's documents read as nested under it.
                indent = "  " * max(depth - 1, 0)
                toc.append(f"{indent}- [{text}](#{anchor})")
            toc.append("")

        parts = [f"# {self.title}", ""]
        parts.extend(header_lines)
        parts.append("")
        parts.extend(toc)
        parts.extend(self._lines)
        markdown = "\n".join(parts).rstrip("\n") + "\n"
        self.result.bytes_out = len(markdown.encode("utf-8"))
        return markdown, self.result


def summary_block(aggregate: dict[str, list[dict]]) -> list[str]:
    """The cross-document facts, as Markdown - the export's answer to "what is in this library".

    Emitted even when there is nothing to report, with the reason. An export that quietly omits the
    summary section leaves the reader unable to tell "this library has no extracted facts yet" from
    "the export lost them".
    """
    lines = ["## 知识汇总（整库聚合）", ""]
    if not aggregate:
        lines += [
            "这次导出没有可汇总的取值：**这个范围内还没有跑过「智能梳理」**，"
            "所以没有抽取出的维度与取值。",
            "",
        ]
        return lines
    total_values = sum(len(values) for values in aggregate.values())
    lines.append(
        f"共 **{len(aggregate)}** 个维度、**{total_values}** 个取值；"
        "每个取值后面是命中它的文档数，跨多篇的排在前面。"
    )
    lines.append("")
    for dimension, values in sorted(aggregate.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        multi = [item for item in values if int(item.get("docs") or 0) > 1]
        singles = [item for item in values if int(item.get("docs") or 0) <= 1]
        lines.append(f"### {dimension}（{len(values)} 个取值）")
        lines.append("")
        for item in multi[:MAX_SUMMARY_VALUES]:
            lines.append(f"- **{item['value']}** —— {item['docs']} 篇")
        if len(multi) > MAX_SUMMARY_VALUES:
            lines.append(f"- …另有 {len(multi) - MAX_SUMMARY_VALUES} 个跨文档取值未列出")
        if singles:
            listed = ", ".join(str(item["value"]) for item in singles[:MAX_SUMMARY_VALUES])
            more = len(singles) - min(len(singles), MAX_SUMMARY_VALUES)
            lines.append(f"- 仅命中 1 篇的取值（{len(singles)} 个）：{listed}"
                         + (f"，另有 {more} 个" if more > 0 else ""))
        lines.append("")
    return lines


def folder_for(rel_path: str) -> str:
    """The directory a document lives in, as the export labels it. Empty means "at the root"."""
    parent = str(Path(rel_path).parent)
    return "" if parent in (".", "") else parent.replace("\\", "/")
