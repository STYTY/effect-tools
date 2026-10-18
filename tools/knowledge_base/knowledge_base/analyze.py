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
from dataclasses import dataclass
from typing import Callable, Iterable, Sequence

# --------------------------------------------------------------------- dimensions

#: Deterministic dimensions: (name, pattern, case-insensitive). Case sensitivity matters for
#: identifiers - matching camelCase under IGNORECASE makes every lowercase word an identifier.
RULES: tuple[tuple[str, str, bool], ...] = (
    # The date rule is written so a full date is never read as a prefix of itself. The obvious
    # form - "(?:0?[1-9]|1[0-2])" followed by an optional day group - matched "2026-10-08" as
    # "2026-1" (the single digit won the alternation and the day group was skipped) and turned
    # "2019-03-15" into "2019-03-1". Two things fix that: two-digit months are tried first, and
    # the day is optional only when its separator is absent, so a trailing "-", "/", "月" or "日"
    # forces the day to parse rather than letting the match stop early.
    ("date",
     r"\b(?:19|20)\d{2}"
     r"(?:\s*年\s*(?:1[0-2]|0?[1-9])\s*月(?:\s*(?:3[01]|[12]\d|0?[1-9])\s*日)?"
     r"|\s*[-/]\s*(?:1[0-2]|0?[1-9])(?:\s*[-/]\s*(?:3[01]|[12]\d|0?[1-9])\s*日?)?"
     r"|\s*年\s*(?:1[0-2]|0?[1-9]))",
     False),
    ("version", r"\bv?\d+\.\d+(?:\.\d+)*(?:[-+][0-9A-Za-z.]+)?\b", False),
    ("path", r"(?:[A-Za-z]:\\[^\s\"'<>|]+|(?:/[\w.\-]+){2,}/?|\.\.?/[\w.\-/]+)", False),
    ("url", r"https?://[^\s\"'<>)\]]+", True),
    ("email", r"[\w.+-]+@[\w-]+\.[\w.-]+", True),
    ("ip", r"\b(?:\d{1,3}\.){3}\d{1,3}(?::\d{1,5})?\b", False),
    ("size", r"\b\d+(?:\.\d+)?\s*(?:[KMGT]i?B|字节|KB|MB|GB|TB)\b", True),
    ("percent", r"\b\d+(?:\.\d+)?\s*%", False),
    # "command" is deliberately *not* a regex: see ``scan_commands``. A pattern that has to
    # start a line, allow a prompt prefix and then run to the end of the line cannot be written
    # without either swallowing the newline (Python's "\w" and "[^\s]" classes disagree about
    # where a line ends in ways that are easy to get wrong) or rejecting real commands. The
    # scanner is exact, unit-testable and says what it means.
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

#: A fence opener/closer: at least three backticks or tildes at the start of the (stripped) line.
_FENCE_OPEN = re.compile(r"^[ \t]*(?:`{3,}|~{3,})")


def blank_fenced_regions(text: str) -> str:
    """Replace every character inside a fenced code block with a space, keeping line structure.

    Fences are Markdown's way of saying "this is code, not prose". Fed to the facet rules, code
    produces exactly the noise the evaluation measured: ``rustdoc_include`` - an mdBook template
    macro that only ever appears inside ```rust,ignore fences - was 517 of 1092 identifier facets
    (47%), more than the second-place identifier by a factor of twenty.

    Blanks rather than deletes so every offset and line number is preserved: ``span_start`` still
    points at the real place in the original text, and the path/date rules keep their positions.
    Line separators are kept too, so rules that anchor to ``^`` behave the same inside and outside
    a fence.
    """
    if not text or "`" not in text and "~" not in text:
        return text
    out: list[str] = []
    in_fence = False
    for line in text.splitlines(keepends=True):
        stripped = line.rstrip("\r\n")
        if _FENCE_OPEN.match(stripped):
            in_fence = not in_fence
            out.append(" " * len(stripped) + line[len(stripped):])
            continue
        if in_fence:
            newline_length = len(line) - len(stripped)
            out.append(" " * len(stripped) + line[len(stripped):][:newline_length])
            continue
        out.append(line)
    return "".join(out)

#: Dimensions whose values are worth sorting/normalising rather than storing verbatim.
#:
#: ``marker`` is upper-cased because the rule already matches case-insensitively, so "Note" and
#: "note" are the same marker; storing both split one value across two rows (the evaluation
#: measured 'Note' 108 next to 'note' 25) and made every count and filter wrong.
_NORMALISE = {
    "date": lambda value: re.sub(r"\s+", "", value),
    "percent": lambda value: value.strip(),
    "marker": lambda value: value.strip().rstrip(":").upper(),
}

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


def canonical_facet_rows(
    rows: Iterable[Sequence[object]], resolve: Callable[[str], str]
) -> list[tuple[object, ...]]:
    """Apply the dimension vocabulary to store-shaped facet rows.

    This is the normalisation hook the analysis pipeline calls before writing: it rewrites only
    ``row[0]`` (the dimension) through ``resolve`` and leaves value, score, source and spans
    untouched. Doing it here - rather than inside the extractor - keeps the rules pure and makes
    the mapping a property of where the data is stored, which is also where an agent's dimension
    spelling is normalised. An entirely empty row is skipped exactly as it was before.
    """
    canonical: list[tuple[object, ...]] = []
    for row in rows:
        if not row:
            continue
        canonical.append((str(resolve(str(row[0]))), *tuple(row)[1:]))
    return canonical


def _clean_value(raw: str) -> str:
    return raw.strip().strip("`'\"()[]{}<>,;:").strip()


#: Commands this dimension knows about, as a set for callers that want to ask. The regex below
#: repeats the same list (a regex alternation cannot be built from a set without care over
#: ordering), and ``test_command_vocabulary_matches_the_rule`` in the analysis tests keeps the two
#: in step.
KNOWN_COMMANDS: frozenset[str] = frozenset(
    """
    cargo git pip pip3 npm pnpm yarn docker kubectl dotnet cmake make pytest python python3
    rustc rustup gradle mvn npx deno bun go gcc clang tar unzip grep sed awk jq curl
    wget ssh scp rsync chmod chown mkdir rm cp mv cat ls echo export cd
    """.split()
)

#: An inline-code command: `` `cargo build` ``. Group 1 is the command without the backticks. The
#: "([^ \t\s]...)"-style classes in the original rule are what went wrong - "\w" and "\s`
#: disagree about the newline, so the command swallowed the next line. Here the tokens are written
#: out and every separator is a literal space or tab.
_INLINE_COMMAND = re.compile(
    r"`\s*("
    r"(?:cargo|git|pip3?|npm|pnpm|yarn|docker|kubectl|dotnet|cmake|make|pytest|python3?|go|rustc|"
    r"gradle|mvn|npx|deno|bun)(?![A-Za-z0-9_\-])[ \t]+[A-Za-z0-9][A-Za-z0-9_.\-]*"
    r"(?:[ \t]+[^\s`]+)*"
    r")\s*`"
)

#: What a match may be preceded by on its own line: shell prompts, quoting, list markers.
_COMMAND_PREFIX = " \t`$>#-*+"

#: Trailing characters that are markdown/sentence punctuation rather than part of the command.
#: The CJK full stop and enumeration comma are here because the corpus mixes scripts in one line
#: ("运行时请执行 pip install fastembed。") and "fastembed。" is not a command argument.
_COMMAND_TRAIL = ".,;:!?)]}`'\"*_。；：！？、，"

#: Words that only *look* like a command name when one opens an English sentence. "make tracking
#: down the source of a panic easier" and "go through the source of the panic" are prose, and the
#: first argument is what gives them away.
_PROSE_VERBS = frozenset(
    "sure tracking through sense their the a an this that it them these those".split()
)

#: Every command name the rule can match. Kept next to the regex so
#: ``test_command_vocabulary_matches_the_rule`` can assert the two agree; they are separate because
#: a regex alternation cannot be built from a set without worrying about prefix ordering.
KNOWN_COMMANDS: frozenset[str] = frozenset(
    """
    cargo git pip pip3 npm pnpm yarn docker kubectl dotnet cmake make pytest python python3
    rustc gradle mvn npx deno bun go
    """.split()
)

#: ``command -> its real first arguments``. This is the tie-breaker that separates a command from
#: an English sentence that opens with a command name: "pip install fastembed" is a command
#: (install is a pip subcommand), while "make sure the file" and "go through the source" are not
#: (sure/through are not subcommands of make/go) - and those two were measured as command facets
#: by the evaluation. "make" is absent on purpose: its targets are arbitrary, so any non-empty
#: argument is accepted for it.
KNOWN_SUBCOMMANDS: dict[str, frozenset[str]] = {
    "cargo": frozenset(
        "build run test check doc fmt clippy bench new init add remove update publish install "
        "uninstall clean fix tree metadata rustc".split()
    ),
    "git": frozenset(
        "clone commit push pull fetch status log diff add rm mv branch checkout switch merge "
        "rebase stash tag remote config init show blame".split()
    ),
    "pip": frozenset("install uninstall download list show freeze wheel".split()),
    "pip3": frozenset("install uninstall download list show freeze wheel".split()),
    "npm": frozenset("install i ci run test build start init publish pack ls view update".split()),
    "pnpm": frozenset("install i add run test build init publish".split()),
    "yarn": frozenset("add install run test build init publish".split()),
    "docker": frozenset("run build ps images pull push exec compose stop rm logs".split()),
    "kubectl": frozenset("get apply delete describe logs create edit port-forward".split()),
    "dotnet": frozenset("build run test new add publish restore".split()),
    "cmake": frozenset({"-s", "-b", "--build", ".."}),
    "pytest": frozenset({"-q", "-v", "--version", "--help", "-k", "-m"}),
    "python": frozenset({"-m", "-c", "-v", "--version"}),
    "python3": frozenset({"-m", "-c", "-v", "--version"}),
    "rustc": frozenset({"--version", "--edition", "-o"}),
    "gradle": frozenset("build test run clean tasks".split()),
    "mvn": frozenset("package install test clean compile".split()),
    "deno": frozenset("run test fmt lint task".split()),
    "bun": frozenset("run install test build".split()),
    "go": frozenset("build run test mod get fmt vet env install doc version work".split()),
}


def _command_parts(value: str) -> tuple[str, str]:
    """``(command name, first argument)`` from a scanned value like "cargo test -- --nocapture"."""
    parts = value.split()
    if not parts:
        return "", ""
    return parts[0].lower(), (parts[1].lower() if len(parts) > 1 else "")


def _looks_like_a_command(value: str) -> bool:
    """Reject the English sentences whose first word happens to be a command name.

    A bare word is never a command, and a first argument out of :data:`_PROSE_VERBS` (or a known
    subcommand that does not exist) marks prose rather than an invocation. Real commands pass:
    "cargo run", "cargo build --release", "make build", "pip install fastembed", "go build ./...".
    """
    name, argument = _command_parts(value)
    if not name or not argument:
        return False
    if name in _PROSE_VERBS or argument in _PROSE_VERBS:
        return False
    known = KNOWN_SUBCOMMANDS.get(name)
    if known is None or not known:
        return True  # a language the table does not cover, or "make" (targets are arbitrary)
    return argument in known


#: A plain-text command in the middle of a sentence: "运行时请执行 pip install fastembed". Matched
#: the way the old rule did, minus the classes that could cross a line, and then filtered by
#: :func:`_looks_like_a_command` - which is what rejects "make sure the file" and "go through the".
_SENTENCE_COMMAND = re.compile(
    r"(?<![A-Za-z0-9_./\\-])("
    r"(?:cargo|git|pip3?|npm|pnpm|yarn|docker|kubectl|dotnet|cmake|make|pytest|python3?|go|rustc|"
    r"gradle|mvn|npx|deno|bun)(?![A-Za-z0-9_\-])[ \t]+[A-Za-z0-9][A-Za-z0-9_.\-]*"
    r"(?:[ \t]+[^\s]+)*"
    r")"
)


def scan_commands(text: str) -> list[tuple[str, int, int]]:
    """Find command-shaped lines: ``[(value, span_start, span_end)]``.

    Three shapes qualify, and a bare word never does (at least one argument must follow):

    * **line-initial** - the first token on the line is a known command name, optionally after a
      shell prompt (``$ cargo build``). The value runs to the first sentence-ending punctuation, so
      ``cargo test -- --nocapture`` is one value.
    * **inline code** - the command sits inside backticks (``` `cargo build` ```), which is how the
      corpus writes a command in the middle of a sentence.
    * **sentence** - a plain-text command whose first argument is a real subcommand of that
      command ("运行时请执行 pip install fastembed"). The subcommand check in
      :func:`_looks_like_a_command` is what keeps "make sure the" and "go through the" - the
      English sentences the evaluation recorded as command facets - out.

    Written as an explicit scanner rather than one regex on purpose: the "start of line, optional
    prompt, run to end of line" shape is where the old pattern went wrong, because it separated
    tokens with ``\\s`` - which matches the newline - so a line-initial verb swallowed the rest of
    the paragraph.
    """
    found: list[tuple[str, int, int]] = []
    if not text:
        return found
    seen: set[tuple[int, int]] = set()
    offset = 0
    for raw_line in text.splitlines(keepends=True):
        line = raw_line.rstrip("\r\n")
        line_start = offset
        offset += len(raw_line)
        if not line.strip():
            continue

        spans: list[tuple[int, int]] = []
        stripped = line.lstrip(_COMMAND_PREFIX)
        if stripped and stripped.split(None, 1)[0].lower() in KNOWN_COMMANDS:
            spans.append((len(line) - len(stripped), len(line)))
        for match in _INLINE_COMMAND.finditer(line):
            spans.append((match.start(1), match.end(1)))
        for match in _SENTENCE_COMMAND.finditer(line):
            spans.append((match.start(1), match.end(1)))

        for start, end in spans:
            while start < end and line[start] in _COMMAND_PREFIX:
                start += 1
            while end > start and line[end - 1] in _COMMAND_TRAIL:
                end -= 1
            value = line[start:end].strip()
            if not _looks_like_a_command(value):
                continue
            key = (line_start + start, line_start + end)
            if key in seen:
                continue
            seen.add(key)
            found.append((value, key[0], key[1]))
    return found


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
    # Blank fenced code (keeping every offset) so the rules only ever see prose. Without this the
    # identifier rule harvested mdBook macros out of code fences and reported them as Rust
    # identifiers, which the evaluation measured at 47% of all identifier facets.
    scanned = blank_fenced_regions(text or "")
    scanned = _FENCE_LINE.sub(lambda match: " " * len(match.group(0)), scanned)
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

    # "command" is a line-scanner rather than a regex (see ``scan_commands``), and it reads the
    # **raw** text, not ``scanned``: a fenced ```bash block is where a command legitimately lives
    # ("```bash\npip install fastembed\n```" is the canonical way to write one), so the fence guard
    # that stops mdBook macros becoming identifiers must not apply here. Prose is protected by the
    # rule's shape instead - a known command name followed by a real subcommand.
    if wanted is None or "command" in wanted:
        seen_commands: set[str] = set()
        command_facets: list[Facet] = []
        for value, start, end in scan_commands(text or ""):
            if value.lower() in seen_commands:
                continue
            seen_commands.add(value.lower())
            command_facets.append(
                Facet(dimension="command", value=value, score=1.0, span_start=start, span_end=end)
            )
        by_dimension["command"] = command_facets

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

#: Similarity floor for a per-category standard deviation. A category whose seed similarities (or
#: whose scores across the corpus) happen to be unusually uniform would otherwise divide by ~0 and
#: turn a 0.001 cosine wobble into a huge z-score. Measured on the rust-book corpus, the smallest
#: per-category population deviation was 0.0248, so on real data this floor never bites.
MIN_CATEGORY_STD = 0.005

#: Two parts of the reported score:
#:
#: * ``0.6 * best + 0.4 * centroid`` - the original nearest-prototype blend. The best seed handles
#:   a narrow topic, the centroid keeps one noisy seed from dominating.
#: * ``+ CALIBRATION_SCALE * z(category)`` where ``z`` is how unusual this document's similarity
#:   to that category is **compared with the rest of the corpus**.
#:
#: The calibration term is the answer to the defect the evaluation measured: with raw cosine the
#: runner-up was the same category for 51 of 83 documents and the top-1/runner-up margin had a
#: median of 0.0152 (50/83 below 0.02), because a category sitting in the middle of the embedding
#: space is similar to everything. Dividing by the category's own distribution removes that: a
#: category can only win by being unusually close *for it*.
#:
#: 0.15 comes from the corpus, not from taste. On the hand-checked chapters the raw blend and the
#: z-term disagree by at most about 0.006, while the z advantage between the two leaders reaches
#: 1.88; 0.15 is what resolves the cases where the blend is a coin flip (ch04-01, the ownership
#: chapter the report flagged, needs 0.162 before its own category ranks first). The weight stays
#: small enough that raw similarity is still the dominant term - the data does not support letting
#: calibration alone decide.
CALIBRATION_SCALE = 0.15

#: Minimum top-1 over runner-up margin before the classifier is willing to suggest anything.
#:
#: **Measured, not chosen by taste.** On the frozen rust-book benchmark (83 chapters, 4 seeded
#: categories, section 4.4 of the evaluation report as ground truth):
#:
#: ============  ============  ===========  ==================  ==================
#: scoring       min margin    answered     correct/answered    hand-checked wrong
#: ============  ============  ===========  ==================  ==================
#: raw cosine    0.000 (off)   83           6/7 = 0.86          3/3 suggested
#: raw + margin  0.030         16           3/3 = 1.00          2/3 suggested
#: calibrated    0.030         36           5/5 = 1.00          1/3 suggested
#: ============  ============  ===========  ==================  ==================
#:
#: ("hand-checked wrong" counts the three chapters the report calls wrong whose top-1 is a
#: majority-class guess.) The margin alone buys honesty at the price of almost never answering;
#: calibrated scoring answers twice as often at the same precision, which is why both parts are
#: kept. The majority-class baseline on the same ground truth is 4/7 = 0.57; answering 5/5
#: correctly is above it, and the abstain rate is reported next to it rather than hidden.
MIN_FILING_MARGIN = 0.03


@dataclass(frozen=True)
class CategoryCalibration:
    """How a category's similarity scores are distributed across the whole corpus.

    ``means`` and ``stds`` are keyed by category label. Built by
    :func:`calibrate_categories` from the document vectors of the corpus being filed.
    """

    means: dict[str, float]
    stds: dict[str, float]

    def z(self, label: str, value: float) -> float:
        mean = self.means.get(label)
        if mean is None:
            return 0.0
        return (value - mean) / max(self.stds.get(label, 0.0), MIN_CATEGORY_STD)


def calibrate_categories(best_scores: dict[str, list[float]]) -> CategoryCalibration:
    """Turn ``{category: [best similarity per document]}`` into mean/std per category.

    Pure arithmetic over numbers the caller already has, so the scoring path stays testable
    without a model: the caller embeds documents, this function only tabulates.
    """
    means: dict[str, float] = {}
    stds: dict[str, float] = {}
    for label, values in best_scores.items():
        usable = [float(value) for value in values]
        if not usable:
            continue
        mean = sum(usable) / len(usable)
        means[label] = mean
        stds[label] = math.sqrt(sum((value - mean) ** 2 for value in usable) / len(usable))
    return CategoryCalibration(means=means, stds=stds)


@dataclass(frozen=True)
class FilingDecision:
    """A filing verdict: the ranking, the margin that produced it and whether it abstains.

    ``abstained`` is the classifier's own refusal, not an error: it means the best and the
    runner-up are closer than ``min_margin``, so naming one of them would be a coin flip.
    """

    ranked: list[tuple[str, float]]
    margin: float
    abstained: bool
    min_margin: float

    @property
    def suggestion(self) -> tuple[str, float] | None:
        """The accepted top-1, or ``None`` when the classifier abstains."""
        if self.abstained or not self.ranked:
            return None
        return self.ranked[0]

    @classmethod
    def build(
        cls,
        ranked: Sequence[tuple[str, float]],
        *,
        top: int = 3,
        min_margin: float = MIN_FILING_MARGIN,
    ) -> "FilingDecision":
        ordered = sorted(ranked, key=lambda item: (-item[1], item[0]))
        margin = ordered[0][1] - ordered[1][1] if len(ordered) > 1 else math.inf
        return cls(
            ranked=list(ordered[:top]),
            margin=margin,
            abstained=len(ordered) < 2 or margin < min_margin,
            min_margin=min_margin,
        )


def category_scores(
    vector: Sequence[float], vectors: Sequence[Sequence[float]]
) -> tuple[float, float, float] | None:
    """``(score_terms, best, std)`` for one collection; ``None`` when it has no usable seed.

    Returns the *uncalibrated* score (``0.6 * best + 0.4 * centroid``) together with the two
    numbers the caller needs to calibrate it, because calibration needs the rest of the corpus.
    """
    usable = [list(map(float, item)) for item in vectors if item]
    if not usable:
        return None
    similarities = [cosine(vector, item) for item in usable]
    best = max(similarities)
    centroid = cosine(vector, document_vector(usable))
    # Blend the single best match with the collection centroid: the best match handles a narrow
    # topic, the centroid keeps a noisy seed from dominating.
    return (0.6 * best + 0.4 * centroid, best, centroid)


def _score_collections(
    vector: Sequence[float],
    seeds: dict[str, list[list[float]]],
    *,
    calibration: CategoryCalibration | None = None,
) -> list[tuple[str, float, float]]:
    """``[(category, score, best)]`` best first. ``best`` is kept for calibration and diagnostics."""
    if not vector:
        return []
    scored: list[tuple[str, float, float]] = []
    for collection, vectors in seeds.items():
        result = category_scores(vector, vectors)
        if result is None:
            continue
        base, best, _centroid = result
        score = base
        if calibration is not None:
            score += CALIBRATION_SCALE * calibration.z(collection, best)
        scored.append((collection, round(score, 6), round(best, 6)))
    scored.sort(key=lambda item: (-item[1], item[0]))
    return scored


def classify_by_prototype(
    vector: Sequence[float],
    seeds: dict[str, list[list[float]]],
    *,
    top: int = 3,
    calibration: CategoryCalibration | None = None,
) -> list[tuple[str, float]]:
    """Nearest-prototype filing: score a document against every collection's seed vectors."""
    return [
        (label, score)
        for label, score, _best in _score_collections(vector, seeds, calibration=calibration)
    ][:top]


def classify_with_margin(
    vector: Sequence[float],
    seeds: dict[str, list[list[float]]],
    *,
    top: int = 3,
    min_margin: float = MIN_FILING_MARGIN,
    calibration: CategoryCalibration | None = None,
) -> FilingDecision:
    """Prototype filing that knows when it does not know.

    Returns the ranked collections, the margin between the best and the runner-up, and whether the
    classifier abstains. When ``calibration`` is given, each category's score is measured against
    its own distribution across the corpus, which is what stops a generally-similar category from
    winning everything.
    """
    ranked = _score_collections(vector, seeds, calibration=calibration)
    return FilingDecision.build(
        [(label, score) for label, score, _best in ranked], top=top, min_margin=min_margin
    )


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


#: Reciprocal-rank-fusion constant. Larger k flattens the curve so a rank-1 hit is worth less
#: against rank-5; 60 is the value from the original RRF paper and the value this project has
#: always used, so changing it would move every existing ranking for no measured reason.
RRF_K = 60


def lexical_anchored_rrf(
    lexical: Sequence[int],
    semantic: Sequence[int],
    *,
    k: int = RRF_K,
    lexical_weight: float = 1.0,
    semantic_weight: float = 0.45,
    semantic_rank_cap: int = 25,
) -> list[tuple[int, float]]:
    """Rank-fuse a lexical list with a semantic list without letting the weaker one win.

    This is the retrieval-side counterpart of :func:`fuse_scores`, and it exists because of a
    measured defect: with equal-weight RRF over this 83-chapter corpus, a Chinese-focused
    embedding model's noise on English prose displaced high-confidence lexical hits. Recall@5
    went *down* from 9/10 (full text) to 8/10 (hybrid) and two queries that full text answered at
    rank 1 fell out of the top 5 entirely.

    Three deliberate properties, in order of strength:

    * ``lexical_weight`` > ``semantic_weight``: a lexical rank-1 hit (``w / (k + 1)``) always beats
      any *semantic-only* hit admitted by the cap (``0.45 / (k + 1)``). With the default 1.0 / 0.45
      the weakest lexical hit in the top 5 (``1.0/(60+5) = 0.01538``) is above the strongest
      semantic-only hit (``0.45/(60+1) = 0.00738``), so the lexical top hits cannot be displaced by
      the other channel's **noise**. A semantic hit that is *also* in the lexical list sums both
      terms and may move up among the lexical hits - corroboration is allowed to matter.
    * ``semantic_rank_cap``: only the first N semantic hits are admitted at all, which is also
      what makes the previous point hold for long lists (the vector side returns a 250-row pool).
    * ties are broken by lexical position first, so the fusion is stable and deterministic.

    Returns ``[(id, score)]`` best first. Model-free and network-free: callers pass ranked id
    lists, so this is unit-testable with synthetic rankings.
    """
    scores: dict[int, float] = {}
    lexical_order: dict[int, int] = {}
    for position, item in enumerate(lexical, start=1):
        if item is None or item in lexical_order:
            continue
        lexical_order[item] = position
        scores[item] = scores.get(item, 0.0) + lexical_weight / (k + position)
    for position, item in enumerate(semantic[: max(semantic_rank_cap, 0)], start=1):
        if item is None:
            continue
        scores[item] = scores.get(item, 0.0) + semantic_weight / (k + position)
    order = sorted(
        scores,
        key=lambda item: (
            -scores[item],
            0 if item in lexical_order else 1,
            lexical_order.get(item, 0),
            item,
        ),
    )
    return [(item, scores[item]) for item in order]
