"""Chinese retrieval benchmark: is the embedding model worth its bytes on Chinese text?

The English benchmark (``test_knowledge_base_retrieval_quality.py``) answers the same question
for *The Rust Programming Language*: the shipped model is ``bge-small-zh-v1.5``, a **Chinese**
model reading English prose, and there the vector channel is measurably worse than full text
(recall@5 8/10 against 9/10, macro precision@5 0.280 against 0.420). The app's users write
Chinese, so that result says nothing about the case that matters. This module measures the
in-domain case on ten original Chinese operations documents.

What is measured, on a fresh scratch database and with the repository's ``model-cache``:

* import with embeddings and import with ``no_embed=True``: wall time, chunk count, vector
  count (the model-dependent half is skipped cleanly when the cache is absent, because the CI
  runner has no 90 MB ONNX file);
* ten hand-verifiable queries in ``fts``, ``vector`` and ``hybrid`` mode at limit 5:
  document-level recall@5, chunk-level macro precision@5, top-1 count and mean latency;
* every miss, with the document titles the mode actually returned. The failures are the useful
  part: a mode that finds 9/10 but ranks the wrong document first is a different product
  problem from one that never finds it.

Measured on this fixture (2026-10-18, repository ``model-cache`` present):

    import no_embed=True   0.16 s   60 chunks    0 vectors
    import with vectors    1.63 s   60 chunks   60 vectors
    mode     recall@5   P@5/ret  top1   mean ms
    fts         9/10     0.510    8/10      0.4
    vector      9/10     0.540    8/10      5.9
    hybrid      9/10     0.510    8/10      6.4

The two single channels miss **different** queries: full text misses Q9, vector misses Q7.
Hybrid equals full text here, because it is lexical-anchored: once the lexical pool has any hits
at all, a semantic-only hit cannot enter the top 5, so a lexical miss is not rescued. That is the
same rule that stopped the English corpus's semantic noise from displacing correct lexical hits.
The model is therefore *not worse* in-domain, but on this fixture it is also not better on
recall - which is exactly the evidence the recommendation has to stand on.

The fixture documents are synthetic and original to this repository; see
``tests/fixtures/zh-docs/ATTRIBUTION.md``. Queries map one-to-one onto documents so recall is a
hand-checkable fact, not a judgement call.

The full-text assertions always run. Everything that needs the model is gated by
``needs_model`` and skips with a reason on a machine without the cache.
"""

from __future__ import annotations

import json
import os
import shutil
import statistics
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "knowledge_base"))

from knowledge_base.embed import DEFAULT_MODEL, Embedder, default_cache_dir  # noqa: E402
from knowledge_base.search import hybrid_search  # noqa: E402
from knowledge_base.service import BackendService  # noqa: E402
from knowledge_base.store import Database  # noqa: E402

FIXTURE = ROOT / "tests" / "fixtures" / "zh-docs"

#: ``(query id, query, expected document, where the answer is)``. Each expected document is the
#: only one in the fixture that contains the answer, so a hit is verifiable by reading one file.
#: Half the queries are near-verbatim ("回滚时需要检查哪些状态") and half are the way a colleague
#: would actually ask ("半夜磁盘快满了找谁"): the first half guards the lexical baseline, the
#: second is where semantics can earn its 41 MB.
QUERIES: list[tuple[str, str, str, str]] = [
    ("Q1", "回滚时需要检查哪些状态", "故障复盘.md", "回滚步骤 §1-6"),
    ("Q2", "只读账号怎么开通", "安全规范.md", "账号与权限 §申请流程"),
    ("Q3", "发完新版本怎么确认线上没出问题", "部署手册.md", "健康检查与验证 §表格"),
    ("Q4", "调用接口被限流了返回哪个错误码", "接口文档.md", "错误码 §429"),
    ("Q5", "半夜磁盘快满了找谁", "值班手册.md", "磁盘告警处理 §升级"),
    ("Q6", "入职第一天要装什么软件", "新员工指南.md", "第一天：开发环境准备"),
    ("Q7", "数据最多能恢复到多久以前", "数据备份与恢复.md", "保留周期 §binlog 7 天"),
    ("Q8", "SQL 多慢就必须加索引", "性能优化笔记.md", "慢查询排查 §超过 500 毫秒"),
    ("Q9", "什么时候可以改生产环境", "运维变更记录.md", "变更窗口 §22:00"),
    ("Q10", "老配置文件升级后还能用吗", "发布说明.md", "兼容性说明 §表格"),
]

QUERY_COUNT = len(QUERIES)
MODES = ("fts", "vector", "hybrid")


# ---------------------------------------------------------------------------------------------
# Measured thresholds are filled in from the run recorded in the module docstring /
# ``ZH_BENCH_*`` history below. The fts floor is model-free and therefore runs everywhere.
# ---------------------------------------------------------------------------------------------

#: Full-text recall@5 measured on this fixture: 9/10 (Q9 - "什么时候可以改生产环境" - is missed;
#: the other nine find the right document, eight of them at rank 1). One query of slack because
#: the tokenizer is not a contract.
FTS_RECALL_FLOOR = 8

#: Macro precision@5 over returned chunks measured: fts 0.510, vector 0.540, hybrid 0.510.
#: Over a fixed denominator of five it is fts 0.48, vector 0.34, hybrid 0.48: vector abstains more
#: (distance filtering) and the two definitions disagree about whether that is caution or a miss.
FTS_PRECISION_FLOOR = 0.42

#: Hybrid recall@5 measured: 9/10, exactly full text's set (the lexical-anchored fusion keeps
#: every lexical hit and adds none above it when the whole lexical pool is already wrong).
HYBRID_RECALL_FLOOR = 8

#: Vector recall@5 measured: 9/10. It misses a different query than full text (Q7), so the floor
#: is the claim under test: on Chinese text the model must not fall far below the lexical baseline.
VECTOR_RECALL_FLOOR = 8


def model_cache_dir() -> Path | None:
    """The repository's model cache, when the ONNX file for the default model is there."""
    candidates = [ROOT / "model-cache"]
    try:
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


# ------------------------------------------------------------------------------- measurement


def _corpus(tmp_path: Path) -> Path:
    """Copy the ten fixture documents (never ATTRIBUTION.md) into a scratch source folder."""
    corpus = tmp_path / "zh-docs"
    corpus.mkdir(parents=True, exist_ok=True)
    for document in FIXTURE.glob("*.md"):
        if document.name != "ATTRIBUTION.md":
            shutil.copy2(document, corpus / document.name)
    return corpus


def _fresh_service(db_path: Path, *, model_cache: Path | None) -> BackendService:
    """A service on a brand-new database with the local HTTP API off (no port to collide on)."""
    seed = Database(db_path, dim=None)
    try:
        seed.set_meta("api_enabled", "0")
    finally:
        seed.close()
    return BackendService(db_path, model_cache=model_cache)


def _counts(service: BackendService) -> tuple[int, int]:
    """``(chunks, embeddings)`` actually stored, asked of the database rather than the reply."""
    chunks = service.db.query("SELECT COUNT(*) AS n FROM chunks")[0]["n"]
    embeddings = service.db.query(
        "SELECT COUNT(*) AS n FROM embed_cache WHERE model = ?", (service.model_id,)
    )[0]["n"]
    return int(chunks), int(embeddings)


def _search(service: BackendService, *, mode: str, limit: int = 5):
    embedder = service.embedder if mode != "fts" else None
    rows = []
    for query_id, question, expected, _where in QUERIES:
        started = time.perf_counter()
        hits = hybrid_search(
            service.db, question, embedder=embedder, limit=limit, mode=mode
        )
        elapsed = (time.perf_counter() - started) * 1000.0
        rows.append(
            {
                "id": query_id,
                "question": question,
                "expected": expected,
                "hits": hits,
                "paths": [hit.rel_path for hit in hits],
                "titles": [hit.title for hit in hits],
                "ms": elapsed,
            }
        )
    return rows


def _summary(rows) -> dict:
    hits = sum(1 for row in rows if row["expected"] in row["paths"])
    top1 = sum(1 for row in rows if row["paths"] and row["paths"][0] == row["expected"])
    # The English benchmark (``test_knowledge_base_retrieval_quality.py``) divides by the number
    # of results actually returned, which is kept here so the two corpora are comparable. An
    # abstaining mode looks better under that definition, so the fixed-denominator form is
    # recorded too: ``count / 5`` regardless of how many slots were filled.
    over_returned = [
        sum(1 for path in row["paths"] if path == row["expected"]) / len(row["paths"] or [1])
        for row in rows
    ]
    fixed = [
        sum(1 for path in row["paths"] if path == row["expected"]) / 5.0 for row in rows
    ]
    return {
        "recall": hits,
        "top1": top1,
        "precision": sum(over_returned) / len(over_returned),
        "precision_fixed": sum(fixed) / len(fixed),
        "latency": statistics.fmean(row["ms"] for row in rows),
    }


def _format_table(rows_by_mode: dict[str, list[dict]]) -> str:
    lines = [
        f"{'mode':7} {'recall@5':>9} {'P@5/ret':>8} {'P@5/fix':>8} {'top1':>6} {'mean ms':>9}",
    ]
    for mode, rows in rows_by_mode.items():
        summary = _summary(rows)
        lines.append(
            f"{mode:7} {summary['recall']:>4}/{QUERY_COUNT:<4} "
            f"{summary['precision']:>8.3f} {summary['precision_fixed']:>8.3f} "
            f"{summary['top1']:>4}/{QUERY_COUNT:<2} "
            f"{summary['latency']:>9.1f}"
        )
    return "\n".join(lines)


def _format_failures(rows_by_mode: dict[str, list[dict]]) -> str:
    """Every query a mode did not find at all, plus its top-1 when the expected was merely late."""
    lines = []
    reported = False
    for mode, rows in rows_by_mode.items():
        for row in rows:
            if row["expected"] in row["paths"] and row["paths"][0] == row["expected"]:
                continue
            reported = True
            reason = "MISS" if row["expected"] not in row["paths"] else "not top-1"
            lines.append(
                f"  {mode:6} {row['id']:<4} {reason:<8} expected {row['expected']}"
            )
            if row["titles"]:
                lines.append(
                    "         returned: " + " | ".join(row["titles"][:5])
                )
            else:
                lines.append("         returned: (nothing)")
    return "\n".join(lines) if reported else "  (none)"


def _print_import_table(label: str, seconds: float, chunks: int, embeddings: int) -> None:
    print(
        f"\n[zh-bench import] {label}: {seconds:.2f}s, {chunks} chunks, "
        f"{embeddings} embeddings"
    )


#: Optional machine-readable copy of the measurements. The Windows console cannot render the
#: Chinese titles these queries return, so a run that needs exact failure text points this at a
#: UTF-8 path (``ZH_BENCH_REPORT=...``) and reads the JSON instead of the captured stdout.
REPORT_BASE = os.environ.get("ZH_BENCH_REPORT")


def _rows_payload(rows) -> list[dict]:
    return [
        {
            "id": row["id"],
            "question": row["question"],
            "expected": row["expected"],
            "paths": row["paths"],
            "titles": row["titles"],
            "ms": round(row["ms"], 3),
        }
        for row in rows
    ]


def _emit(kind: str, payload: dict) -> None:
    if not REPORT_BASE:
        return
    path = Path(f"{REPORT_BASE}-{kind}.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


# ------------------------------------------------------------------------- model-free half


def test_zh_fts_benchmark_and_import_without_embeddings(tmp_path: Path) -> None:
    """The part CI can always run: import text-only, then measure full-text retrieval.

    ``no_embed=True`` is the real deployment story when the model is absent or the user turned
    embedding off: the text index must be complete and searchable. If this regresses, the vector
    numbers below have no baseline to beat.
    """
    corpus = _corpus(tmp_path)
    db_path = tmp_path / "zh-no-embed.db"
    service = _fresh_service(db_path, model_cache=MODEL_CACHE)
    try:
        started = time.perf_counter()
        reply = service.dispatch(
            "import",
            {"roots": [str(corpus)], "no_embed": True},
            lambda *_: None,
            threading.Event(),
        )
        elapsed = time.perf_counter() - started
        chunks, embeddings = _counts(service)
        _print_import_table("no_embed=True", elapsed, chunks, embeddings)
        print(f"[zh-bench import] reply totals: {reply.get('totals')}")

        assert reply["totals"]["added"] == 10
        assert chunks > 0
        assert embeddings == 0, "no_embed=True must not write vectors"

        rows = _search(service, mode="fts")
        summary = _summary(rows)
        print(f"\n[zh-bench fts]\n{_format_table({'fts': rows})}")
        print(f"[zh-bench fts] misses:\n{_format_failures({'fts': rows})}")
        _emit(
            "fts",
            {
                "import": {
                    "no_embed": True,
                    "seconds": round(elapsed, 3),
                    "chunks": chunks,
                    "embeddings": embeddings,
                },
                "modes": {
                    "fts": {"summary": summary, "rows": _rows_payload(rows)},
                },
            },
        )
        assert summary["recall"] >= FTS_RECALL_FLOOR, (
            f"fts recall@5 {summary['recall']}/{QUERY_COUNT} fell below {FTS_RECALL_FLOOR}"
        )
        assert summary["precision"] >= FTS_PRECISION_FLOOR, (
            f"fts macro precision@5 {summary['precision']:.3f} fell below "
            f"{FTS_PRECISION_FLOOR}"
        )
    finally:
        service.close()


# ----------------------------------------------------------------------------- model half


@needs_model
def test_zh_vector_and_hybrid_benchmark(tmp_path: Path) -> None:
    """Import with embeddings, then compare fts / vector / hybrid on the same ten queries.

    Skipped when the repository has no model cache: the numbers cannot be invented, and the CI
    runner deliberately does not carry a 90 MB ONNX file.
    """
    corpus = _corpus(tmp_path)
    db_path = tmp_path / "zh-embedded.db"
    service = _fresh_service(db_path, model_cache=MODEL_CACHE)
    try:
        started = time.perf_counter()
        reply = service.dispatch(
            "import",
            {"roots": [str(corpus)]},
            lambda *_: None,
            threading.Event(),
        )
        elapsed = time.perf_counter() - started
        chunks, embeddings = _counts(service)
        _print_import_table("with embeddings", elapsed, chunks, embeddings)
        print(f"[zh-bench import] reply totals: {reply.get('totals')}")
        assert embeddings == chunks, (
            f"only {embeddings} of {chunks} chunks have a vector; the model half is not a "
            "measurement if the import skipped embedding"
        )

        assert service.embedder.loaded, "the import reported embeddings but loaded no model"
        db = service.db

        rows_by_mode = {mode: _search(service, mode=mode) for mode in MODES}
        print(f"\n[zh-bench modes]\n{_format_table(rows_by_mode)}")
        print(f"[zh-bench failures]\n{_format_failures(rows_by_mode)}")
        _emit(
            "modes",
            {
                "import": {
                    "no_embed": False,
                    "seconds": round(elapsed, 3),
                    "chunks": chunks,
                    "embeddings": embeddings,
                },
                "modes": {
                    mode: {
                        "summary": _summary(rows_by_mode[mode]),
                        "rows": _rows_payload(rows_by_mode[mode]),
                    }
                    for mode in MODES
                },
            },
        )

        fts = _summary(rows_by_mode["fts"])
        vector = _summary(rows_by_mode["vector"])
        hybrid = _summary(rows_by_mode["hybrid"])
        assert vector["recall"] >= VECTOR_RECALL_FLOOR, (
            f"vector recall@5 {vector['recall']}/{QUERY_COUNT} below {VECTOR_RECALL_FLOOR}"
        )
        assert hybrid["recall"] >= HYBRID_RECALL_FLOOR, (
            f"hybrid recall@5 {hybrid['recall']}/{QUERY_COUNT} below {HYBRID_RECALL_FLOOR}"
        )
        assert hybrid["recall"] >= fts["recall"], (
            f"hybrid recall@5 {hybrid['recall']} is worse than fts {fts['recall']}"
        )
        assert db.vec_enabled, "the import must leave a usable vector index"
    finally:
        service.close()
