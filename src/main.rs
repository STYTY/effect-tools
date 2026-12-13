#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

//! 一个可执行文件，三种形态：
//!
//! ```text
//! effect-tools.exe                 启动器
//! effect-tools.exe --tool erofs-parser      EROFS 解析器（独立进程）
//! effect-tools.exe --tool reminder-tool     提醒工具（独立进程 + 托盘）
//! ```
//!
//! 启动器点「启动」时用 `--tool` 拉起自己，因此三个工具仍然各自一个进程，
//! 与原版「每个工具是独立程序」的语义一致，但只需要构建一次。

mod catalog;
mod commands;
mod erofs;
mod icons;
mod importer;
mod paths;
mod reminder;
mod skills;

use tauri::{Emitter, Manager, WebviewUrl, WebviewWindowBuilder, WindowEvent};

fn tool_mode() -> Option<String> {
    let mut args = std::env::args().skip(1);
    while let Some(arg) = args.next() {
        if arg == "--tool" {
            return args.next();
        }
        if let Some(value) = arg.strip_prefix("--tool=") {
            return Some(value.to_string());
        }
    }
    None
}

fn main() {
    tauri::Builder::default()
        .plugin(tauri_plugin_dialog::init())
        .invoke_handler(tauri::generate_handler![
            commands::catalogue,
            commands::launch_tool,
            commands::pick_import_file,
            commands::pick_import_folder,
            commands::detect_source,
            commands::import_tool,
            commands::remove_tool,
            commands::about,
            commands::erofs_env,
            commands::erofs_state,
            commands::erofs_pick_image,
            commands::erofs_pick_output,
            commands::erofs_default_output,
            commands::erofs_start,
            commands::reminders_list,
            commands::reminder_add,
            commands::reminder_set_triggered,
            commands::reminder_delete,
            commands::reminder_stop_alerting,
            commands::reminder_hide,
            commands::reminder_quit,
            skills::skills_snapshot,
            skills::skills_add_source,
            skills::skills_pick_local_folder,
            skills::skills_add_local,
            skills::skills_remove_source,
            skills::skills_refresh,
            skills::skills_detail,
            skills::skills_open_folder,
            skills::skills_install,
        ])
        .setup(|app| {
            match tool_mode().as_deref() {
                Some("erofs-parser") => {
                    app.manage(erofs::ErofsState::default());
                    build_erofs_window(app.handle())?;
                }
                Some("reminder-tool") => {
                    app.manage(reminder::ReminderState::new());
                    if let Err(exc) = reminder::create_tray(app.handle()) {
                        eprintln!("无法创建托盘图标：{exc}");
                    }
                    reminder::start_loops(app.handle().clone());
                    build_reminder_window(app.handle())?;
                }
                Some("skill-manager") => {
                    app.manage(skills::SkillsState::load());
                    build_skills_window(app.handle())?;
                }
                _ => {
                    build_launcher_window(app.handle())?;
                }
            }
            Ok(())
        })
        .on_window_event(|window, event| {
            let app = window.app_handle();
            match event {
                WindowEvent::CloseRequested { api, .. } => {
                    // 提醒工具：关窗即退出（「隐藏到托盘」才是继续在后台）。
                    if window.label() == "reminder" {
                        api.prevent_close();
                        reminder::quit(app);
                    }
                }
                WindowEvent::DragDrop(tauri::DragDropEvent::Enter { .. })
                    if window.label() == "erofs" =>
                {
                    let _ = app.emit("erofs://drag", true);
                }
                WindowEvent::DragDrop(tauri::DragDropEvent::Leave) if window.label() == "erofs" => {
                    let _ = app.emit("erofs://drag", false);
                }
                WindowEvent::DragDrop(tauri::DragDropEvent::Drop { paths, .. })
                    if window.label() == "erofs" =>
                {
                    let _ = app.emit("erofs://drag", false);
                    erofs::handle_drop(app, paths.clone());
                }
                _ => {}
            }
        })
        .run(tauri::generate_context!())
        .expect("error while running tauri application");
}

fn build_launcher_window(app: &tauri::AppHandle) -> tauri::Result<()> {
    let mut builder =
        WebviewWindowBuilder::new(app, "launcher", WebviewUrl::App("launcher.html".into()))
            .title("effect-tools 工具箱")
            .inner_size(1000.0, 660.0)
            .min_inner_size(980.0, 640.0)
            .center();
    if let Some(icon) = icons::window_icon(icons::APP_PNG) {
        builder = builder.icon(icon)?;
    }
    builder.build()?;
    Ok(())
}

fn build_erofs_window(app: &tauri::AppHandle) -> tauri::Result<()> {
    let mut builder = WebviewWindowBuilder::new(app, "erofs", WebviewUrl::App("erofs.html".into()))
        .title("EROFS 解析器")
        .inner_size(880.0, 680.0)
        .min_inner_size(760.0, 520.0)
        .center();
    if let Some(icon) = icons::window_icon(icons::EROFS_PNG) {
        builder = builder.icon(icon)?;
    }
    builder.build()?;
    Ok(())
}

fn build_reminder_window(app: &tauri::AppHandle) -> tauri::Result<()> {
    let mut builder =
        WebviewWindowBuilder::new(app, "reminder", WebviewUrl::App("reminder.html".into()))
            .title("提醒工具")
            .inner_size(760.0, 560.0)
            .min_inner_size(640.0, 460.0)
            .center();
    if let Some(icon) = icons::window_icon(icons::REMINDER_PNG) {
        builder = builder.icon(icon)?;
    }
    builder.build()?;
    Ok(())
}

fn build_skills_window(app: &tauri::AppHandle) -> tauri::Result<()> {
    let mut builder =
        WebviewWindowBuilder::new(app, "skills", WebviewUrl::App("skills.html".into()))
            .title("SKILL 管理器")
            .inner_size(1040.0, 720.0)
            .min_inner_size(820.0, 560.0)
            .center();
    if let Some(icon) = icons::window_icon(icons::SKILLS_PNG) {
        builder = builder.icon(icon)?;
    }
    builder.build()?;
    Ok(())
}
