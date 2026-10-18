# TODO — 现状、待办与验收标准

> 本文件是交接用的单一事实来源。更新时请保留"验收标准"，删掉条目时要写明原因。
> 最近一次更新：见本文件所在提交。

## 0. 怎么验证（先看这一节）

```powershell
# 全量（默认并行，约 70 秒）
.\.venv\Scripts\python.exe -m pytest tests -q --no-header

# 串行对照（排查并发问题时用）
.\.venv\Scripts\python.exe -m pytest tests -q --no-header -n0

# 只在 HEAD + 自己改的文件里跑（避免别人未提交的改动污染结论）
powershell -NoProfile -ExecutionPolicy Bypass -File ..\_bootstrap\verify-own.ps1 `
  -Label <名字> -Include <自己改的文件,逗号分隔>

# 跑任何会开窗口的脚本（保证跑完零残留）
powershell -NoProfile -ExecutionPolicy Bypass -File ..\_bootstrap\run-verified.ps1 `
  -Script <脚本绝对路径> -Label <名字>
```

注意：`-p no:xdist` **不能用**——`pyproject.toml` 的 `addopts` 里有 `-n auto`，禁用 xdist 后 `-n` 会变成非法参数。串行请用 `-n0`。

## 1. 进行中（子代理，文件互不重叠）

| 任务 | 交付物 | 验收标准 |
|---|---|---|
| 中文语料基准（回答"模型值不值"） | `tests/fixtures/zh-docs/`（10 篇原创中文文档）+ 基准测试 | 10 个可手工核对的查询；三模式 recall@5 / precision@5 / 延迟；导入耗时（带/不带嵌入）；失败案例逐条列出 |
| 用例看护 | `tests/test_suite_guard.py` + 仓库外 `check-suite-parallel.ps1` | 能抓到：用例数下降、无理由跳过、文件不再被收集、`--dist loadfile` 被移除；串并行差异脚本退出码非零 |
| 优化建议闭环 | `/v1/implementation`、`/v1/suggestions`、`optimization_suggestions` 表、界面 | 建议只进暂存区，接受才落库；拒绝不重复提；`read` 令牌 403 |
| 帮助导航树 | `ui/help.py` + 新测试 | 两级树（章节 + `##/###`）；筛选；键盘；**`help_jump` 兼容层不破**；卡片数==围栏数、复制逐字节相等 |

## 2. 已提交、尚未推送

| 提交 | 内容 |
|---|---|
| `0febb1f` | 审计顺序修复：`_record_audit` 移到 `_send` 之前（并行下真实竞态）+ 两个结构化测试的确定性修复 |
| `d8349bb` | 并行测试默认：`-n auto --dist loadfile`，`-n0` 逃生口；561 项 71 秒（原 146–172 秒） |

## 3. 清理项（收工后一次做完）

- [ ] 仓库内的 `_bootstrap/` 移到工作区（`C:\...\toolcode\_bootstrap`），**不得进提交**
- [ ] `tests/conftest.py` 归属确认；无人认领则删除（未引用的 conftest 只带来隐式行为）
- [ ] `tests/test_knowledge_base_split.py` 的改动归属确认
- [ ] 根目录 `tmp*` 残留目录清理
- [ ] `tests/test_suite_guard.py` 的 `SyntaxWarning: invalid escape '\_'`（docstring 改为 raw string）
- [ ] 上述落地后按最终 HEAD 重打本地安装包

## 4. 产品路线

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
- 聚类出候选分类 + 命名（可用 agent）
- 带弃权门控的自动归档；首次建库人工确认一遍

### 帮助文档

- 「结构化数据怎么看」章节（当前/已取代、出处、合并实体）
- 端点总表与快速上手（进行中）

## 5. 待决定

| 事项 | 说明 |
|---|---|
| 是否推送 | 本地领先远端 2 个提交；推送会触发 CI（CI 上的红是旧提交 `5a0345e`，本地已修但未实跑确认） |
| 模型去留 | 等中文基准数字：保持可选 / 换多语模型 / 从默认包移除（影响 +41 MB 与约 50 秒导入） |
| 是否恢复线上构建修理 | CI 绿 → release 才产出两个安装包；当前远端产物仍是 `97395eb`（10 月 9 日） |

## 6. 已知风险

1. **远端 Release 产物过期**：最新安装包对应 10 月 9 日的代码，与当前差距很大
2. **`/v1/annotations` 仍是 501**：agent 只能提建议/暂存，不能直接写批注
3. **`document_relations` 不存在**：关系类条目无处可存（P1 补）
4. **结构化显示的可信度**：`source` 已随 v9 补进 `document_facets`，但界面渲染结果尚未逐一目视确认
5. **本地安装包早于最近 2 个提交**：需要重打

## 7. 协作约定（血泪教训）

1. **一个文件一个写入者**；同一文件出现来源不明的改动时，先停手确认
2. **改之前先读**：本仓库已多次因"盲替换"引入过 `for`/`if` 关键字丢失、`==` 写成 `!=`、互斥断言等事故
3. 改完**立即做解析/AST 检查**，不要只看"命令退出码为 0"
4. 并行验证用 `verify-own.ps1`；开窗口用 `run-verified.ps1`（它断言零残留）
5. 提交**按批次分**，不要一次 `git add -A` 混入多个不相关改动
