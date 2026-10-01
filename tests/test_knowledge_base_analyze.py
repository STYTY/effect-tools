"""Tests for facet extraction, keyphrases and the filing classifier."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "knowledge_base"))

from knowledge_base import analyze  # noqa: E402

SAMPLE = """
# 增量同步设计 v1.2.0

2024-05-06 完成了 `apply_changes` 的重写，配置文件在 C:\\Users\\me\\config.toml，
参考 https://hf-mirror.com/Qdrant 与 ops@example.com，端口 10.0.0.5:8080。

模型体积 90.4 MB，命中率提升 12.5%，提交 3f2a9c1 修掉了 #128。
TODO: 补上传队列。运行时请执行 pip install fastembed。

```python
def embed_missing_chunks(db, embedder):
    return db.count()
```
"""


def test_deterministic_dimensions_are_extracted() -> None:
    facets = analyze.extract_facets(SAMPLE)
    by_dimension: dict[str, list[str]] = {}
    for facet in facets:
        by_dimension.setdefault(facet.dimension, []).append(facet.value)

    assert any(value.startswith("2024") for value in by_dimension.get("date", []))
    assert any(value.lstrip("v") == "1.2.0" for value in by_dimension.get("version", []))
    # Overlap resolution: an address or a size must not also be reported as a version.
    assert "10.0.0.5" not in by_dimension.get("version", [])
    assert "90.4" not in by_dimension.get("version", [])
    assert any("config.toml" in value for value in by_dimension.get("path", []))
    assert all("hf-mirror.com" not in value for value in by_dimension.get("path", []))
    assert "https://hf-mirror.com/Qdrant" in by_dimension.get("url", [])
    assert "ops@example.com" in by_dimension.get("email", [])
    assert "10.0.0.5:8080" in by_dimension.get("ip", [])
    assert "90.4 MB" in by_dimension.get("size", [])
    assert "12.5%" in by_dimension.get("percent", [])
    assert any("pip install fastembed" in value for value in by_dimension.get("command", []))
    assert "TODO" in by_dimension.get("marker", [])
    assert any("#128" == value for value in by_dimension.get("issue", []))


def test_identifiers_and_spans_are_reported() -> None:
    facets = analyze.extract_facets("调用 apply_changes 和 documentVector 两次。")
    identifiers = {facet.value for facet in facets if facet.dimension == "identifier"}
    assert "apply_changes" in identifiers
    assert "documentVector" in identifiers
    for facet in facets:
        assert facet.span_end > facet.span_start >= 0
        assert SAMPLE[0:0] == ""  # keep the sample referenced for clarity of intent


def test_values_are_deduplicated_and_capped() -> None:
    text = " ".join(f"v1.{index}.0" for index in range(40))
    facets = analyze.extract_facets(text, max_per_dimension=5)
    versions = [facet for facet in facets if facet.dimension == "version"]
    assert len(versions) == 5
    assert len({facet.value for facet in versions}) == 5


def test_dimension_filter_is_respected() -> None:
    facets = analyze.extract_facets(SAMPLE, dimensions=["url"])
    assert {facet.dimension for facet in facets} == {"url"}


def test_keyphrases_prefer_topics_and_drop_stopwords() -> None:
    phrases = analyze.keyphrases(SAMPLE, limit=6)
    assert phrases, "expected some keyphrases"
    assert all(phrase not in analyze.STOPWORDS for phrase in phrases)
    assert any("增量" in phrase or "同步" in phrase for phrase in phrases)


def test_keyphrases_do_not_return_numbers() -> None:
    phrases = analyze.keyphrases("8080 12345 2024 完成部署", limit=5)
    assert all(not phrase.isdigit() for phrase in phrases)


def test_document_vector_is_normalised() -> None:
    vector = analyze.document_vector([[3.0, 0.0], [1.0, 0.0]])
    assert vector == pytest.approx([1.0, 0.0])


def test_cosine_handles_degenerate_input() -> None:
    assert analyze.cosine([], [1.0]) == 0.0
    assert analyze.cosine([0.0, 0.0], [1.0, 0.0]) == 0.0
    assert analyze.cosine([1.0, 0.0], [1.0, 0.0]) == pytest.approx(1.0)


def test_prototype_classification_ranks_the_closest_seed_first() -> None:
    seeds = {
        "运维": [[1.0, 0.0, 0.0]],
        "前端": [[0.0, 1.0, 0.0]],
    }
    ranked = analyze.classify_by_prototype([0.9, 0.1, 0.0], seeds)
    assert ranked[0][0] == "运维"
    assert ranked[0][1] > ranked[-1][1]


def test_prototype_classification_needs_a_vector() -> None:
    assert analyze.classify_by_prototype([], {"a": [[1.0]]}) == []


def test_softmax_head_learns_a_separable_problem() -> None:
    features = [
        [1.0, 0.0], [0.95, 0.05], [0.9, 0.1], [0.05, 0.95], [0.1, 0.9], [0.0, 1.0],
    ]
    labels = ["a", "a", "a", "b", "b", "b"]
    head = analyze.SoftmaxHead(epochs=400)
    assert head.fit(features, labels) is True

    prediction = head.predict([0.99, 0.01])
    assert prediction[0][0] == "a"
    assert prediction[0][1] > 0.8
    assert head.predict([0.02, 0.98])[0][0] == "b"


def test_softmax_head_refuses_a_single_class() -> None:
    head = analyze.SoftmaxHead()
    assert head.fit([[1.0, 0.0], [0.9, 0.1]], ["a", "a"]) is False
    assert head.predict([1.0, 0.0]) == []


def test_softmax_head_round_trips_through_json() -> None:
    head = analyze.SoftmaxHead(epochs=200)
    head.fit([[1.0, 0.0], [0.0, 1.0]], ["a", "b"])
    restored = analyze.SoftmaxHead.from_json(head.to_json())
    assert restored.labels == head.labels
    assert restored.predict([1.0, 0.0])[0][0] == head.predict([1.0, 0.0])[0][0]


def test_fuse_scores_blends_both_sources() -> None:
    fused = analyze.fuse_scores([("a", 0.9), ("b", 0.3)], [("a", 1.0), ("c", 0.8)])
    labels = [label for label, _score in fused]
    assert labels[0] == "a"
    assert set(labels) == {"a", "b", "c"}


def test_empty_input_is_safe() -> None:
    assert analyze.extract_facets("") == []
    assert analyze.keyphrases("") == []
