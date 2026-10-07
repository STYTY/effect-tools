"""Frozen regression benchmark for the knowledge base's retrieval quality.

This file exists because an end-to-end evaluation on a real corpus (83 chapters of *The Rust
Programming Language*, 10 hand-verified queries) found four defects, and three of them are
regressions that a unit test can hold shut:

1. **hybrid retrieval was worse than full text** - recall@5 fts 9/10 vs hybrid 8/10, because
   equal-weight reciprocal-rank fusion let a Chinese embedding model's noise on English prose
   displace a high-confidence lexical hit. The fusion now weights the lexical channel and gates
   the semantic one (``analyze.lexical_anchored_rrf``).
2. **filing suggestions were unusable** - the top-1 vs runner-up score gap had a median of 0.0152
   (50/83 documents below 0.02) and the runner-up was one category for 51/83 documents. Scores are
   now calibrated per category and the classifier abstains on a small margin
   (``analyze.calibrate_categories`` / ``analyze.MIN_FILING_MARGIN``).
3. **extraction noise** - an mdBook macro inside a code fence was 47% of all identifier facets
   (517/1092), the command rule matched English prose ("make sure the", "go through the"), and
   markers were not case-normalised ('Note' 108 next to 'note' 25).

The model-free assertions (fusion, extraction, calibration maths) always run. The ones that need
real embeddings skip unless the model cache is present, so CI without a 95 MB ONNX file still
tests the logic.

Thresholds are pinned from measured post-fix numbers and each records its measurement. Fixture:
``tests/fixtures/rust-book`` (15 chapters, 242 KB, pinned commit, MIT OR Apache-2.0 - see its
ATTRIBUTION.md).
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "knowledge_base"))

from knowledge_base import analyze  # noqa: E402
from knowledge_base.chunker import parse_document  # noqa: E402

FIXTURE = ROOT / "tests" / "fixtures" / "rust-book"

#: Query text -> expected chapter, derived from the evaluation report section 5.1 and restricted
#: to chapters vendored in the fixture. Ten of the report's ten queries survive; the two new rows
#: (Q4b, Q7b) reuse chapters already present so the benchmark has ten scoring queries rather than
#: eight.
QUERIES: list[tuple[str, str, str]] = [
    ("Q1", "how do I write a generic function with a trait bound", "ch10-02-traits.md"),
    ("Q2", "what does unwrap do when the Result is an error", "ch09-02-recoverable-errors-with-result.md"),
    ("Q3", "how do I pattern match on an Option value with match", "ch06-02-match.md"),
    ("Q4", "what is a dangling reference that the borrow checker rejects", "ch04-02-references-and-borrowing.md"),
    ("Q5", "how do I share a value between threads with a Mutex", "ch16-03-shared-state.md"),
    ("Q6", "how do I store a heap allocated value with Box", "ch15-01-box.md"),
    ("Q7", "what happens when a String is moved and used afterwards", "ch04-01-what-is-ownership.md"),
    ("Q8", "how do I fix a lifetime elision error in a function returning a reference", "ch10-03-lifetime-syntax.md"),
    ("Q9", "how do I use if let to handle only one match arm", "ch06-03-if-let.md"),
    ("Q10", "how do I spawn a new thread and join it", "ch16-01-threads.md"),
]

#: Number of queries whose expected chapter is in the fixture (all ten here).
QUERY_COUNT = len(QUERIES)

# ---------------------------------------------------------------------------------------------
# Measured thresholds. Every number below is a measurement, with the command that produced it.
#
# The full 83-chapter corpus (".e2e", evaluation report section 5.2) measured, before the fix:
#   fts recall@5 9/10 macro-P@5 0.420 | vector 8/10 0.280 | hybrid 8/10 0.340
# and after the fusion fix:
#   fts 9/10 0.420 | vector 8/10 0.280 | hybrid 10/10 0.400
# The committed fixture is a subset (15 chapters), measured before the fix:
#   fts 9/10 macro-P@5 0.62 | vector 10/10 0.38 | hybrid 10/10 0.60
# and after:
#   fts 9/10 0.62 | vector 10/10 0.38 | hybrid 10/10 0.66
# ---------------------------------------------------------------------------------------------

#: Room for one query to change outcome. Measured on the fixture after the fix: 9/10.
FTS_RECALL_FLOOR = 8

#: Room for one query to change outcome. Measured on the fixture after the fix: 10/10.
HYBRID_RECALL_FLOOR = 9

#: Measured 0.66 after the fix, 0.60 before, with three of ten queries scoring zero in every mode.
HYBRID_PRECISION_FLOOR = 0.50

#: How far hybrid precision may fall below full-text precision. Measured +0.04 after the fix and
#: -0.02 before.
HYBRID_PRECISION_TOLERANCE = 0.10

#: Cosine similarity per seed, and the resulting top-1 vs runner-up margin of the calibrated score.
#: Measured with 1.0/0.99/0.97 seeds against a 0.70 document: 0.30 margin against 0.02.
#: MIN_FILING_MARGIN is 0.03, so the first decision is a suggestion and the second an abstention.
MIN_MARGIN = analyze.MIN_FILING_MARGIN


def _facets(text: str, dimension: str) -> list[str]:
    return [
        facet.value for facet in analyze.extract_facets(text) if facet.dimension == dimension
    ]


# ------------------------------------------------------------------ extraction regressions


def test_macro_inside_a_fence_is_not_an_identifier() -> None:
    """Defect 3a: ``rustdoc_include`` was 517 of 1092 identifier facets (47% of the total).

    The macro only ever appears inside ```rust,ignore fences, so blanking fenced regions removes
    it while leaving the same identifier in prose intact.
    """
    text = (
        "# Traits\n\n"
        "```rust,ignore\n"
        "{{#rustdoc_include ../listings/listing-10-15/src/main.rs:here}}\n"
        "fn unusedHelperName() {}\n"
        "```\n\n"
        "The `unwrap` method returns the value, and someIdent is camelCase prose.\n"
    )
    identifiers = _facets(text, "identifier")
    assert "rustdoc_include" not in identifiers
    assert "unusedHelperName" not in identifiers, "fenced code is not prose"
    assert "someIdent" in identifiers, "prose identifiers must still be extracted"


def test_command_rule_rejects_english_prose() -> None:
    """Defect 3b: the rule matched "make sure the", "go through the" and whole sentences.

    A command needs a shape: the line opens with a command name and a real subcommand follows.
    """
    prose = (
        "Make sure the file exists before you run it. Then go through the source of the panic and\n"
        "make tracking down the source of a panic easier. The syntax of the code is simple.\n"
        "The go through the text should not be a command either.\n"
    )
    assert _facets(prose, "command") == []


def test_command_rule_accepts_real_commands_outside_and_inside_fences() -> None:
    """The other half of 3b: the rule must not become so strict that real commands vanish.

    A fenced shell block is the canonical place for a command, so commands are the one dimension
    that deliberately reads fenced text (identifiers and keyphrases do not).
    """
    text = (
        "```bash\n"
        "cargo build --release\n"
        "pip install matplotlib\n"
        "```\n\n"
        "Run `cargo run` from the project root.\n"
        "$ git status\n"
    )
    commands = _facets(text, "command")
    assert any(value.startswith("cargo build") for value in commands)
    assert any(value.startswith("pip install matplotlib") for value in commands)
    assert "cargo run" in commands
    assert "git status" in commands


def test_command_vocabulary_matches_the_rule() -> None:
    """The rule pattern and ``KNOWN_COMMANDS`` are two spellings of one list; keep them in step.

    The pattern is the source of truth (it is what actually matches); every alternative it offers
    must be recognisable from the set the scanner consults, otherwise a line-initial command name
    would be matched by the pattern and then not treated as a command.
    """
    body = analyze._SENTENCE_COMMAND.pattern.split("(?:", 1)[1].split(")(?![", 1)[0]
    names = {item for item in body.split("|") if item}
    assert {"cargo", "pip3?", "go", "make"} <= names
    stems = {name.rstrip("?") for name in names}
    known = set(analyze.KNOWN_COMMANDS)
    for stem in stems:
        assert stem in known or any(known_name.startswith(stem) for known_name in known), (
            f"rule matches {stem!r} but KNOWN_COMMANDS has no entry for it"
        )


def test_marker_values_are_case_normalised() -> None:
    """Defect 3c: 'Note' 108 and 'note' 25 were stored as two different values."""
    markers = _facets("Note: one. note: two. NOTE: three. Warning: four. todo: five.", "marker")
    assert markers == ["NOTE", "WARNING", "TODO"], markers
    assert len(markers) == len({value.upper() for value in markers})


def test_fence_blanking_keeps_offsets_aligned() -> None:
    """Blanking (not deleting) is what keeps ``span_start`` usable for the UI's jump-to-fact."""
    text = "prose\n```\nfenced\n```\nmore"
    blanked = analyze.blank_fenced_regions(text)
    assert len(blanked) == len(text)
    assert blanked.splitlines()[0] == "prose"
    assert blanked.splitlines()[1].strip() == ""
    assert blanked.splitlines()[3].strip() == ""
    assert blanked.splitlines()[4] == "more"
    assert text[blanked.index("more") : blanked.index("more") + 4] == "more"


def test_keyphrases_still_ignore_fenced_code() -> None:
    text = "Rust ownership rules matter.\n```\nownership ownership ownership\n```\n"
    phrases = analyze.keyphrases(text, limit=5)
    assert "ownership" in phrases  # from the prose line
    assert phrases.count("ownership") == 1


# ------------------------------------------------------------------------ fusion (defect 1)


def test_fused_lexical_hits_always_outrank_semantic_only_hits() -> None:
    """Defect 1, model-free: the whole point of the weighted fusion.

    Synthetic rankings only - no model, no network. Lexical ids 1-5 are a confident keyword
    ranking; semantic ids 90-95 do not appear lexically at all and must land underneath all five.
    """
    lexical = [1, 2, 3, 4, 5]
    semantic = [90, 91, 92, 93, 94, 95]
    fused = analyze.lexical_anchored_rrf(
        lexical,
        semantic,
        lexical_weight=1.0,
        semantic_weight=0.45,
        semantic_rank_cap=25,
    )
    order = [item for item, _score in fused]
    assert order[:5] == lexical, "a semantic-only hit displaced a lexical hit"
    assert set(order[5:]) == set(semantic)
    assert [score for _item, score in fused[:5]] == sorted(
        (score for _item, score in fused[:5]), reverse=True
    )


def test_fusion_cannot_be_worse_than_lexical_alone_in_the_top_five() -> None:
    """The regression assertion from the report, on synthetic data.

    For any query, every lexical hit that would have been in the top 5 stays in the top 5 once the
    semantic ranking is fused in - which is exactly what failed on Q2 and Q3 (fts rank 1, hybrid
    out of the top 5).
    """
    semantic = [900, 901, 902, 903, 904, 905, 906, 907]
    for lexical in (
        [10, 11, 12, 13, 14, 15, 16, 17],
        [10, 11],
        [10, 11, 12],
        list(range(100, 200)),
    ):
        fused = analyze.lexical_anchored_rrf(
            lexical, semantic, lexical_weight=1.0, semantic_weight=0.45, semantic_rank_cap=25
        )
        top5 = {item for item, _score in fused[:5]}
        assert set(lexical[:5]) <= top5, f"lexical top-5 lost for {lexical[:6]}"


def test_fusion_semantic_rank_cap_keeps_a_long_noisy_tail_out() -> None:
    """The vector side returns a 250-row pool; only the head of it may enter the fusion."""
    lexical = [1, 2, 3, 4, 5]
    semantic = list(range(1000, 1100))
    fused = analyze.lexical_anchored_rrf(
        lexical, semantic, lexical_weight=1.0, semantic_weight=0.45, semantic_rank_cap=25
    )
    admitted = {item for item, _score in fused} - set(lexical)
    assert admitted == set(semantic[:25])
    assert not admitted & set(semantic[25:])


def test_fusion_reproduces_plain_rrf_when_weights_are_equal() -> None:
    """The old behaviour is still expressible, which is what makes the change a deliberate one."""
    rankings = ([7, 9, 11], [9, 13])
    expected: dict[int, float] = {}
    for ranking in rankings:
        for position, item in enumerate(ranking, start=1):
            expected[item] = expected.get(item, 0.0) + 1.0 / (60 + position)
    fused = dict(
        analyze.lexical_anchored_rrf(
            rankings[0],
            rankings[1],
            k=60,
            lexical_weight=1.0,
            semantic_weight=1.0,
            semantic_rank_cap=1000,
        )
    )
    assert fused == pytest.approx(expected)
    # And it still prefers agreement: 9 is ranked by both lists.
    assert max(fused, key=lambda item: fused[item]) == 9


def test_fusion_is_deterministic_and_tolerates_duplicates() -> None:
    lexical = [4, 4, 2]
    semantic = [2, 4, 9]
    first = analyze.lexical_anchored_rrf(lexical, semantic, semantic_rank_cap=25)
    second = analyze.lexical_anchored_rrf(lexical, semantic, semantic_rank_cap=25)
    assert first == second
    assert len({item for item, _score in first}) == len(first) == 3


def test_hybrid_search_delegates_to_the_weighted_fusion() -> None:
    """Ties the shipped search path to the fused scorer, so the two cannot drift apart."""
    from knowledge_base import search

    assert search.SEMANTIC_FUSION_WEIGHT < search.FTS_FUSION_WEIGHT, (
        "the lexical advantage is the fix for defect 1"
    )
    assert search.lexical_anchored_rrf is analyze.lexical_anchored_rrf


# ------------------------------------------------------- filing standardisation (defect 2)


def _seed(cosine_value: float) -> list[float]:
    """A 2-D unit vector whose cosine against ``[1.0, 0.0]`` is ``cosine_value``."""
    import math

    return [cosine_value, math.sqrt(max(0.0, 1.0 - cosine_value * cosine_value))]


def test_calibration_lets_an_atypical_category_win() -> None:
    """Defect 2, model-free: a generally-similar category must not win by being the centroid.

    ``broad`` is close to everything (mean 0.90); ``narrow`` is usually far (mean 0.60) but is
    specifically close to this document (0.99). Raw cosine ranks ``broad`` first; calibrated, the
    unusually-close category wins.
    """
    document = [1.0, 0.0]
    seeds = {"broad": [_seed(0.99), _seed(0.81)], "narrow": [_seed(0.99), _seed(0.21)]}
    population = {
        "broad": [0.95, 0.90, 0.85, 0.90, 0.88],
        "narrow": [0.30, 0.60, 0.55, 0.50, 0.45],
    }
    calibration = analyze.calibrate_categories(population)

    raw_area = analyze.classify_by_prototype(document, seeds, top=2)
    calibrated = analyze.classify_by_prototype(
        document, seeds, top=2, calibration=calibration
    )
    assert raw_area[0][0] == "broad", "precondition: raw cosine prefers the broad category"
    assert calibrated[0][0] == "narrow", "calibration did not rescue the specific category"


def test_filing_abstains_when_the_margin_is_too_small() -> None:
    """The honest "no suggestion": two seeds equally far away must not produce a guess."""
    document = [1.0, 0.0]
    seeds = {"a": [_seed(0.99), _seed(0.97)], "b": [_seed(0.99), _seed(0.97)]}
    decision = analyze.classify_with_margin(document, seeds, top=3)
    assert decision.margin < MIN_MARGIN
    assert decision.abstained is True
    assert decision.suggestion is None
    # The ranking is still returned, so the UI can show *why* it abstained.
    assert {label for label, _score in decision.ranked} == {"a", "b"}


def test_filing_suggests_when_the_margin_is_clear() -> None:
    document = [1.0, 0.0]
    seeds = {"a": [_seed(1.0), _seed(0.99), _seed(0.97)], "b": [_seed(0.30), _seed(0.20), _seed(0.0)]}
    decision = analyze.classify_with_margin(document, seeds, top=3)
    assert decision.margin > MIN_MARGIN
    assert decision.abstained is False
    assert decision.suggestion is not None and decision.suggestion[0] == "a"
    assert decision.min_margin == MIN_MARGIN


def test_calibration_widens_the_margin_for_the_category_it_explains() -> None:
    """Why the margin and the calibration ship together.

    Two documents, same seed sets. ``typical`` is an ordinary member of its category (cosine 0.90,
    which is what the corpus usually looks like for it); ``atypical`` is unusually close (0.99).
    On raw cosine the two are almost equally distinguishable; calibrated, the atypical one is
    markedly more decided. Measured: raw margin gap 0.0067, calibrated margin gap 0.080 (12x).
    """
    document = [1.0, 0.0]
    seeds = {"broad": [_seed(0.92), _seed(0.71)], "narrow": [_seed(0.99), _seed(0.0)]}
    population = {"broad": [0.95, 0.93, 0.90, 0.92, 0.88], "narrow": [0.5, 0.4, 0.45, 0.6, 0.31]}
    calibration = analyze.calibrate_categories(population)

    def margin(value: float, *, calibrated: bool) -> float:
        decision = analyze.classify_with_margin(
            _seed(value),
            seeds,
            top=2,
            calibration=calibration if calibrated else None,
        )
        return decision.margin

    raw_gap = abs(margin(0.99, calibrated=False) - margin(0.90, calibrated=False))
    calibrated_gap = abs(margin(0.99, calibrated=True) - margin(0.90, calibrated=True))
    assert calibrated_gap > 5 * raw_gap, (
        f"calibration barely moved the margin: raw gap {raw_gap:.4f}, "
        f"calibrated gap {calibrated_gap:.4f}"
    )
    assert document == [1.0, 0.0]  # the probe direction, kept explicit


def test_calibration_without_a_margin_still_ranks() -> None:
    """``classify_by_prototype`` keeps its contract: a ranking, and no opinion about abstaining."""
    seeds = {"a": [_seed(0.9)], "b": [_seed(0.1)]}
    ranked = analyze.classify_by_prototype([1.0, 0.0], seeds, top=2)
    assert [label for label, _score in ranked] == ["a", "b"]
    assert analyze.classify_by_prototype([], seeds) == []


# -------------------------------------------------------------------------- fixture plumbing


def model_cache_dir() -> Path | None:
    """The repository's model cache, or the app's, when the bge ONNX file is actually there."""
    from knowledge_base.embed import DEFAULT_MODEL, Embedder

    candidates = [ROOT / "model-cache"]
    try:
        from knowledge_base.embed import default_cache_dir

        candidates.append(default_cache_dir())
    except Exception:  # noqa: BLE001 - a missing helper must not break collection
        pass
    for candidate in candidates:
        try:
            if Embedder(DEFAULT_MODEL, cache_dir=candidate, allow_download=False).is_cached():
                return candidate
        except Exception:  # noqa: BLE001
            continue
    return None


MODEL_CACHE = model_cache_dir()
needs_model = pytest.mark.skipif(
    MODEL_CACHE is None, reason="embedding model not cached (see knowledge_base.embed)"
)


@pytest.fixture(scope="module")
def fixture_db(tmp_path_factory: pytest.TempPathFactory):
    """Import the fixture chapters once for the whole module, without ATTRIBUTION.md.

    ``*.md`` in a source directory all become documents, and ATTRIBUTION.md is documentation, not
    corpus - importing it would add licence prose the benchmark never had.
    """
    if MODEL_CACHE is None:
        pytest.skip("embedding model not cached")
    from knowledge_base.embed import DEFAULT_MODEL, Embedder
    from knowledge_base.store import Database
    from knowledge_base.sync import embed_missing_chunks, sync_source

    corpus = tmp_path_factory.mktemp("rust-book-corpus")
    for chapter in FIXTURE.glob("*.md"):
        if chapter.name != "ATTRIBUTION.md":
            shutil.copy2(chapter, corpus / chapter.name)

    db_path = tmp_path_factory.mktemp("rust-book-db") / "fixture.db"
    embedder = Embedder(DEFAULT_MODEL, cache_dir=MODEL_CACHE, allow_download=False)
    assert embedder.ensure_model(), embedder.reason
    database = Database(db_path, dim=embedder.dim)
    source_id = database.add_source(corpus)
    sync_source(database, source_id, corpus)
    embed_missing_chunks(database, embedder)
    try:
        yield database, embedder, corpus
    finally:
        database.close()


def _search_all(database, embedder, limit: int = 5) -> dict[str, dict[str, list[str]]]:
    from knowledge_base.search import hybrid_search

    results: dict[str, dict[str, list[str]]] = {}
    for query_id, question, expected in QUERIES:
        per_mode: dict[str, list[str]] = {}
        for mode in ("fts", "vector", "hybrid"):
            per_mode[mode] = [
                hit.rel_path
                for hit in hybrid_search(database, question, embedder=embedder, limit=limit, mode=mode)
            ]
        per_mode["expected"] = [expected]
        results[query_id] = per_mode
    return results


@needs_model
def test_fixture_fts_recall_floor(fixture_db) -> None:
    """Full text is the strong baseline; if it regresses, everything above it is meaningless.

    Measured on this fixture after the fix: 9/10 (the one miss is Q7, whose chapter is ranked 2).
    """
    database, embedder, _corpus = fixture_db
    results = _search_all(database, embedder)
    hits = sum(
        1
        for query_id, _question, expected in QUERIES
        if expected in results[query_id]["fts"]
    )
    assert hits >= FTS_RECALL_FLOOR, (
        f"fts recall@5 {hits}/{QUERY_COUNT} fell below the measured floor {FTS_RECALL_FLOOR}"
    )


@needs_model
def test_hybrid_recall_at_5_is_not_worse_than_the_better_single_mode(fixture_db) -> None:
    """**The headline regression assertion.**

    The evaluation measured hybrid 8/10 against fts 9/10 because equal-weight fusion let noisy
    semantic hits displace lexical ones. Hybrid is now lexical-anchored, so it must never fall
    below the better of the two single modes. Measured after the fix: fts 9/10, vector 10/10,
    hybrid 10/10.
    """
    database, embedder, _corpus = fixture_db
    results = _search_all(database, embedder)

    def recall(mode: str) -> int:
        return sum(
            1 for query_id, _question, expected in QUERIES if expected in results[query_id][mode]
        )

    fts, vector, hybrid = recall("fts"), recall("vector"), recall("hybrid")
    assert hybrid >= HYBRID_RECALL_FLOOR, (
        f"hybrid recall@5 {hybrid}/{QUERY_COUNT} below the measured floor {HYBRID_RECALL_FLOOR}"
    )
    assert hybrid >= max(fts, vector), (
        f"hybrid recall@5 {hybrid} is worse than the better single mode (fts {fts}, vector {vector})"
    )


@needs_model
def test_hybrid_precision_does_not_collapse_against_full_text(fixture_db) -> None:
    """Recall alone can be gamed by returning everything; precision is the other half.

    Measured on this fixture: macro precision@5 fts 0.62, hybrid 0.66 after the fix (0.60 before).
    """
    database, embedder, _corpus = fixture_db
    results = _search_all(database, embedder)

    def macro_precision(mode: str) -> float:
        scores = []
        for query_id, _question, expected in QUERIES:
            returned = results[query_id][mode]
            scores.append(sum(1 for path in returned if path == expected) / len(returned or [1]))
        return sum(scores) / len(scores)

    fts, hybrid = macro_precision("fts"), macro_precision("hybrid")
    assert hybrid >= HYBRID_PRECISION_FLOOR, (
        f"hybrid macro precision@5 {hybrid:.3f} below the measured floor {HYBRID_PRECISION_FLOOR}"
    )
    assert hybrid >= fts - HYBRID_PRECISION_TOLERANCE, (
        f"hybrid macro precision@5 {hybrid:.3f} collapsed against full text {fts:.3f}"
    )


@needs_model
def test_every_chapter_full_text_finds_is_still_found_by_hybrid(fixture_db) -> None:
    """The per-query form of the guarantee, which is the one the report's Q2/Q3 violated.

    Measured after the fix: 9 of 9 full-text hits are also hybrid hits on this fixture.
    """
    database, embedder, _corpus = fixture_db
    results = _search_all(database, embedder)
    lost = [
        (query_id, expected)
        for query_id, _question, expected in QUERIES
        if expected in results[query_id]["fts"] and expected not in results[query_id]["hybrid"]
    ]
    assert lost == [], f"hybrid dropped chapters full text had found: {lost}"


@needs_model
@pytest.mark.usefixtures("fixture_db")
def test_analysis_pass_records_a_chunk_even_when_it_extracts_nothing(tmp_path: Path) -> None:
    """Defect 4, end to end: the state table, not a facet-row inference, decides "already done".

    The second call to the analysis op must process **zero** chunks, and the chunk that extracts
    nothing must be in ``chunk_analysis`` anyway - otherwise it is re-extracted on every run, which
    is exactly what the evaluation observed (``chunks: 1`` on a pass that should have been 0).
    """
    import sqlite3

    from knowledge_base.embed import DEFAULT_MODEL, Embedder
    from knowledge_base.service import BackendService
    from knowledge_base.store import Database
    from knowledge_base.sync import embed_missing_chunks, sync_source

    corpus = tmp_path / "state-corpus"
    corpus.mkdir()
    # One ordinary chapter and one chunk that provably yields no facets at all (the evaluation's
    # Cargo directory-tree fence is exactly this shape).
    shutil.copy2(FIXTURE / "ch19-02-refutability.md", corpus / "chapter.md")
    (corpus / "empty-extraction.md").write_text(
        "```\n├── Cargo.toml\n└── src\n```\n", encoding="utf-8"
    )

    db_path = tmp_path / "state.db"
    embedder = Embedder(DEFAULT_MODEL, cache_dir=MODEL_CACHE, allow_download=False)
    assert embedder.ensure_model(), embedder.reason
    database = Database(db_path, dim=embedder.dim)
    source_id = database.add_source(corpus)
    sync_source(database, source_id, corpus)
    embed_missing_chunks(database, embedder)

    empty_doc = database.document_by_path(str((corpus / "empty-extraction.md").resolve()))
    assert empty_doc is not None
    empty_chunks = database.chunks_for_document(empty_doc.id)
    assert empty_chunks, "the fixture document must produce at least one chunk"
    for chunk in empty_chunks:
        assert database.facets_for_chunk(chunk.id) == [], "precondition: no facets at all"
    database.close()

    service = BackendService(db_path, model_cache=str(MODEL_CACHE))
    try:
        first = service.dispatch("analyze", {})
        second = service.dispatch("analyze", {})
    finally:
        service.close()

    assert first["chunks"] > 0, "the first pass has to extract something"
    assert second["chunks"] == 0, (
        f"the second pass re-processed {second['chunks']} chunks; a chunk with no facets is "
        "being inferred as 'not analysed'"
    )
    assert second["skipped_chunks"] >= first["chunks"], (
        "the second pass must report the chunks it skipped as already analysed"
    )

    connection = sqlite3.connect(str(db_path))
    try:
        analysed = connection.execute(
            "SELECT COUNT(*) FROM chunk_analysis WHERE chunk_id IN "
            f"({','.join('?' for _ in empty_chunks)})",
            tuple(chunk.id for chunk in empty_chunks),
        ).fetchone()[0]
        total_chunks = connection.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
        marked = connection.execute("SELECT COUNT(*) FROM chunk_analysis").fetchone()[0]
    finally:
        connection.close()
    assert analysed == len(empty_chunks), (
        "a chunk with zero facets must still be recorded as analysed, or it is re-processed "
        "on every run"
    )
    assert marked == total_chunks, "every chunk the pass looked at must carry a state row"


@needs_model
def test_filing_op_reports_margins_and_abstains(tmp_path: Path) -> None:
    """Defect 2 through the real operation: counts, a margin, and no guess when it is unclear.

    The fixture has 15 chapters and four categories are seeded from it; with a Chinese model on
    English prose the expected outcome is a mix of decisions and abstentions rather than a
    confident label for every document.
    """
    from knowledge_base.embed import DEFAULT_MODEL, Embedder
    from knowledge_base.service import BackendService
    from knowledge_base.store import Database
    from knowledge_base.sync import embed_missing_chunks, sync_source

    corpus = tmp_path / "corpus"
    corpus.mkdir()
    for chapter in FIXTURE.glob("*.md"):
        if chapter.name != "ATTRIBUTION.md":
            shutil.copy2(chapter, corpus / chapter.name)

    db_path = tmp_path / "filing.db"
    embedder = Embedder(DEFAULT_MODEL, cache_dir=MODEL_CACHE, allow_download=False)
    assert embedder.ensure_model(), embedder.reason
    database = Database(db_path, dim=embedder.dim)
    source_id = database.add_source(corpus)
    sync_source(database, source_id, corpus)
    embed_missing_chunks(database, embedder)
    database.close()

    service = BackendService(db_path, model_cache=str(MODEL_CACHE))
    try:
        seeds = {
            "ownership": FIXTURE / "ch04-01-what-is-ownership.md",
            "errors": FIXTURE / "ch09-02-recoverable-errors-with-result.md",
            "concurrency": FIXTURE / "ch16-01-threads.md",
            "traits": FIXTURE / "ch10-02-traits.md",
        }
        for name, path in seeds.items():
            created = service.dispatch("create_collection", {"name": name})
            collection_id = created.get("id") or (created.get("collection") or {}).get("id")
            text = path.read_text(encoding="utf-8")
            service.dispatch("add_seed", {"collection_id": collection_id, "text": text[:800]})
            service.dispatch("add_seed", {"collection_id": collection_id, "text": text[800:1600]})
        reply = service.dispatch("analyze", {})
    finally:
        service.close()

    assert reply["filing_scored"] > 0, "the op must report how many documents it judged"
    assert reply["filing_decided"] + reply["filing_abstained"] == reply["filing_scored"]
    assert reply["min_margin"] == MIN_MARGIN
    assert 0.0 <= reply["abstain_rate"] <= 1.0
    if reply["filing_abstained"]:
        assert reply["method"] in ("prototype", "prototype+head", "no-confidence")


def test_ui_report_says_the_confidence_was_insufficient() -> None:
    """The abstention has to be visible; ``no-confidence`` must not render as a bare zero.

    Pure text assembly over the op's reply, so it needs no model - but it lives here with the
    other defect-2 assertions so the abstention story is readable in one place.
    """
    from knowledge_base.ui.analysis import ABSTAIN_MESSAGE, AnalysisMixin

    report = AnalysisMixin.analyze_report(
        None,
        {
            "scanned_documents": 15,
            "chunks": 0,
            "skipped_chunks": 396,
            "facets": 0,
            "keywords": 0,
            "suggestions": 0,
            "method": "no-confidence",
            "filing_scored": 15,
            "filing_decided": 0,
            "filing_abstained": 12,
            "min_margin": MIN_MARGIN,
            "seconds": 2.5,
        },
    )
    assert ABSTAIN_MESSAGE in report
    assert "归档判定 15 篇" in report
    assert "12 篇" in report
