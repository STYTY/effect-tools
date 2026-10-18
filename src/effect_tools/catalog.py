from __future__ import annotations

from dataclasses import dataclass

#: 「全部」是内置分类，不属于任何具体工具，工具列表里也要显示这一项。
ALL_CATEGORY = "全部"
#: 用户从外部导入的工具都归到这一分类；它们不在 TOOLS 里，而是启动时从磁盘合并进来。
IMPORTED_CATEGORY = "导入工具"


@dataclass(frozen=True)
class ToolItem:
    """工具卡片的数据源。

    内置工具只填 ``name``/``description``/``category``/``executable``，其中 ``executable`` 是
    相对仓库（或安装目录）的路径。导入的工具由 ``effect_tools.toolkit`` 在磁盘上发现的清单
    生成，此时 ``executable`` 与 ``workdir`` 是绝对路径，``imported`` 为真；额外字段只在这条
    路径上使用，内置工具保持默认值，因此 ``TOOLS`` 仍然可以按值比较。
    """

    name: str
    description: str
    category: str
    executable: str
    status: str = "就绪"
    #: "exe" 或 "python"；内置工具都是 exe。
    kind: str = "exe"
    #: 导入工具的启动工作目录（绝对路径）；内置工具留空，由可执行文件位置推导。
    workdir: str = ""
    #: 启动时附加的参数（来自 tool.json）。
    args: tuple[str, ...] = ()
    #: 导入时记录的入口文件 SHA-256；内置工具为空。
    sha256: str = ""
    #: 是否是导入的工具（决定启动前是否确认以及启动方式）。
    imported: bool = False
    #: 导入工具所在的目录（绝对路径）；内置工具为空。
    tool_dir: str = ""
    #: 能否从启动器里移除。随安装包分发的工具位于安装目录，普通用户无权删除。
    removable: bool = False


CATEGORIES = (ALL_CATEGORY, "文件解析", "提醒", "知识库", IMPORTED_CATEGORY)

TOOLS: tuple[ToolItem, ...] = (
    ToolItem(
        "EROFS 解析器",
        "使用 fsck.erofs 与 Cygwin 运行库解包 EROFS IMG 镜像文件。",
        "文件解析",
        "tools/erofs_parser/erofs-parser.exe",
    ),
    ToolItem(
        "提醒工具",
        "在托盘中静默提醒，到期闪烁图标，双击 Ctrl 可唤起窗口。",
        "提醒",
        "tools/reminder/reminder-tool.exe",
    ),
    ToolItem(
        "知识库",
        "把 Markdown 文档建立成本地索引，支持关键词与语义检索。",
        "知识库",
        "tools/knowledge_base/knowledge-base.exe",
    ),
)


def tools_for_category(category: str) -> tuple[ToolItem, ...]:
    if category == ALL_CATEGORY:
        return TOOLS
    return tuple(tool for tool in TOOLS if tool.category == category)
