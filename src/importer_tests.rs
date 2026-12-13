//! 导入工具核心的测试：来源检测、zip 解包、清单扫描、合并与移除。
//! （由 `importer.rs` 以 `#[path]` 引入）

use super::*;
use std::io::Write;
use zip::write::SimpleFileOptions;

/// 测试用临时目录。
///
/// 不用 `%TEMP%`：在 DSH 的 workspace 里跑测试时，可执行文件带 Low 完整性标签，
/// 低完整性进程无法写入中完整性的 `%TEMP%`（No-Write-Up）。`target/` 在 workspace 内，
/// 标签一致，读写都正常，测试也因此是自包含的。
fn test_tmp_dir(name: String) -> PathBuf {
    let dir = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("target")
        .join("test-tmp")
        .join(name);
    let _ = fs::remove_dir_all(&dir);
    fs::create_dir_all(&dir).unwrap();
    dir
}

fn temp_root(tag: &str) -> PathBuf {
    let dir = test_tmp_dir(format!(
        "et-import-{tag}-{}-{}",
        std::process::id(),
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|value| value.as_nanos())
            .unwrap_or_default()
    ));
    let _ = fs::remove_dir_all(&dir);
    fs::create_dir_all(&dir).unwrap();
    dir
}

fn write_file(path: &Path, content: &[u8]) {
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent).unwrap();
    }
    fs::write(path, content).unwrap();
}

fn make_zip(path: &Path, entries: &[(&str, &[u8])]) {
    let file = File::create(path).unwrap();
    let mut writer = zip::ZipWriter::new(file);
    let options = SimpleFileOptions::default();
    for (name, content) in entries {
        writer.start_file(*name, options).unwrap();
        writer.write_all(content).unwrap();
    }
    writer.finish().unwrap();
}

#[test]
fn normalize_relative_keeps_paths_inside_and_rejects_escapes() {
    assert_eq!(normalize_relative("a/b", "entry", false).unwrap(), "a/b");
    assert_eq!(normalize_relative("a\\b", "entry", false).unwrap(), "a/b");
    assert_eq!(normalize_relative("./a", "entry", false).unwrap(), "a");
    assert_eq!(normalize_relative(".", "workdir", true).unwrap(), ".");

    assert!(normalize_relative("", "entry", false).is_err());
    assert!(normalize_relative("/abs", "entry", false).is_err());
    assert!(normalize_relative("C:/abs", "entry", false).is_err());
    assert!(normalize_relative("../evil", "entry", false).is_err());
    assert!(normalize_relative(".", "entry", false).is_err());
}

#[test]
fn detects_a_single_exe_as_its_own_entry() {
    let root = temp_root("exe");
    let exe = root.join("demo.exe");
    write_file(&exe, b"MZ");

    let detection = detect_source(&exe).unwrap();
    assert_eq!(detection.source_kind, "exe");
    assert_eq!(detection.candidates.len(), 1);
    assert_eq!(detection.candidates[0].entry, "demo.exe");
    assert_eq!(detection.candidates[0].kind, KIND_EXE);

    let _ = fs::remove_dir_all(&root);
}

#[test]
fn ambiguous_folder_is_not_guessed() {
    let root = temp_root("folder");
    write_file(&root.join("one.exe"), b"MZ");
    write_file(&root.join("two.exe"), b"MZ");
    write_file(&root.join("notes.txt"), b"x");

    let detection = detect_source(&root).unwrap();
    let entries: Vec<String> = detection
        .candidates
        .iter()
        .map(|candidate| candidate.entry.clone())
        .collect();
    assert_eq!(entries, vec!["one.exe".to_string(), "two.exe".to_string()]);
    assert!(select_candidate(&detection, None).is_err());
    assert_eq!(
        select_candidate(&detection, Some("two.exe")).unwrap().entry,
        "two.exe"
    );

    let tools = root.join("tools");
    let error = import_tool(&root, &tools, None, &[]).unwrap_err();
    assert!(error.contains("多个候选入口"), "实际错误：{error}");

    let _ = fs::remove_dir_all(&root);
}

#[test]
fn folder_with_main_py_falls_back_to_python() {
    let root = temp_root("python");
    write_file(&root.join("__main__.py"), b"print('hi')");

    let detection = detect_source(&root).unwrap();
    assert_eq!(detection.candidates.len(), 1);
    assert_eq!(detection.candidates[0].kind, KIND_PYTHON);

    let _ = fs::remove_dir_all(&root);
}

#[test]
fn folder_without_entry_is_rejected_with_locations() {
    let root = temp_root("noentry");
    write_file(&root.join("readme.txt"), b"nothing");
    let error = detect_source(&root).unwrap_err();
    assert!(error.contains("没有找到入口文件"));
    assert!(error.contains("*.exe"));
    let _ = fs::remove_dir_all(&root);
}

#[test]
fn zip_with_single_top_level_folder_uses_it_as_root() {
    let root = temp_root("zip");
    let archive = root.join("bundle.zip");
    make_zip(
        &archive,
        &[("app/readme.txt", b"hi"), ("app/app.exe", b"MZ")],
    );

    let detection = detect_source(&archive).unwrap();
    assert_eq!(detection.source_kind, "zip");
    assert_eq!(detection.top_level.as_deref(), Some("app"));
    assert_eq!(detection.candidates[0].entry, "app.exe");

    let _ = fs::remove_dir_all(&root);
}

#[test]
fn zip_with_files_at_root_has_no_prefix() {
    let root = temp_root("zip-flat");
    let archive = root.join("bundle.zip");
    make_zip(&archive, &[("readme.txt", b"hi"), ("tool.exe", b"MZ")]);

    let detection = detect_source(&archive).unwrap();
    assert_eq!(detection.top_level, None);
    assert_eq!(detection.candidates[0].entry, "tool.exe");

    let _ = fs::remove_dir_all(&root);
}

#[test]
fn importing_a_zip_writes_manifest_with_digest() {
    let root = temp_root("zip-import");
    let archive = root.join("bundle.zip");
    make_zip(
        &archive,
        &[
            ("pkg/app.exe", b"MZ-binary"),
            ("pkg/data/info.txt", b"info"),
        ],
    );
    let tools = root.join("tools");

    let imported = import_tool(&archive, &tools, None, &[]).unwrap();
    let tool_dir = tools.join("bundle");
    assert_eq!(imported.name, "bundle");
    assert!(tool_dir.join("app.exe").is_file());
    assert!(tool_dir.join("data/info.txt").is_file());

    let manifest = read_manifest(&tool_dir).unwrap();
    assert_eq!(manifest.entry, "app.exe");
    assert_eq!(manifest.kind, KIND_EXE);
    assert_eq!(manifest.workdir, ".");
    assert_eq!(
        manifest.sha256,
        sha256_file(&tool_dir.join("app.exe")).unwrap()
    );
    assert!(tool_dir.join("tool.json").is_file());

    let scanned = scan_imported_tools(&[ToolRoot {
        path: tools.clone(),
        origin: Origin::Local,
    }]);
    assert_eq!(scanned.len(), 1);
    assert_eq!(scanned[0].name, "bundle");
    assert!(scanned[0].problem.is_none());

    let _ = fs::remove_dir_all(&root);
}

#[test]
fn importing_the_same_name_twice_is_refused() {
    let root = temp_root("dup");
    let exe = root.join("demo.exe");
    write_file(&exe, b"MZ");
    let tools = root.join("tools");

    import_tool(&exe, &tools, None, &[]).unwrap();
    let error = import_tool(&exe, &tools, None, &[]).unwrap_err();
    assert!(error.contains("已经存在"), "实际错误：{error}");

    let _ = fs::remove_dir_all(&root);
}

#[test]
fn zip_slip_entries_are_rejected_and_staging_removed() {
    let root = temp_root("slip");
    let archive = root.join("evil.zip");
    make_zip(&archive, &[("app.exe", b"MZ"), ("../escape.txt", b"evil")]);
    let tools = root.join("tools");

    assert!(import_tool(&archive, &tools, None, &[]).is_err());
    let leftovers: Vec<PathBuf> = fs::read_dir(&tools)
        .map(|entries| entries.flatten().map(|entry| entry.path()).collect())
        .unwrap_or_default();
    assert!(leftovers.is_empty(), "暂存目录没被清理：{leftovers:?}");

    let _ = fs::remove_dir_all(&root);
}

#[test]
fn remove_tool_only_accepts_direct_children_of_the_tools_dir() {
    let root = temp_root("remove");
    let tools = root.join("tools");
    let exe = root.join("demo.exe");
    write_file(&exe, b"MZ");
    let imported = import_tool(&exe, &tools, None, &[]).unwrap();

    let error = remove_tool(&imported.tool_dir, &root).unwrap_err();
    assert!(error.contains("只能移除"), "实际错误：{error}");

    remove_tool(&imported.tool_dir, &tools).unwrap();
    assert!(!imported.tool_dir.exists());

    let _ = fs::remove_dir_all(&root);
}

#[test]
fn merge_tools_puts_imported_tools_into_the_imported_category() {
    let root = temp_root("merge");
    let tools = root.join("tools");
    let exe = root.join("demo.exe");
    write_file(&exe, b"MZ");
    let imported = import_tool(&exe, &tools, None, &[]).unwrap();

    let builtin = crate::catalog::builtin_tools();
    let merged = merge_tools(builtin, vec![imported.clone()]);
    let entry = merged
        .iter()
        .find(|tool| tool.name == "demo")
        .expect("导入工具必须出现在合并结果里");
    assert!(entry.imported);
    assert!(entry.removable);
    assert_eq!(entry.category, IMPORTED_CATEGORY);
    assert_eq!(entry.kind, KIND_EXE);
    assert!(entry.executable.ends_with("demo.exe"));

    let _ = fs::remove_dir_all(&root);
}

#[test]
fn broken_manifest_shows_up_as_an_unavailable_tool() {
    let root = temp_root("broken");
    let tools = root.join("tools");
    let tool_dir = tools.join("broken");
    write_file(&tool_dir.join("tool.json"), b"{not json");

    let scanned = scan_imported_tools(&[ToolRoot {
        path: tools.clone(),
        origin: Origin::Local,
    }]);
    assert_eq!(scanned.len(), 1);
    assert!(scanned[0].manifest.is_none());
    assert!(scanned[0].problem.is_some());

    let merged = merge_tools(crate::catalog::builtin_tools(), scanned);
    let entry = merged.iter().find(|tool| tool.name == "broken").unwrap();
    assert!(entry.status.starts_with("不可用"), "状态：{}", entry.status);

    let _ = fs::remove_dir_all(&root);
}

#[test]
fn safe_name_sanitises_windows_names() {
    assert_eq!(safe_name("demo.exe"), "demo.exe");
    assert_eq!(safe_name("a<b>:c"), "a_b__c");
    assert_eq!(safe_name("  . "), "tool");
    assert_eq!(safe_name("CON"), "CON_tool");
    assert!(safe_name(&"x".repeat(200)).chars().count() <= 80);
}
