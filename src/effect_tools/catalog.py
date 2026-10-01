from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ToolItem:
    name: str
    description: str
    category: str
    executable: str
    status: str = "Ready"


CATEGORIES = ("All", "File Parsing", "Reminders", "Knowledge")

TOOLS: tuple[ToolItem, ...] = (
    ToolItem(
        "EROFS Parser",
        "Extract EROFS IMG files with fsck.erofs and cygwin.dll.",
        "File Parsing",
        "tools/erofs_parser/erofs-parser.exe",
    ),
    ToolItem(
        "Reminder Tool",
        "Schedule quiet tray reminders with flashing icon alerts and double-Ctrl wake.",
        "Reminders",
        "tools/reminder/reminder-tool.exe",
    ),
    ToolItem(
        "Knowledge Base",
        "Index Markdown into a local database and search it by keyword or meaning.",
        "Knowledge",
        "tools/knowledge_base/knowledge-base.exe",
    ),
)


def tools_for_category(category: str) -> tuple[ToolItem, ...]:
    if category == "All":
        return TOOLS
    return tuple(tool for tool in TOOLS if tool.category == category)
