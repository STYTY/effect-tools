//! 启动器目录的测试：分类、内置工具、合并后的过滤。
//! （由 `catalog.rs` 以 `#[path]` 引入）

use super::*;

#[test]
fn categories_list_keeps_the_original_order_without_the_knowledge_base() {
    assert_eq!(
        categories(),
        vec![
            "全部".to_string(),
            "文件解析".to_string(),
            "提醒".to_string(),
            "技能".to_string(),
            "导入工具".to_string()
        ]
    );
}

#[test]
fn builtin_tools_are_the_three_kept_tools() {
    let tools = builtin_tools();
    assert_eq!(tools.len(), 3);
    assert_eq!(tools[0].name, "EROFS 解析器");
    assert_eq!(tools[0].category, FILE_CATEGORY);
    assert_eq!(tools[0].tool_id, TOOL_EROFS);
    assert_eq!(tools[1].name, "提醒工具");
    assert_eq!(tools[1].category, REMINDER_CATEGORY);
    assert_eq!(tools[1].tool_id, TOOL_REMINDER);
    assert_eq!(tools[2].name, "SKILL 管理器");
    assert_eq!(tools[2].category, SKILL_CATEGORY);
    assert_eq!(tools[2].tool_id, TOOL_SKILLS);
    assert!(tools.iter().all(|tool| !tool.imported));
    assert!(tools.iter().all(|tool| tool.status == "就绪"));
}

#[test]
fn tool_ids_match_the_tool_argument_values() {
    // 启动器用 `--tool <id>` 拉起子进程，这里的值必须与 main.rs 的分支一致。
    assert_eq!(TOOL_EROFS, "erofs-parser");
    assert_eq!(TOOL_REMINDER, "reminder-tool");
    assert_eq!(TOOL_SKILLS, "skill-manager");
}
