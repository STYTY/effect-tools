//! 导入外部工具的核心：检测来源、解包/复制、写 `tool.json`、扫描与合并。
//!
//! 这是 Python 版 `effect_tools.toolkit` 的移植，行为保持一致：
//! `.exe` 本身即入口；`.zip` 只有一个顶层目录时以它为根；文件夹在根目录找 `*.exe`，
//! 没有则找 `__main__.py`；入口不唯一时不猜，把候选交给界面；路径越界一律拒绝。

use std::collections::{BTreeSet, HashSet};
use std::fs::{self, File};
use std::io::{Read, Write};
use std::path::{Path, PathBuf};

use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

use crate::catalog::{ToolItem, IMPORTED_CATEGORY};
use crate::paths::{self, Origin, ToolRoot};

pub const MANIFEST_NAME: &str = "tool.json";
pub const KIND_EXE: &str = "exe";
pub const KIND_PYTHON: &str = "python";
const STAGING_PREFIX: &str = ".import-";

const WINDOWS_RESERVED: [&str; 22] = [
    "CON", "PRN", "AUX", "NUL", "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8",
    "COM9", "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9",
];

#[derive(Clone, Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct Candidate {
    pub entry: String,
    pub kind: String,
}

#[derive(Clone, Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct Detection {
    pub source: String,
    pub source_kind: String,
    pub candidates: Vec<Candidate>,
    pub searched: Vec<String>,
    pub top_level: Option<String>,
    pub note: String,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct ToolManifest {
    pub name: String,
    pub entry: String,
    pub workdir: String,
    pub kind: String,
    #[serde(default)]
    pub icon: Option<String>,
    #[serde(default)]
    pub args: Vec<String>,
    pub sha256: String,
    pub imported_at: String,
    pub source: String,
}

#[derive(Clone, Debug)]
pub struct ImportedTool {
    pub name: String,
    pub tool_dir: PathBuf,
    pub manifest: Option<ToolManifest>,
    pub problem: Option<String>,
    pub origin: Origin,
}

impl ImportedTool {
    pub fn entry_path(&self) -> PathBuf {
        match &self.manifest {
            None => self.tool_dir.clone(),
            Some(manifest) => join_relative(&self.tool_dir, &manifest.entry),
        }
    }

    pub fn workdir_path(&self) -> PathBuf {
        match &self.manifest {
            None => self.tool_dir.clone(),
            Some(manifest) => join_relative(&self.tool_dir, &manifest.workdir),
        }
    }

    pub fn removable(&self) -> bool {
        self.origin == Origin::Local
    }
}

/// 把清单里的 `a/b` 相对路径拼到工具目录上。
fn join_relative(base: &Path, relative: &str) -> PathBuf {
    let mut path = base.to_path_buf();
    for part in relative.split('/') {
        if !part.is_empty() && part != "." {
            path.push(part);
        }
    }
    path
}

// ------------------------------------------------------------------ small helpers

pub fn sha256_file(path: &Path) -> Result<String, String> {
    let mut file = File::open(path).map_err(|exc| format!("无法读取 {}：{exc}", path.display()))?;
    let mut digest = Sha256::new();
    let mut buffer = vec![0u8; 1024 * 1024];
    loop {
        let read = file
            .read(&mut buffer)
            .map_err(|exc| format!("无法读取 {}：{exc}", path.display()))?;
        if read == 0 {
            break;
        }
        digest.update(&buffer[..read]);
    }
    Ok(format!("{:x}", digest.finalize()))
}

/// 把清单里的相对路径统一成 `a/b`，拒绝绝对路径与 `..`。
pub fn normalize_relative(value: &str, field: &str, allow_dot: bool) -> Result<String, String> {
    if value.trim().is_empty() {
        return Err(format!("tool.json 的 {field} 必须是非空字符串。"));
    }
    let normalized = value.replace('\\', "/");
    if normalized.starts_with('/') || normalized.contains(':') {
        return Err(format!("tool.json 的 {field} 必须是相对路径：{value:?}"));
    }
    let mut parts: Vec<&str> = Vec::new();
    for part in normalized.split('/') {
        if part.is_empty() || part == "." {
            continue;
        }
        if part == ".." {
            return Err(format!("tool.json 的 {field} 不能包含 '..'：{value:?}"));
        }
        parts.push(part);
    }
    if parts.is_empty() {
        if allow_dot {
            return Ok(".".to_string());
        }
        return Err(format!("tool.json 的 {field} 不能指向目录本身。"));
    }
    Ok(parts.join("/"))
}

fn safe_name(raw: &str) -> String {
    let mut cleaned: String = raw
        .chars()
        .map(|ch| {
            if ch.is_control() || matches!(ch, '<' | '>' | ':' | '"' | '/' | '\\' | '|' | '?' | '*')
            {
                '_'
            } else {
                ch
            }
        })
        .collect();
    cleaned = cleaned
        .trim_matches(|ch| ch == ' ' || ch == '.')
        .to_string();
    if cleaned.is_empty() || cleaned == "." || cleaned == ".." {
        cleaned = "tool".to_string();
    }
    let stem = cleaned.split('.').next().unwrap_or("").to_ascii_uppercase();
    if WINDOWS_RESERVED.contains(&stem.as_str()) {
        cleaned = format!("{cleaned}_tool");
    }
    cleaned.chars().take(80).collect()
}

fn derive_tool_name(detection: &Detection) -> String {
    let path = Path::new(&detection.source);
    let raw = if detection.source_kind == "exe" || detection.source_kind == "zip" {
        path.file_stem()
            .map(|value| value.to_string_lossy().to_string())
            .unwrap_or_default()
    } else {
        path.file_name()
            .map(|value| value.to_string_lossy().to_string())
            .unwrap_or_default()
    };
    safe_name(&raw)
}

fn nothing_found_message(source: &Path, searched: &[String]) -> String {
    format!(
        "在 {} 中没有找到入口文件。已查找：{}",
        source.display(),
        searched.join("、")
    )
}

// --------------------------------------------------------------------- detection

pub fn detect_source(source: &Path) -> Result<Detection, String> {
    if !source.exists() {
        return Err(format!("路径不存在：{}", source.display()));
    }
    if source.is_file() {
        let suffix = source
            .extension()
            .map(|value| value.to_string_lossy().to_lowercase())
            .unwrap_or_default();
        if suffix == "exe" {
            let name = source
                .file_name()
                .map(|value| value.to_string_lossy().to_string())
                .unwrap_or_default();
            return Ok(Detection {
                source: source.display().to_string(),
                source_kind: "exe".to_string(),
                candidates: vec![Candidate {
                    entry: name,
                    kind: KIND_EXE.to_string(),
                }],
                searched: vec![source.display().to_string()],
                top_level: None,
                note: "可执行文件本身就是入口，工作目录为它所在的文件夹。".to_string(),
            });
        }
        if suffix == "zip" {
            return detect_zip(source);
        }
        return Err(format!(
            "只支持 .exe、.zip 压缩包或文件夹，收到的是：{}",
            source.display()
        ));
    }
    if source.is_dir() {
        return detect_folder(source);
    }
    Err(format!("不支持的来源：{}", source.display()))
}

fn detect_folder(root: &Path) -> Result<Detection, String> {
    let searched = vec![
        root.join("*.exe").display().to_string(),
        root.join("__main__.py").display().to_string(),
    ];
    let mut exes: BTreeSet<String> = BTreeSet::new();
    if let Ok(entries) = fs::read_dir(root) {
        for entry in entries.flatten() {
            let path = entry.path();
            if !path.is_file() {
                continue;
            }
            let name = entry.file_name().to_string_lossy().to_string();
            if name.to_lowercase().ends_with(".exe") {
                exes.insert(name);
            }
        }
    }
    if !exes.is_empty() {
        return Ok(Detection {
            source: root.display().to_string(),
            source_kind: "folder".to_string(),
            candidates: exes
                .into_iter()
                .map(|name| Candidate {
                    entry: name,
                    kind: KIND_EXE.to_string(),
                })
                .collect(),
            searched,
            top_level: None,
            note: String::new(),
        });
    }
    let main_py = root.join("__main__.py");
    if main_py.is_file() {
        return Ok(Detection {
            source: root.display().to_string(),
            source_kind: "folder".to_string(),
            candidates: vec![Candidate {
                entry: "__main__.py".to_string(),
                kind: KIND_PYTHON.to_string(),
            }],
            searched,
            top_level: None,
            note: String::new(),
        });
    }
    Err(nothing_found_message(root, &searched))
}

fn zip_entry_names(archive: &mut zip::ZipArchive<File>) -> Result<Vec<String>, String> {
    let mut names = Vec::with_capacity(archive.len());
    for index in 0..archive.len() {
        let entry = archive
            .by_index(index)
            .map_err(|exc| format!("无法读取压缩包条目：{exc}"))?;
        names.push(entry.name().replace('\\', "/"));
    }
    Ok(names)
}

fn single_top_level_prefix(names: &[String]) -> Option<String> {
    let mut top_levels: BTreeSet<String> = BTreeSet::new();
    for raw in names {
        let name = raw.replace('\\', "/");
        let stripped = name.trim_matches('/');
        if stripped.is_empty() {
            continue;
        }
        let parts: Vec<&str> = stripped.split('/').collect();
        if parts.len() == 1 && !name.ends_with('/') {
            return None;
        }
        top_levels.insert(parts[0].to_string());
    }
    if top_levels.len() == 1 {
        let name = top_levels.into_iter().next().unwrap_or_default();
        return Some(format!("{name}/"));
    }
    None
}

fn detect_zip(archive_path: &Path) -> Result<Detection, String> {
    let file = File::open(archive_path)
        .map_err(|exc| format!("无法读取 zip 压缩包 {}：{exc}", archive_path.display()))?;
    let mut archive = zip::ZipArchive::new(file)
        .map_err(|exc| format!("无法读取 zip 压缩包 {}：{exc}", archive_path.display()))?;
    let names = zip_entry_names(&mut archive)?;
    let prefix = single_top_level_prefix(&names);
    let root_label = match &prefix {
        Some(value) => format!(
            "{0}（顶层目录 {1}）",
            archive_path.display(),
            value.trim_end_matches('/')
        ),
        None => format!("{}（压缩包根目录）", archive_path.display()),
    };
    let searched = vec![
        format!("{root_label}/*.exe"),
        format!("{root_label}/__main__.py"),
    ];

    let mut exes: BTreeSet<String> = BTreeSet::new();
    let mut has_main = false;
    for raw in &names {
        let name = raw.replace('\\', "/");
        if name.is_empty() || name.ends_with('/') {
            continue;
        }
        let relative = match &prefix {
            Some(value) => match name.strip_prefix(value.as_str()) {
                Some(rest) => rest.to_string(),
                None => continue,
            },
            None => name.clone(),
        };
        if relative.is_empty() || relative.contains('/') {
            continue;
        }
        if relative.to_lowercase().ends_with(".exe") {
            exes.insert(relative);
        } else if relative == "__main__.py" {
            has_main = true;
        }
    }

    let note = match &prefix {
        Some(value) => format!(
            "压缩包只有一个顶层目录「{}」，已把它作为工具根目录。",
            value.trim_end_matches('/')
        ),
        None => String::new(),
    };
    let top_level = prefix.map(|value| value.trim_end_matches('/').to_string());

    if !exes.is_empty() {
        return Ok(Detection {
            source: archive_path.display().to_string(),
            source_kind: "zip".to_string(),
            candidates: exes
                .into_iter()
                .map(|name| Candidate {
                    entry: name,
                    kind: KIND_EXE.to_string(),
                })
                .collect(),
            searched,
            top_level,
            note,
        });
    }
    if has_main {
        return Ok(Detection {
            source: archive_path.display().to_string(),
            source_kind: "zip".to_string(),
            candidates: vec![Candidate {
                entry: "__main__.py".to_string(),
                kind: KIND_PYTHON.to_string(),
            }],
            searched,
            top_level,
            note,
        });
    }
    Err(nothing_found_message(archive_path, &searched))
}

// ------------------------------------------------------------------------ import

fn copy_dir_all(source: &Path, destination: &Path) -> std::io::Result<()> {
    fs::create_dir_all(destination)?;
    for entry in fs::read_dir(source)? {
        let entry = entry?;
        let path = entry.path();
        let target = destination.join(entry.file_name());
        if path.is_dir() {
            copy_dir_all(&path, &target)?;
        } else {
            fs::copy(&path, &target)?;
        }
    }
    Ok(())
}

fn safe_destination(destination: &Path, relative: &str) -> Result<PathBuf, String> {
    let normalized = relative.replace('\\', "/");
    if normalized.starts_with('/') || normalized.contains(':') {
        return Err(format!("压缩包中包含非法路径：{relative}"));
    }
    let mut target = destination.to_path_buf();
    let mut any = false;
    for part in normalized.split('/') {
        if part.is_empty() || part == "." {
            continue;
        }
        if part == ".." {
            return Err(format!("压缩包中包含非法路径：{relative}"));
        }
        target.push(part);
        any = true;
    }
    if !any {
        return Err(format!("压缩包中包含非法路径：{relative}"));
    }
    Ok(target)
}

fn extract_zip(
    archive_path: &Path,
    destination: &Path,
    top_level: Option<&str>,
) -> Result<(), String> {
    let file = File::open(archive_path)
        .map_err(|exc| format!("解包 {} 失败：{exc}", archive_path.display()))?;
    let mut archive = zip::ZipArchive::new(file)
        .map_err(|exc| format!("解包 {} 失败：{exc}", archive_path.display()))?;
    let prefix = top_level.map(|value| format!("{}/", value.trim_end_matches('/')));
    for index in 0..archive.len() {
        let mut entry = archive
            .by_index(index)
            .map_err(|exc| format!("解包 {} 失败：{exc}", archive_path.display()))?;
        let name = entry.name().replace('\\', "/");
        if name.is_empty() || name.ends_with('/') {
            continue;
        }
        let relative = match &prefix {
            Some(value) => match name.strip_prefix(value.as_str()) {
                Some(rest) => rest.to_string(),
                None => continue,
            },
            None => name.clone(),
        };
        let target = safe_destination(destination, &relative)?;
        if let Some(parent) = target.parent() {
            fs::create_dir_all(parent)
                .map_err(|exc| format!("解包 {} 失败：{exc}", archive_path.display()))?;
        }
        let mut output = File::create(&target)
            .map_err(|exc| format!("解包 {} 失败：{exc}", archive_path.display()))?;
        std::io::copy(&mut entry, &mut output)
            .map_err(|exc| format!("解包 {} 失败：{exc}", archive_path.display()))?;
        output.flush().ok();
    }
    Ok(())
}

pub fn import_tool(
    source: &Path,
    tools_dir: &Path,
    entry: Option<&str>,
    reserved_names: &[String],
) -> Result<ImportedTool, String> {
    let detection = detect_source(source)?;
    let candidate = select_candidate(&detection, entry)?;

    let destination_name = safe_name(&derive_tool_name(&detection));
    let reserved: HashSet<String> = reserved_names
        .iter()
        .map(|name| name.to_lowercase())
        .collect();
    let destination = tools_dir.join(&destination_name);
    if reserved.contains(&destination_name.to_lowercase()) || destination.exists() {
        return Err(format!(
            "已经存在名为「{destination_name}」的工具，请换一个名字或先移除它。"
        ));
    }

    fs::create_dir_all(tools_dir).map_err(|exc| format!("无法创建工具目录：{exc}"))?;
    let staging = tools_dir.join(format!(
        "{STAGING_PREFIX}{}",
        chrono::Utc::now().timestamp_nanos_opt().unwrap_or_default()
    ));

    let result = (|| -> Result<ImportedTool, String> {
        fs::create_dir_all(&staging).map_err(|exc| format!("无法创建暂存目录：{exc}"))?;
        match detection.source_kind.as_str() {
            "exe" => {
                let file_name = Path::new(&detection.source)
                    .file_name()
                    .map(|value| value.to_string_lossy().to_string())
                    .unwrap_or_default();
                fs::copy(&detection.source, staging.join(file_name))
                    .map_err(|exc| format!("复制入口文件失败：{exc}"))?;
            }
            "folder" => {
                copy_dir_all(Path::new(&detection.source), &staging)
                    .map_err(|exc| format!("复制文件夹失败：{exc}"))?;
            }
            "zip" => {
                extract_zip(
                    Path::new(&detection.source),
                    &staging,
                    detection.top_level.as_deref(),
                )?;
            }
            other => return Err(format!("不支持的来源类型：{other}")),
        }

        let staged_entry = join_relative(&staging, &candidate.entry);
        if !staged_entry.is_file() {
            return Err(format!("解包后没有找到入口文件：{}", candidate.entry));
        }

        let manifest = ToolManifest {
            name: destination_name.clone(),
            entry: candidate.entry.clone(),
            workdir: ".".to_string(),
            kind: candidate.kind.clone(),
            icon: None,
            args: Vec::new(),
            sha256: sha256_file(&staged_entry)?,
            imported_at: chrono::Utc::now().to_rfc3339_opts(chrono::SecondsFormat::Secs, true),
            source: detection.source.clone(),
        };
        let payload = serde_json::to_string_pretty(&manifest)
            .map_err(|exc| format!("无法生成 tool.json：{exc}"))?;
        fs::write(staging.join(MANIFEST_NAME), payload)
            .map_err(|exc| format!("无法写入 tool.json：{exc}"))?;
        fs::rename(&staging, &destination).map_err(|exc| format!("无法启用工具目录：{exc}"))?;
        Ok(ImportedTool {
            name: destination_name.clone(),
            tool_dir: destination.clone(),
            manifest: Some(manifest),
            problem: None,
            origin: Origin::Local,
        })
    })();

    if result.is_err() {
        let _ = fs::remove_dir_all(&staging);
    }
    result
}

fn select_candidate(detection: &Detection, entry: Option<&str>) -> Result<Candidate, String> {
    if let Some(entry) = entry {
        for candidate in &detection.candidates {
            if candidate.entry.eq_ignore_ascii_case(entry) {
                return Ok(candidate.clone());
            }
        }
        let available = detection
            .candidates
            .iter()
            .map(|candidate| candidate.entry.clone())
            .collect::<Vec<_>>()
            .join("、");
        return Err(format!("入口「{entry}」不在候选列表里。可选：{available}"));
    }
    if detection.candidates.len() == 1 {
        return Ok(detection.candidates[0].clone());
    }
    let names = detection
        .candidates
        .iter()
        .map(|candidate| candidate.entry.clone())
        .collect::<Vec<_>>()
        .join("、");
    Err(format!("发现多个候选入口（{names}），请先选择其中一个。"))
}

// --------------------------------------------------------------------- discovery

pub fn read_manifest(tool_dir: &Path) -> Result<ToolManifest, String> {
    let path = tool_dir.join(MANIFEST_NAME);
    let payload =
        fs::read_to_string(&path).map_err(|exc| format!("无法读取 {}：{exc}", path.display()))?;
    let manifest: ToolManifest =
        serde_json::from_str(&payload).map_err(|exc| format!("tool.json 不是合法的清单：{exc}"))?;
    validate_manifest(&manifest)?;
    Ok(manifest)
}

fn validate_manifest(manifest: &ToolManifest) -> Result<(), String> {
    if manifest.name.trim().is_empty() {
        return Err("tool.json 缺少字段：name".to_string());
    }
    let entry = normalize_relative(&manifest.entry, "entry", false)?;
    if entry != manifest.entry {
        return Err(format!(
            "tool.json 的 entry 必须是相对路径：{:?}",
            manifest.entry
        ));
    }
    normalize_relative(&manifest.workdir, "workdir", true)?;
    if manifest.kind != KIND_EXE && manifest.kind != KIND_PYTHON {
        return Err(format!(
            "tool.json 的 kind 必须是 exe/python，实际是 {:?}。",
            manifest.kind
        ));
    }
    let sha = manifest.sha256.to_lowercase();
    if sha.len() != 64 || !sha.chars().all(|ch| ch.is_ascii_hexdigit()) {
        return Err("tool.json 的 sha256 必须是 64 位十六进制摘要。".to_string());
    }
    Ok(())
}

fn entry_problem(tool_dir: &Path, manifest: &ToolManifest) -> Option<String> {
    let target = join_relative(tool_dir, &manifest.entry);
    let resolved_target = target.canonicalize().ok();
    let resolved_root = tool_dir.canonicalize().ok();
    if let (Some(target), Some(root)) = (&resolved_target, &resolved_root) {
        if target != root && !target.starts_with(root) {
            return Some(format!("入口路径越界：{}", manifest.entry));
        }
    }
    if !target.is_file() {
        return Some(format!("入口文件缺失：{}", target.display()));
    }
    None
}

pub fn scan_imported_tools(roots: &[ToolRoot]) -> Vec<ImportedTool> {
    let mut found: Vec<ImportedTool> = Vec::new();
    let mut seen: HashSet<String> = HashSet::new();

    for root in roots {
        if !root.path.is_dir() {
            continue;
        }
        let mut children: Vec<PathBuf> = match fs::read_dir(&root.path) {
            Ok(entries) => entries
                .flatten()
                .map(|entry| entry.path())
                .filter(|path| path.is_dir())
                .collect(),
            Err(_) => continue,
        };
        children.sort_by(|left, right| {
            left.file_name()
                .unwrap_or_default()
                .to_string_lossy()
                .to_lowercase()
                .cmp(
                    &right
                        .file_name()
                        .unwrap_or_default()
                        .to_string_lossy()
                        .to_lowercase(),
                )
        });

        for child in children {
            let dir_name = child
                .file_name()
                .map(|value| value.to_string_lossy().to_string())
                .unwrap_or_default();
            if dir_name.starts_with('.') {
                continue;
            }
            if !child.join(MANIFEST_NAME).is_file() {
                continue;
            }
            let (manifest, problem) = match read_manifest(&child) {
                Ok(manifest) => {
                    let problem = entry_problem(&child, &manifest);
                    (Some(manifest), problem)
                }
                Err(exc) => (None, Some(format!("tool.json 无效：{exc}"))),
            };
            let name = manifest
                .as_ref()
                .map(|manifest| manifest.name.clone())
                .unwrap_or(dir_name);
            let key = name.to_lowercase();
            if !seen.insert(key) {
                continue;
            }
            found.push(ImportedTool {
                name,
                tool_dir: child,
                manifest,
                problem,
                origin: root.origin,
            });
        }
    }
    found
}

pub fn remove_tool(tool_dir: &Path, tools_dir: &Path) -> Result<(), String> {
    let target = tool_dir
        .canonicalize()
        .map_err(|exc| format!("无法定位 {}：{exc}", tool_dir.display()))?;
    let root = tools_dir
        .canonicalize()
        .map_err(|exc| format!("无法定位 {}：{exc}", tools_dir.display()))?;
    if target.parent() != Some(root.as_path()) {
        return Err(format!(
            "只能移除 {} 下的导入工具：{}",
            root.display(),
            target.display()
        ));
    }
    let manifest = read_manifest(&target)?;
    let target_name = target
        .file_name()
        .map(|value| value.to_string_lossy().to_string())
        .unwrap_or_default();
    if manifest.name.to_lowercase() != target_name.to_lowercase() {
        return Err(format!(
            "目录名与清单不一致（目录 {target_name}，清单 {}），拒绝删除。",
            manifest.name
        ));
    }
    fs::remove_dir_all(&target).map_err(|exc| format!("删除失败：{exc}"))
}

// ----------------------------------------------------------------------- catalogue

pub fn merge_tools(builtin: Vec<ToolItem>, imported: Vec<ImportedTool>) -> Vec<ToolItem> {
    let mut merged = builtin;
    let mut names: HashSet<String> = merged.iter().map(|tool| tool.name.to_lowercase()).collect();
    for tool in imported {
        if !names.insert(tool.name.to_lowercase()) {
            continue;
        }
        if tool.manifest.is_none() || tool.problem.is_some() {
            let reason = tool
                .problem
                .clone()
                .unwrap_or_else(|| "tool.json 无效".to_string());
            merged.push(ToolItem {
                name: tool.name.clone(),
                description: format!("导入的工具无法使用：{reason}"),
                category: IMPORTED_CATEGORY.to_string(),
                executable: String::new(),
                status: format!("不可用：{reason}"),
                kind: String::new(),
                workdir: String::new(),
                args: Vec::new(),
                sha256: String::new(),
                imported: true,
                tool_dir: tool.tool_dir.display().to_string(),
                removable: tool.removable(),
                tool_id: String::new(),
            });
            continue;
        }
        let manifest = tool.manifest.clone().unwrap_or(ToolManifest {
            name: tool.name.clone(),
            entry: String::new(),
            workdir: ".".to_string(),
            kind: KIND_EXE.to_string(),
            icon: None,
            args: Vec::new(),
            sha256: String::new(),
            imported_at: String::new(),
            source: String::new(),
        });
        merged.push(ToolItem {
            name: tool.name.clone(),
            description: format!("导入的 {} 工具 · 来源：{}", manifest.kind, manifest.source),
            category: IMPORTED_CATEGORY.to_string(),
            executable: tool.entry_path().display().to_string(),
            status: "已导入".to_string(),
            kind: manifest.kind.clone(),
            workdir: tool.workdir_path().display().to_string(),
            args: manifest.args.clone(),
            sha256: manifest.sha256.clone(),
            imported: true,
            tool_dir: tool.tool_dir.display().to_string(),
            removable: tool.removable(),
            tool_id: String::new(),
        });
    }
    merged
}

// -------------------------------------------------------------------------- launch

pub fn python_interpreter() -> Result<PathBuf, String> {
    if let Some(value) = std::env::var_os(paths::PYTHON_ENV) {
        let candidate = PathBuf::from(value);
        if candidate.is_file() {
            return Ok(candidate);
        }
        return Err(format!(
            "{} 指向的解释器不存在：{}",
            paths::PYTHON_ENV,
            candidate.display()
        ));
    }
    let base = paths::payload_dir();
    for relative in [
        "python.exe",
        "runtime/python.exe",
        "python/python.exe",
        "_internal/python.exe",
    ] {
        let candidate = join_relative(&base, relative);
        if candidate.is_file() {
            return Ok(candidate);
        }
    }
    Err(format!(
        "打包版没有内置 Python 解释器，无法启动 .py 工具。请把 python.exe 放到程序目录下的 runtime\\ 里，或设置环境变量 {}。",
        paths::PYTHON_ENV
    ))
}

pub fn launch_command(entry: &Path, kind: &str, args: &[String]) -> Result<Vec<String>, String> {
    let mut command = Vec::new();
    match kind {
        KIND_EXE => command.push(entry.display().to_string()),
        KIND_PYTHON => {
            command.push(python_interpreter()?.display().to_string());
            command.push(entry.display().to_string());
        }
        other => return Err(format!("未知的工具类型：{other:?}")),
    }
    command.extend(args.iter().cloned());
    Ok(command)
}

#[cfg(test)]
#[path = "importer_tests.rs"]
mod tests;
