//! 提醒核心逻辑的测试：到期判断、预览、持久化往返。（由 `reminder.rs` 以 `#[path]` 引入）

use super::*;

/// 测试用临时目录（放在 `target/` 下，理由见 `importer_tests.rs`）。
fn test_tmp_dir(name: String) -> PathBuf {
    let dir = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("target")
        .join("test-tmp")
        .join(name);
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).unwrap();
    dir
}

fn at(text: &str) -> NaiveDateTime {
    parse_due(text).expect("测试用的时间必须可解析")
}

fn reminder(id: &str, due: &str, content: &str, triggered: bool) -> Reminder {
    Reminder {
        id: id.to_string(),
        due_at: due.to_string(),
        content: content.to_string(),
        triggered,
    }
}

#[test]
fn due_reminders_returns_only_untriggered_due_items() {
    let now = at("2026-01-01T12:00:00");
    let items = vec![
        reminder("due", "2026-01-01T11:59:00", "stand up", false),
        reminder("future", "2026-01-01T12:01:00", "drink water", false),
        reminder("done", "2026-01-01T11:58:00", "done", true),
    ];
    let due = due_reminders(&items, now);
    assert_eq!(due.len(), 1);
    assert_eq!(due[0].id, "due");
}

#[test]
fn next_reminder_ignores_triggered_items() {
    let now = at("2026-01-01T12:00:00");
    let items = vec![
        reminder("later", "2026-01-01T12:10:00", "later", false),
        reminder("soon", "2026-01-01T12:05:00", "soon", false),
        reminder("done", "2026-01-01T12:01:00", "done", true),
    ];
    assert_eq!(
        next_reminder(&items, now).map(|item| item.id),
        Some("soon".to_string())
    );
    assert!(next_reminder(&[], now).is_none());
}

#[test]
fn preview_formats_due_and_content() {
    let item = reminder("x", "2026-01-01T12:30:00", "meeting", false);
    assert_eq!(preview(Some(&item)), "2026-01-01 12:30 - meeting");
    assert_eq!(preview(None), "暂无提醒");
}

#[test]
fn sort_by_due_orders_ascending() {
    let mut items = vec![
        reminder("b", "2026-01-01T13:00:00", "b", false),
        reminder("a", "2026-01-01T12:30:00", "a", false),
    ];
    sort_by_due(&mut items);
    assert_eq!(items[0].id, "a");
}

#[test]
fn view_marks_completed_items() {
    let pending = reminder("p", "2026-01-01T12:30:00", "meeting", false);
    assert_eq!(view(&pending).prefix, "待提醒");
    assert_eq!(view(&pending).label, "待提醒 | 2026-01-01 12:30 - meeting");
    let done = reminder("d", "2026-01-01T12:30:00", "meeting", true);
    assert_eq!(view(&done).prefix, "已完成");
}

#[test]
fn parses_both_iso_and_space_separated_times() {
    assert!(parse_due("2026-01-01T12:30:00").is_some());
    assert!(parse_due("2026-01-01 12:30").is_some());
    assert!(parse_due("明天下午").is_none());
}

#[test]
fn reminders_round_trip_through_the_store() {
    let dir = test_tmp_dir(format!("et-reminder-test-{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).unwrap();
    let store = dir.join("reminders.json");

    let items = vec![reminder("keep", "2026-01-01T12:30:00", "meeting", true)];
    save_reminders(&store, &items);
    let loaded = read_store(&store);
    assert_eq!(loaded.len(), 1);
    assert_eq!(loaded[0].id, "keep");
    assert!(loaded[0].triggered);

    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn invalid_store_entries_are_ignored() {
    let dir = test_tmp_dir(format!("et-reminder-bad-{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).unwrap();
    let store = dir.join("reminders.json");

    std::fs::write(&store, r#"{"not":"a list"}"#).unwrap();
    assert!(read_store(&store).is_empty());

    std::fs::write(
        &store,
        r#"[{"content":"missing due date"},{"due_at":"2026-01-01T10:00:00","content":"  "},{"due_at":"2026-01-02T10:00:00","content":"ok"}]"#,
    )
    .unwrap();
    let loaded = read_store(&store);
    assert_eq!(loaded.len(), 1);
    assert_eq!(loaded[0].content, "ok");

    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn tray_icons_are_valid_rgba_images() {
    for icon in [normal_icon(), alert_icon()] {
        assert_eq!(icon.width(), 32);
        assert_eq!(icon.height(), 32);
        let pixels = icon.rgba();
        assert_eq!(pixels.len(), 32 * 32 * 4);
        // 中心必须不透明，四角必须透明。
        let center = ((16 * 32 + 16) * 4) as usize;
        assert_eq!(pixels[center + 3], 255);
        assert_eq!(pixels[3], 0);
    }
}
