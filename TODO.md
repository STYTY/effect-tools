# TODO — 现状、待办与验收标准

> 本文件是交接用的单一事实来源。更新时请保留"验收标准"，删掉条目时要写明原因。
> 最近一次核对：`d111fe3`（2026-10-19）。按本检出代码、远端 CI 与 Release 逐条核实，过期条目已删除，原因见文末附录。

## 0. 怎么验证（先看这一节）

```powershell
# 全量（默认并行，约 70 秒）
.\.venv\Scripts\python.exe -m pytest tests -q --no-header

# 串行对照（排查并发问题时用）
.\.venv\Scripts\python.exe -m pytest tests -q --no-header -n0
```

注意：`.venv` 已建立（Python 3.13 + `requirements.txt`）；重建时用 `python -m venv .venv` 后装依赖。
注意：测试还需要 `pip install -e .` —— `tests/test_catalog.py` 直接 `import effect_tools`，只装 requirements 会收集失败。
注意：`-p no:xdist` **不能用**——`pyproject.toml` 的 `addopts` 里有 `-n auto`，禁用 xdist 后 `-n` 会变成非法参数。串行请用 `-n0`。

## 1. 清理项

- [ ] `tests/conftest.py` 归属确认；无人认领则删除（未引用的 conftest 只带来隐式行为）

## 2. 产品路线

### P1 — 实体与关系（数据层）

- `entities(id, type, name, canonical, created_at)`，`UNIQUE(type, canonical)`
- `entity_mentions(entity_id, doc_id, chunk_id, surface, span_start, span_end, source, confidence)`
- `relations(id, src_kind, src_id, dst_kind, dst_id, kind, confidence, source, created_at, valid_from, valid_to)`

验收：同一设备出现在 3 篇文档 → `entities` 1 条、`entity_mentions` 3 条；关系可筛选；全部走暂存审阅。
注意：本检出**目前没有 `document_relations` 表**，知识树缺的正是这些边。

### P2 — 事实与时效

`facts(id, subject_entity, predicate, object_value, object_entity, doc_id, chunk_id, confidence, valid_from, valid_to, supersedes_id)`。
验收：写入"新版本取代旧版本"后，查询"当前版本"只返回新的；旧事实保留可追溯。

### P3 — 记录（表格）

`records(id, doc_id, chunk_id, kind, columns_json, values_json, source, confidence)`。
验收：一张 3 行设备表 → 3 条记录，字段名与表头一致。

### UI 扩展（随数据层推进）

- 实体页：类型徽章、事实表（当前/已取代）、提及（带引文）、关系、**合并实体**
- 关系视图：按主体分组的列表优先，图形视图可选（>200 节点退回列表）
- 事实视图：`主体 | 谓词 | 值 | 有效期 | 置信度 | 出处`，默认只看当前
- 记录：真 `QTableView`，每行带来源列
- 原则：不新增第四栏，用左侧"模式切换"（文档树 / 实体 / 关系 / 事实）

### 导入即建库

- 导入后自动分析（已完成）
- 聚类出候选分类 + 命名（可用 agent）——未做
- 带弃权门控的自动归档；首次建库人工确认一遍——未做

### 帮助文档

- 「结构化数据怎么看」章节（当前/已取代、出处、合并实体）——未做

## 3. 待决定

| 事项 | 说明 |
|---|---|
| 模型去留 | 中文基准已出（10 查询三模式 recall@5 均 9/10、P@5 0.51–0.54；带嵌入导入 1.63 s / 10 篇），据此在"保持可选 / 换多语模型 / 从默认包移除"之间决定（影响 +41 MB 与导入耗时） |

## 4. 已知风险

1. **`/v1/annotations` 仍是 501**：agent 只能提建议/暂存，不能直接写批注
2. **`document_relations` 不存在**：关系类条目无处可存（P1 补）
3. **结构化显示的可信度**：`source` 已随 v9 补进 `document_facets`，但界面渲染结果尚未逐一目视确认

## 5. 协作约定（血泪教训）

1. **一个文件一个写入者**；同一文件出现来源不明的改动时，先停手确认
2. **改之前先读**：本仓库已多次因"盲替换"引入过 `for`/`if` 关键字丢失、`==` 写成 `!=`、互斥断言等事故
3. 改完**立即做解析/AST 检查**，不要只看"命令退出码为 0"
4. 并行验证用 `verify-own.ps1`；开窗口用 `run-verified.ps1`（它断言零残留）。**本检出没有这两个脚本**，见 §0 的说明
5. 提交**按批次分**，不要一次 `git add -A` 混入多个不相关改动

## 附录：本次删除的过期条目与原因（2026-10-19，核对于 `d111fe3`）

| 原条目 | 删除原因 |
|---|---|
| §1 进行中：中文语料基准 / 用例看护 / 优化建议闭环 / 帮助导航树 | 四项均已落地：`tests/test_knowledge_base_zh_benchmark.py`（10 篇原创中文文档 + 10 查询实测表）、`tests/test_suite_guard.py`、`ops/optimization.py` 与 `ui/optimization.py`、`ui/help.py` 两级树；改动落在 `b0eb084`…`d111fe3` 之间 |
| §2 已提交、尚未推送（`0febb1f`、`d8349bb`） | 本检出无这两个对象；`main` 与 `origin/main` 已同步于 `d111fe3`，工作区干净 |
| §3 `_bootstrap/` 移到仓库外 | 仓库内与工作区均无 `_bootstrap/`，无可清理 |
| §3 `tests/test_knowledge_base_split.py` 的改动归属确认 | 工作区干净，该文件已随上游提交入库，没有待确认的未提交改动 |
| §3 根目录 `tmp*` 残留 | 根目录无 `tmp*` 目录 |
| §3 `test_suite_guard.py` 的 `SyntaxWarning: invalid escape '\_'` | 文件中已无该写法 |
| §3 按最终 HEAD 重打本地安装包 | Release `main-34-d111fe3` 已产出（2026-10-18 23:35），对应当前 HEAD |
| §4 帮助文档「端点总表与快速上手（进行中）」 | 已完成：`help.py`「### 5. 端点总表」 |
| §5 待决定：是否推送 | 已推送：`main` 与 `origin/main` 同步，无本地领先提交 |
| §5 待决定：是否恢复线上构建修理 | CI 对 `d111fe3` 连续绿（Main Branch CI 2m39s、Build and Release 12m15s），Release 正常产出 |
| §6 风险 1：远端 Release 产物过期 | 最新 Release 即当前 HEAD |
| §6 风险 5：本地安装包早于最近 2 个提交 | 同上，已随 `d111fe3` 重打 |
| §0 `..\_bootstrap\verify-own.ps1`、`run-verified.ps1` 用法 | 脚本不在本检出，也不在工作区；保留会误导，改用 pytest 命令（需要时自行重建） |
