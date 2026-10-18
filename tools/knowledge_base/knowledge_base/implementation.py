"""``GET /v1/implementation``: the knowledge base's own implementation report.

The audience is a code agent that has a token and wants to improve this tool rather than use it.
It needs three things in one reply, and nothing that is not one of them:

* **what the implementation can do**, by area, with the module that proves it;
* **the numbers the project has actually measured** - import/query latency and the retrieval
  benchmark's headline results - each carrying its source and its conditions;
* **what it cannot do, or what this checkout does not contain**, so a suggestion is aimed at a real
  gap instead of a capability that already exists.

The rule this module follows: every statement is either derived from code (a module/constant it
names) or copied from a recorded measurement (a test, a comment, the help text), and anything else
is listed under ``unknown`` with the reason it cannot be confirmed here. There is deliberately no
prose that invents a capability, no "supports X" without a module behind it, and no live timing
that pretends to be a benchmark.

The payload is built from three inputs, so it cannot drift from the program:

* ``schema_version`` -- ``knowledge_base.store.SCHEMA_VERSION``;
* ``endpoints`` -- one row per route in ``knowledge_base.api_server.ROUTES``;
* ``live`` -- optional counts from the ``stats`` operation (``None`` when unavailable, which is
  rendered as ``unknown`` rather than omitted).
"""

from __future__ import annotations

from typing import Mapping, Sequence

#: One row for the capability table. ``evidence`` names the module(s) that implement it, so a
#: reader can check the claim instead of trusting the prose.
CAPABILITIES: tuple[dict, ...] = (
    {
        "area": "import",
        "label": "导入",
        "status": "available",
        "summary": "把目录或单个文件里的 Markdown 导入本机 SQLite：解析 front matter、按标题切块、建全文索引，可选地存向量。",
        "details": (
            "只导入 Markdown（.md / .markdown，见 sync.MARKDOWN_SUFFIXES）；其它格式会被跳过。",
            "按内容哈希判断变化：未变的文件重复导入不写库；块的向量按内容哈希缓存，块移位不重算。",
            "每个导入过的目录自动获得一个同名分类，文档自动归入其中。",
            "没有可用模型时导入仍然成功（全文可用），向量化跳过并说明原因。",
            "导入结束后自动跑一遍增量梳理（只处理新增/变化的块）。",
        ),
        "evidence": "ops/maintenance.py（_op_import）· sync.py · chunker.py · store.py（chunks / embed_cache）",
    },
    {
        "area": "analysis",
        "label": "智能梳理（抽取与归档建议）",
        "status": "available",
        "summary": "对新增或变化的块做规则抽取（日期、版本、路径、URL、邮箱、IP、体积、百分比、TODO 标记、issue、哈希、标识符、命令、关键词），再按分类的说明与种子算归档建议。",
        "details": (
            "抽取维度由 analyze.RULES 定义；关键词按中日韩连续文本的双字切分产生。",
            "归档建议使用按分类校准后的分数；最高分与第二名差距小于 analyze.MIN_FILING_MARGIN（0.03）时弃权，不猜。",
            "接受一条建议才写 chunk_facets / document_collections；抽取结果本身也先暂存。",
            "接受的事实带引文（quoted + span），引文取不到时存 NULL，不编造句子。",
        ),
        "evidence": "analyze.py（RULES / calibrate_categories / MIN_FILING_MARGIN）· ops/analysis.py · store.py（chunk_facets / facet_citations）",
    },
    {
        "area": "retrieval",
        "label": "检索",
        "status": "available",
        "summary": "三种模式：全文（FTS5，中文按双字切分）、语义（sqlite-vec + 本地 ONNX 模型 bge-small-zh-v1.5）、融合（词法锚定的 RRF）。",
        "details": (
            "全文检索不需要模型；语义检索需要向量表（sqlite-vec）与已加载的模型。",
            "融合检索以词法命中为锚：词法池有命中时，纯语义命中不会挤进前 5；没有向量时退化为全文检索。",
            "返回的是块级命中（chunk_id + 文档 + 标题路径 + 分数 + 截断摘录），不是整篇正文。",
        ),
        "evidence": "search.py（fts_search / vector_search / hybrid_search）· analyze.py（lexical_anchored_rrf）· embed.py",
    },
    {
        "area": "categories",
        "label": "分类",
        "status": "available",
        "summary": "分类是树（可多级、可手动/按来源），一篇文档可属于多个分类；分类可以带「说明」与「种子文本」，两者都参与归档打分。",
        "details": (
            "document_collections 是多对多关系；删除分类不影响文档本身。",
            "分类说明（collection_seeds.kind='description'）与种子样本（kind='sample'）是两回事，界面分开显示。",
            "新分类只有在暂存的 new_label 条目被接受时才创建。",
        ),
        "evidence": "store.py（collections / document_collections / collection_seeds）· ops/library.py · ops/analysis.py",
    },
    {
        "area": "review_gate",
        "label": "审阅门控",
        "status": "available",
        "summary": "智能体产出的一切先进暂存区（staged_changes），逐条接受后才写库；拒绝会按指纹记住，同一个提议不再出现。",
        "details": (
            "暂存条目按文档/类型分组，逐条接受；接受一条只写一条（chunk_facets、document_collections 或 optimization_suggestions）。",
            "正文改动走 change_proposals + content_locks：已检阅的内容不会被静默覆盖，要用户接受提案。",
            "内容提案与正文锁定是审阅门控的一部分，任何令牌范围都不能直接改正文。",
        ),
        "evidence": "ops/staging.py · proposals.py · store.py（staged_changes / change_proposals / content_locks）",
    },
)


def _api_capability(endpoints: Sequence[Mapping[str, object]]) -> dict:
    """The API area's summary, with every route the server actually exposes."""
    live = [row for row in endpoints if row.get("availability") == "live"]
    pending = [row for row in endpoints if row.get("availability") != "live"]
    return {
        "area": "api",
        "label": "本机 HTTP API",
        "status": "available",
        "summary": (
            "只监听回环地址的 HTTP 服务：Bearer 令牌（SHA-256 存哈希）、scope 为 read/annotate/content，"
            "每个请求写一行访问日志。"
        ),
        "details": (
            f"共 {len(endpoints)} 个路由：{len(live)} 个可用（live），{len(pending)} 个返回 501（not_implemented）。",
            "GET 路由只读；POST /v1/annotations 与 /v1/documents/{{id}}/annotations 本版本返回 501。",
            "POST /v1/suggestions 只把建议放进暂存区，不写库；接受由用户在界面完成。",
            "响应上限 512 KiB，请求体上限 64 KiB；documents limit≤100、search limit≤50、facets/taxonomy limit≤200。",
            "不能监听非回环地址，也没有跨机访问方式；没有 DELETE/PUT/PATCH 路由。",
        ),
        "evidence": "api_server.py（ROUTES / build_contract）· tokens.py · ops/api.py",
        "endpoints": [dict(row) for row in endpoints],
    }


#: Measurements the project has already recorded. Each row names the file the number comes from,
#: and the conditions it was measured under - a latency without its corpus and model state would
#: be a claim, not a measurement.
MEASUREMENTS: tuple[dict, ...] = (
    {
        "id": "import_no_embed",
        "area": "import",
        "label": "导入 10 篇中文文档（不向量化）",
        "value": 0.16,
        "unit": "s",
        "chunks": 60,
        "vectors": 0,
        "conditions": "10 篇中文运维文档；no_embed=True；空库；仓库 model-cache",
        "source": "tests/test_knowledge_base_zh_benchmark.py（模块 docstring 记录的实测，2026-10-18）",
    },
    {
        "id": "import_with_vectors",
        "area": "import",
        "label": "导入同样 10 篇并生成向量",
        "value": 1.63,
        "unit": "s",
        "chunks": 60,
        "vectors": 60,
        "conditions": "同上；带 bge-small-zh-v1.5 嵌入",
        "source": "tests/test_knowledge_base_zh_benchmark.py（模块 docstring 记录的实测，2026-10-18）",
    },
    {
        "id": "incremental_import",
        "area": "import",
        "label": "二次导入（内容未变）",
        "value": 0.05,
        "unit": "s",
        "chunks": 120,
        "conditions": "120 个块全部复用向量缓存",
        "source": "help.py「常见问题」记录的实测",
    },
    {
        "id": "auto_analysis",
        "area": "analysis",
        "label": "导入后的增量梳理",
        "value": 1.43,
        "unit": "s",
        "chunks": 1826,
        "conditions": "只处理新增/变化的块",
        "source": "ops/maintenance.py 的注释记录的实测（1.43 s for 1826 chunks）",
    },
    {
        "id": "analysis_corpus",
        "area": "analysis",
        "label": "60 篇 / 120 个块的梳理",
        "value": 5.9,
        "unit": "s",
        "chunks": 120,
        "facets": 972,
        "keywords": 960,
        "conditions": "60 篇语料，972 条抽取结果、960 个关键词",
        "source": "help.py「智能梳理」记录的实测",
    },
    {
        "id": "query_fts",
        "area": "retrieval",
        "label": "全文检索平均延迟",
        "value": 0.4,
        "unit": "ms",
        "mode": "fts",
        "conditions": "10 个中文查询、limit=5、10 篇语料",
        "source": "tests/test_knowledge_base_zh_benchmark.py（实测表）",
    },
    {
        "id": "query_vector",
        "area": "retrieval",
        "label": "语义检索平均延迟",
        "value": 5.9,
        "unit": "ms",
        "mode": "vector",
        "conditions": "同上；bge-small-zh-v1.5",
        "source": "tests/test_knowledge_base_zh_benchmark.py（实测表）",
    },
    {
        "id": "query_hybrid",
        "area": "retrieval",
        "label": "融合检索平均延迟",
        "value": 6.4,
        "unit": "ms",
        "mode": "hybrid",
        "conditions": "同上",
        "source": "tests/test_knowledge_base_zh_benchmark.py（实测表）",
    },
)

#: The retrieval benchmark's headline results, as a small table. ``P@5`` is macro precision@5 over
#: the returned chunks; ``top1`` counts queries whose first hit is the expected document.
BENCHMARKS: tuple[dict, ...] = (
    {
        "id": "zh_benchmark",
        "label": "中文基准（10 篇原创中文运维文档、10 个可手工核对的查询）",
        "queries": 10,
        "results": {
            "fts": {"recall_at_5": "9/10", "precision_at_5": 0.510, "top1": "8/10", "mean_ms": 0.4},
            "vector": {"recall_at_5": "9/10", "precision_at_5": 0.540, "top1": "8/10", "mean_ms": 5.9},
            "hybrid": {"recall_at_5": "9/10", "precision_at_5": 0.510, "top1": "8/10", "mean_ms": 6.4},
        },
        "note": "两个单路各漏不同的查询：全文漏 Q9，语义漏 Q7；融合因词法锚定而没有超过全文。",
        "source": "tests/test_knowledge_base_zh_benchmark.py（模块 docstring 的实测表，2026-10-18）",
    },
    {
        "id": "rust_benchmark",
        "label": "英文基准（The Rust Programming Language 15 章切片的回归基准）",
        "queries": 10,
        "results": {
            "fts": {"recall_at_5": "9/10", "precision_at_5": 0.62},
            "vector": {"recall_at_5": "10/10", "precision_at_5": 0.38},
            "hybrid": {"recall_at_5": "10/10", "precision_at_5": 0.66},
        },
        "note": "融合修复（词法锚定 RRF）之后；修复前融合 recall@5 为 8/10。全量 83 章语料上修复后融合为 10/10、macro P@5 0.400。",
        "source": "tests/test_knowledge_base_retrieval_quality.py（测量阈值注释）",
    },
)

#: Things this checkout cannot do. A suggestion that asks for one of these is asking for new work,
#: not for a setting; saying so here is what keeps ``/v1/implementation`` from over-promising.
KNOWN_LIMITATIONS: tuple[dict, ...] = (
    {
        "id": "no_document_relations",
        "statement": "本检出没有 document_relations 表，也没有文档与文档之间的关系边。",
        "evidence": "TODO.md「已知风险 3」与「P1」；store._SCHEMA 中没有 document_relations",
        "impact": "关系类信息无处可存；知识树没有关系边；相关文档只能靠检索近似。",
        "status": "confirmed",
    },
    {
        "id": "annotations_501",
        "statement": "POST /v1/annotations 与 POST /v1/documents/{id}/annotations 返回 501 not_implemented。",
        "evidence": "api_server.WRITES_ENABLED = False；两个路由的 availability 由它决定",
        "impact": "智能体不能通过 API 提交批注；只能提交优化建议（POST /v1/suggestions，先进暂存区）。",
        "status": "confirmed",
    },
    {
        "id": "document_facets_without_chunk_bodies",
        "statement": "document_facets 只返回抽取结果，不返回文本块正文；因此 GET /v1/documents/{id} 的 chunks 为空、chunks_available=false。",
        "evidence": "ops/analysis.py（document_facets）· api_server._read_document_detail",
        "impact": "API 客户端拿不到块正文；search 只给不超过 400 字符的摘录。",
        "status": "confirmed",
    },
    {
        "id": "related_is_title_search",
        "statement": "GET /v1/documents/{id}/related 是标题检索的近似，不是专门的文档相似度索引（回复里 method='search_title'）。",
        "evidence": "api_server._read_related 的 docstring 与 notes 字段",
        "impact": "相关文档的质量受标题影响；标题不相似的文档不会被发现。",
        "status": "confirmed",
    },
    {
        "id": "documents_list_without_summary_or_headings",
        "statement": "GET /v1/documents 的 summary 与 headings 恒为空，回复里以 unsupported 列表标注。",
        "evidence": "api_server._read_documents",
        "impact": "列表接口不是目录树；要看标题层级只能读文档本身。",
        "status": "confirmed",
    },
    {
        "id": "suggestions_need_user_acceptance",
        "statement": "POST /v1/suggestions 只把建议放进暂存区；optimization_suggestions 只有用户接受后才出现一行。",
        "evidence": "ops/optimization.py（submit 只调用 stage_change）· ops/staging.py（接受才写）",
        "impact": "建议不会自动生效；拒绝过的建议按指纹记住，不会再次被提议。",
        "status": "confirmed",
    },
    {
        "id": "loopback_only",
        "statement": "API 只监听回环地址（127.0.0.1 / ::1 / localhost），没有远程访问方式。",
        "evidence": "api_server.ApiServer.__init__ 的 _is_loopback 检查",
        "impact": "同一台机器之外无法调用；也没有 TLS。",
        "status": "confirmed",
    },
)

#: What an agent must not expect from this API at all. Kept separate from the limitations above:
#: those are gaps in a capability, these are outside the surface by design.
CANNOT: tuple[str, ...] = (
    "直接写入或修改文档正文（content 范围也只能提交变更提案，仍需人工接受）。",
    "通过 API 提交批注（/v1/annotations 在本版本返回 501）。",
    "读取文本块正文（只有检索摘录，最长 400 字符）。",
    "查询文档关系图或实体关系（本检出没有 document_relations）。",
    "一次拉取整库（分页上限：documents 100、search 50、facets/taxonomy 200、vocabulary 200、related 20）。",
    "删除文档、分类或任何数据（没有 DELETE 路由）。",
    "在非回环地址上提供服务，或绕过令牌/scope 访问。",
    "让建议自动生效（接受是用户在界面里的动作）。",
)

#: Questions this endpoint will not pretend to answer. Every entry is something a reader might
#: expect from an "implementation report" but that cannot be confirmed from here.
UNKNOWN: tuple[dict, ...] = (
    {
        "id": "current_machine_latency",
        "question": "这台机器此刻的导入/查询延迟是多少？",
        "status": "unknown",
        "why": "本接口不运行基准；上面列出的是已记录的实测值，不是在本次请求里测的。",
    },
    {
        "id": "user_corpus_retrieval_quality",
        "question": "在用户自己的语料上，三种检索模式的 recall 是多少？",
        "status": "unknown",
        "why": "基准只覆盖仓库自带的两套语料（中文 10 篇、Rust 15 章）；用户语料没有标注答案。",
    },
    {
        "id": "embedding_model_ready",
        "question": "语义检索现在可用吗？",
        "status": "unknown",
        "why": "模型的加载是惰性的；live 段里的 model_id / vectors 只说明配置，不证明模型已加载。",
    },
    {
        "id": "annotation_payload_final",
        "question": "批注接口开放后的最终请求体与行为是什么？",
        "status": "unknown",
        "why": "本版本返回 501；契约里的 payloads.annotations 是设计，不是已实现的行为。",
    },
    {
        "id": "future_agent_areas",
        "question": "还有哪些改进方向已经被计划？",
        "status": "unknown",
        "why": "仓库里有 TODO.md 的路线（实体/关系、事实、记录），但那不是本检出已实现的能力。",
    },
)


def build_implementation(
    *,
    schema_version: int,
    endpoints: Sequence[Mapping[str, object]],
    live: Mapping[str, object] | None = None,
) -> dict:
    """Assemble the report from code facts, recorded measurements and the live counts.

    ``endpoints`` is the route table already reduced to ``method/path/scope/availability`` rows;
    ``live`` is the optional result of the ``stats`` operation.  A missing ``live`` is rendered as
    ``status: unknown`` - never as zeros, which would read as an empty library.
    """
    rows = [dict(row) for row in endpoints]
    capabilities = [dict(entry) for entry in CAPABILITIES]
    capabilities.append(_api_capability(rows))
    if live is None:
        live_section: dict = {
            "status": "unknown",
            "why": "stats 操作没有返回结果；无法确认这台机器上的库规模与模型状态。",
        }
    else:
        live_section = {
            "status": "available",
            "counts": dict(live.get("counts") or {}),
            "model": dict(live.get("model") or {}),
            "db_bytes": int(live.get("db_bytes") or 0),
        }
    return {
        "kind": "implementation",
        "schema_version": int(schema_version),
        "generated_from": (
            "knowledge_base.store.SCHEMA_VERSION",
            "knowledge_base.api_server.ROUTES",
            "knowledge_base.analyze.RULES",
            "knowledge_base.help（实测值）",
            "tests/test_knowledge_base_retrieval_quality.py",
            "tests/test_knowledge_base_zh_benchmark.py",
            "TODO.md（已知缺失）",
        ),
        "live": live_section,
        "capabilities": capabilities,
        "measurements": {
            "note": "以下数字都来自仓库里已记录的实测，不是在本次请求中测得的；条件与出处逐条给出。",
            "items": [dict(item) for item in MEASUREMENTS],
            "benchmarks": [dict(item) for item in BENCHMARKS],
        },
        "known_limitations": [dict(item) for item in KNOWN_LIMITATIONS],
        "cannot": list(CANNOT),
        "unknown": [dict(item) for item in UNKNOWN],
        "how_to_suggest": {
            "endpoint": "POST /v1/suggestions",
            "scope": "annotate",
            "body": {
                "area": "string（建议的方向，例如 import / analysis / retrieval / categories / review_gate / api）",
                "title": "string（一句话建议）",
                "detail": "string（可选：具体怎么做）",
                "evidence": "string（可选：你在库或接口里看到的依据）",
                "severity": "low | medium | high（默认 medium）",
                "expected_effect": "string（可选：预期改善什么）",
            },
            "review": "建议先进「待审核变更」/「优化建议」；用户接受后才写入 optimization_suggestions。",
        },
    }
