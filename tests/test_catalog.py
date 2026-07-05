from effect_tools.catalog import CATEGORIES, TOOLS, tools_for_category


def test_all_tools_have_known_categories() -> None:
    known_categories = set(CATEGORIES)

    assert TOOLS
    assert all(tool.category in known_categories for tool in TOOLS)


def test_tools_for_category_filters_expected_items() -> None:
    system_tools = tools_for_category("System")

    assert len(system_tools) == 2
    assert {tool.name for tool in system_tools} == {"System Overview", "Process Viewer"}


def test_all_category_returns_every_tool() -> None:
    assert tools_for_category("All") == TOOLS
