"""Text helpers for CJK-aware indexing and highlighting.

Why this module exists
----------------------
SQLite's FTS5 ``unicode61`` tokenizer treats an unbroken run of Chinese characters as a
single token, so a query such as ``知识库`` matches nothing at all. The FTS5 ``trigram``
tokenizer fixes that but cannot match queries shorter than three characters
(``增量`` returns zero rows).

Both behaviours were measured on this project's SQLite (3.53.1). The approach used here
is to store an extra, derived column where every CJK run is expanded into overlapping
bigrams, indexed with ``unicode61``. A two character query then becomes the bigram
``增量``, a four character query becomes the phrase ``"知识 识库"``, and Latin words keep
their normal tokenization. This was verified to match 2, 3 and 4 character queries.
"""

from __future__ import annotations

import re
import unicodedata

# CJK ideographs plus Japanese kana and CJK compatibility ideographs. These are the
# scripts that unicode61 cannot split and that therefore need bigram expansion.
_CJK_RANGES = (
    (0x3040, 0x30FF),  # hiragana + katakana
    (0x3400, 0x4DBF),  # CJK extension A
    (0x4E00, 0x9FFF),  # CJK unified ideographs
    (0xF900, 0xFAFF),  # CJK compatibility ideographs
)

_WORD_RE = re.compile(r"[\w\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+", re.UNICODE)
_CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")


def is_cjk(char: str) -> bool:
    """Return True when the character needs bigram expansion."""
    code = ord(char)
    return any(low <= code <= high for low, high in _CJK_RANGES)


def normalize_text(text: str) -> str:
    """Normalise newlines and unicode form so that hashes are stable across platforms."""
    return unicodedata.normalize("NFC", text.replace("\r\n", "\n").replace("\r", "\n"))


def cjk_bigrams(run: str) -> list[str]:
    """Expand a CJK run into overlapping bigrams, keeping lone characters intact."""
    if len(run) <= 1:
        return [run]
    return [run[index : index + 2] for index in range(len(run) - 1)]


def to_grams(text: str) -> str:
    """Build the searchable text stored in the derived FTS column.

    CJK runs become space separated bigrams; Latin/digit runs are lowercased and kept
    whole so that normal word search and prefix queries keep working.
    """
    parts: list[str] = []
    for match in _WORD_RE.finditer(text):
        token = match.group(0)
        if is_cjk(token[0]):
            parts.extend(cjk_bigrams(token))
        else:
            parts.append(token.lower())
    return " ".join(parts)


def split_query(query: str) -> tuple[list[str], list[str]]:
    """Split a user query into (cjk_runs, latin_words) preserving order within each."""
    cjk_runs: list[str] = []
    latin_words: list[str] = []
    for match in _WORD_RE.finditer(query):
        token = match.group(0)
        if is_cjk(token[0]):
            cjk_runs.append(token)
        else:
            latin_words.append(token.lower())
    return cjk_runs, latin_words


def fts_query(query: str) -> str:
    """Translate a user query into a strict FTS5 MATCH expression.

    CJK runs become quoted bigram phrases (adjacent tokens must appear in order), Latin
    words become quoted tokens so that FTS5 operators typed by the user are inert.
    Returns an empty string when the query holds nothing searchable.
    """
    cjk_runs, latin_words = split_query(query)
    clauses: list[str] = []
    for run in cjk_runs:
        gram = " ".join(cjk_bigrams(run))
        clauses.append(f'"{gram}"')
    for word in latin_words:
        clauses.append(f'"{word}"')
    return " AND ".join(clauses)


def fts_query_loose(query: str) -> str:
    """A recall-oriented variant of :func:`fts_query`.

    Used as a second attempt when the strict expression finds nothing. Every bigram and
    every Latin word becomes an alternative, so a compound query such as ``向量检索`` still
    surfaces chunks that talk about ``向量索引`` or ``混合检索``. bm25 then ranks chunks that
    match more of the query higher, so precision is not lost, only traded down.
    """
    cjk_runs, latin_words = split_query(query)
    terms: list[str] = []
    for run in cjk_runs:
        terms.extend(cjk_bigrams(run))
    terms.extend(latin_words)
    return " OR ".join(f'"{term}"' for term in dict.fromkeys(terms) if term)


def search_terms(query: str) -> list[str]:
    """Literal strings used for highlighting hits in the original text."""
    cjk_runs, latin_words = split_query(query)
    terms = [run for run in cjk_runs if run]
    terms.extend(word for word in latin_words if word)
    # Longest first so that overlapping terms highlight the widest span.
    return sorted(dict.fromkeys(terms), key=len, reverse=True)


def highlight_spans(text: str, terms: list[str], *, limit: int = 40) -> list[tuple[int, int]]:
    """Find non-overlapping (start, end) spans of ``terms`` in ``text``.

    Highlighting is done here rather than with FTS5's ``snippet()`` because that function
    would return the bigram-expanded column, not the readable original text.
    """
    if not terms:
        return []
    lowered = text.lower()
    spans: list[tuple[int, int]] = []
    for term in terms:
        needle = term.lower()
        start = 0
        while len(spans) < limit:
            index = lowered.find(needle, start)
            if index < 0:
                break
            end = index + len(needle)
            if not any(index < s_end and s_start < end for s_start, s_end in spans):
                spans.append((index, end))
            start = index + 1
    spans.sort()
    return spans


def snippet(text: str, terms: list[str], *, width: int = 220) -> str:
    """Return a single readable excerpt around the first hit of ``terms``."""
    spans = highlight_spans(text, terms, limit=1)
    if not spans:
        cleaned = " ".join(text.split())
        return cleaned[:width]
    start, end = spans[0]
    left = max(0, start - width // 3)
    right = min(len(text), end + width)
    excerpt = " ".join(text[left:right].split())
    prefix = "..." if left > 0 else ""
    suffix = "..." if right < len(text) else ""
    return f"{prefix}{excerpt}{suffix}"
