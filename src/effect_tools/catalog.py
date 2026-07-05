from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ToolItem:
    name: str
    description: str
    category: str
    status: str = "Ready"


CATEGORIES = ("All", "System", "Storage", "Network", "Effects", "Settings")

TOOLS: tuple[ToolItem, ...] = (
    ToolItem("System Overview", "View CPU, memory, OS, and runtime basics.", "System"),
    ToolItem("Process Viewer", "Inspect active processes and resource usage.", "System"),
    ToolItem("Disk Inspector", "Check drives, partitions, and space pressure.", "Storage"),
    ToolItem("Cleanup Planner", "Find cache and temporary files before removal.", "Storage"),
    ToolItem("Network Probe", "Run quick ping, DNS, and port checks.", "Network"),
    ToolItem("Route Trace", "Trace network path and latency hotspots.", "Network"),
    ToolItem("Effect Presets", "Manage reusable visual or media effect presets.", "Effects"),
    ToolItem("Batch Runner", "Queue effect-related helper tasks.", "Effects"),
    ToolItem("Preferences", "Configure toolbox behavior and local paths.", "Settings"),
)


def tools_for_category(category: str) -> tuple[ToolItem, ...]:
    if category == "All":
        return TOOLS
    return tuple(tool for tool in TOOLS if tool.category == category)
