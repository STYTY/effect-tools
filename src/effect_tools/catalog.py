from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ToolItem:
    name: str
    description: str
    category: str
    executable: str
    status: str = "Ready"


CATEGORIES = ("All", "File Parsing")

TOOLS: tuple[ToolItem, ...] = (
    ToolItem(
        "EROFS Parser",
        "Extract EROFS IMG files with fsck.erofs and cygwin.dll.",
        "File Parsing",
        "tools/erofs_parser/erofs-parser.exe",
    ),
)


def tools_for_category(category: str) -> tuple[ToolItem, ...]:
    if category == "All":
        return TOOLS
    return tuple(tool for tool in TOOLS if tool.category == category)
