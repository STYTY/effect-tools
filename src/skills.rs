//! SKILL 管理器：关联远端 git 仓库（或本机技能目录），拉取后按 `SKILL.md` 生成卡片。
//!
//! 设计与格式对齐 [Agent Skills 规范](https://agentskills.io)：frontmatter 里
//! `name` / `description` 必填，`license`、`metadata.version`、`allowed-tools`、`tags`
//! 都是可选的；卡片墙 + 搜索/来源过滤 + 详情抽屉的做法参考了 SkillDeck、
//! skill-manager、dsh-capability-catalog 这几个同类工具。
//!
//! 数据布局（`<data>` 默认是 `%LOCALAPPDATA%\effect-tools`）：
//!
//! ```text
//! <data>\skills.json                 来源清单（远端仓库 + 本地目录）
//! <data>\skills\<source-id>\          远端仓库的克隆（git 工作区）
//! %USERPROFILE%\.claude\skills\       「安装到本地」的目标目录
//! ```

use std::collections::BTreeMap;
use std::fs;
use std::os::windows::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::Mutex;

use serde::{Deserialize, Serialize};
use tauri::{AppHandle, Emitter, Manager};

use crate::paths;

const CREATE_NO_WINDOW: u32 = 0x0800_0000;
const MAX_DEPTH: usize = 8;
const DESCRIPTION_LIMIT: usize = 160;
const FILE_COUNT_LIMIT: usize = 2000;
const MAX_SKILL_BYTES: u64 = 512 * 1024;

const SKIP_DIRS: [&str; 8] = [
    ".git",
    "node_modules",
    "target",
    "dist",
    "venv",
    ".venv",
    "__pycache__",
    ".idea",
];

// ------------------------------------------------------------------------ models

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SkillSource {
    pub id: String,
    pub name: String,
    /// 远端是 git 地址；本地来源是目录路径。
    pub url: String,
    #[serde(default)]
    pub branch: String,
    #[serde(default)]
    pub subdir: String,
    #[serde(default)]
    pub added_at: String,
    /// `remote`（git 仓库）或 `local`（本机目录，只读扫描）。
    #[serde(default = "default_kind")]
    pub kind: String,
}

fn default_kind() -> String {
    "remote".to_string()
}

#[derive(Clone, Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct SkillCard {
    pub name: String,
    /// frontmatter 的 `version`，没有就退回 `metadata.version`，再退回提交号。
    pub version: String,
    pub license: String,
    pub description: String,
    pub summary: String,
    pub tags: Vec<String>,
    pub source_id: String,
    pub source_name: String,
    /// `remote` / `local`，卡片上的来源徽标用。
    pub source_kind: String,
    pub rel_path: String,
    pub abs_path: String,
    pub file_count: usize,
    pub commit: String,
    /// 是否符合 Agent Skills 规范（name/description 必填、name 合法）。
    pub spec_ok: bool,
    /// 是否已经安装到 `~/.claude/skills`。
    pub installed: bool,
}

#[derive(Serialize, Clone)]
#[serde(rename_all = "camelCase")]
pub struct SkillsSnapshot {
    pub sources: Vec<SkillSource>,
    pub cards: Vec<SkillCard>,
    pub busy: bool,
    pub status: String,
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
pub struct SkillDetail {
    pub name: String,
    pub version: String,
    pub license: String,
    pub allowed_tools: String,
    pub description: String,
    pub tags: Vec<String>,
    pub metadata: BTreeMap<String, String>,
    pub spec_problems: Vec<String>,
    pub path: String,
    pub content: String,
    pub files: Vec<String>,
    pub installed_path: String,
}

#[derive(Default, Serialize, Deserialize)]
struct StoreData {
    #[serde(default)]
    sources: Vec<SkillSource>,
}

pub struct SkillsState {
    sources: Mutex<Vec<SkillSource>>,
    cards: Mutex<Vec<SkillCard>>,
    busy: Mutex<bool>,
    status: Mutex<String>,
}

// ------------------------------------------------------------------------- paths

pub fn store_path() -> PathBuf {
    paths::data_dir().join("skills.json")
}

pub fn skills_root() -> PathBuf {
    paths::data_dir().join("skills")
}

/// 「安装到本地」的目标目录：默认 `~/.claude/skills`，可用 `EFFECT_TOOLS_SKILLS_DIR` 覆盖。
pub fn local_skills_dir() -> PathBuf {
    if let Some(value) = std::env::var_os("EFFECT_TOOLS_SKILLS_DIR") {
        if !value.is_empty() {
            return PathBuf::from(value);
        }
    }
    paths::home_dir().join(".claude").join("skills")
}

fn source_dir(source: &SkillSource) -> PathBuf {
    skills_root().join(&source.id)
}

fn append_subdir(base: PathBuf, subdir: &str) -> PathBuf {
    let mut path = base;
    for part in subdir.split('/') {
        if !part.is_empty() && part != "." {
            path.push(part);
        }
    }
    path
}

fn source_root(source: &SkillSource) -> PathBuf {
    if source.kind == "local" {
        return append_subdir(PathBuf::from(&source.url), &source.subdir);
    }
    append_subdir(source_dir(source), &source.subdir)
}

// ------------------------------------------------------------------------- state

impl SkillsState {
    pub fn load() -> Self {
        let sources = read_store(&store_path());
        Self {
            sources: Mutex::new(sources),
            cards: Mutex::new(Vec::new()),
            busy: Mutex::new(false),
            status: Mutex::new("就绪：添加一个远端仓库或本地技能目录后点「刷新」。".to_string()),
        }
    }

    pub fn snapshot(&self) -> SkillsSnapshot {
        SkillsSnapshot {
            sources: self.sources.lock().unwrap().clone(),
            cards: self.cards.lock().unwrap().clone(),
            busy: *self.busy.lock().unwrap(),
            status: self.status.lock().unwrap().clone(),
        }
    }
}

fn read_store(path: &Path) -> Vec<SkillSource> {
    let Ok(payload) = fs::read_to_string(path) else {
        return Vec::new();
    };
    let Ok(data) = serde_json::from_str::<StoreData>(&payload) else {
        return Vec::new();
    };
    data.sources
        .into_iter()
        .filter(|source| !source.url.trim().is_empty())
        .collect()
}

fn save_store(sources: &[SkillSource]) {
    let path = store_path();
    if let Some(parent) = path.parent() {
        let _ = fs::create_dir_all(parent);
    }
    let payload = serde_json::to_string_pretty(&StoreData {
        sources: sources.to_vec(),
    })
    .unwrap_or_else(|_| "{\"sources\":[]}".to_string());
    let temporary = path.with_extension("tmp");
    if fs::write(&temporary, payload).is_ok() {
        let _ = fs::rename(&temporary, &path);
    }
}

// ------------------------------------------------------------------------ events

fn emit_log(app: &AppHandle, line: impl Into<String>) {
    let _ = app.emit("skills://log", line.into());
}

fn set_status(app: &AppHandle, message: impl Into<String>) {
    {
        let state = app.state::<SkillsState>();
        *state.status.lock().unwrap() = message.into();
    }
    emit_state(app);
}

fn emit_state(app: &AppHandle) {
    let snapshot = app.state::<SkillsState>().snapshot();
    let _ = app.emit("skills://state", snapshot);
}

// ------------------------------------------------------------------ frontmatter

/// 解析 `SKILL.md` 的 YAML frontmatter，覆盖描述文件常用的子集：
/// 标量、引号、行内注释、`|` / `>` 块标量、`- item` 列表、`metadata:` 嵌套映射。
/// 嵌套键以 `metadata.xxx` 的形式放进同一个 map。
pub fn parse_frontmatter(content: &str) -> (BTreeMap<String, String>, String) {
    let normalized = content.replace("\r\n", "\n");
    let mut map: BTreeMap<String, String> = BTreeMap::new();
    let trimmed = normalized.trim_start();
    if !trimmed.starts_with("---") {
        return (map, normalized);
    }
    let Some(start) = trimmed.find('\n').map(|index| index + 1) else {
        return (map, normalized);
    };
    let rest = &trimmed[start..];
    let Some(end) = find_frontmatter_end(rest) else {
        return (map, normalized);
    };
    let yaml = &rest[..end];
    let body_start = end
        + rest[end..]
            .find('\n')
            .map(|index| index + 1)
            .unwrap_or(rest.len() - end);
    let body = rest.get(body_start..).unwrap_or("").to_string();

    let lines: Vec<&str> = yaml.lines().collect();
    let mut index = 0;
    while index < lines.len() {
        let line = lines[index];
        if line.trim().is_empty() || line.trim_start().starts_with('#') {
            index += 1;
            continue;
        }
        if line.starts_with([' ', '\t']) {
            index += 1;
            continue;
        }
        let Some((raw_key, raw_value)) = line.split_once(':') else {
            index += 1;
            continue;
        };
        let key = raw_key.trim().to_string();
        let value = raw_value.trim();
        index += 1;

        if matches!(value, "|" | ">" | "|-" | ">-") {
            let folded = value.starts_with('>');
            let mut block: Vec<String> = Vec::new();
            while index < lines.len() {
                let next = lines[index];
                if !next.trim().is_empty() && !next.starts_with([' ', '\t']) {
                    break;
                }
                block.push(next.trim().to_string());
                index += 1;
            }
            let text = if folded {
                block.join(" ")
            } else {
                block.join("\n")
            };
            map.insert(key, text.trim().to_string());
            continue;
        }

        if value.is_empty() {
            // 可能是 `- item` 列表，也可能是 `metadata:` 这种嵌套映射。
            let mut items: Vec<String> = Vec::new();
            let mut nested: Vec<(String, String)> = Vec::new();
            while index < lines.len() {
                let next = lines[index];
                let trimmed_next = next.trim();
                if trimmed_next.is_empty() {
                    index += 1;
                    continue;
                }
                if !next.starts_with([' ', '\t']) {
                    break;
                }
                index += 1;
                if let Some(item) = trimmed_next.strip_prefix("- ") {
                    items.push(unquote(item));
                } else if let Some((nested_key, nested_value)) = trimmed_next.split_once(':') {
                    nested.push((nested_key.trim().to_string(), unquote(nested_value)));
                }
            }
            if !items.is_empty() {
                map.insert(key.clone(), items.join(", "));
            }
            for (nested_key, nested_value) in nested {
                map.insert(format!("{key}.{nested_key}"), nested_value);
            }
            continue;
        }

        if value.starts_with('[') && value.ends_with(']') && value.len() >= 2 {
            let list: Vec<String> = value[1..value.len() - 1]
                .split(',')
                .map(unquote)
                .filter(|item| !item.trim().is_empty())
                .collect();
            map.insert(key, list.join(", "));
            continue;
        }

        map.insert(key, unquote(value));
    }
    (map, body)
}

fn find_frontmatter_end(rest: &str) -> Option<usize> {
    let mut offset = 0;
    for line in rest.split_inclusive('\n') {
        if line.trim() == "---" {
            return Some(offset);
        }
        offset += line.len();
    }
    None
}

fn unquote(value: &str) -> String {
    let value = value.trim();
    // 引号值：取第一个闭合引号之间的内容，后面的行内注释直接丢掉。
    if let Some(rest) = value.strip_prefix('"') {
        if let Some(end) = rest.find('"') {
            return rest[..end].to_string();
        }
    }
    if let Some(rest) = value.strip_prefix('\'') {
        if let Some(end) = rest.find('\'') {
            return rest[..end].to_string();
        }
    }
    match value.find(" #") {
        Some(index) => value[..index].trim().to_string(),
        None => value.to_string(),
    }
}

pub fn summarize(text: &str) -> String {
    let flat = text.split_whitespace().collect::<Vec<_>>().join(" ");
    if flat.chars().count() <= DESCRIPTION_LIMIT {
        return flat;
    }
    let truncated: String = flat.chars().take(DESCRIPTION_LIMIT).collect();
    format!("{}…", truncated.trim_end())
}

fn body_summary(body: &str) -> String {
    for line in body.lines() {
        let line = line.trim();
        if line.is_empty() || line.starts_with('#') || line.starts_with("```") {
            continue;
        }
        return line.to_string();
    }
    String::new()
}

fn split_list(value: &str) -> Vec<String> {
    value
        .split(',')
        .map(|item| item.trim().to_string())
        .filter(|item| !item.is_empty())
        .collect()
}

fn is_valid_skill_name(name: &str) -> bool {
    if name.is_empty() || name.chars().count() > 64 {
        return false;
    }
    let mut previous_dash = true;
    for ch in name.chars() {
        if ch.is_ascii_lowercase() || ch.is_ascii_digit() {
            previous_dash = false;
        } else if ch == '-' {
            if previous_dash {
                return false;
            }
            previous_dash = true;
        } else {
            return false;
        }
    }
    !previous_dash
}

fn spec_problems(front: &BTreeMap<String, String>) -> Vec<String> {
    let mut problems = Vec::new();
    let name = front.get("name").map(|value| value.trim()).unwrap_or("");
    if name.is_empty() {
        problems.push("缺少 name（Agent Skills 规范要求必填）".to_string());
    } else if !is_valid_skill_name(name) {
        problems.push(
            "name 必须匹配 ^[a-z0-9]+(-[a-z0-9]+)*$（小写字母/数字/连字符，最长 64）".to_string(),
        );
    }
    let description = front
        .get("description")
        .map(|value| value.trim())
        .unwrap_or("");
    if description.is_empty() {
        problems.push("缺少 description（Agent Skills 规范要求必填）".to_string());
    } else if description.chars().count() > 1024 {
        problems.push("description 超过 1024 个字符".to_string());
    }
    problems
}

// --------------------------------------------------------------------------- scan

/// 深度优先找所有 `SKILL.md`，跳过 `.git` / `node_modules` 之类的目录。
pub fn find_skill_files(root: &Path) -> Vec<PathBuf> {
    let mut found = Vec::new();
    let mut stack = vec![(root.to_path_buf(), 0usize)];
    while let Some((dir, depth)) = stack.pop() {
        if depth > MAX_DEPTH {
            continue;
        }
        let Ok(entries) = fs::read_dir(&dir) else {
            continue;
        };
        let mut paths: Vec<PathBuf> = entries.flatten().map(|entry| entry.path()).collect();
        paths.sort();
        for path in paths {
            if path.is_dir() {
                let name = path
                    .file_name()
                    .map(|value| value.to_string_lossy().to_string())
                    .unwrap_or_default();
                if name.starts_with('.') || SKIP_DIRS.contains(&name.as_str()) {
                    continue;
                }
                stack.push((path, depth + 1));
            } else if path
                .file_name()
                .map(|value| value.eq_ignore_ascii_case("SKILL.md"))
                .unwrap_or(false)
            {
                found.push(path);
            }
        }
    }
    found
}

fn scan_source(source: &SkillSource, commit: &str) -> Vec<SkillCard> {
    let root = source_root(source);
    let mut cards = Vec::new();
    for file in find_skill_files(&root) {
        let Ok(metadata) = fs::metadata(&file) else {
            continue;
        };
        if metadata.len() > MAX_SKILL_BYTES {
            continue;
        }
        let Ok(content) = fs::read_to_string(&file) else {
            continue;
        };
        let (front, body) = parse_frontmatter(&content);
        let skill_dir = file.parent().unwrap_or(&root).to_path_buf();
        let fallback_name = skill_dir
            .file_name()
            .map(|value| value.to_string_lossy().to_string())
            .unwrap_or_else(|| source.name.clone());
        let name = front
            .get("name")
            .map(|value| value.trim().to_string())
            .filter(|value| !value.is_empty())
            .unwrap_or(fallback_name);
        let description = front
            .get("description")
            .map(|value| value.trim().to_string())
            .filter(|value| !value.is_empty())
            .unwrap_or_else(|| body_summary(&body));
        let version = front
            .get("version")
            .or_else(|| front.get("metadata.version"))
            .map(|value| value.trim().trim_start_matches('v').to_string())
            .filter(|value| !value.is_empty())
            .unwrap_or_else(|| commit.to_string());
        let license = front
            .get("license")
            .or_else(|| front.get("metadata.license"))
            .map(|value| value.trim().to_string())
            .unwrap_or_default();
        let tags = split_list(
            front
                .get("tags")
                .or_else(|| front.get("keywords"))
                .map(String::as_str)
                .unwrap_or(""),
        );
        let rel_path = skill_dir
            .strip_prefix(&root)
            .map(|path| {
                let text = path.to_string_lossy().replace('\\', "/");
                if text.is_empty() {
                    ".".to_string()
                } else {
                    text
                }
            })
            .unwrap_or_else(|_| ".".to_string());
        cards.push(SkillCard {
            spec_ok: spec_problems(&front).is_empty(),
            installed: local_skills_dir().join(&name).is_dir(),
            summary: summarize(&description),
            description,
            name,
            version,
            license,
            tags,
            source_id: source.id.clone(),
            source_name: source.name.clone(),
            source_kind: source.kind.clone(),
            rel_path,
            abs_path: skill_dir.display().to_string(),
            file_count: count_files(&skill_dir),
            commit: commit.to_string(),
        });
    }
    cards
}

fn count_files(dir: &Path) -> usize {
    let mut count = 0usize;
    let mut stack = vec![dir.to_path_buf()];
    while let Some(current) = stack.pop() {
        let Ok(entries) = fs::read_dir(&current) else {
            continue;
        };
        for entry in entries.flatten() {
            let path = entry.path();
            let name = entry.file_name().to_string_lossy().to_string();
            if path.is_dir() {
                if !name.starts_with('.') && !SKIP_DIRS.contains(&name.as_str()) {
                    stack.push(path);
                }
            } else {
                count += 1;
                if count >= FILE_COUNT_LIMIT {
                    return count;
                }
            }
        }
    }
    count
}

// ---------------------------------------------------------------------------- git

/// 跑一条 git 命令并把它 stdout/stderr 里的非空行返回给调用方。
///
/// 这里刻意不在子进程运行时流式读取：git clone/pull 的输出很小，一次收齐更简单，
/// 也避免了「git 已经退出但读线程还挂在管道上」这种卡死方式。
fn run_git_capture(args: &[String]) -> Result<Vec<String>, String> {
    let mut command = Command::new("git");
    command
        .args(args)
        .env("GIT_TERMINAL_PROMPT", "0")
        .env("GIT_ASKPASS", "echo")
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .creation_flags(CREATE_NO_WINDOW);
    let output = command
        .output()
        .map_err(|exc| format!("无法启动 git（需要安装 Git for Windows 并在 PATH 中）：{exc}"))?;
    let mut lines: Vec<String> = String::from_utf8_lossy(&output.stdout)
        .lines()
        .map(str::trim)
        .filter(|line| !line.is_empty())
        .map(str::to_string)
        .collect();
    lines.extend(
        String::from_utf8_lossy(&output.stderr)
            .lines()
            .map(str::trim)
            .filter(|line| !line.is_empty())
            .map(str::to_string),
    );
    if output.status.success() {
        Ok(lines)
    } else {
        Err(format!(
            "git 退出码 {}：{}\n{}",
            output.status.code().unwrap_or(-1),
            args.join(" "),
            lines.join("\n")
        ))
    }
}

fn head_commit(dir: &Path) -> String {
    let output = Command::new("git")
        .arg("-C")
        .arg(dir)
        .args(["rev-parse", "--short", "HEAD"])
        .env("GIT_TERMINAL_PROMPT", "0")
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .creation_flags(CREATE_NO_WINDOW)
        .output();
    match output {
        Ok(result) if result.status.success() => {
            String::from_utf8_lossy(&result.stdout).trim().to_string()
        }
        _ => String::new(),
    }
}

/// 把来源同步到 `dir`（远端克隆/更新；本地来源只检查目录存在）。
/// 返回要打印到拉取日志里的行——不直接 emit，方便单元测试。
fn sync_into(source: &SkillSource, dir: &Path) -> Result<Vec<String>, String> {
    let mut lines = Vec::new();
    let branch_label = if source.branch.is_empty() {
        "默认分支"
    } else {
        source.branch.as_str()
    };
    lines.push(format!(
        "== {}  {}  ({branch_label})",
        source.name, source.url
    ));
    if dir.join(".git").is_dir() {
        let mut args = vec![
            "-C".to_string(),
            dir.display().to_string(),
            "pull".to_string(),
            "--ff-only".to_string(),
        ];
        if !source.branch.is_empty() {
            args.push("origin".to_string());
            args.push(source.branch.clone());
        }
        lines.extend(run_git_capture(&args)?);
    } else {
        if dir.exists() {
            fs::remove_dir_all(dir).map_err(|exc| format!("无法清理旧目录：{exc}"))?;
        }
        if let Some(parent) = dir.parent() {
            fs::create_dir_all(parent).map_err(|exc| format!("无法创建目录：{exc}"))?;
        }
        let mut args = vec!["clone".to_string(), "--depth".to_string(), "1".to_string()];
        if !source.branch.is_empty() {
            args.push("--branch".to_string());
            args.push(source.branch.clone());
        }
        args.push(source.url.clone());
        args.push(dir.display().to_string());
        lines.extend(run_git_capture(&args)?);
    }
    Ok(lines)
}

fn sync_source(source: &SkillSource) -> Result<Vec<String>, String> {
    if source.kind == "local" {
        let root = source_root(source);
        if !root.is_dir() {
            return Err(format!("本地目录不存在：{}", root.display()));
        }
        return Ok(vec![format!(
            "== {}  {}（本地目录）",
            source.name,
            root.display()
        )]);
    }
    if !source_root(source).is_dir() {
        return Err(format!("仓库里没有子目录：{}", source.subdir));
    }
    sync_into(source, &source_dir(source))
}

// ----------------------------------------------------------------------- commands

pub fn snapshot(app: &AppHandle) -> SkillsSnapshot {
    app.state::<SkillsState>().snapshot()
}

#[tauri::command]
pub fn skills_snapshot(app: AppHandle) -> SkillsSnapshot {
    snapshot(&app)
}

#[tauri::command]
pub fn skills_add_source(
    app: AppHandle,
    name: String,
    url: String,
    branch: String,
    subdir: String,
) -> Result<SkillsSnapshot, String> {
    let url = url.trim().to_string();
    if url.is_empty() {
        return Err("远端地址不能为空。".to_string());
    }
    add_source(app, name, url, branch, subdir, "remote")
}

#[tauri::command]
pub async fn skills_pick_local_folder(app: AppHandle) -> Result<Option<String>, String> {
    use tauri_plugin_dialog::DialogExt;
    let handle = app.clone();
    tauri::async_runtime::spawn_blocking(move || {
        handle
            .dialog()
            .file()
            .set_title("选择本地技能目录")
            .blocking_pick_folder()
            .and_then(|file| file.into_path().ok())
            .map(|path| path.display().to_string())
    })
    .await
    .map_err(|exc| format!("打开文件夹对话框失败：{exc}"))
}

#[tauri::command]
pub fn skills_add_local(
    app: AppHandle,
    name: String,
    path: String,
) -> Result<SkillsSnapshot, String> {
    let path = PathBuf::from(path.trim());
    if !path.is_dir() {
        return Err(format!("目录不存在：{}", path.display()));
    }
    let display_name = if name.trim().is_empty() {
        path.file_name()
            .map(|value| value.to_string_lossy().to_string())
            .unwrap_or_else(|| "本地技能".to_string())
    } else {
        name.trim().to_string()
    };
    add_source(
        app,
        display_name,
        path.display().to_string(),
        String::new(),
        String::new(),
        "local",
    )
}

fn add_source(
    app: AppHandle,
    name: String,
    url: String,
    branch: String,
    subdir: String,
    kind: &str,
) -> Result<SkillsSnapshot, String> {
    let subdir = crate::importer::normalize_relative(
        if subdir.trim().is_empty() {
            "."
        } else {
            subdir.trim()
        },
        "subdir",
        true,
    )?;
    let display_name = if name.trim().is_empty() {
        derive_name(&url)
    } else {
        name.trim().to_string()
    };
    {
        let state = app.state::<SkillsState>();
        let mut sources = state.sources.lock().unwrap();
        if sources.iter().any(|source| source.url == url) {
            return Err(format!("这个地址已经关联过了：{url}"));
        }
        let mut id = slug(&display_name);
        let mut suffix = 1;
        while sources.iter().any(|source| source.id == id) {
            suffix += 1;
            id = format!("{}-{}", slug(&display_name), suffix);
        }
        sources.push(SkillSource {
            id,
            name: display_name,
            url,
            branch: branch.trim().to_string(),
            subdir: if subdir == "." { String::new() } else { subdir },
            added_at: chrono::Utc::now().to_rfc3339_opts(chrono::SecondsFormat::Secs, true),
            kind: kind.to_string(),
        });
        save_store(&sources);
    }
    set_status(&app, "已添加来源，正在扫描…");
    refresh(app.clone());
    Ok(snapshot(&app))
}

#[tauri::command]
pub fn skills_remove_source(app: AppHandle, id: String) -> Result<SkillsSnapshot, String> {
    {
        let state = app.state::<SkillsState>();
        let mut sources = state.sources.lock().unwrap();
        let Some(position) = sources.iter().position(|source| source.id == id) else {
            return Err("没有这个来源。".to_string());
        };
        let removed = sources.remove(position);
        save_store(&sources);
        state
            .cards
            .lock()
            .unwrap()
            .retain(|card| card.source_id != removed.id);
        if removed.kind != "local" {
            let dir = skills_root().join(&removed.id);
            if dir.exists() {
                let _ = fs::remove_dir_all(&dir);
            }
        }
        emit_log(&app, format!("已移除来源：{}", removed.name));
    }
    set_status(&app, "已移除来源。");
    Ok(snapshot(&app))
}

#[tauri::command]
pub fn skills_refresh(app: AppHandle) -> Result<(), String> {
    refresh(app);
    Ok(())
}

#[tauri::command]
pub fn skills_detail(app: AppHandle, path: String) -> Result<SkillDetail, String> {
    let _ = &app;
    let dir = PathBuf::from(&path)
        .canonicalize()
        .map_err(|exc| format!("无法定位技能目录：{exc}"))?;
    if !dir.join("SKILL.md").is_file() {
        return Err("这个目录里没有 SKILL.md。".to_string());
    }
    let file = dir.join("SKILL.md");
    let content =
        fs::read_to_string(&file).map_err(|exc| format!("无法读取 {}：{exc}", file.display()))?;
    let (front, body) = parse_frontmatter(&content);
    let name = front.get("name").cloned().unwrap_or_else(|| {
        dir.file_name()
            .map(|value| value.to_string_lossy().to_string())
            .unwrap_or_default()
    });
    let description = front
        .get("description")
        .cloned()
        .unwrap_or_else(|| body_summary(&body));
    let mut files: Vec<String> = Vec::new();
    collect_files(&dir, &dir, &mut files, 0);
    files.sort();
    let metadata: BTreeMap<String, String> = front
        .iter()
        .filter(|(key, _)| key.starts_with("metadata."))
        .map(|(key, value)| {
            (
                key.trim_start_matches("metadata.").to_string(),
                value.clone(),
            )
        })
        .collect();
    let version = front
        .get("version")
        .or_else(|| front.get("metadata.version"))
        .cloned()
        .unwrap_or_default();
    let installed = local_skills_dir().join(&name);
    Ok(SkillDetail {
        name,
        version,
        license: front.get("license").cloned().unwrap_or_default(),
        allowed_tools: front.get("allowed-tools").cloned().unwrap_or_default(),
        description,
        tags: split_list(
            front
                .get("tags")
                .or_else(|| front.get("keywords"))
                .map(String::as_str)
                .unwrap_or(""),
        ),
        metadata,
        spec_problems: spec_problems(&front),
        path: display_path(&dir),
        content,
        files,
        installed_path: if installed.is_dir() {
            display_path(&installed)
        } else {
            String::new()
        },
    })
}

fn collect_files(root: &Path, current: &Path, out: &mut Vec<String>, depth: usize) {
    if depth > 4 || out.len() >= 200 {
        return;
    }
    let Ok(entries) = fs::read_dir(current) else {
        return;
    };
    let mut paths: Vec<PathBuf> = entries.flatten().map(|entry| entry.path()).collect();
    paths.sort();
    for path in paths {
        let name = path
            .file_name()
            .map(|value| value.to_string_lossy().to_string())
            .unwrap_or_default();
        if path.is_dir() {
            if !name.starts_with('.') && !SKIP_DIRS.contains(&name.as_str()) {
                collect_files(root, &path, out, depth + 1);
            }
        } else if let Ok(relative) = path.strip_prefix(root) {
            out.push(relative.to_string_lossy().replace('\\', "/"));
        }
    }
}

#[tauri::command]
pub fn skills_open_folder(app: AppHandle, path: String) -> Result<(), String> {
    let _ = &app;
    let dir = PathBuf::from(&path)
        .canonicalize()
        .map_err(|exc| format!("无法定位技能目录：{exc}"))?;
    if !dir.join("SKILL.md").is_file() {
        return Err("这个目录里没有 SKILL.md。".to_string());
    }
    Command::new("explorer.exe")
        .arg(&dir)
        .spawn()
        .map_err(|exc| format!("无法打开资源管理器：{exc}"))?;
    Ok(())
}

/// 把技能目录复制到 `~/.claude/skills/<name>`，同名时整体替换。
#[tauri::command]
pub fn skills_install(app: AppHandle, path: String) -> Result<String, String> {
    let _ = &app;
    let source = PathBuf::from(&path)
        .canonicalize()
        .map_err(|exc| format!("无法定位技能目录：{exc}"))?;
    if !source.join("SKILL.md").is_file() {
        return Err("这个目录里没有 SKILL.md。".to_string());
    }
    let content = fs::read_to_string(source.join("SKILL.md"))
        .map_err(|exc| format!("无法读取 SKILL.md：{exc}"))?;
    let (front, _) = parse_frontmatter(&content);
    let name = front
        .get("name")
        .map(|value| value.trim().to_string())
        .filter(|value| !value.is_empty())
        .unwrap_or_else(|| {
            source
                .file_name()
                .map(|value| value.to_string_lossy().to_string())
                .unwrap_or_else(|| "skill".to_string())
        });
    if !is_valid_skill_name(&name) {
        return Err(format!(
            "技能名「{name}」不符合 Agent Skills 规范（^[a-z0-9]+(-[a-z0-9]+)*$），无法安装。"
        ));
    }
    let target_root = local_skills_dir();
    let target = target_root.join(&name);
    if target.exists() {
        fs::remove_dir_all(&target).map_err(|exc| format!("无法替换旧版本：{exc}"))?;
    }
    copy_dir_all(&source, &target).map_err(|exc| format!("复制失败：{exc}"))?;
    Ok(display_path(&target))
}

/// `canonicalize` 在 Windows 上返回 `\\?\C:\...`，界面上不需要这个前缀。
fn display_path(path: &Path) -> String {
    let text = path.display().to_string();
    text.strip_prefix(r"\\?\").unwrap_or(&text).to_string()
}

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

// -------------------------------------------------------------------------- helpers

fn slug(value: &str) -> String {
    let mut out = String::new();
    for ch in value.chars() {
        if ch.is_ascii_alphanumeric() {
            out.push(ch.to_ascii_lowercase());
        } else if ch.is_alphanumeric() {
            out.push(ch);
        } else if !out.ends_with('-') {
            out.push('-');
        }
    }
    let trimmed = out.trim_matches('-').to_string();
    if trimmed.is_empty() {
        "source".to_string()
    } else {
        trimmed.chars().take(48).collect()
    }
}

fn derive_name(url: &str) -> String {
    let cleaned = url.trim_end_matches('/').trim_end_matches(".git");
    let last = cleaned
        .rsplit(['/', '\\', ':'])
        .next()
        .unwrap_or("skill-source");
    if last.is_empty() {
        "skill-source".to_string()
    } else {
        last.to_string()
    }
}

pub fn refresh(app: AppHandle) {
    {
        let state = app.state::<SkillsState>();
        let mut busy = state.busy.lock().unwrap();
        if *busy {
            return;
        }
        *busy = true;
    }
    set_status(&app, "正在拉取远端技能…");
    std::thread::spawn(move || {
        let sources = {
            let state = app.state::<SkillsState>();
            let sources = state.sources.lock().unwrap().clone();
            sources
        };
        let mut cards: Vec<SkillCard> = Vec::new();
        let mut failures: Vec<String> = Vec::new();
        for source in &sources {
            match sync_source(source) {
                Ok(lines) => {
                    for line in lines {
                        emit_log(&app, line);
                    }
                    let commit = if source.kind == "local" {
                        String::new()
                    } else {
                        head_commit(&source_dir(source))
                    };
                    let mut found = scan_source(source, &commit);
                    let commit_label = if commit.is_empty() {
                        "-"
                    } else {
                        commit.as_str()
                    };
                    emit_log(
                        &app,
                        format!("   {} 个技能（commit {commit_label}）", found.len()),
                    );
                    cards.append(&mut found);
                }
                Err(exc) => {
                    emit_log(&app, format!("拉取失败：{exc}"));
                    failures.push(format!("{}：{}", source.name, exc));
                }
            }
        }
        cards.sort_by(|left, right| {
            left.name
                .to_lowercase()
                .cmp(&right.name.to_lowercase())
                .then_with(|| left.source_name.cmp(&right.source_name))
        });
        let total = cards.len();
        {
            let state = app.state::<SkillsState>();
            *state.cards.lock().unwrap() = cards;
            *state.busy.lock().unwrap() = false;
        }
        let summary = if sources.is_empty() {
            "还没有来源：点「添加来源」关联远端仓库，或「添加本地目录」扫描本机技能。".to_string()
        } else if failures.is_empty() {
            format!("已更新 {} 个来源、{total} 个技能。", sources.len())
        } else {
            format!("{} 个来源失败：{}", failures.len(), failures.join("；"))
        };
        set_status(&app, summary);
    });
}

#[cfg(test)]
#[path = "skills_tests.rs"]
mod tests;
