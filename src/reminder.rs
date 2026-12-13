//! 提醒工具：JSON 持久化、到期检查、托盘图标闪烁、双击 Ctrl 唤起窗口。

use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};

use chrono::{Local, NaiveDateTime};
use serde::{Deserialize, Serialize};
use tauri::image::Image;
use tauri::menu::{Menu, MenuItem, PredefinedMenuItem};
use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
use tauri::{AppHandle, Emitter, Manager};

use crate::paths;

pub const TRAY_ID: &str = "reminder";

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct Reminder {
    pub id: String,
    /// 本地时间，`YYYY-MM-DDTHH:MM:SS`，与 Python 版的 `datetime.isoformat()` 一致。
    pub due_at: String,
    pub content: String,
    #[serde(default)]
    pub triggered: bool,
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
pub struct ReminderView {
    pub id: String,
    pub due_at: String,
    pub content: String,
    pub triggered: bool,
    /// `已完成` / `待提醒`
    pub prefix: String,
    pub preview: String,
    pub label: String,
}

#[derive(Serialize, Clone)]
#[serde(rename_all = "camelCase")]
pub struct AlertPayload {
    pub contents: Vec<String>,
    pub first: String,
}

pub struct ReminderState {
    pub store: PathBuf,
    pub reminders: Mutex<Vec<Reminder>>,
    pub active: Mutex<Vec<String>>,
    pub flashing: Arc<AtomicBool>,
}

impl ReminderState {
    pub fn new() -> Self {
        let store = paths::reminders_path();
        let loaded = load_reminders(&store);
        Self {
            store,
            reminders: Mutex::new(loaded),
            active: Mutex::new(Vec::new()),
            flashing: Arc::new(AtomicBool::new(false)),
        }
    }
}

pub fn format_due(value: &str) -> String {
    match parse_due(value) {
        Some(due) => due.format("%Y-%m-%d %H:%M").to_string(),
        None => value.to_string(),
    }
}

fn parse_due(value: &str) -> Option<NaiveDateTime> {
    let trimmed = value.trim();
    for format in [
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%dT%H:%M",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
    ] {
        if let Ok(parsed) = NaiveDateTime::parse_from_str(trimmed, format) {
            return Some(parsed);
        }
    }
    None
}

pub fn preview(reminder: Option<&Reminder>) -> String {
    match reminder {
        None => "暂无提醒".to_string(),
        Some(item) => format!("{} - {}", format_due(&item.due_at), item.content),
    }
}

fn now() -> NaiveDateTime {
    Local::now().naive_local()
}

pub fn due_reminders(reminders: &[Reminder], at: NaiveDateTime) -> Vec<Reminder> {
    reminders
        .iter()
        .filter(|item| !item.triggered)
        .filter(|item| {
            parse_due(&item.due_at)
                .map(|due| due <= at)
                .unwrap_or(false)
        })
        .cloned()
        .collect()
}

pub fn next_reminder(reminders: &[Reminder], at: NaiveDateTime) -> Option<Reminder> {
    reminders
        .iter()
        .filter(|item| !item.triggered)
        .filter(|item| parse_due(&item.due_at).map(|due| due > at).unwrap_or(false))
        .min_by_key(|item| item.due_at.clone())
        .cloned()
}

pub fn sort_by_due(reminders: &mut [Reminder]) {
    reminders.sort_by(|left, right| left.due_at.cmp(&right.due_at));
}

pub fn view(reminder: &Reminder) -> ReminderView {
    let prefix = if reminder.triggered {
        "已完成"
    } else {
        "待提醒"
    };
    ReminderView {
        id: reminder.id.clone(),
        due_at: reminder.due_at.clone(),
        content: reminder.content.clone(),
        triggered: reminder.triggered,
        prefix: prefix.to_string(),
        preview: preview(Some(reminder)),
        label: format!("{prefix} | {}", preview(Some(reminder))),
    }
}

// --------------------------------------------------------------------------- store

fn read_store(path: &std::path::Path) -> Vec<Reminder> {
    let Ok(payload) = std::fs::read_to_string(path) else {
        return Vec::new();
    };
    let Ok(data) = serde_json::from_str::<serde_json::Value>(&payload) else {
        return Vec::new();
    };
    let Some(items) = data.as_array() else {
        return Vec::new();
    };
    let mut reminders = Vec::new();
    for item in items {
        let Some(object) = item.as_object() else {
            continue;
        };
        let Some(due_at) = object.get("due_at").and_then(|value| value.as_str()) else {
            continue;
        };
        let Some(content) = object.get("content").and_then(|value| value.as_str()) else {
            continue;
        };
        let content = content.trim();
        if content.is_empty() || parse_due(due_at).is_none() {
            continue;
        }
        let id = object
            .get("id")
            .and_then(|value| value.as_str())
            .filter(|value| !value.is_empty())
            .map(|value| value.to_string())
            .unwrap_or_else(uuid_like);
        reminders.push(Reminder {
            id,
            due_at: due_at.to_string(),
            content: content.to_string(),
            triggered: object
                .get("triggered")
                .and_then(|value| value.as_bool())
                .unwrap_or(false),
        });
    }
    reminders
}

fn load_reminders(store: &std::path::Path) -> Vec<Reminder> {
    if store.exists() {
        return read_store(store);
    }
    // 首次启动：把旧版（PySide6）提醒数据搬过来一次。
    if let Some(legacy) = paths::legacy_reminders_path() {
        if legacy.exists() {
            let reminders = read_store(&legacy);
            if !reminders.is_empty() {
                save_reminders(store, &reminders);
            }
            return reminders;
        }
    }
    Vec::new()
}

pub fn save_reminders(store: &std::path::Path, reminders: &[Reminder]) {
    let Ok(payload) = serde_json::to_string_pretty(reminders) else {
        return;
    };
    if let Some(parent) = store.parent() {
        let _ = std::fs::create_dir_all(parent);
    }
    let temporary = store.with_extension("tmp");
    if std::fs::write(&temporary, payload).is_ok() {
        let _ = std::fs::rename(&temporary, store);
    }
}

fn uuid_like() -> String {
    let nanos = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|value| value.as_nanos())
        .unwrap_or_default();
    format!("{nanos:x}")
}

// ---------------------------------------------------------------------------- icons

/// 托盘普通状态：提醒工具自己的图标，缩到 32×32。
pub fn normal_icon() -> Image<'static> {
    crate::icons::tray_icon(crate::icons::REMINDER_PNG)
}

/// 托盘到期状态：同一个图标整体染成橙色，闪烁时一眼能看出区别。
pub fn alert_icon() -> Image<'static> {
    crate::icons::alert_icon(crate::icons::REMINDER_PNG)
}

// ----------------------------------------------------------------------------- tray

pub fn create_tray(app: &AppHandle) -> Result<(), String> {
    let show = MenuItem::with_id(app, "show", "显示提醒工具", true, None::<&str>)
        .map_err(|exc| exc.to_string())?;
    let stop = MenuItem::with_id(app, "stop", "停止闪烁", true, None::<&str>)
        .map_err(|exc| exc.to_string())?;
    let quit_item = MenuItem::with_id(app, "quit", "退出", true, None::<&str>)
        .map_err(|exc| exc.to_string())?;
    let separator = PredefinedMenuItem::separator(app).map_err(|exc| exc.to_string())?;
    let menu = Menu::with_items(app, &[&show, &stop, &separator, &quit_item])
        .map_err(|exc| exc.to_string())?;

    TrayIconBuilder::with_id(TRAY_ID)
        .icon(normal_icon())
        .tooltip("暂无提醒")
        .menu(&menu)
        .show_menu_on_left_click(false)
        .on_menu_event(|app, event| match event.id.as_ref() {
            "show" => wake(app),
            "stop" => stop_alerting(app),
            "quit" => quit(app),
            _ => {}
        })
        .on_tray_icon_event(|tray, event| match event {
            TrayIconEvent::DoubleClick {
                button: MouseButton::Left,
                ..
            } => wake(&tray.app_handle().clone()),
            TrayIconEvent::Click {
                button: MouseButton::Left,
                button_state: MouseButtonState::Up,
                ..
            } => wake(&tray.app_handle().clone()),
            _ => {}
        })
        .build(app)
        .map_err(|exc| exc.to_string())?;
    refresh_tooltip(app);
    Ok(())
}

pub fn refresh_tooltip(app: &AppHandle) {
    let state = app.state::<ReminderState>();
    let tooltip = {
        let active = state.active.lock().unwrap().clone();
        let reminders = state.reminders.lock().unwrap().clone();
        if let Some(last) = active.last() {
            format!("提醒到期：{last}")
        } else {
            preview(next_reminder(&reminders, now()).as_ref())
        }
    };
    if let Some(tray) = app.tray_by_id(TRAY_ID) {
        let _ = tray.set_tooltip(Some(tooltip));
    }
}

pub fn set_icon(app: &AppHandle, alert: bool) {
    if let Some(tray) = app.tray_by_id(TRAY_ID) {
        let icon = if alert { alert_icon() } else { normal_icon() };
        let _ = tray.set_icon(Some(icon));
    }
}

pub fn wake(app: &AppHandle) {
    if let Some(window) = app.get_webview_window("reminder") {
        let _ = window.unminimize();
        let _ = window.show();
        let _ = window.set_focus();
    }
}

pub fn stop_alerting(app: &AppHandle) {
    let state = app.state::<ReminderState>();
    state.active.lock().unwrap().clear();
    state.flashing.store(false, Ordering::SeqCst);
    set_icon(app, false);
    refresh_tooltip(app);
}

pub fn quit(app: &AppHandle) {
    let state = app.state::<ReminderState>();
    let reminders = state.reminders.lock().unwrap().clone();
    save_reminders(&state.store, &reminders);
    app.exit(0);
}

// ---------------------------------------------------------------------------- loops

pub fn start_loops(app: AppHandle) {
    // 每秒检查到期。
    let check_app = app.clone();
    std::thread::spawn(move || loop {
        std::thread::sleep(std::time::Duration::from_secs(1));
        let state = check_app.state::<ReminderState>();
        let due = {
            let reminders = state.reminders.lock().unwrap();
            due_reminders(&reminders, now())
        };
        if due.is_empty() {
            continue;
        }
        let mut contents = Vec::new();
        {
            let mut reminders = state.reminders.lock().unwrap();
            for item in &due {
                if let Some(target) = reminders.iter_mut().find(|entry| entry.id == item.id) {
                    target.triggered = true;
                }
                contents.push(item.content.clone());
            }
            save_reminders(&state.store, &reminders);
        }
        {
            let mut active = state.active.lock().unwrap();
            active.extend(contents.iter().cloned());
        }
        state.flashing.store(true, Ordering::SeqCst);
        let payload = AlertPayload {
            first: contents.first().cloned().unwrap_or_default(),
            contents,
        };
        let _ = check_app.emit("reminder://due", payload);
        let _ = check_app.emit("reminder://changed", ());
        refresh_tooltip(&check_app);
    });

    // 闪烁托盘图标。
    let flash_app = app.clone();
    std::thread::spawn(move || {
        let mut on = false;
        loop {
            std::thread::sleep(std::time::Duration::from_millis(450));
            let flashing = {
                let state = flash_app.state::<ReminderState>();
                state.flashing.load(Ordering::SeqCst)
            };
            if !flashing {
                if on {
                    set_icon(&flash_app, false);
                    on = false;
                }
                continue;
            }
            on = !on;
            set_icon(&flash_app, on);
        }
    });

    // 双击 Ctrl 唤起窗口（每 60ms 轮询一次）。
    let hotkey_app = app.clone();
    std::thread::spawn(move || {
        use windows_sys::Win32::UI::Input::KeyboardAndMouse::GetAsyncKeyState;
        const VK_CONTROL: i32 = 0x11;
        let mut was_down = false;
        let mut last_press = std::time::Instant::now();
        let mut last_seen: Option<std::time::Instant> = None;
        loop {
            std::thread::sleep(std::time::Duration::from_millis(60));
            let down = unsafe { GetAsyncKeyState(VK_CONTROL) as u16 & 0x8000 != 0 };
            if down && !was_down {
                let at = std::time::Instant::now();
                if let Some(previous) = last_seen {
                    if at.duration_since(previous).as_millis() <= 420 {
                        wake(&hotkey_app);
                    }
                }
                last_seen = Some(last_press);
                last_press = at;
            }
            was_down = down;
        }
    });
}

#[cfg(test)]
#[path = "reminder_tests.rs"]
mod tests;
