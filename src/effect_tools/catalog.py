from __future__ import annotations

from dataclasses import dataclass

#: 「全部」是内置分类，不属于任何具体工具，工具列表里也要显示这一项。
ALL_CATEGORY = "全部"


@dataclass(frozen=True)
class ToolItem:
    name: str
    description: str
    category: str
    executable: str
    status: str = "就绪"


CATEGORIES = (ALL_CATEGORY, "文件解析", "提醒", "知识库")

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
