//! EROFS 解析器的纯逻辑测试：输出目录推导、镜像识别、拖放收集。
//! （由 `erofs.rs` 以 `#[path]` 引入）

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

fn temp_root(tag: &str) -> PathBuf {
    let dir = test_tmp_dir(format!(
        "et-erofs-{tag}-{}-{}",
        std::process::id(),
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|value| value.as_nanos())
            .unwrap_or_default()
    ));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).unwrap();
    dir
}

fn touch(path: &Path) {
    if let Some(parent) = path.parent() {
        std::fs::create_dir_all(parent).unwrap();
    }
    std::fs::write(path, b"img").unwrap();
}

#[test]
fn default_output_dir_is_a_sibling_named_after_the_stem() {
    let output = default_output_dir(Path::new(r"D:\roms\system.img"));
    assert_eq!(output, PathBuf::from(r"D:\roms\system_output"));
    let output = default_output_dir(Path::new(r"D:\roms\vendor.erofs"));
    assert_eq!(output, PathBuf::from(r"D:\roms\vendor_output"));
}

#[test]
fn image_suffixes_are_case_insensitive() {
    assert!(is_image(Path::new("a.img")));
    assert!(is_image(Path::new("a.IMG")));
    assert!(is_image(Path::new("a.erofs")));
    assert!(!is_image(Path::new("a.zip")));
    assert!(!is_image(Path::new("a")));
}

#[test]
fn folder_scan_finds_images_at_any_depth() {
    let root = temp_root("scan");
    touch(&root.join("a.img"));
    touch(&root.join("nested/b.erofs"));
    touch(&root.join("nested/c.txt"));

    let (found, truncated) = images_in_folder(&root).unwrap();
    assert!(!truncated);
    let names: Vec<String> = found
        .iter()
        .map(|path| path.file_name().unwrap().to_string_lossy().to_string())
        .collect();
    assert_eq!(names, vec!["a.img".to_string(), "b.erofs".to_string()]);

    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn folder_scan_stops_at_the_limit() {
    let root = temp_root("limit");
    for index in 0..(FOLDER_IMAGE_LIMIT + 5) {
        touch(&root.join(format!("image-{index:03}.img")));
    }
    let (found, truncated) = images_in_folder(&root).unwrap();
    assert!(truncated);
    assert_eq!(found.len(), FOLDER_IMAGE_LIMIT);

    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn drop_targets_expand_folders_and_report_rejections() {
    let root = temp_root("drop");
    touch(&root.join("a.img"));
    touch(&root.join("b.erofs"));
    touch(&root.join("c.zip"));
    let empty = root.join("empty");
    std::fs::create_dir_all(&empty).unwrap();

    let paths = vec![
        root.join("a.img"),
        root.join("a.img"), // 重复路径只算一次
        root.join("b.erofs"),
        root.join("c.zip"),
        empty.clone(),
        root.join("missing.img"),
    ];
    let (images, rejections, notices) = collect_drop_targets(&paths);

    assert_eq!(images.len(), 2);
    assert!(notices.is_empty());
    assert!(rejections
        .iter()
        .any(|line| line.contains("不支持的文件类型：zip")));
    assert!(rejections
        .iter()
        .any(|line| line.contains("文件夹中没有镜像文件")));
    assert!(rejections.iter().any(|line| line.contains("路径不存在")));

    let _ = std::fs::remove_dir_all(&root);
}
