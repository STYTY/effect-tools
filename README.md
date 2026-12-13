# effect-tools（Rust + Tauri 重写版）

Windows 桌面工具箱，中文「工具集」风格：主区是工具卡片，右侧是分类菜单，每个工具在自己的进程里运行。
本仓库是原 PySide6 版 `effect-tools` 的 Rust + Tauri v2 重写：保留启动器、EROFS 解析器、提醒工具，
知识库（Markdown 索引、混合检索、智能体收件箱）整体裁剪，并新增了 **SKILL 管理器**。

- 一个可执行文件：`effect-tools.exe`
- 四个形态：不带参数是启动器；`--tool erofs-parser`、`--tool reminder-tool`、`--tool skill-manager` 分别是另外三个工具
- 启动器点「启动」时用 `--tool` 拉起**自己的新进程**，因此各工具仍然独立，一个崩溃不影响另一个

![启动器](docs/launcher.png)

## 快速开始

```powershell
# 开发运行（自动编译、修正完整性标签、后台启动）
.\scripts\dev_run.ps1
.\scripts\dev_run.ps1 -ToolArgs @("--tool","erofs-parser")
.\scripts\dev_run.ps1 -ToolArgs @("--tool","reminder-tool")
.\scripts\dev_run.ps1 -ToolArgs @("--tool","skill-manager")

# 测试
cargo test                      # 44 个单元测试，无需界面

# 打包（测试 + release 构建 + 装配到 dist\effect-tools）
.\scripts\fetch_erofs_runtime.ps1   # 首次：下载 fsck.erofs.exe + Cygwin 运行库
.\scripts\build_release.ps1

# 再打一个 NSIS 安装包（需要 NSIS 3.x，默认找 PATH 或 Program Files）
.\scripts\build_installer.ps1
```

要求：Windows 10/11、Rust 1.90+（MSVC 工具链）、WebView2 Runtime（Windows 11 自带；Windows 10 一版会按需装）、
构建机需要 `cargo`。界面是静态 HTML/CSS/JS，**不需要 Node.js**。

## 四个工具

### 启动器

| 能力 | 说明 |
| --- | --- |
| 分类 | `全部 / 文件解析 / 提醒 / 导入工具`，右侧菜单切换，卡片按两列排布 |
| 启动 | 内置工具拉起 `effect-tools.exe --tool <id>`；导入工具先复核 SHA-256，再弹确认框显示绝对路径与摘要 |
| 导入工具… | 支持 `.exe`、`.zip`、文件夹；检测入口（压缩包只有一个顶层目录时以它为根）、候选不唯一时不猜、`..` 路径越界拒绝；安装到 `<data>\tools\<name>\` 并写 `tool.json` |
| 移除 | 只对用户导入的工具出现；确认后删除整个工具目录 |
| 刷新 | 重新扫描 `<data>\tools`（关闭程序再打开也会重新扫描） |
| 关于 | 版本、MIT 许可证、第三方组件声明（读取随包的 `THIRD_PARTY_NOTICES.md`） |

![导入工具](docs/import-dialog.png)

启动器、EROFS 解析器、提醒工具各用自己的图标（窗口标题栏与任务栏），提醒工具的托盘图标在到期时会染成橙色闪烁。

### EROFS 解析器

- 选择或拖入 `.img` / `.erofs`；**拖入文件夹**会递归收集其中的镜像（上限 64 个，超过给出提示）
- 自动推导输出目录：`system.img` → 同目录下 `system_output`
- 调用 `fsck.erofs --extract=<输出目录> <镜像>`，日志逐行回显、显示退出码、批次进度与失败清单
- 队列语义：解析进行中再次提交只排队，不会并发开第二个进程；拖放与按钮共用同一个队列
- 运行环境检测：启动时显示 `fsck.erofs` 与 `cygwin1.dll` 的实际路径或缺失原因

![EROFS 解析器](docs/erofs.png)

### 提醒工具

- 多条提醒：添加、标记完成、重新启用、删除；列表按到期时间排序，已完成置灰
- 每秒检查一次，到期后托盘图标闪烁（蓝 ↔ 橙），并弹一个窗内提示；「停止闪烁」立即恢复
- 托盘：提示气泡显示下一条提醒或「提醒到期：…」，菜单含显示窗口 / 停止闪烁 / 退出，双击托盘图标唤起窗口
- **双击 Ctrl** 唤起窗口（每 60ms 轮询 `GetAsyncKeyState`，420ms 内两次算双击）
- 「隐藏到托盘」在后台继续提醒；**关闭窗口 = 直接退出**（与原版一致），退出时会落盘

![提醒工具](docs/reminder.png)

### SKILL 管理器

关联远端技能仓库或本机技能目录，把 `SKILL.md` 变成卡片墙。格式对齐
[Agent Skills 规范](https://agentskills.io)：`name` / `description` 必填，
`license`、`metadata.version`、`allowed-tools`、`tags` 可选；解析在本地完成，卡片信息全部来自远端内容。

![SKILL 管理器](docs/skills.png)

- **两种来源**：远端 git 仓库（`git clone --depth 1` / `git pull --ff-only`，可指定分支与子目录），
  或本机目录（只读扫描，不复制）
- **卡片**：名称、版本徽标（`version` → `metadata.version` → 提交号）、来源、许可证、标签、
  描述概要、相对路径与文件数；不符合规范的卡片标「规范不完整」（详情里列出具体原因）
- **搜索与过滤**：按名称/描述/标签搜索，按来源过滤；界面右侧计数显示命中数
- **详情**：元数据、标签、文件清单、`SKILL.md` 原文，可直接打开目录或安装
- **安装到本地**：复制到 `%USERPROFILE%\.claude\skills\<name>`（`EFFECT_TOOLS_SKILLS_DIR` 可覆盖），
  同名整体替换；技能名不合规范时拒绝安装
- **设计参考**：[SkillDeck](https://github.com/SpaceZephyr/skilldeck) 的卡片墙与本地目录扫描、
  [skill-manager](https://github.com/buzhangsan/skill-manager) 与
  [skills.sh](https://skills.sh) 的仓库安装、
  [dsh-capability-catalog](https://www.npmjs.com/package/@khorsheed/dsh-capability-catalog) 的搜索/过滤/详情抽屉
- 数据：`<data>\skills.json` 存来源，`<data>\skills\<id>\` 是仓库克隆

![技能详情](docs/skills-detail.png)

## 结构

```text
src/
  main.rs       入口：--tool 分支、窗口创建、拖放事件、关闭语义
  catalog.rs    内置工具与分类、内置 + 导入工具的合并
  importer.rs   导入工具核心：检测 / 解包 / tool.json / 扫描 / 移除 / 启动命令
  erofs.rs      运行库定位、输出目录推导、镜像收集、队列、子进程与事件
  reminder.rs   提醒模型、JSON 持久化、到期循环、托盘闪烁、双击 Ctrl
  skills.rs     SKILL 管理器：来源/克隆、frontmatter 解析、扫描、安装到本地
  commands.rs   前端可调用的全部 #[tauri::command]
  paths.rs      数据目录、安装目录、工具根目录、运行库候选目录
  icons.rs      内嵌 PNG 图标：窗口图标、托盘 32×32 缩放、到期橙色染色
  *_tests.rs    单元测试（通过 #[path] 挂在各模块下）
ui/             launcher / erofs / reminder / skills 四个页面 + app.css + 四个 .js
icons/          五个 ico/png：effect-tools、erofs-parser、reminder-tool、skill-manager（内嵌进二进制）
capabilities/   Tauri v2 权限（事件监听、对话框）
installer/      effect-tools.nsi（含 /DTESTMODE、/DSANDBOXSAFE 两个验证分支）
scripts/        dev_run / build_release / build_installer / smoke_test / fetch_erofs_runtime / capture_window
resources/bin/  EROFS 运行库（下载得到，不入库）
docs/           界面与安装程序截图
```

前端与后端只通过 `#[tauri::command]` 和事件通信：

- 命令：`catalogue`、`launch_tool`、`pick_import_file/folder`、`detect_source`、`import_tool`、`remove_tool`、`about`、
  `erofs_env/state/pick_image/pick_output/default_output/start`、
  `reminders_list`、`reminder_add/set_triggered/delete/stop_alerting/hide/quit`、
  `skills_snapshot/add_source/add_local/pick_local_folder/remove_source/refresh/detail/open_folder/install`
- 事件：`erofs://log`、`erofs://state`、`erofs://clear`、`erofs://env`、`erofs://drag`、
  `reminder://changed`、`reminder://due`、`skills://state`、`skills://log`

## 数据与路径

| 内容 | 位置 |
| --- | --- |
| 数据目录 | `%LOCALAPPDATA%\effect-tools`，可用环境变量 `EFFECT_TOOLS_DATA` 覆盖 |
| 导入的工具 | `<data>\tools\<name>\`（`tool.json` + 入口文件）；安装目录下的 `tools\` 也会扫描，只读不可移除 |
| 提醒数据 | `<data>\reminders.json`（写临时文件再改名，避免写一半） |
| EROFS 运行库 | exe 同目录、exe 同目录下的 `bin\`；开发构建还会找仓库的 `resources\bin` |

首次启动时若 `<data>\reminders.json` 不存在，会尝试从旧版路径
`%APPDATA%\STYTY\effect-tools-reminder\reminders.json` 迁移一次。

## 安装程序（NSIS）

`scripts\build_installer.ps1` 产出 `dist\effect-tools-setup.exe`（约 2.89 MB，LZMA 实心压缩）和一个同名 `.sha256`。
脚本用 `installer\effect-tools.nsi` 编译（makensis 3.x），安装内容就是 `dist\effect-tools`（exe + `bin\` 运行库 + 声明文件）。

![安装程序](docs/installer.png)

- 向导：欢迎 → 许可证 → 安装目录 → 组件（桌面快捷方式可选）→ 安装 → 完成（可直接勾选运行）
- 装到 `$PROGRAMFILES64\effect-tools`，`RequestExecutionLevel admin`（写 Program Files 与 HKLM 必须提权）
- 写 `HKLM\Software\STYTY\effect-tools\InstallDir` 与标准的「Apps & features」卸载项，开始菜单建程序与卸载两个快捷方式
- 卸载只删安装目录与快捷方式；`%LOCALAPPDATA%\effect-tools` 下用户数据（提醒、导入的工具）**不**删除
- 版本资源（产品名/版本/厂商）、`ManifestSupportedOS all`、`ManifestDPIAware true`
- 未做代码签名，所以仍有「未知发布者」提示；签名需要自己的证书，脚本没有内置

两个只用于验证的开关（正式包不带）：

| 开关 | 行为 | 用途 |
| --- | --- | --- |
| `-TestMode` | 装到 `%LOCALAPPDATA%\effect-tools-test`，写 HKCU，普通用户可跑 | 不需要提权的安装/卸载演练 |
| `-SandboxSafe` | 在上面的基础上把快捷方式放进安装目录、跳过注册表 | DSH 这类只允许写 workspace 的受限环境 |

实测：`-SandboxSafe` 包走完了「静默安装 → 文件齐全（exe + `bin\fsck.erofs.exe` + 卸载器 + 快捷方式）→ 运行安装后的 exe 并解包镜像 → 静默卸载 → 目录清空」整条链路；
正式包与它只差目标目录、注册表根和快捷方式位置，未在提权环境下实机安装（本沙箱无法接受 UAC）。

导入工具的清单（`tool.json`，全部路径相对工具目录，`sha256` 是入口文件本身的摘要）：

```json
{
  "name": "pinger",
  "entry": "ping.exe",
  "workdir": ".",
  "kind": "exe",
  "icon": null,
  "args": ["127.0.0.1", "-n", "6"],
  "sha256": "<64 位十六进制>",
  "imported_at": "2026-12-13T14:00:00+00:00",
  "source": "C:\\tools\\ping.exe"
}
```

`kind` 为 `python` 时用解释器执行 `__main__.py`：优先环境变量 `EFFECT_TOOLS_PYTHON`，
其次程序目录下的 `python.exe`、`runtime\python.exe`、`python\python.exe`、`_internal\python.exe`。
重写版不再内置 Python 运行时，所以纯 Python 工具需要自己准备解释器。

## 测试与验证

- `cargo test`：44 个单元测试，覆盖导入检测（单 exe / 多候选 / `__main__.py` / zip 顶层目录 / zip-slip / 清单损坏 /
  重名 / 扫描合并 / 移除越界）、EROFS（输出目录、后缀识别、文件夹递归与上限、拖放拒绝原因）、
  提醒（到期判断、下一条、预览、排序、视图、持久化往返、坏数据忽略、托盘图标像素）、
  SKILL（frontmatter：引号/块标量/metadata 嵌套/列表、规范校验、扫描跳过 `.git`/`node_modules`、
  卡片版本与标签、旧清单兼容、真实 git 克隆与 pull）。
- `scripts\smoke_test.ps1`：不点界面，写一条已到期的提醒 → 启动提醒工具 → 断言 `reminders.json` 里
  `triggered` 变 true 且进程仍在运行。
- 本轮重写已用 UI Automation 跑通的端到端路径：启动器「启动」拉起独立进程、导入工具卡片出现、
  确认框显示路径与摘要后启动外部程序、移除工具、EROFS 用真实镜像完成一次解包（`mkfs.erofs` 造镜像 →
  界面填路径 → `fsck.erofs` 解包 → 校验文件内容）、提醒到期后界面刷新并弹提示、
  SKILL 管理器添加本地 git 仓库 → 3 张卡片（含版本/commit/规范校验）→ 搜索 `pdf` 命中 1/3 →
  打开详情 → 安装到本地技能目录并校验文件。

## 与 Python 版的差异

| 项 | 原版 | 本版 |
| --- | --- | --- |
| 知识库 | 完整（混合检索、检阅门控、知识树、导出、本机 HTTP API） | **已裁剪** |
| 进程模型 | 四个独立 exe | 一个 exe，`--tool` 分支；每个工具仍是独立进程 |
| 界面技术 | PySide6（Qt 控件） | Tauri v2 + 静态 HTML/CSS/JS（WebView2） |
| 安装包 | NSIS 双安装器（含模型版） | NSIS 单安装器（3 MB，无模型版） |
| 图标 | 每个工具自己的 ico | 沿用同一套 ico：四个窗口各用各的（SKILL 管理器是新增的），exe 图标是 effect-tools |
| SKILL 管理 | 无 | 新增：远端仓库/本地目录、规范校验、卡片墙、搜索过滤、安装到 `~/.claude/skills` |
| Python 工具 | 打包版内置解释器查找链 | 需要 `EFFECT_TOOLS_PYTHON` 或自备 `python.exe` |
| 测试数 | 413（含知识库） | 44（保留下来的工具 + SKILL 管理器） |

## 已知限制

- 提醒的「到期」按本地时间比较，不做重复提醒/贪睡；原版也没有。
- EROFS 解包依赖外部的 `fsck.erofs.exe` + Cygwin 运行库，本仓库只提供下载脚本。
- 导入工具的 Python 入口只支持「解释器 + `__main__.py`」，不支持虚拟环境自动发现。
- SKILL 管理器依赖本机 `git`（在 PATH 里）；没有 git 时远端来源会直接报错，本地目录扫描仍可用。
- 技能来源只支持 git 仓库；zip 包 / 单个 `SKILL.md` 的导入没有做。
- 「安装到本地」是覆盖式复制，没有卸载按钮；目标目录默认 `~/.claude/skills`，没有做 IDE/Agent 自动发现。
- 搜索是前端过滤（名称/描述/标签），不建索引；技能很多时没有分页。
- 安装包未签名（没有证书），因此仍有 SmartScreen「未知发布者」提示；`build_installer.ps1` 也没有接签名步骤。
- 安装器只在 `-SandboxSafe` 模式下整链跑通过；提权安装（写 Program Files/HKLM）没有实机验证。

## ⚠ DSH workspace 的低完整性标签

如果从带 `Mandatory Label\Low Mandatory Level:(OI)(CI)(NW)` 的目录（例如本仓库所在的工作区）启动，
WebView2 的浏览器进程会因为低完整性拿不到授权而崩溃，表现为
`failed to create webview: WindowsError(0x80070005)` 或 `0x800700AA`。修复办法是给可执行文件换标签：

```powershell
icacls .\effect-tools.exe /setintegritylevel Medium
```

`dev_run.ps1`、`build_release.ps1` 和 `smoke_test.ps1` 都会自动执行这一步。
在普通目录（如 `C:\Tools\effect-tools`）里运行不受影响。

## 许可证

应用代码 MIT（见 [LICENSE](LICENSE)）。随包的 EROFS 运行库是第三方 GPL 系程序（`fsck.erofs`）与
Cygwin 运行库，只在运行时调用；再分发需保留其声明与许可证全文。详见
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
