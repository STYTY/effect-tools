//! 前端（`window.__TAURI__.core.invoke`）能调用的全部命令。

use std::path::{Path, PathBuf};

use serde::Serialize;
use tauri::{AppHandle, Emitter, Manager};
use tauri_plugin_dialog::DialogExt;

use crate::catalog::{self, Catalogue};
use crate::erofs::{self, BatchState, EnvStatus, StartItem};
use crate::importer::{self, Detection};
use crate::paths;
use crate::reminder::{self, ReminderState, ReminderView};

// ------------------------------------------------------------------- launcher

#[tauri::command]
pub fn catalogue(category: String) -> Catalogue {
    catalog::catalogue(&category)
}

#[tauri::command]
pub fn launch_tool(app: AppHandle, name: String) -> Result<String, String> {
    let _ = &app;
    let tool = catalog::all_tools()
        .into_iter()
        .find(|tool| tool.name == name)
        .ok_or_else(|| format!("找不到工具：{name}"))?;

    if !tool.imported {
        if tool.tool_id.is_empty() {
            return Err(format!("「{}」不可用：{}", tool.name, tool.status));
        }
        let exe = std::env::current_exe().map_err(|exc| format!("无法定位程序：{exc}"))?;
        std::process::Command::new(exe)
            .arg("--tool")
            .arg(&tool.tool_id)
            .spawn()
            .map_err(|exc| format!("启动失败：{exc}"))?;
        return Ok(format!("已启动 {}", tool.name));
    }

    if tool.executable.is_empty() {
        return Err(format!("无法启动「{}」：{}", tool.name, tool.status));
    }
    let entry = PathBuf::from(&tool.executable);
    if !entry.is_file() {
        return Err(format!("入口文件不存在：{}", entry.display()));
    }
    let actual = importer::sha256_file(&entry)?;
    if !tool.sha256.is_empty() && actual.to_lowercase() != tool.sha256.to_lowercase() {
        return Err(format!(
            "校验失败，已阻止启动：入口文件的 SHA-256 与导入时记录的不一致，文件可能已被替换。\n\n文件：{}\n\n记录：{}\n实际：{}",
            entry.display(),
            tool.sha256,
            actual
        ));
    }
    let command = importer::launch_command(&entry, &tool.kind, &tool.args)?;
    let mut process = std::process::Command::new(&command[0]);
    process.args(&command[1..]);
    let workdir = if tool.workdir.is_empty() {
        entry.parent().map(Path::to_path_buf)
    } else {
        Some(PathBuf::from(&tool.workdir))
    };
    if let Some(workdir) = workdir {
        process.current_dir(workdir);
    }
    process
        .spawn()
        .map_err(|exc| format!("无法启动「{}」：{exc}", tool.name))?;
    Ok(format!("已启动 {}", tool.name))
}

#[tauri::command]
pub async fn pick_import_file(app: AppHandle) -> Result<Option<String>, String> {
    let handle = app.clone();
    tauri::async_runtime::spawn_blocking(move || {
        handle
            .dialog()
            .file()
            .set_title("选择要导入的可执行文件或压缩包")
            .add_filter("可执行文件或压缩包 (*.exe *.zip)", &["exe", "zip"])
            .blocking_pick_file()
            .and_then(|file| file.into_path().ok())
            .map(|path| path.display().to_string())
    })
    .await
    .map_err(|exc| format!("打开文件对话框失败：{exc}"))
}

#[tauri::command]
pub async fn pick_import_folder(app: AppHandle) -> Result<Option<String>, String> {
    let handle = app.clone();
    tauri::async_runtime::spawn_blocking(move || {
        handle
            .dialog()
            .file()
            .set_title("选择要导入的工具文件夹")
            .blocking_pick_folder()
            .and_then(|file| file.into_path().ok())
            .map(|path| path.display().to_string())
    })
    .await
    .map_err(|exc| format!("打开文件夹对话框失败：{exc}"))
}

#[tauri::command]
pub fn detect_source(path: String) -> Result<Detection, String> {
    importer::detect_source(Path::new(&path))
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
pub struct ImportedSummary {
    pub name: String,
    pub entry: String,
    pub sha256: String,
    pub tool_dir: String,
}

#[tauri::command]
pub fn import_tool(source: String, entry: Option<String>) -> Result<ImportedSummary, String> {
    let tools_dir = paths::data_dir().join(paths::TOOLS_SUBDIR);
    let reserved: Vec<String> = catalog::builtin_tools()
        .into_iter()
        .map(|tool| tool.name)
        .collect();
    let imported =
        importer::import_tool(Path::new(&source), &tools_dir, entry.as_deref(), &reserved)?;
    let sha256 = imported
        .manifest
        .as_ref()
        .map(|manifest| manifest.sha256.clone())
        .unwrap_or_default();
    let entry_path = imported.entry_path().display().to_string();
    Ok(ImportedSummary {
        name: imported.name,
        entry: entry_path,
        sha256,
        tool_dir: imported.tool_dir.display().to_string(),
    })
}

#[tauri::command]
pub fn remove_tool(tool_dir: String) -> Result<(), String> {
    let tools_dir = paths::data_dir().join(paths::TOOLS_SUBDIR);
    importer::remove_tool(Path::new(&tool_dir), &tools_dir)
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
pub struct AboutInfo {
    pub name: String,
    pub version: String,
    pub license: String,
    pub notices: String,
}

#[tauri::command]
pub fn about(app_name: String) -> AboutInfo {
    let license = "本项目以 MIT 许可证发布，许可证全文见随程序分发的 LICENSE 文件。".to_string();
    let notices = find_project_file("THIRD_PARTY_NOTICES.md").unwrap_or_else(|| {
        "未找到 THIRD_PARTY_NOTICES.md，无法显示第三方组件声明的完整内容。\n该文件随安装包一起分发，请确认它与本程序位于同一目录。".to_string()
    });
    AboutInfo {
        name: app_name,
        version: env!("CARGO_PKG_VERSION").to_string(),
        license,
        notices,
    }
}

fn find_project_file(name: &str) -> Option<String> {
    let mut bases = vec![paths::exe_dir()];
    if let Some(parent) = paths::exe_dir().parent() {
        bases.push(parent.to_path_buf());
    }
    bases.push(PathBuf::from(env!("CARGO_MANIFEST_DIR")));
    for base in bases {
        let candidate = base.join(name);
        if candidate.is_file() {
            if let Ok(text) = std::fs::read_to_string(&candidate) {
                if !text.trim().is_empty() {
                    return Some(text);
                }
            }
        }
    }
    None
}

// ---------------------------------------------------------------------- EROFS

#[tauri::command]
pub fn erofs_env() -> EnvStatus {
    erofs::env_status()
}

#[tauri::command]
pub fn erofs_state(app: AppHandle) -> BatchState {
    app.state::<ErofsStateProxy>().snapshot()
}

/// `ErofsState` 定义在 `erofs` 模块里；这里只是给命令签名一个短名字。
pub type ErofsStateProxy = erofs::ErofsState;

#[tauri::command]
pub async fn erofs_pick_image(app: AppHandle) -> Result<Option<String>, String> {
    let handle = app.clone();
    tauri::async_runtime::spawn_blocking(move || {
        handle
            .dialog()
            .file()
            .set_title("选择 EROFS IMG 镜像")
            .add_filter("镜像文件 (*.img *.erofs)", &["img", "erofs"])
            .blocking_pick_file()
            .and_then(|file| file.into_path().ok())
            .map(|path| path.display().to_string())
    })
    .await
    .map_err(|exc| format!("打开文件对话框失败：{exc}"))
}

#[tauri::command]
pub async fn erofs_pick_output(app: AppHandle) -> Result<Option<String>, String> {
    let handle = app.clone();
    tauri::async_runtime::spawn_blocking(move || {
        handle
            .dialog()
            .file()
            .set_title("选择输出目录")
            .blocking_pick_folder()
            .and_then(|file| file.into_path().ok())
            .map(|path| path.display().to_string())
    })
    .await
    .map_err(|exc| format!("打开文件夹对话框失败：{exc}"))
}

#[tauri::command]
pub fn erofs_default_output(image: String) -> String {
    erofs::default_output_dir(Path::new(&image))
        .display()
        .to_string()
}

#[tauri::command]
pub fn erofs_start(app: AppHandle, items: Vec<StartItem>) -> Result<BatchState, String> {
    if items.is_empty() {
        return Err("没有要解析的镜像。".to_string());
    }
    let pairs = items
        .into_iter()
        .map(|item| (PathBuf::from(item.image), PathBuf::from(item.output)))
        .collect();
    erofs::start(app.clone(), pairs);
    Ok(app.state::<ErofsStateProxy>().snapshot())
}

// ------------------------------------------------------------------- reminder

fn reminder_views(app: &AppHandle) -> Vec<ReminderView> {
    let state = app.state::<ReminderState>();
    let mut items = state.reminders.lock().unwrap().clone();
    reminder::sort_by_due(&mut items);
    items.iter().map(reminder::view).collect()
}

fn persist(app: &AppHandle) {
    let state = app.state::<ReminderState>();
    let reminders = state.reminders.lock().unwrap().clone();
    reminder::save_reminders(&state.store, &reminders);
}

#[tauri::command]
pub fn reminders_list(app: AppHandle) -> Vec<ReminderView> {
    reminder_views(&app)
}

#[tauri::command]
pub fn reminder_add(
    app: AppHandle,
    due_at: String,
    content: String,
) -> Result<Vec<ReminderView>, String> {
    let content = content.trim().to_string();
    if content.is_empty() {
        return Err("提醒内容不能为空。".to_string());
    }
    if !due_at.contains('T') && !due_at.contains(' ') {
        return Err(format!("时间格式无法识别：{due_at}"));
    }
    {
        let state = app.state::<ReminderState>();
        let mut reminders = state.reminders.lock().unwrap();
        reminders.push(reminder::Reminder {
            id: reminder_id(),
            due_at,
            content,
            triggered: false,
        });
        reminder::sort_by_due(&mut reminders);
    }
    persist(&app);
    reminder::refresh_tooltip(&app);
    let _ = app.emit("reminder://changed", ());
    Ok(reminder_views(&app))
}

/// 把某条提醒从「正在闪烁」清单里摘掉；清单空了就停掉闪烁并恢复普通图标。
fn forget_alert(app: &AppHandle, content: Option<String>) {
    let state = app.state::<ReminderState>();
    if let Some(content) = content {
        state
            .active
            .lock()
            .unwrap()
            .retain(|entry| entry != &content);
    }
    if state.active.lock().unwrap().is_empty() {
        state
            .flashing
            .store(false, std::sync::atomic::Ordering::SeqCst);
        reminder::set_icon(app, false);
    }
}

#[tauri::command]
pub fn reminder_set_triggered(app: AppHandle, id: String, triggered: bool) -> Vec<ReminderView> {
    let content = {
        let state = app.state::<ReminderState>();
        let mut reminders = state.reminders.lock().unwrap();
        reminders.iter_mut().find(|item| item.id == id).map(|item| {
            item.triggered = triggered;
            item.content.clone()
        })
    };
    forget_alert(&app, content);
    persist(&app);
    reminder::refresh_tooltip(&app);
    let _ = app.emit("reminder://changed", ());
    reminder_views(&app)
}

#[tauri::command]
pub fn reminder_delete(app: AppHandle, id: String) -> Vec<ReminderView> {
    let content = {
        let state = app.state::<ReminderState>();
        let mut reminders = state.reminders.lock().unwrap();
        let position = reminders.iter().position(|item| item.id == id);
        position.map(|index| reminders.remove(index).content)
    };
    forget_alert(&app, content);
    persist(&app);
    reminder::refresh_tooltip(&app);
    let _ = app.emit("reminder://changed", ());
    reminder_views(&app)
}

#[tauri::command]
pub fn reminder_stop_alerting(app: AppHandle) {
    reminder::stop_alerting(&app);
}

#[tauri::command]
pub fn reminder_hide(app: AppHandle) {
    if let Some(window) = app.get_webview_window("reminder") {
        let _ = window.hide();
    }
}

#[tauri::command]
pub fn reminder_quit(app: AppHandle) {
    reminder::quit(&app);
}

fn reminder_id() -> String {
    let nanos = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|value| value.as_nanos())
        .unwrap_or_default();
    format!("{nanos:x}")
}
