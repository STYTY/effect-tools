//! 内置工具目录。知识库已按需求裁剪，只保留 EROFS 解析器与提醒工具。

use serde::Serialize;

use crate::importer::{merge_tools, scan_imported_tools};
use crate::paths::tool_roots;

pub const ALL_CATEGORY: &str = "全部";
pub const IMPORTED_CATEGORY: &str = "导入工具";
pub const FILE_CATEGORY: &str = "文件解析";
pub const REMINDER_CATEGORY: &str = "提醒";
pub const SKILL_CATEGORY: &str = "技能";

pub const TOOL_EROFS: &str = "erofs-parser";
pub const TOOL_REMINDER: &str = "reminder-tool";
pub const TOOL_SKILLS: &str = "skill-manager";

#[derive(Clone, Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct ToolItem {
    pub name: String,
    pub description: String,
    pub category: String,
    pub executable: String,
    pub status: String,
    /// `builtin` / `exe` / `python`
    pub kind: String,
    pub workdir: String,
    pub args: Vec<String>,
    pub sha256: String,
    pub imported: bool,
    pub tool_dir: String,
    pub removable: bool,
    /// 内置工具的内部 id（用于 `--tool` 启动）；导入工具为空。
    pub tool_id: String,
}

impl ToolItem {
    fn builtin(
        name: &str,
        description: &str,
        category: &str,
        tool_id: &str,
        executable: &str,
    ) -> Self {
        Self {
            name: name.to_string(),
            description: description.to_string(),
            category: category.to_string(),
            executable: executable.to_string(),
            status: "就绪".to_string(),
            kind: "builtin".to_string(),
            workdir: String::new(),
            args: Vec::new(),
            sha256: String::new(),
            imported: false,
            tool_dir: String::new(),
            removable: false,
            tool_id: tool_id.to_string(),
        }
    }
}

pub fn categories() -> Vec<String> {
    vec![
        ALL_CATEGORY.to_string(),
        FILE_CATEGORY.to_string(),
        REMINDER_CATEGORY.to_string(),
        SKILL_CATEGORY.to_string(),
        IMPORTED_CATEGORY.to_string(),
    ]
}

pub fn builtin_tools() -> Vec<ToolItem> {
    vec![
        ToolItem::builtin(
            "EROFS 解析器",
            "使用 fsck.erofs 与 Cygwin 运行库解包 EROFS IMG 镜像文件。",
            FILE_CATEGORY,
            TOOL_EROFS,
            "tools/erofs_parser/erofs-parser.exe",
        ),
        ToolItem::builtin(
            "提醒工具",
            "在托盘中静默提醒，到期闪烁图标，双击 Ctrl 可唤起窗口。",
            REMINDER_CATEGORY,
            TOOL_REMINDER,
            "tools/reminder/reminder-tool.exe",
        ),
        ToolItem::builtin(
            "SKILL 管理器",
            "关联远端 SKILL 仓库，拉取到本地并按 SKILL.md 的名称、版本与描述生成卡片。",
            SKILL_CATEGORY,
            TOOL_SKILLS,
            "tools/skills/skill-manager.exe",
        ),
    ]
}

/// 内置工具 + 磁盘上的导入工具。
pub fn all_tools() -> Vec<ToolItem> {
    merge_tools(builtin_tools(), scan_imported_tools(&tool_roots()))
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
pub struct Catalogue {
    pub categories: Vec<String>,
    pub tools: Vec<ToolItem>,
    pub current_category: String,
    pub page_title: String,
    pub total: usize,
    pub imported: usize,
}

pub fn catalogue(category: &str) -> Catalogue {
    let tools = all_tools();
    let visible = tools
        .iter()
        .filter(|tool| category == ALL_CATEGORY || tool.category == category)
        .cloned()
        .collect::<Vec<_>>();
    Catalogue {
        categories: categories(),
        page_title: if category == ALL_CATEGORY {
            "全部工具".to_string()
        } else {
            category.to_string()
        },
        total: tools.len(),
        imported: tools.iter().filter(|tool| tool.imported).count(),
        current_category: category.to_string(),
        tools: visible,
    }
}

#[cfg(test)]
#[path = "catalog_tests.rs"]
mod tests;
