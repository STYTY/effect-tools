"""Markdown to chunk conversion.

Design notes
------------
* Block line numbers come from markdown-it's ``Token.map``, so every chunk knows the
  exact source range it came from. The UI relies on this to jump to a hit.
* Code fences, tables, lists and block quotes are captured as whole source slices and are
  never split across chunks, which keeps them readable and keeps retrieval meaningful.
* Front matter is parsed with YAML but a parse failure is never fatal: the text is then
  treated as ordinary body content so nothing is silently dropped.
* Chunks are split on block boundaries first. A single oversized block is split on
  sentence boundaries with a small character overlap.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field

from markdown_it import MarkdownIt

from knowledge_base.textutil import normalize_text, to_grams

DEFAULT_TARGET_CHARS = 800
DEFAULT_MAX_CHARS = 1500
DEFAULT_OVERLAP_CHARS = 80

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")

# Top-level tokens captured as a whole, so their internal structure is preserved.
_CONTAINER_TYPES = {
    "paragraph_open",
    "blockquote_open",
    "bullet_list_open",
    "ordered_list_open",
    "fence",
    "code_block",
    "table_open",
    "html_block",
    "hr",
}

_ATOMIC_TYPES = {"fence", "code_block", "table_open", "html_block", "hr"}

_SENTENCE_ENDS = "。！？；.!?;\n"


@dataclass(frozen=True)
class Block:
    """One top-level markdown block with its 1-based inclusive line range."""

    text: str
    start_line: int
    end_line: int
    atomic: bool = False


@dataclass(frozen=True)
class Chunk:
    """A retrievable unit of text."""

    ordinal: int
    heading_path: str
    body: str
    start_line: int
    end_line: int
    sha256: str = field(default="")

    @property
    def body_grams(self) -> str:
        return to_grams(self.body)

    @property
    def heading_grams(self) -> str:
        return to_grams(self.heading_path)


@dataclass(frozen=True)
class ParsedDocument:
    title: str
    front_matter: dict
    body: str
    chunks: list[Chunk]


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def split_front_matter(text: str) -> tuple[dict, str, int]:
    """Return ``(metadata, body, consumed_line_count)``.

    The delimiter must be the very first line. When YAML parsing fails the whole text is
    returned unchanged so a malformed header cannot destroy content.
    """
    if not text.startswith("---"):
        return {}, text, 0

    lines = text.split("\n")
    if lines[0].strip() != "---":
        return {}, text, 0

    closing = None
    for index in range(1, len(lines)):
        if lines[index].strip() in ("---", "..."):
            closing = index
            break
    if closing is None:
        return {}, text, 0

    raw = "\n".join(lines[1:closing])
    try:
        import yaml

        parsed = yaml.safe_load(raw)
    except Exception:  # noqa: BLE001 - a broken header must not break ingestion
        return {}, text, 0

    if not isinstance(parsed, dict):
        return {}, text, 0

    body = "\n".join(lines[closing + 1 :])
    return parsed, body, closing + 1


def parse_blocks(body: str) -> list[Block]:
    """Split markdown into top-level blocks carrying absolute 1-based line numbers."""
    md = MarkdownIt("commonmark").enable("table")
    tokens = md.parse(body)
    lines = body.split("\n")
    blocks: list[Block] = []

    for token in tokens:
        if token.level != 0 or token.map is None:
            continue
        if token.type == "heading_open":
            start, end = token.map
            text = "\n".join(lines[start:end]).strip()
            if text:
                blocks.append(Block(text=text, start_line=start + 1, end_line=end, atomic=True))
            continue
        if token.type in _CONTAINER_TYPES:
            start, end = token.map
            text = "\n".join(lines[start:end]).strip("\n")
            if not text.strip():
                continue
            blocks.append(
                Block(
                    text=text,
                    start_line=start + 1,
                    end_line=max(end, start + 1),
                    atomic=token.type in _ATOMIC_TYPES,
                )
            )
    return blocks


def _split_oversized(block: Block, maximum: int, overlap: int) -> list[Block]:
    """Split one too-large block on sentence boundaries, tracking consumed lines."""
    pieces: list[Block] = []
    text = block.text
    position = 0
    consumed_lines = 0
    length = len(text)

    while position < length:
        end = min(position + maximum, length)
        if end < length:
            cut = max((text.rfind(char, position, end) for char in _SENTENCE_ENDS), default=-1)
            newline = text.rfind("\n", position, end)
            if cut > position + maximum // 3:
                end = cut + 1
            elif newline > position + maximum // 3:
                end = newline + 1

        piece = text[position:end]
        newlines = piece.count("\n")
        start_line = block.start_line + consumed_lines
        pieces.append(
            Block(
                text=piece.strip("\n"),
                start_line=start_line,
                end_line=start_line + newlines,
                atomic=False,
            )
        )
        consumed_lines += newlines
        if end >= length:
            break
        position = max(end - overlap, position + 1)
        # Keep the running line counter aligned with the text we are about to re-read.
        consumed_lines -= piece[-overlap:].count("\n") if overlap else 0

    return [piece for piece in pieces if piece.text.strip()]


def build_chunks(
    body: str,
    *,
    target_chars: int = DEFAULT_TARGET_CHARS,
    max_chars: int = DEFAULT_MAX_CHARS,
    overlap_chars: int = DEFAULT_OVERLAP_CHARS,
    line_offset: int = 0,
) -> list[Chunk]:
    """Group blocks into chunks, carrying a heading breadcrumb on every chunk."""
    blocks = parse_blocks(body)
    if not blocks:
        return []

    stack: list[tuple[int, str]] = []
    chunks: list[Chunk] = []
    ordinal = 0
    buffer: list[str] = []
    buffer_start: int | None = None
    buffer_end: int | None = None

    def breadcrumb() -> str:
        return " > ".join(item[1] for item in stack)

    def emit(text: str, start_line: int, end_line: int) -> None:
        nonlocal ordinal
        chunks.append(
            Chunk(
                ordinal=ordinal,
                heading_path=breadcrumb(),
                body=text,
                start_line=start_line + line_offset,
                end_line=end_line + line_offset,
                sha256=sha256_text(text),
            )
        )
        ordinal += 1

    def flush() -> None:
        nonlocal buffer, buffer_start, buffer_end
        text = "\n\n".join(part for part in buffer if part.strip()).strip()
        if text and buffer_start is not None and buffer_end is not None:
            emit(text, buffer_start, buffer_end)
        buffer = []
        buffer_start = None
        buffer_end = None

    for block in blocks:
        heading = _HEADING_RE.match(block.text.strip())
        if heading is not None:
            flush()
            level = len(heading.group(1))
            stack = [item for item in stack if item[0] < level]
            stack.append((level, heading.group(2).strip()))
            continue

        if len(block.text) > max_chars:
            flush()
            for piece in _split_oversized(block, max_chars, overlap_chars):
                emit(piece.text, piece.start_line, piece.end_line)
            continue

        buffered = sum(len(part) for part in buffer)
        if buffer and buffered + len(block.text) > target_chars:
            flush()

        if not buffer:
            buffer_start = block.start_line
        buffer.append(block.text)
        buffer_end = block.end_line

    flush()
    return chunks


def parse_document(text: str, *, fallback_title: str = "", **kwargs: object) -> ParsedDocument:
    """Parse normalised markdown text into a title, front matter and chunks."""
    normalised = normalize_text(text)
    metadata, body, consumed = split_front_matter(normalised)

    title = ""
    raw_title = metadata.get("title") if isinstance(metadata, dict) else None
    if isinstance(raw_title, str):
        title = raw_title.strip()
    if not title:
        for line in body.split("\n"):
            stripped = line.strip()
            if stripped.startswith("# "):
                title = stripped[2:].strip()
                break
    if not title:
        title = fallback_title

    chunks = build_chunks(body, line_offset=consumed, **kwargs)  # type: ignore[arg-type]
    return ParsedDocument(title=title, front_matter=metadata, body=body, chunks=chunks)
