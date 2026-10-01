"""Facet extraction and automatic filing.

Two capabilities, both deliberately free of heavyweight dependencies:

* **extraction (B层)** - pull structured, multi-dimensional facts out of a chunk: dates,
  versions, paths, URLs, addresses, sizes, code identifiers, markers, issue references and
  semantic keyphrases. The deterministic dimensions are pure rules, so they are exact and free;
  keyphrases come from frequency scoring over CJK bigrams and latin words, optionally reranked
  by the embedding model when one is loaded.
* **filing (A层)** - decide which collections a document belongs to. Seeds (a handful of example
  snippets per collection) are embedded and compared by cosine similarity (a nearest-prototype
  classifier), and when a collection has enough examples a small numpy softmax head is trained
  on top of the embeddings. Nothing leaves the machine and nothing needs a GPU.

The classifier head is plain numpy on purpose: scikit-learn is not part of the runtime and
torch is far too large to ship for a logistic regression.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from typing import Iterable, Sequence

# --------------------------------------------------------------------- dimensions

#: Deterministic dimensions: (name, pattern, case-insensitive). Case sensitivity matters for
#: identifiers - matching camelCase under IGNORECASE makes every lowercase word an identifier.
RULES: tuple[tuple[str, str, bool], ...] = (
    ("date", r"\b(?:19|20)\d{2}\s*[-/年]\s*(?:0?[1-9]|1[0-2])\s*(?:[-/月]\s*(?:0?[1-9]|[12]\d|3[01])\s*日?)?", False),
    ("version", r"\bv?\d+\.\d+(?:\.\d+)*(?:[-+][0-9A-Za-z.]+)?\b", False),
    ("path", r"(?:[A-Za-z]:\\[^\s\"'<>|]+|(?:/[\w.\-]+){2,}/?|\.\.?/[\w.\-/]+)", False),
    ("url", r"https?://[^\s\"'<>)\]]+", True),
    ("email", r"[\w.+-]+@[\w-]+\.[\w.-]+", True),
    ("ip", r"\b(?:\d{1,3}\.){3}\d{1,3}(?::\d{1,5})?\b", False),
    ("size", r"\b\d+(?:\.\d+)?\s*(?:[KMGT]i?B|字节|KB|MB|GB|TB)\b", True),
    ("percent", r"\b\d+(?:\.\d+)?\s*%", False),
    # A command is one line: "\s+" here used to swallow the following line.
    ("command", r"(?:^|[\s`])(?:git|pip|npm|pnpm|python|pytest|cargo|go|docker|kubectl|yarn|dotnet|cmake|make)[ \t]+[a-z][\w\-]*(?:[ \t]+[\w\-./=:]+)*", True),
    ("marker", r"\b(?:TODO|FIXME|XXX|HACK|NOTE|WARNING|BUG)\b[::]?", True),
    ("issue", r"(?:#\d{1,6}\b|(?i:\b(?:issue|pr|pull request)\s*#?\d{1,6}\b))", True),
    # Requiring a digit keeps ordinary words like "defaced" out of the hash dimension.
    ("hash", r"\b(?=[0-9a-f]*\d)[0-9a-f]{8,40}\b", True),
    ("identifier", r"\b[a-z][a-z0-9]*(?:_[a-z0-9]+){1,4}\b|\b[a-z]+(?:[A-Z][a-z0-9]+){1,4}\b", False),
)

_COMPILED: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (name, re.compile(pattern, re.IGNORECASE if fold else 0 | re.MULTILINE))
    for name, pattern, fold in RULES
)

#: Lines that are pure Markdown machinery; blanked (not removed) so spans stay aligned.
_FENCE_LINE = re.compile(r"^[ \t]*(?:```|~~~).*$", re.MULTILINE)

#: Dimensions whose values are worth sorting/normalising rather than storing verbatim.
_NORMALISE = {"date": lambda value: re.sub(r"\s+", "", value), "percent": lambda value: value.strip()}

#: When two rules match overlapping text, the earlier dimension wins. Without this, a version
#: rule happily reports "10.0.0.5" (an address) and "90.4" (a file size), and the path rule
#: reports the tail of a URL.
_PRIORITY: tuple[str, ...] = (
    "url",
    "email",
    "ip",
    "size",
    "percent",
    "date",
    "path",
    "command",
    "hash",
    "issue",
    "marker",
    "version",
    "identifier",
)

#: Very common words that must never become a keyphrase.
STOPWORDS = frozenset(
    """
    的 了 和 与 及 或 是 在 有 为 对 从 到 被 把 而 也 就 都 还 又 很 更 最 这 那 你 我 他 她 它 我们 你们 他们
    一个 一些 这个 那个 可以 可能 需要 应该 已经 因为 所以 但是 如果 虽然 然后 以及 通过 使用 进行 提供
    支持 包括 例如 注意 由于 因此 目前 现在 同时 其中 以上 以下 关于 对于 根据 按照 一旦 否则 并且 或者
    the a an and or of to in on for with is are was were be been being this that these those it its as at by
    from into over under not no yes can could should would may might must do does did done have has had
    """.split()
)

_CJK = re.compile(r"[\u4e00-\u9fff]+")
_LATIN = re.compile(r"[A-Za-z][A-Za-z0-9+#\-]*(?:\.[A-Za-z0-9+#\-]+)*")
#: Matched against the *start* of a line. An earlier version anchored the pattern to the whole
#: line, so "# 增量同步设计" was never recognised as a heading and lost its topic boost.
_HEADING = re.compile(r"^\s{0,3}#{1,6}\s+(?P<title>.*\S)\s*$")
_LINE_PREFIX = re.compile(r"^\s*(?:[-*+]\s+|\d+[.)]\s+|>\s*)")
_FENCE = re.compile(r"^\s*(?:```|~~~)")


@dataclass(frozen=True)
class Facet:
    """One extracted fact about a chunk."""

    dimension: str
    value: str
    score: float = 1.0
    span_start: int = -1
    span_end: int = -1
    source: str = "rule"

    def as_row(self) -> tuple[str, str, float, str, int, int]:
        return (self.dimension, self.value, self.score, self.source, self.span_start, self.span_end)


def _clean_value(raw: str) -> str:
    return raw.strip().strip("`'\"()[]{}<>,;:").strip()


def extract_facets(
    text: str,
    *,
    max_per_dimension: int = 12,
    dimensions: Iterable[str] | None = None,
    rules: Sequence[tuple[str, re.Pattern[str]]] = _COMPILED,
) -> list[Facet]:
    """Pull deterministic facts out of ``text``.

    Values are deduplicated per dimension, keeping the first occurrence (and its span) so the UI
    can jump to where the fact came from. Overlapping matches are resolved by dimension
    priority, so a URL is not also reported as a path and an IP is not also a version.
    """
    wanted = set(dimensions) if dimensions else None
    # Blank fence markers (keeping every offset) so "```python" does not register "python" as a
    # command invocation.
    scanned = _FENCE_LINE.sub(lambda match: " " * len(match.group(0)), text or "")
    by_dimension: dict[str, list[Facet]] = {}
    for dimension, pattern in rules:
        if wanted is not None and dimension not in wanted:
            continue
        seen: set[str] = set()
        collected: list[Facet] = []
        for match in pattern.finditer(scanned):
            value = _clean_value(match.group(0))
            if not value:
                continue
            normalise = _NORMALISE.get(dimension)
            if normalise:
                value = normalise(value)
            key = value.lower()
            if key in seen:
                continue
            seen.add(key)
            collected.append(
                Facet(
                    dimension=dimension,
                    value=value,
                    score=1.0,
                    span_start=match.start(),
                    span_end=match.end(),
                )
            )
        by_dimension[dimension] = collected

    order = [name for name in _PRIORITY if name in by_dimension]
    order += [name for name in by_dimension if name not in _PRIORITY]
    accepted: list[Facet] = []
    taken: list[tuple[int, int]] = []

    def overlaps(start: int, end: int) -> bool:
        return any(not (end <= taken_start or start >= taken_end) for taken_start, taken_end in taken)

    for dimension in order:
        kept = 0
        for facet in by_dimension[dimension]:
            if kept >= max_per_dimension:
                break
            if overlaps(facet.span_start, facet.span_end):
                continue
            accepted.append(facet)
            taken.append((facet.span_start, facet.span_end))
            kept += 1
    accepted.sort(key=lambda facet: facet.span_start)
    return accepted


def keyphrases(text: str, *, limit: int = 8) -> list[str]:
    """Frequency-based keyphrases, CJK bigrams included.

    Chinese has no word delimiters and the runtime has no segmenter, so consecutive CJK runs are
    scored as overlapping bigrams (the same trick the full-text index uses); latin words are
    taken as they are. Phrases in headings are boosted because they name the topic.

    Every candidate carries its position, and selection refuses to take two candidates whose
    spans overlap. Without that, a run like "增量导入" also yields the crossing pairs "量导" and
    "导入" fragments, which are not words at all.
    """
    if not text:
        return []
    heading_spans: list[tuple[int, int]] = []
    body_spans: list[tuple[int, int]] = []
    in_fence = False
    offset = 0
    for line in text.splitlines(keepends=True):
        start, end = offset, offset + len(line)
        offset = end
        if _FENCE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue  # code is not prose: identifiers there are not topic words
        heading = _HEADING.match(line.rstrip("\n"))
        if heading:
            heading_spans.append((start, end))
            continue
        body_spans.append((start, end))

    def collect(spans: list[tuple[int, int]], weight: float) -> list[tuple[str, float, int, int]]:
        found: list[tuple[str, float, int, int]] = []
        for start, end in spans:
            segment = text[start:end]
            for match in _CJK.finditer(segment):
                run = match.group(0)
                if len(run) == 1:
                    found.append((run, weight, start + match.start(), start + match.end()))
                    continue
                for index in range(len(run) - 1):
                    position = start + match.start() + index
                    found.append((run[index : index + 2], weight, position, position + 2))
            for match in _LATIN.finditer(segment):
                found.append(
                    (match.group(0).lower(), weight, start + match.start(), start + match.end())
                )
        return found

    candidates = collect(body_spans, 1.0) + collect(heading_spans, 3.0)
    counts: dict[str, float] = {}
    spans_by_phrase: dict[str, list[tuple[int, int]]] = {}
    for phrase, weight, start, end in candidates:
        counts[phrase] = counts.get(phrase, 0.0) + weight
        spans_by_phrase.setdefault(phrase, []).append((start, end))

    scored = [
        (score * (1.0 + 0.12 * min(len(phrase), 8)), phrase)
        for phrase, score in counts.items()
        if phrase not in STOPWORDS and not phrase.isdigit() and len(phrase.strip()) >= 2
    ]
    scored.sort(key=lambda item: (-item[0], item[1]))

    chosen: list[str] = []
    taken: list[tuple[int, int]] = []
    for _score, phrase in scored:
        if any(phrase in existing for existing in chosen):
            continue
        spans = spans_by_phrase.get(phrase, [])[:20]
        free = any(
            not any(not (end <= taken_start or start >= taken_end) for taken_start, taken_end in taken)
            for start, end in spans
        )
        if not free:
            continue  # every occurrence crosses an already chosen phrase
        chosen.append(phrase)
        # Record *every* occurrence, not just the first: a heading and a body occurrence sit at
        # different offsets, and leaving one unrecorded lets a crossing bigram slip in there.
        taken.extend(spans)
        if len(chosen) >= limit:
            break
    return chosen


# ------------------------------------------------------------------ classification


def document_vector(vectors: Sequence[Sequence[float]]) -> list[float]:
    """Mean of the chunk vectors, L2-normalised - a cheap document embedding."""
    usable = [list(map(float, vector)) for vector in vectors if vector]
    if not usable:
        return []
    width = len(usable[0])
    total = [0.0] * width
    for vector in usable:
        if len(vector) != width:
            continue
        for index, value in enumerate(vector):
            total[index] += value
    count = len(usable)
    mean = [value / count for value in total]
    norm = math.sqrt(sum(value * value for value in mean))
    return [value / norm for value in mean] if norm else mean


def cosine(left: Sequence[float], right: Sequence[float]) -> float:
    if not left or not right or len(left) != len(right):
        return 0.0
    dot = sum(a * b for a, b in zip(left, right))
    left_norm = math.sqrt(sum(value * value for value in left))
    right_norm = math.sqrt(sum(value * value for value in right))
    if not left_norm or not right_norm:
        return 0.0
    return dot / (left_norm * right_norm)


def classify_by_prototype(
    vector: Sequence[float],
    seeds: dict[str, list[list[float]]],
    *,
    top: int = 3,
) -> list[tuple[str, float]]:
    """Nearest-prototype filing: score a document against every collection's seed vectors."""
    if not vector:
        return []
    scores: list[tuple[str, float]] = []
    for collection, vectors in seeds.items():
        usable = [item for item in vectors if item]
        if not usable:
            continue
        best = max(cosine(vector, item) for item in usable)
        mean = cosine(vector, document_vector(usable))
        # Blend the single best match with the collection centroid: the best match handles a
        # narrow topic, the centroid keeps a noisy seed from dominating.
        scores.append((collection, round(0.6 * best + 0.4 * mean, 6)))
    scores.sort(key=lambda item: (-item[1], item[0]))
    return scores[:top]


class SoftmaxHead:
    """A tiny multinomial logistic regression over embeddings, in numpy.

    This is the "few-shot" part of the design: a handful of labelled examples per collection is
    enough to learn a decision boundary, and it trains in milliseconds on a CPU. It exists
    instead of pulling in scikit-learn, which is not part of the shipped runtime.
    """

    def __init__(self, *, epochs: int = 300, learning_rate: float = 0.5, l2: float = 1e-3) -> None:
        self.epochs = epochs
        self.learning_rate = learning_rate
        self.l2 = l2
        self.labels: list[str] = []
        self.weights: list[list[float]] = []

    def fit(self, features: Sequence[Sequence[float]], labels: Sequence[str]) -> bool:
        import numpy as np

        pairs = [(vector, label) for vector, label in zip(features, labels) if len(vector)]
        if len(pairs) < 2 or len({label for _vector, label in pairs}) < 2:
            return False

        self.labels = sorted({label for _vector, label in pairs})
        index = {label: position for position, label in enumerate(self.labels)}
        matrix = np.asarray([vector for vector, _label in pairs], dtype=np.float64)
        # Normalise so the learning rate behaves the same regardless of the model's scale.
        norms = np.linalg.norm(matrix, axis=1, keepdims=True)
        matrix = matrix / np.where(norms == 0, 1.0, norms)
        targets = np.zeros((len(pairs), len(self.labels)))
        for row, (_vector, label) in enumerate(pairs):
            targets[row, index[label]] = 1.0

        weights = np.zeros((matrix.shape[1], len(self.labels)))
        for _epoch in range(self.epochs):
            logits = matrix @ weights
            logits -= logits.max(axis=1, keepdims=True)
            probabilities = np.exp(logits)
            probabilities /= probabilities.sum(axis=1, keepdims=True)
            gradient = matrix.T @ (probabilities - targets) / len(pairs) + self.l2 * weights
            weights -= self.learning_rate * gradient

        self.weights = weights.tolist()
        return True

    def predict(self, vector: Sequence[float]) -> list[tuple[str, float]]:
        if not self.weights or not self.labels or not vector:
            return []
        import numpy as np

        matrix = np.asarray(vector, dtype=np.float64)
        norm = float(np.linalg.norm(matrix)) or 1.0
        logits = (matrix / norm) @ np.asarray(self.weights, dtype=np.float64)
        logits -= logits.max()
        probabilities = np.exp(logits)
        probabilities /= probabilities.sum()
        scored = sorted(
            ((label, float(probability)) for label, probability in zip(self.labels, probabilities)),
            key=lambda item: -item[1],
        )
        return scored

    def to_json(self) -> str:
        return json.dumps({"labels": self.labels, "weights": self.weights})

    @classmethod
    def from_json(cls, payload: str) -> "SoftmaxHead":
        head = cls()
        try:
            data = json.loads(payload)
        except ValueError:
            return head
        head.labels = list(data.get("labels") or [])
        head.weights = [list(map(float, row)) for row in data.get("weights") or []]
        return head


# ------------------------------------------------------------------------ ranking


def fuse_scores(
    prototype: Sequence[tuple[str, float]],
    head: Sequence[tuple[str, float]],
    *,
    head_weight: float = 0.5,
) -> list[tuple[str, float]]:
    """Merge the nearest-prototype scores with the trained head's probabilities."""
    merged: dict[str, float] = {}
    for label, score in prototype:
        merged[label] = merged.get(label, 0.0) + (1.0 - head_weight) * score
    for label, score in head:
        merged[label] = merged.get(label, 0.0) + head_weight * score
    return sorted(merged.items(), key=lambda item: (-item[1], item[0]))
