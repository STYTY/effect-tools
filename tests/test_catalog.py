from effect_tools.catalog import ALL_CATEGORY, CATEGORIES, TOOLS, tools_for_category


def test_all_tools_have_known_categories() -> None:
    known_categories = set(CATEGORIES)

    assert TOOLS
    assert all(tool.category in known_categories for tool in TOOLS)


def test_tools_for_category_filters_expected_items() -> None:
    file_tools = tools_for_category("文件解析")

    assert len(file_tools) == 1
    assert file_tools[0].name == "EROFS 解析器"
    assert file_tools[0].executable == "tools/erofs_parser/erofs-parser.exe"

    reminder_tools = tools_for_category("提醒")

    assert len(reminder_tools) == 1
    assert reminder_tools[0].name == "提醒工具"
    assert reminder_tools[0].executable == "tools/reminder/reminder-tool.exe"


def test_all_category_returns_every_tool() -> None:
    assert tools_for_category(ALL_CATEGORY) == TOOLS
