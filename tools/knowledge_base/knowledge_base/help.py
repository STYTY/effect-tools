"""In-app help: what the tool does, and how to actually use it.

Written as data rather than code so it can be rendered by the same Markdown pipeline the
document preview uses (:func:`knowledge_base.render.markdown_to_html`), which means the help
looks exactly like the documents it is describing and needs no second renderer.

Every example here is one that was actually run while building the tool - real paths, real
queries, real JSON - because a help page whose examples do not work is worse than no help page.
"""

from __future__ import annotations

import re
from typing import NamedTuple

#: (section title, Markdown body). Order is the reading order in the help dialog.
SECTIONS: tuple[tuple[str, str], ...] = (
    (
        "五分钟上手",
        """
知识库把一堆 Markdown 变成本机能搜、能浏览、能读的东西。全部在本机运行，文档不会离开这台电脑。

### 1. 把文档放进来

点工具栏 **添加文件夹**，选一个有 `.md` 文件的目录。导入过程在独立进程里跑，界面不会卡，
进度条右侧可以随时 **取消**。

```
示例：选择 D:\\notes        → 导入后左侧分类树出现 📂 notes (60)
```

### 2. 浏览，而不是只会搜

不输入任何关键词，中间栏就是**文档列表**（标题 / 文本块数 / 修改时间）。左侧树里的自动视图：

| 视图 | 作用 |
|---|---|
| 全部文档 | 整库 |
| 🕘 最近查看 | 你刚读过的（存在数据库里，重启还在） |
| 🏷 标签 | 按文档头部的 `tags:` 聚合 |
| 📂 来源目录 | 每个导入过的目录 |

### 3. 搜

```
增量同步          → 融合检索，最常用
cygwin1.dll       → 全文检索就够了（精确词）
怎么提高导入速度   → 语义检索（换了说法也能找到）
```

三种模式的区别见下面「检索」一节。选中结果后右侧会**渲染整篇文档并跳到命中处**。

### 4. 读

预览区是按 Notion 风格排版的：标题层级、代码块语法高亮、表格、引用、提示卡片。
上方下拉框是**大纲**，可以跳章节；下方是 **上一篇 / 下一篇**。
""",
    ),
    (
        "检索：三种模式怎么选",
        """
| 模式 | 原理 | 什么时候用 |
|---|---|---|
| **融合检索**（推荐） | 全文 + 语义两路，按 RRF 融合排名 | 默认就用它 |
| **全文检索** | SQLite FTS5 关键词匹配（bm25 排序），中文按双字切分 | 找确切的名字、路径、报错文本、函数名 |
| **语义检索** | 本地模型把查询和文本块编码成向量后近邻检索 | 只记得"意思"、不记得用词 |

```
实测：搜「增量」       → 融合 3 条
      搜「向量检索」   → 融合 3 条
      搜「cygwin1.dll」→ 0 条（这个语料里确实没有）
```

**语义检索需要先加载模型**（工具栏右上角胶囊，见「模型」一节）。没加载时全文检索照样能用，
只是少了"换种说法也能找到"的能力。
""",
    ),
    (
        "分类树：一个文档可以属于多个分类",
        """
- 左侧树里 **新建分类 / 重命名 / 删除**，也可以**拖拽**改父级
- 把检索结果或文档**拖到分类上**即可归类
- 一个文档**可以同时属于多个分类**（比如既在 `运维手册` 又在 `编码规范`）
- 点父分类时，检索与浏览都按**递归子树**生效（包含所有子分类）
- 导入目录会自动建一个 `📂 来源` 分类并挂载其中的文档

```
示例：把「文档 051 - 索引结构」拖到 运维手册
      → 左侧计数立刻变成 运维手册 (1)，检索范围也跟着变成该子树
      再拖一次到 编码规范 → 同一篇文档同时出现在两个分类里（多归属）
```
""",
    ),
    (
        "智能梳理：抽取维度 + 归档建议",
        """
点工具栏 **智能梳理**。它对**新增或改动过的文本块**做两件事（已处理过的块会跳过，所以重复点很快）：

**⓪ 导入后自动梳理**：不必再点 —— 每次导入成功后会自动跑一遍同样的增量梳理
（实测 1826 个新文本块约 1.4 秒，只处理新增/变化的块）。设置 →「导入后自动梳理」可以关掉它，
大库一次性导入时不想等就关掉，事后点一次「智能梳理」即可。

**① 多维度抽取**（预览区下方那一行就是）：关键词、日期、版本、路径、URL、邮箱、IP、
文件体积、百分比、命令、TODO 标记、issue 号、哈希、代码标识符，以及与智能体对接后的
摘要 / 标签 / 实体 / **章节主题**。实测 60 篇 120 个块 → **972 条抽取结果、960 个关键词**，5.9 秒。

**② 归档建议**：根据分类的**分类说明**和**种子文本**，算每篇文档与各分类的相似度，给出建议。
点 **归档建议 (N)** 打开审阅：**默认只勾选分数 ≥0.9 的高置信项**，其余需要你确认后勾上（或点「全选」），
可以 **全部接受** 或 **接受所选**；一次接受超过 20 条会先确认一次。

> 建议只是建议——**接受之后才会真正归类**，不会背着你改数据库。
> 一个分类**没有种子也能出建议**：右键分类 →「分类说明…」写一句「本类收：部署步骤、回滚流程」即可，
> 说明和种子一样参与打分。
> 文档预览里会直接写出结论：`建议分类 · 运维（置信度 0.91）`；
> 最高分与第二名太接近时，它会明说 **「置信度不足，未给出建议」**，而不是猜一个错的。

```
实测：接受 120 条建议后，60 篇文档分别进入「运维手册」和「编码规范」
     单篇预览底部：建议分类 · 运维手册（置信度 0.93）
     分差不够时： 建议分类 · 置信度不足，未给出建议（最小分差 0.0300）
```
""",
    ),
    (
        "分类说明：没有种子也能给出建议",
        """
**分类说明**是一句话，说明这个分类收什么。它和种子文本一样是**原型文本**：
都会被向量化，再和文档做相似度比较。

> 右键分类 →「分类说明…」

为什么需要它：种子是"举例"，一个新分类往往一条例子都没有，这时归档建议只能空着。
写一句说明，第一天就能得到像样的建议；之后再加种子会一起参与打分。

```
示例：分类「运维」还没有任何种子，只写了一句说明：
  本类收：部署步骤、回滚流程、值班手册、故障排查与应急预案
→ 点「智能梳理」后，讲「上线与回滚」的文档得到 0.9 以上的建议

分类树上的显示：运维 (3) · 说明        ← 只有说明
                运维 (3) · 种子2 · 说明  ← 说明和种子都有
```

- 每个分类只有**一条**说明，再写一次会覆盖旧的
- 「管理种子…」里说明会标成 **【分类说明】**，可以删除；删掉后它就不再参与打分
- 说明不替代种子：例子仍然是最准的，说明负责"从 0 到 1"
""",
    ),
    (
        "章节主题：智能体读懂每个小节",
        """
导入一篇长文档时，真正想知道的是「**哪一节在讲什么**」。智能体可以按小节回答，程序把
一句话主题**存到那一节自己的文本块上**，预览区上方就会按顺序列出来。

- 请求里已经带了小节编号：任务包的 `sections.json` 有每篇文档的 `chunk_id / heading_path / text`
- 回答里用 `sections` 归属到小节（见「和智能体对接」的格式）；省略它也完全兼容旧格式
- 文档预览上方显示：`章节主题 · 回滚步骤：先摘流量，再回滚镜像   |   校验：回滚后跑冒烟`
- 每个小节的分类建议也一起存下来，并参与整篇文档的归档打分
- 没配置智能体时这一行不出现——本地规则不会假装"读懂了"

```
示例：sections.json 里的一节
  {"chunk_id": 41, "heading_path": "网络变更 > 回滚", "text": "1. 摘除新链路 2. 恢复旧路由…"}

智能体回答
  {"id": 7, "sections": [{"chunk_id": 41, "topic": "回滚步骤与校验点",
                          "labels": [{"label": "运维", "score": 0.92}]}]}
→ 预览上方出现：章节主题 · 回滚：回滚步骤与校验点
```
""",
    ),
    (
        "智能体队列：发件箱、收件箱、已处理",
        """
任务包不是一个看不见的目录：工具栏 **智能体队列** 打开一个界面，三组一目了然。

| 分组 | 里面是什么 | 能做什么 |
|---|---|---|
| **发件箱（等待智能体处理）** | 已导出、还没写结果的任务包 | 打开文件夹 / 复制提示词 / 归档（不吸收） |
| **收件箱（结果已就绪，待吸收）** | 智能体已写好 `out/result.json` | 逐条「吸收结果」，或「全部吸收」 |
| **已处理（吸收记录）** | 吸收过的任务，带时间 | 追溯"什么时候吸收了什么" |

**吸收只暂存，先看清楚会暂存什么。** 收件箱每一行的「将暂存」列就是预览，例如
`将暂存：章节主题 12 · 分类建议 7 · 变更提案 1`；鼠标悬停有分项明细。它用的是和真正暂存
**同一套规则**（未知分类丢弃、小节编号必须属于该文档），所以预览的数字就是「待审核变更」里的条数。

- 吸收**不写**任何抽取或正文：全部条目进入「待审核变更」，逐条（或勾选）接受后才写入
- 接受一条才写一条；`already_present` 的条目会自动标成「已存在」，不会被重复写入
- `enrich` 的正文补充仍然走「变更提案」的审阅流程；拒绝的条目会被记住，不会再次提议
- 「归档」只把任务移到 `processed/`，**不吸收**——"不想要这个结果"和"要应用这个结果"是两件事
- 智能体提议的**新分类**是一个「新分类」条目：在「待审核变更」里接受后才真正建出来，并把提议它的文档归进去
- 顶部有队列根目录、「打开目录」「复制路径」「立即扫描」（等于跑一遍定时扫描）
- 空的时候不是空白框，每组的灰字会告诉你下一步该做什么

```
示例：智能体队列 → 收件箱（结果已就绪，待吸收） (1)
   task-20261018-110000-1234   2026-10-18 11:00   3   ← 将暂存：章节主题 9 · 分类建议 5
   选中它 → 「吸收结果」→ 任务移动到「已处理」，收件箱变空，条目进入「待审核变更」
   在「待审核变更」里接受后，文档预览才出现章节主题

空状态示例：还没有任务包：导入文档或点「AI 整理」后会出现。
```
""",
    ),
    (
        "种子：让分类建议变准",
        """
在**分类上点右键** → 「添加种子文本…」，一行一条。分类建议就是用这些种子与文档做相似度比较得出的。
同一菜单里的 **「分类说明…」** 是它的轻量替代：一句「本类收：…」，新分类没有种子时也能出建议。

```
运维手册 的种子示例：
部署、监控、故障排查、日志与备份的运维操作说明
服务器巡检、容量规划与应急预案

编码规范 的种子示例：
代码风格、命名约定、目录结构与提交信息规范
单元测试编写、评审清单与静态检查配置
```

每类 **2–5 条**就能跑。分类树上会显示 `运维手册 (60) · 种子2`；
只写了说明、没写种子时显示 `运维手册 (60) · 说明`。

**怎么读分数**：≥0.9 很像；0.7–0.9 可能相关，建议看一眼；<0.5 通常不值得接受。
分差太小（最高分与第二名太接近）时，程序会直接说「置信度不足，未给出建议」，而不是硬猜。

右键菜单里还有「管理种子…」可以删除种子或说明，以及「只梳理此范围」只处理该分类子树。
""",
    ),
    (
        "和智能体对接（OpenCode 等）",
        """
本工具**不绑定任何命令行参数**——接口是**文件收件箱**。OpenCode 明天改了 CLI 也不影响。

### 目录结构

```
%LOCALAPPDATA%\\effect-tools\\agent-queue\\
├── pending\\<任务>\\
│   ├── README.md          ← 给智能体的指令（写明结果写到哪个绝对路径）
│   ├── task.json          ← 文档编号列表、候选分类、JSON schema
│   ├── documents\\12.md    ← 每篇文档一个文件，文件名就是编号
│   ├── sections.json      ← 每篇文档的小节编号 / 标题路径 / 正文（写 sections 时用）
│   └── out\\               ← 智能体把 result.json 写这里
└── processed\\<任务>\\      ← 吸收后自动归档，留作审计
```

### 三步走

1. 设置 → 智能体区 → **导出任务包**（默认每 8 篇一个任务），或打开一篇文档点 **「AI 整理」**
2. 在「智能体队列 → 发件箱」选中任务 → **「复制提示词」**，粘给 OpenCode 即可

```
cd %LOCALAPPDATA%\\effect-tools\\agent-queue\\pending\\task-20261007-120000-1234
opencode
# 会话里说：读取当前目录，按 README.md 处理 documents/ 里的每篇 Markdown，
#           把结果写到 out/result.json；只写这个 JSON 文件，不要改其它文件
```

3. 回到界面，在「智能体队列 → 收件箱」点 **「吸收结果」**（或「全部吸收」）

### 结果格式

```json
{
  "documents": [
    {
      "id": 12,
      "summary": "一句话摘要",
      "tags": ["增量同步", "向量缓存"],
      "entities": [{"label": "版本", "value": "v1.2.0"}],
      "labels": [{"label": "运维手册", "score": 0.9}],
      "sections": [{"chunk_id": 41, "topic": "回滚步骤与校验点", "labels": [{"label": "运维手册", "score": 0.88}]}]
    }
  ]
}
```

- 也可以**逐篇写** `out\\12.json`、`out\\13.json`（两种都收）
- 填不出来的字段省略即可，不要编造；候选分类**只能从 README 列出的里选**
- `sections` 里的 `chunk_id` 必须取自 `sections.json`；写错编号的那一节会被丢弃（不会错挂到别的文档）
- 空库（还没有你自己的分类）时不要硬套「来源」分类，用 `suggested_categories` 自由提议，
  确认后才建分类
- 有人想提议**修改/补充正文**时，用 `enrich` 字段（这会变成待审提案，不会直接改写）：

```json
{"documents": [{"id": 12, "enrich": [{"title": "补充说明", "text": "这段代码的作用是……"}]}]}
```

### 为什么这样设计

| 保险 | 效果 |
|---|---|
| 不调用 CLI、不解析 stdout | 智能体换参数、换输出格式都不影响 |
| 人也行 | 用编辑器手写那个 JSON 一样能吸收 |
| 坏 JSON 不吞 | 留在 `pending\\` 并报告原因，修好再点一次 |
| 幂等 | 吸收后任务移走，重复扫描不会写两遍 |
| 未知分类丢弃 | 智能体编造的分类名不会进库 |
""",
    ),
    (
        "本机 HTTP API：智能体直接读库",
        """
不想每次导出任务包？打开 **设置 → 智能体访问**，知识库会在本机回环地址上开一个小 HTTP 服务，
智能体拿令牌就能直接查**实时**数据库，而不是一份导出快照。服务只监听 `127.0.0.1`，
端口每次启动随机分配，所以**不要写死地址** —— 地址在数据库旁边的 `api.json` 里。

### 1. 地址与令牌

- 地址：`api.json` 的 `url` 字段，例如 `http://127.0.0.1:53194`。默认数据库是
  `%LOCALAPPDATA%\\effect-tools\\knowledge.db`，说明文件就是同目录的 `api.json`
- 令牌：在 **设置 → 智能体访问** 点「创建令牌」，选权限（`read` 只读 / `annotate` 批注 /
  `content` 内容提案）和有效期（1 小时 / 24 小时 / 7 天 / 30 天 / 永不过期）
- **明文只显示一次**：关掉设置窗口就再也看不到，只能吊销后重建
- 每个请求都要带 `Authorization: Bearer <token>`；没有、过期或已吊销一律返回 401

读地址（PowerShell）：

```powershell
$api = Get-Content "$env:LOCALAPPDATA\\effect-tools\\api.json" -Raw | ConvertFrom-Json
$api.url
```

同一条命令的一行版（写进 agent 的脚本时常用）：

```bash
python -c "import json,os;print(json.load(open(os.path.join(os.environ['LOCALAPPDATA'],'effect-tools','api.json'), encoding='utf-8'))['url'])"
```

> `api.json` 只是提示：程序崩溃后它可能还在。读到 `url` 后先用 `/v1/whoami` 试一下，
> 连不上就说明 API 没开，按下面的文件收件箱方式处理。

### 2. 用 curl 试一下

在 Git Bash / WSL / cmd 里直接执行；PowerShell 里请写 `curl.exe`，否则 `curl` 是
`Invoke-WebRequest` 的别名，不认下面的参数。

`whoami` 返回令牌权限、库的计数和 API 版本，用来确认「地址 + 令牌」都对上了：

```bash
curl -H "Authorization: Bearer $KB_API_TOKEN" "$KB_API_URL/v1/whoami"
```

搜索（`mode` 可选 `hybrid` / `fts` / `vector`）：

```bash
curl -H "Authorization: Bearer $KB_API_TOKEN" \\
  "$KB_API_URL/v1/search?q=回滚&mode=hybrid&limit=5"
```

不确定端点、鉴权头或写入格式时，让服务自己说明：

```bash
curl -s -H "Authorization: Bearer $KB_API_TOKEN" \\
  http://127.0.0.1:<port>/v1/contract | jq .
```

不确定怎么对接时，先请求 `/v1/contract`：它返回鉴权方式、端点清单、写入格式和一段可直接贴进提示词的 `agent_brief`。

### 3. Python（标准库，不用装依赖）

```python
import json
import os
import urllib.parse
import urllib.request

query = urllib.parse.urlencode({"q": "回滚", "mode": "hybrid", "limit": 5})
request = urllib.request.Request(
    f"{os.environ['KB_API_URL']}/v1/search?{query}",
    headers={"Authorization": f"Bearer {os.environ['KB_API_TOKEN']}"},
)
with urllib.request.urlopen(request, timeout=30) as response:
    payload = json.load(response)

for hit in payload["hits"]:
    print(hit["score"], hit["title"], hit["heading_path"])
```

### 4. 把令牌交给智能体

**令牌是密码。** 拿到它就能读整个库，所以不要写进任务包、README、代码仓库、日志或截图：
任务包会被复制、转发、归档，令牌会跟着一起泄漏。正确做法是只放进智能体自己的环境变量：

```powershell
$env:KB_API_URL = (Get-Content "$env:LOCALAPPDATA\\effect-tools\\api.json" -Raw | ConvertFrom-Json).url
$env:KB_API_TOKEN = "创建令牌时显示的那一串"
```

请求头长这样（每个请求都要带）：

```http
GET /v1/whoami HTTP/1.1
Host: 127.0.0.1:53194
Authorization: Bearer <token>
```

- 泄露后立刻去 **设置 → 智能体访问** 的令牌表格点「吊销」，吊销立即生效：同一个令牌的
  **下一个请求**就会收到 401；到期也会自动失效
- 轮换：先建新令牌交给智能体，确认能用后再吊销旧的，不要反过来
- 记不清是哪一份令牌：表格里只显示前缀（前 8 个字符），足够分辨，但无法还原明文

### 5. 端点总表

完整清单（14 个路由）。`作用域` 是令牌至少要有的 scope；`可用性` 为 **501** 的接口本版本还没开放，
调用会返回 `501 not_implemented`，重试无用。

| 方法 | 路径 | 作用域 | 可用性 | 用途 |
|---|---|---|---|---|
| `GET` | `/v1/contract` | read | 可用（live） | 自描述：鉴权、端点清单、请求体、错误码与 `agent_brief` |
| `GET` | `/v1/implementation` | read | 可用（live） | 本检出的实现报告：能力、实测数字、已知限制、做不到的事 |
| `GET` | `/v1/whoami` | read | 可用（live） | 令牌范围、版本、库的计数 |
| `GET` | `/v1/taxonomy` | read | 可用（live） | 分类树，含说明、种子数和文档数 |
| `GET` | `/v1/vocabulary` | read | 可用（live） | 已有标签，以及 keyword / entity / label 等维度的取值 |
| `GET` | `/v1/documents` | read | 可用（live） | 文档分页列表（`query` / `since` / `limit`） |
| `GET` | `/v1/search?q=&mode=` | read | 可用（live） | 检索结果，`mode` 取 `hybrid` / `fts` / `vector`，带 `chunk_id` 与摘录 |
| `GET` | `/v1/facets?dimension=` | read | 可用（live） | 某个维度的取值与文档数 |
| `GET` | `/v1/suggestions?status=` | read | 可用（live） | 优化建议列表：`pending` / `accepted` / `rejected` / `implemented` |
| `POST` | `/v1/suggestions` | annotate | 可用（live） | 提交一条优化建议；只进暂存区，不写库 |
| `POST` | `/v1/annotations` | annotate | 501 | 提交批注（本版本未开放） |
| `GET` | `/v1/documents/{id}` | read | 可用（live） | 单篇文档详情与 facets |
| `GET` | `/v1/documents/{id}/related` | read | 可用（live） | 相关文档（标题检索的近似，不是关系索引） |
| `POST` | `/v1/documents/{id}/annotations` | annotate | 501 | 给单篇文档提交批注（本版本未开放） |

### 快速上手（最小调用顺序）

```
1. GET  /v1/contract       先读契约；端点、鉴权或写入格式不确定时以它为准
2. GET  /v1/whoami         确认令牌 scope 与库规模
3. GET  /v1/documents      拿文档 id（可加 query / since / limit）
4. POST /v1/annotations    提交批注 —— 本版本返回 501，暂时跳过
5. POST /v1/suggestions    提交一条优化建议（scope=annotate，先进暂存区）
```

`GET /v1/implementation` 是第 0 步的补充：想知道这个工具现在能做什么、实测数字、已知限制，
以及建议该往哪儿提，先读它。

### 6. 写入走审阅：先暂存，不直接改库

这一阶段批注写入还没开放：`POST /v1/annotations` 返回 **501**。**任何权限的令牌都不能直接改正文**——
`content` 能做的也只是「提案」，最终仍要你在「待审核变更」里逐条接受。

`POST /v1/suggestions` 是**可用**的，但它同样只把建议放进暂存区（`staged_changes`，kind=`suggestion`）：
在「优化建议」里接受后才写入 `optimization_suggestions`，拒绝则不写任何一行，并记住这条建议，
下次不会再提。用 curl 提交一条：

```bash
curl -s -X POST -H "Authorization: Bearer $KB_API_TOKEN" \\
  -H "Content-Type: application/json" \\
  -d '{
        "area": "retrieval",
        "title": "为相关文档建一个真正的相似度索引",
        "detail": "现在 related 只是标题检索",
        "evidence": "related 的回复里 method=search_title",
        "severity": "medium",
        "expected_effect": "相关文档不再依赖标题用词"
      }' \\
  "$KB_API_URL/v1/suggestions"
```

同样的两件事用 Python 标准库（读实现报告 + 提交建议）：

```python
import json
import os
import urllib.request

base = os.environ["KB_API_URL"]
headers = {
    "Authorization": f"Bearer {os.environ['KB_API_TOKEN']}",
    "Content-Type": "application/json",
}

with urllib.request.urlopen(
    urllib.request.Request(f"{base}/v1/implementation", headers=headers), timeout=30
) as response:
    report = json.load(response)
print(report["schema_version"], [item["id"] for item in report["known_limitations"]])

payload = {
    "area": "retrieval",
    "title": "为相关文档建一个真正的相似度索引",
    "detail": "现在 /v1/documents/{id}/related 只是标题检索",
    "evidence": "related 的回复里 method=search_title",
    "severity": "medium",
    "expected_effect": "相关文档不再依赖标题用词",
}
request = urllib.request.Request(
    f"{base}/v1/suggestions",
    data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
    headers=headers,
    method="POST",
)
with urllib.request.urlopen(request, timeout=30) as response:
    print(json.load(response)["result"])  # staged
```

```text
待审核变更 (2)
  [ ] 章节主题 · 回滚步骤与校验点
  [ ] 变更提案 · 补充说明：这段命令要先摘流量

接受一条才写一条；不勾选就不会改库。
```

智能体让程序收下的东西（章节主题、分类建议、变更提案、新分类、优化建议）**全部先暂存**，
在「待审核变更」里一条一条接受后才真正写入；拒绝的条目会被记住，不会反复出现。
优化建议另有一个按状态查看的「优化建议 (N)」窗口，可以逐条接受 / 拒绝 / 标记已实现。

### 7. 不能发 HTTP 的智能体：还是文件收件箱

有些 agent 只能读写文件。设置 → **导出任务包**，把目录交给它，让它只写一个
`out\\result.json`；回界面在「智能体队列 → 收件箱」点「吸收结果」，条目同样先进暂存：

```text
%LOCALAPPDATA%\\effect-tools\\agent-queue\\pending\\task-20261018-120000-1234\\
  README.md        给智能体的完整说明
  task.json        机器可读的元数据
  documents\\12.md  每篇文档一个文件，文件名就是编号
  sections.json    小节编号 / 标题路径 / 正文
  out\\result.json  ← 智能体只写这一个文件
```

```json
{
  "documents": [
    {
      "id": 12,
      "summary": "一句话摘要",
      "tags": ["增量同步", "向量缓存"],
      "labels": [{"label": "运维手册", "score": 0.9}],
      "sections": [{"chunk_id": 41, "topic": "回滚步骤与校验点"}]
    }
  ]
}
```

> 两种接法可以混用：能发 HTTP 的智能体用 API 查实时库，不能的用任务包；
> 无论哪一种，写回的内容都要经过「待审核变更」。更完整的任务包格式见
> 「和智能体对接（OpenCode 等）」一节。
""",
    ),
    (
        "审阅门控：锁定与变更提案",
        """
**已经检阅过的内容，不会被静默覆盖。**

| 情况 | 行为 |
|---|---|
| 块未锁定 | 增量同步照旧直接写入 |
| 块已锁定，新内容与批准版本**一致** | 跳过 |
| 块已锁定，新内容**不一致** | **不覆盖**，生成一条「变更提案」等你审阅 |

因此源文件被改动、或智能体提议补充正文时，你会在 **变更提案 (N)** 里看到**旧内容与新内容并排对照**，
逐条 **接受** 或 **拒绝**。

- **接受** → 写入新内容，并按新内容重新锁定（已检阅状态更新）
- **拒绝** → 内容保持不变，同一条提案不会再次出现

锁定记录的是**被批准内容的哈希**，所以"这是不是我批准过的版本"是可判定的，不靠时间戳猜。

```
示例：你在库里把某段说明改好并检阅通过（该块已锁定）
      之后源文件被改回旧版本、或增量同步带来别的写法
      → 界面出现「变更提案 (1)」，库里那段内容仍然是你批准的那一版
      点接受 → 采用新写法并按新哈希重新锁定；点拒绝 → 保持现状且不再重复打扰
```
""",
    ),
    (
        "模型：语义检索的动力",
        """
模型只干一件事：**把文字变成向量**，用来"按意思搜索"。它不会写文章、不回答问题——
它是个编码器，不是聊天模型。

| 项 | 数值 |
|---|---|
| 模型 | `BAAI/bge-small-zh-v1.5`（ONNX，512 维） |
| 许可 | **MIT，可免费商用** |
| 体积 / 耗时 | 90.4 MB；下载约 20–30 秒（国内镜像） |
| 是否必须 | **不是**。不加载时全文检索、浏览、分类、预览全部照常 |

**一键加载**：点右上角模型胶囊。它会按顺序尝试下载源：**hf-mirror.com → huggingface.co**，
支持**断点续传**（中断后重跑从已下载的字节继续），下载完自动加载并预热。

**两个安装包**：

| 安装包 | 说明 |
|---|---|
| 精简版 | 不含模型，首次点「一键加载模型」时下载 |
| 预置模型版 | 内含 90.4 MB 模型，**完全离线可用**，装完即可语义检索 |

**离线模型包**：设置里可以「导出离线模型包」把已下载的模型打成 zip 给同事，对方用「导入离线模型包」即可，
全程不需要联网。

> 下载失败怎么办：设置里看「下载源（按顺序）」，或直接换用预置模型版安装包；
> 也可以在设置里手工指定模型目录，把别人给的模型文件夹放进去。

```
示例：设置 → 模型目录 → 选 D:\\models
      把同事给的 models--Qdrant--bge-small-zh-v1.5 文件夹放进去
      回到界面点模型胶囊 → 显示「● 已加载 512 维 · MIT」即可使用语义检索

无网环境示例：同事在自己机器上 设置 → 导出离线模型包 → 得到 bge-small-zh-v1.5.zip
             你这边 设置 → 导入离线模型包 → 选那个 zip → 点一键加载模型
```
""",
    ),
    (
        "快捷键",
        """
| 按键 | 作用 |
|---|---|
| `Ctrl+F` | 聚焦检索框 |
| `Esc` | 清空检索，回到浏览 |
| `Ctrl+E` | 回到浏览视图 |
| `F5` | 刷新（分类、标签、最近查看、建议数、队列状态） |
| `Alt+←` / `Alt+→` | 上一篇 / 下一篇 |
| 双击分类 | 重命名 |
| 右键分类 | 添加种子 / 管理种子 / 只梳理此范围 |
""",
    ),
    (
        "名词解释",
        """
界面上出现的几个词，一句话一个，按你会遇到的顺序：

| 名词 | 一句话解释 |
|---|---|
| **种子** | 你给某个分类写的几条示例文本（右键分类 →「添加种子文本…」）。归档建议就是文档与这些示例的相似度比较，没有种子就没有建议。 |
| **分类说明** | 一句话说明分类收什么（右键分类 →「分类说明…」，如「本类收：部署步骤、回滚流程」）。它和种子一样参与打分，所以新分类没有种子也能出建议。 |
| **章节主题** | 智能体按小节给出的一句话主题，存在那一节的文本块上，预览区上方按顺序显示。没接智能体时不会出现。 |
| **智能体队列** | 工具栏「智能体队列」：发件箱（等结果）、收件箱（可吸收，先显示将暂存多少条）、已处理（吸收记录）。 |
| **抽取维度** | 「智能梳理」从正文里按规则抽出的字段类别：关键词、日期、版本、路径、URL、邮箱、IP、百分比、命令、TODO、issue 号、哈希、代码标识符……预览区下方那行 `抽取维度 · …` 就是它。 |
| **归档建议** | 系统给出的一条"这篇文档更像哪个分类"的候选，带 0–1 的分数。**只是建议**，你在「归档建议 (N)」里接受之后才会真正归类。 |
| **置信度不足** | 最高分与第二名太接近，猜一个只会是错的，所以程序明说「置信度不足，未给出建议」，而不是硬给一个分类。 |
| **变更提案** | 已经「已检阅」的内容被源文件或智能体改动时，不直接覆盖，而是排进「变更提案 (N)」等你逐条对照、接受或拒绝。 |
| **优化建议** | 智能体对**工具本身**的改进建议（读 `/v1/implementation` 后提交）。同样先进暂存区，在「优化建议 (N)」里接受才记录，落实后可以标记为已实现。 |
| **锁定 / 已检阅** | 预览区点「锁定检阅」把当前文本块标记为已批准，并记下它的内容哈希。之后增量同步不会静默覆盖它，改动会变成变更提案。 |
| **任务包 / 吸收** | 设置里「导出任务包」或文档预览的「AI 整理」把待处理文档写成一批目录交给智能体；智能体把结果放进 `out\\result.json` 后，在「智能体队列」里点「吸收结果」收进库里。 |
| **融合检索** | 同时跑全文（FTS5）与语义（向量）两路检索，再按 RRF 融合排名——精确词和"换了说法"都能命中。 |

```
实测（60 篇语料）：搜索「增量」        → 融合 3 条
                    搜索「cygwin1.dll」 → 0 条（这个语料里确实没有）
读法：归档建议分数 ≥0.9 很像；0.7–0.9 看一眼再接受；<0.5 通常不值得接受
```
""",
    ),
    (
        "对接 code agent（接口示例）",
        """
知识库不需要知道你的 agent 是什么、用什么命令——**接口就是文件系统**。两种接法，任选其一。

### 接法一：命令模板（程序直接调用你的 agent）

设置 →「智能体命令」里填一条命令模板，程序会把提示词交给它，然后读它写出的 JSON。

| 占位符 | 会被替换成 |
|---|---|
| `{prompt}` | 完整提示词（用它时程序通过参数传入，不开 stdin） |
| 不给 `{prompt}` | 提示词写在 stdin 里（走 JSON 请求） |

```
实测示例（OpenCode）：
  opencode run {prompt}

实测示例（任意支持 stdin 的 CLI）：
  my-agent --json

其他可用占位：{timeout} 之外还可设 环境变量 KB_AGENT_TIMEOUT（秒，默认 180）
```

> 中文提示词必须能正确编码。程序已经给子进程设了 `PYTHONIOENCODING=utf-8` 和
> `PYTHONUTF8=1`，否则基于 Python 的桥会死在 `UnicodeEncodeError`。

### 接法二：文件收件箱（agent 完全不用改）

设置 →「导出任务包」会写出这样一批目录，交给任何 agent（或人）读：

```
<队列根>\agent-queue\\pending\\<任务号>\\
  README.md            给 agent 看的完整说明（含输出格式与规则）
  task.json            机器可读的元数据
  documents\\<id>.md   每篇待处理的文档，文件名就是文档编号
  out\\                把你的结果写到这里
```

agent 要做的只有一件事：**在 `out\\result.json` 写出一个 JSON**。写完之后回界面点
「吸收智能体结果」，程序就会收进库里；`enrich` 字段不会直接改文档，而是变成一条
「变更提案」等你审阅。

**结果 JSON 示例**（字段填不出来就省略，不要编造）：

```json
{
  "documents": [
    {
      "id": 12,
      "summary": "一句话摘要",
      "tags": ["增量同步", "内容寻址"],
      "entities": [
        {"label": "系统", "value": "effect-tools"},
        {"label": "版本", "value": "v1.2.0"}
      ],
      "labels": [{"label": "知识库设计", "score": 0.9}],
      "sections": [
        {"chunk_id": 41, "topic": "回滚步骤与校验点", "labels": [{"label": "知识库设计", "score": 0.88}]}
      ],
      "suggested_categories": [{"name": "运维", "reason": "这一节讲部署与回滚"}],
      "enrich": [{"title": "补充说明", "text": "建议补充进正文的内容……"}]
    }
  ]
}
```

| 字段 | 含义 | 限制 |
|---|---|---|
| `id` | 输入文档编号（就是 `documents\\` 下的文件名） | 必需的匹配键 |
| `summary` | 一句话摘要 | 可省略 |
| `tags` | 3–6 个短关键词 | 可省略 |
| `entities` | 具体事实：系统、版本、文件、日期、人名 | 可省略 |
| `labels` | 归类，**只能从 README 给出的候选分类里选**，`score` 取 0–1 | 可省略 |
| `sections` | 按小节的 `chunk_id` 给一句话 `topic` 和 `labels`；编号在 `sections.json` 里 | 可省略，省略＝旧格式 |
| `suggested_categories` | 自由提议新分类名（`name` + `reason`）；**只记录，不自动建** | 空库时用它代替 `labels` |
| `enrich` | 提议补充正文；**不会直接改写**，会成为变更提案 | 只写有把握的，不要用它删改原文 |

> **候选分类里不包含「来源」分类。** 导入目录会自动建一个 📂 来源分类（例如 `corpus`），
> 那是导入记账，不是分类体系。一个刚建好的库如果还没有你自己的分类，README 不会让你
> "只从这个列表里选"，而是让你用 `suggested_categories` 自由提议；提议只进队列，
> 等你在「待审核变更」里接受后才真正建出来。

也可以在 `out/` 下按文档编号分别写 `<id>.json`，两种写法程序都接受。

### 接法三：投递文件夹（最省事）

设置 →「投递文件夹」指定一个目录，之后**把文件丢进去就不用管了**：

```
<投递根目录>\\
  inbox\\        ← 你把 .md / .txt / .json 丢这里
  documents\\    ← 程序自动生成的 Markdown（会被索引进库）
  processed\\    ← 处理完的原文件搬到这里，所以不会被重复处理
```

- 支持的扩展名可在设置里改，默认 `.md .markdown .txt .json`
- `.txt` 和 `.json` 会被自动包成 Markdown（JSON 套代码围栏，避免花括号被当成结构）
- 刚写入的文件会先等约 3 秒（防止读到只写了一半的文件）
- 定时扫描会自动消化；也可以点「立即消化」不等定时

```
示例：把一份会议纪要丢进 inbox
      D:\\watch\\inbox\2026-10-08-评审会.txt
      → 自动生成 D:\\watch\\documents\2026-10-08-评审会.md 并索引进库
      → 原文件移到 D:\\watch\\processed\2026-10-08-评审会.txt
      → 中间栏搜索「评审会」即可命中
```

### 排查

| 现象 | 原因与处理 |
|---|---|
| 命令模式没反应 | agent 不在 PATH，或命令模板写错。程序把超时/非零退出都降级为失败结果，不会让界面卡住 |
| 中文变成乱码或直接失败 | 提示词编码问题；确认命令行模板支持 UTF-8 |
| 收件箱丢进去没动静 | 看设置里的扫描开关与间隔；或点「立即消化」；扩展名是否在允许列表里 |
| 结果吸收不到 | `result.json` 位置不对（必须在 `out\\` 下），或 JSON 语法错误 |
| 想确认写没写进去 | 顶栏 `F5` 刷新后看文档数；或命令行 `knowledge-base.exe --db <库> stats` |
""",
    ),
    (
        "安装、提权与「发布者未知」",
        """
安装包在别人机器上会遇到两个和程序本身无关的问题，这里讲清楚，省得当成缺陷排查。

### 为什么一定会弹 UAC

安装包要写 `C:\\Program Files` 和注册表 HKLM，所以清单里声明了 `RequestExecutionLevel admin`。
**双击就弹管理员授权是设计如此**；没有它反而会在解压阶段以「拒绝访问」失败。

### 「发布者未知」/ SmartScreen 只能靠签名

看到「Windows 已保护你的电脑」或发布者显示为**未知**，原因是**文件没有 Authenticode 签名**：
这不是打包参数能改的，也不是安装脚本的问题。签名需要**代码签名证书**，必须向受信任的 CA
实名申请（付费），程序无法自己生成。

拿到证书后这样接入（证书不要放进仓库）：

```powershell
# 方式一：.pfx 文件
.\\scripts\\sign_artefacts.ps1 -PfxPath C:\\secrets\\codesign.pfx -PfxPassword <密码>

# 方式二：证书存储里的指纹（命令行不带密码）
.\\scripts\\sign_artefacts.ps1 -Thumbprint 0123456789ABCDEF...

# 让安装包构建顺便签名
powershell -NoProfile -ExecutionPolicy Bypass -File .\\scripts\\build_installer.ps1 -Sign
```

| 环境变量 | 作用 |
|---|---|
| `ET_SIGN_PFX` | `.pfx` 路径；设了它构建时会自动签名，不必加开关 |
| `ET_SIGN_PFX_PASSWORD` | 上面那个 `.pfx` 的密码 |
| `ET_SIGN_THUMBPRINT` | 证书指纹（从 Windows 证书存储选） |
| `ET_SIGN_TIMESTAMP` | 时间戳服务器，默认 `http://timestamp.digicert.com` |

签名用 SHA-256 + RFC 3161 时间戳，**证书过期后签名依然有效**；签完会逐个用
`Get-AuthenticodeSignature` 复核。没配证书时脚本说明缺什么并正常退出；加 `-Require`（或安装包
构建的 `-RequireSign`）则直接报错，**避免发布时忘了签名却没人发现**。

> 签名解决的是「发布者是谁」，**SmartScreen 信誉是另一回事**：签名后信誉逐步积累，
> 想立刻消除警告需要 EV 证书，这不是脚本能替代的。

### 安装后自查三件事

1. 右键安装包 → 属性 → 数字签名：有签名才算签成功；
2. 属性 → 详细信息：应显示产品名与公司名（未签名也有，版本资源是嵌进去的）；
3. 安装目录：根目录只有 `effect-tools.exe`，三个子工具各在 `tools\\` 下自己的目录里 ——
   **不要手工移动**，启动器按这个结构查找。
""",
    ),
    (
        "投递文件夹：把文件丢进去就入库",
        """
这一节回答「监听是怎么用的、在哪里设置」。**入口只有一个**：

> 设置 → 定时扫描 → **投递文件夹**

指定一个目录后，目录里会自动生成三个子文件夹：

```
<你指定的目录>\\
  inbox\\        ← 你把 .md / .markdown / .txt / .json 丢这里
  documents\\    ← 程序转换出的 Markdown，被索引的就是它
  processed\\    ← 处理完的原文件搬到这里（可在设置里关掉保留）
```

### 怎么用

1. 设置里点 **选择…** 挑一个目录（比如 `D:\\watch`），或直接键入路径
2. 点 **打开** 会用资源管理器打开 `inbox`
3. 把文件拖进 `inbox` —— **不用再做别的**
4. 定时扫描会自动消化；不想等就点 **立即消化**

消化完成的文件会：入库 → 自动归入一个以目录名命名的分类 → 原文件离开 `inbox`。
状态行会显示 `已启用，还没有文件被消化` 或 `上次消化 3 个文件，归入分类 #4`。

### 与「智能体任务队列」的区别（这两个不是一个东西）

| | 方向 | 谁产生内容 | 在哪设置 |
|---|---|---|---|
| **投递文件夹** | 外面 → 入库 | 你或智能体丢**新文档**进来 | 设置 → 定时扫描 |
| **任务队列** | 库 → 智能体 → 库 | 程序导出待处理文档，智能体写回结果 | 设置 → 智能体 |

一句话：**投递文件夹是"把新文档拿进来"，任务队列是"把库里的文档拿出去加工"**。

### 几个细节

- **扩展名可配**，默认 `.md .markdown .txt .json`；不在列表里的文件会被忽略（原样留在 inbox）
- `.txt` 与 `.json` 会被包成 Markdown 文档，JSON 套代码围栏 —— 否则里面的花括号会被当成 Markdown 结构
- 刚写入不到约 3 秒的文件会等下一轮，避免读到写了一半的内容
- 原文件**总是**离开 `inbox`，那个移动就是"已处理"的标记；设置里只决定它是保留到 `processed` 还是被删除
- 已经入库的文档不会因为原文件被移走而消失，也不受"清除投递文件夹"影响

### 排查

| 现象 | 原因 |
|---|---|
| 丢进去没反应 | 没设投递文件夹（**默认是不启用的**）；或扩展名不在允许列表；或定时扫描被关了且没点「立即消化」 |
| 状态说"失败 1 个" | 文件读取失败或转换失败，详情看设置里那行状态 |
| 找不到文档 | 点 `F5` 刷新；它归在按目录名新建的分类下，也在「知识树 → 按归档分类」里 |
""",
    ),
    (
        "知识树：两种粒度、五个视角",
        """
工具栏的 **知识树：…** 按钮是一个菜单（不是循环切换），提供五个视角，分两种粒度。

### 全库视角（建议先看这两个）

**按知识主题（全库）** —— 整库聚合成 **维度 → 取值 → 文档**：

```
keyword
├─ example.com —— 5 篇         ← 同一主题横跨多篇时只出现一次
│   ├─ 知识库增量同步设计
│   ├─ 测试计划：增量同步与审核门
│   └─ …（其余 3 篇）
└─ todo —— 4 篇
```

它回答的是「**这一批文档整体在讲什么**」。同一个词出现在五篇文档里，这里是**一个**节点，
而在单篇视角里会散成五个互不相干的节点。

只命中 1 篇的取值不算"主题"，默认折叠，并在顶部告诉你折叠了多少个。
想只看横跨多篇的，可以直接从菜单选（`min_docs=2`）。

**按归档分类** —— **分类 → 文档 → 维度 → 取值**，和左栏分类树对齐，
用来回答「这个分类里积累了哪些知识」。

### 单篇视角

| 视角 | 骨架 | 回答什么问题 |
|---|---|---|
| 按标题层级 | 来源 → 文档 → H1/H2/H3 | 这篇文档的提纲 |
| 按目录结构 | 来源 → 目录 → 文档 | 内容在磁盘上的归属 |
| 按梳理结果 | 来源 → 文档 → 维度 → 取值 | 每篇各自抽出了什么 |

### 前提与注意

- **主题取值来自「智能梳理」**。没跑过梳理时，全库视角是空的 —— 界面会明说这一点，并指向那个按钮
- 知识树渲染在阅读区里，所以 `Ctrl+F` 能搜它、能选中复制，也能整体粘到别处
- 它只读已建好的索引，**不加载模型**，所以在导入或梳理进行中也能随时打开
- 中文关键词按 **bigram** 计频（没有分词器），所以「增量同步」会显示成「增量」和「同步」两条。
  这是已知限制，不是抽取失败
""",
    ),
    (
        "导出整理稿：把知识库变成一份分层级的 Markdown",
        """
把整个知识库（或一个分类）导出成 **一个分层级的 Markdown 文档**，用来交付、归档或贴进 Wiki。

> 工具栏 **导出整理稿** → 选范围与组织方式 → 开始导出

### 文档长什么样

层级是固定的三层，文档自身的标题会自动**降级**，所以不会出现两套互相打架的标题级别：

```markdown
# 知识库 · 整个知识库          ← 文档标题

> 导出自 … · 范围 · 篇数 · 组织方式

## 知识汇总（整库聚合）        ← 跨文档聚合：每个维度下按命中篇数排序
### keyword（151 个取值）
- **example.com** —— 5 篇
- 仅命中 1 篇的取值（127 个）：backup, core-sw, ...

## 目录                        ← 可点击跳转
- [知识库设计](#知识库设计)     ← 章节（# 级）
  - [1. 增量同步设计](#1-增量同步设计)

# 知识库设计                   ← 章节 = 组织方式的产物
## 1. 增量同步设计             ← 每篇文档一个条目
> `01-增量同步设计.md`  ·  标签：network
### 知识库增量同步设计          ← 原文档的 H1 降到这里
#### 方案                      ← 原文档的 H2 降到这里
```

关键是**降级是相对的**：一篇通篇用 `##` 写的文档只降一级，用 `###` 写的反而会**升**到同一层 ——
目标始终是"文档自己的标题落在导出条目下面"，而不是机械地加一级。代码块里的 `#` 注释不会被当成标题。

### 三个选项

| 选项 | 作用 |
|---|---|
| **导出范围** | 整个知识库，或左栏选中的分类（含其子分类） |
| **组织方式** | `按归档分类`（推荐，用左栏分类做章节，支持嵌套 `父 / 子`）、`按来源目录`（用导入来源做章节）、`不分组`（平铺列表） |
| **开关** | 知识汇总、目录、每篇标注源文件路径 |

**交付给外部时建议关掉「源文件路径」** —— 那个开关存在就是为了这个。

### 几个要知道的点

- **只读**：导出不改动知识库，也不写任何标记（已锁定/已检阅的状态不会进导出稿）
- **源文件丢失会被点名**：索引里还有、磁盘上已删除的文档，会在导出稿里标 `⚠ 内容缺失`，
  并在完成报告里列出路径 —— 不会静默漏掉
- **没跑过「智能梳理」时**，「知识汇总」仍会出现，但内容是"这个范围内还没跑过梳理"。
  这一节不是消失，而是解释自己为什么是空的
- 导出用的是**源文件正文**，不是提取出的纯文本，所以原有表格、列表、代码围栏都会保留
- 大库导出会比较慢（要走一遍所有文档），所以它跑在重任务线程上，有进度条和取消按钮

### 和「知识树」的关系

知识树是**在屏幕上**回答"这个库讲了什么"；导出整理稿是**把它变成一份文档**。
两者用同一套聚合数据，所以数字应当一致。若要连主题树一起导出，将来可以加个开关（现在没有）。
""",
    ),
    (
        "数据放在哪、怎么备份",
        """
| 内容 | 位置 |
|---|---|
| 数据库 | `%LOCALAPPDATA%\\effect-tools\\knowledge.db` |
| 模型缓存 | `%LOCALAPPDATA%\\effect-tools\\models` |
| 智能体任务队列 | `%LOCALAPPDATA%\\effect-tools\\agent-queue` |

**备份**：关掉程序，复制 `knowledge.db` 即可。恢复就把它放回去。

```
备份示例（PowerShell）：
copy "%LOCALAPPDATA%\\effect-tools\\knowledge.db" "D:\\backup\\knowledge-2026-10-07.db"

恢复示例：关掉程序 → 把上面那个文件复制回 %LOCALAPPDATA%\\effect-tools\\knowledge.db
```

**注意**：数据库里只存索引与抽取结果，**原始 Markdown 仍在你的目录里**。删掉库不会删文档；
反过来，源文件被删掉后可以在「清理已删除」里把这些记录清出去。

设置里还有：重建全文索引、重建向量索引、清理已删除、压缩数据库。
""",
    ),
    (
        "常见问题",
        """
**导入很慢或像卡住了？**
不会卡。重活都在独立进程里：实测导入期间界面心跳 20ms 一次、最大间隔 172ms、0 次卡顿。
进度条右侧有 **取消**；取消 20 秒没响应会自动强制重启后端进程。

**语义检索一直是 0 条？**
看右上角模型胶囊是不是「已加载」。没加载时"语义检索"这一格会返回 0 条并说明原因。

**同一个文件改动后重新导入，会不会重算所有向量？**
不会。向量按**内容哈希**缓存，只重算真正改动的块（实测二次导入 120 个块全部复用、耗时 0.05 秒）。

**想确认打包/安装的版本没问题？**
命令行里可以跑自检（会真实派生后端进程并输出 JSON 报告）：

```
knowledge-base.exe --selftest 报告.json --corpus <语料目录> --db <库文件> --model-cache <模型目录>
```
""",
    ),
)


class HelpPart(NamedTuple):
    """One piece of a section body: either Markdown prose or one fenced snippet."""

    kind: str  # "prose" | "code"
    text: str
    language: str = ""


#: Opening fence: up to three spaces, then three or more backticks/tildes, then an info string.
_FENCE_OPEN = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
#: Closing fence: the same character, at least as long, with nothing after it.
_FENCE_CLOSE = re.compile(r"^ {0,3}(`{3,}|~{3,})[ \t]*$")


def section_parts(body: str) -> list[HelpPart]:
    """Split a section body into prose and fenced-snippet parts.

    The dialog needs the fenced blocks as real widgets (so each can carry its own copy button),
    while the surrounding text must stay Markdown. Splitting here - next to the data - keeps the
    help source the single authority for both the rendered text and the copy payload.

    Snippet text is exactly the lines between the fences, joined with ``\\n``: no fences, no
    re-indentation, and no trailing newline. That is what the copy button puts on the clipboard.
    """
    lines = body.splitlines()
    parts: list[HelpPart] = []
    prose: list[str] = []

    def flush_prose() -> None:
        text = "\n".join(prose)
        prose.clear()
        if text.strip():
            parts.append(HelpPart("prose", text))

    index = 0
    while index < len(lines):
        opening = _FENCE_OPEN.match(lines[index])
        if opening is None:
            prose.append(lines[index])
            index += 1
            continue
        fence = opening.group(1)
        closing: int | None = None
        cursor = index + 1
        while cursor < len(lines):
            end = _FENCE_CLOSE.match(lines[cursor])
            if end is not None and end.group(1)[0] == fence[0] and len(end.group(1)) >= len(fence):
                closing = cursor
                break
            cursor += 1
        if closing is None:  # an unclosed fence is prose, not a snippet that swallows the section
            prose.append(lines[index])
            index += 1
            continue
        flush_prose()
        info = opening.group(2).strip()
        parts.append(
            HelpPart(
                "code",
                "\n".join(lines[index + 1 : closing]),
                info.split()[0] if info else "text",
            )
        )
        index = closing + 1
    flush_prose()
    return parts


def section_titles() -> list[str]:
    return [title for title, _body in SECTIONS]


def full_markdown() -> str:
    """One Markdown document for the whole help, ready for the preview renderer."""
    parts = ["# 使用帮助", ""]
    for index, (title, body) in enumerate(SECTIONS, start=1):
        parts.append(f"## {index}. {title}")
        parts.append(body.strip())
        parts.append("")
    return "\n".join(parts).strip() + "\n"


def outline() -> list[str]:
    """Section titles, for a jump list in the dialog."""
    return section_titles()


def to_html() -> str:
    """Render the help with the same pipeline the document preview uses."""
    from knowledge_base.render import markdown_to_html

    return markdown_to_html(full_markdown())
