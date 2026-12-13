//! EROFS 解析器：定位 `fsck.erofs` + Cygwin 运行库，按队列逐个解包，并把日志/进度推给界面。

use std::collections::VecDeque;
use std::io::{BufRead, BufReader};
use std::os::windows::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::Mutex;

use serde::{Deserialize, Serialize};
use tauri::{AppHandle, Emitter, Manager};

use crate::paths;

pub const SUPPORTED_IMAGE_SUFFIXES: [&str; 2] = ["img", "erofs"];
pub const FOLDER_IMAGE_LIMIT: usize = 64;
/// 不弹控制台窗口。
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

#[derive(Clone, Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct EnvStatus {
    pub fsck: Option<String>,
    pub cygwin: Option<String>,
    pub ready: bool,
}

#[derive(Clone, Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct BatchState {
    pub busy: bool,
    pub index: usize,
    pub total: usize,
    pub status: String,
}

#[derive(Clone, Debug, Deserialize)]
pub struct StartItem {
    pub image: String,
    pub output: String,
}

#[derive(Default)]
struct Runtime {
    queue: VecDeque<(PathBuf, PathBuf)>,
    total: usize,
    index: usize,
    failures: Vec<(String, String)>,
    active: Option<PathBuf>,
}

#[derive(Default)]
pub struct ErofsState {
    runtime: Mutex<Runtime>,
    status: Mutex<String>,
}

impl ErofsState {
    pub fn snapshot(&self) -> BatchState {
        let runtime = self.runtime.lock().unwrap();
        BatchState {
            busy: runtime.active.is_some(),
            index: runtime.index,
            total: runtime.total,
            status: self.status.lock().unwrap().clone(),
        }
    }
}

// ------------------------------------------------------------------------ runtime

fn find_in_binary_dirs(names: &[&str]) -> Option<PathBuf> {
    for directory in paths::binary_dirs() {
        for name in names {
            let candidate = directory.join(name);
            if candidate.exists() {
                return Some(candidate);
            }
        }
    }
    None
}

pub fn find_fsck_erofs() -> Option<PathBuf> {
    find_in_binary_dirs(&["fsck.erofs.exe", "fsck.erofs"])
}

pub fn find_cygwin_dll() -> Option<PathBuf> {
    find_in_binary_dirs(&["cygwin.dll", "cygwin1.dll"])
}

pub fn env_status() -> EnvStatus {
    let fsck = find_fsck_erofs();
    let cygwin = find_cygwin_dll();
    EnvStatus {
        ready: fsck.is_some() && cygwin.is_some(),
        fsck: fsck.map(|path| path.display().to_string()),
        cygwin: cygwin.map(|path| path.display().to_string()),
    }
}

pub fn default_output_dir(image: &Path) -> PathBuf {
    let stem = image
        .file_stem()
        .map(|value| value.to_string_lossy().to_string())
        .unwrap_or_else(|| "image".to_string());
    image.with_file_name(format!("{stem}_output"))
}

fn is_image(path: &Path) -> bool {
    path.extension()
        .map(|value| {
            let suffix = value.to_string_lossy().to_lowercase();
            SUPPORTED_IMAGE_SUFFIXES.contains(&suffix.as_str())
        })
        .unwrap_or(false)
}

fn images_in_folder(folder: &Path) -> Result<(Vec<PathBuf>, bool), String> {
    let mut found = Vec::new();
    let mut stack = vec![folder.to_path_buf()];
    while let Some(current) = stack.pop() {
        let mut entries: Vec<PathBuf> = std::fs::read_dir(&current)
            .map_err(|exc| format!("无法读取文件夹：{}（{exc}）", current.display()))?
            .flatten()
            .map(|entry| entry.path())
            .collect();
        entries.sort_by_key(|path| path.to_string_lossy().to_lowercase());
        // 目录倒序压栈，保证按名字升序访问。
        for entry in entries.iter().rev() {
            if entry.is_dir() {
                stack.push(entry.clone());
            }
        }
        for entry in &entries {
            if entry.is_file() && is_image(entry) {
                if found.len() >= FOLDER_IMAGE_LIMIT {
                    return Ok((found, true));
                }
                found.push(entry.clone());
            }
        }
    }
    Ok((found, false))
}

/// 把拖入的路径展开成镜像列表；无法接受的路径给出显式原因。
fn collect_drop_targets(paths: &[PathBuf]) -> (Vec<PathBuf>, Vec<String>, Vec<String>) {
    let mut images: Vec<PathBuf> = Vec::new();
    let mut rejections = Vec::new();
    let mut notices = Vec::new();
    let mut seen = std::collections::HashSet::new();

    for path in paths {
        if path.is_dir() {
            match images_in_folder(path) {
                Ok((found, truncated)) => {
                    if truncated {
                        notices.push(format!(
                            "文件夹镜像超过 {FOLDER_IMAGE_LIMIT} 个，只取前 {FOLDER_IMAGE_LIMIT} 个：{}",
                            path.display()
                        ));
                    }
                    if found.is_empty() {
                        rejections.push(format!("文件夹中没有镜像文件：{}", path.display()));
                    }
                    for image in found {
                        if seen.insert(image.to_string_lossy().to_lowercase()) {
                            images.push(image);
                        }
                    }
                }
                Err(reason) => rejections.push(reason),
            }
        } else if path.is_file() {
            if is_image(path) {
                if seen.insert(path.to_string_lossy().to_lowercase()) {
                    images.push(path.clone());
                }
            } else {
                let suffix = path
                    .extension()
                    .map(|value| value.to_string_lossy().to_string())
                    .unwrap_or_default();
                rejections.push(format!(
                    "不支持的文件类型：{}",
                    if suffix.is_empty() {
                        "（无扩展名）".to_string()
                    } else {
                        suffix
                    }
                ));
            }
        } else {
            rejections.push(format!("路径不存在：{}", path.display()));
        }
    }
    (images, rejections, notices)
}

// ------------------------------------------------------------------------- events

fn emit_log(app: &AppHandle, line: impl Into<String>) {
    let _ = app.emit("erofs://log", line.into());
}

fn emit_state(app: &AppHandle) {
    let state = app.state::<ErofsState>();
    let snapshot = state.snapshot();
    let _ = app.emit("erofs://state", snapshot);
}

fn set_status(app: &AppHandle, message: impl Into<String>) {
    {
        let state = app.state::<ErofsState>();
        *state.status.lock().unwrap() = message.into();
    }
    emit_state(app);
}

// -------------------------------------------------------------------------- start

pub fn start(app: AppHandle, items: Vec<(PathBuf, PathBuf)>) {
    if items.is_empty() {
        return;
    }
    let state = app.state::<ErofsState>();
    let mut runtime = state.runtime.lock().unwrap();
    if runtime.active.is_some() {
        runtime.total += items.len();
        let queued = items.len();
        let total = runtime.total;
        runtime.queue.extend(items);
        let active_name = runtime
            .active
            .as_ref()
            .map(|path| {
                path.file_name()
                    .map(|value| value.to_string_lossy().to_string())
                    .unwrap_or_default()
            })
            .unwrap_or_default();
        let index = runtime.index;
        drop(runtime);
        emit_log(
            &app,
            format!("已排队 {queued} 个镜像，当前批次共 {total} 个。"),
        );
        set_status(
            &app,
            format!("正在解析 {index}/{total}：{active_name}（已排队 {queued} 个）"),
        );
        return;
    }

    runtime.queue = items.into_iter().collect();
    runtime.total = runtime.queue.len();
    runtime.index = 0;
    runtime.failures.clear();
    runtime.active = Some(PathBuf::new());
    drop(runtime);
    let _ = app.emit("erofs://clear", ());
    run_worker(app);
}

fn run_worker(app: AppHandle) {
    std::thread::spawn(move || loop {
        let next = {
            let state = app.state::<ErofsState>();
            let mut runtime = state.runtime.lock().unwrap();
            match runtime.queue.pop_front() {
                Some(item) => {
                    runtime.index += 1;
                    runtime.active = Some(item.0.clone());
                    Some((item, runtime.index, runtime.total))
                }
                None => {
                    runtime.active = None;
                    None
                }
            }
        };
        let Some(((image, output), index, total)) = next else {
            finish_batch(&app);
            return;
        };
        run_one(&app, &image, &output, index, total);
    });
}

fn run_one(app: &AppHandle, image: &Path, output: &Path, index: usize, total: usize) {
    let name = image
        .file_name()
        .map(|value| value.to_string_lossy().to_string())
        .unwrap_or_default();
    set_status(app, format!("正在解析 {index}/{total}：{name}"));
    emit_log(app, format!("[{index}/{total}] {}", image.display()));

    if let Err(exc) = std::fs::create_dir_all(output) {
        fail(app, image, format!("无法创建输出目录：{exc}"));
        return;
    }

    let (Some(fsck), Some(_cygwin)) = (find_fsck_erofs(), find_cygwin_dll()) else {
        fail(app, image, "缺少 fsck.erofs 或 cygwin.dll".to_string());
        return;
    };

    let mut command = Command::new(&fsck);
    command
        .arg(format!("--extract={}", output.display()))
        .arg(image)
        .current_dir(fsck.parent().unwrap_or(Path::new(".")))
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .creation_flags(CREATE_NO_WINDOW);
    let mut path_value = fsck
        .parent()
        .map(|parent| parent.display().to_string())
        .unwrap_or_default();
    if let Some(existing) = std::env::var_os("PATH") {
        path_value.push(';');
        path_value.push_str(&existing.to_string_lossy());
    }
    command.env("PATH", path_value);

    emit_log(
        app,
        format!(
            "+ {} --extract={} {}",
            fsck.display(),
            output.display(),
            image.display()
        ),
    );

    let mut child = match command.spawn() {
        Ok(child) => child,
        Err(exc) => {
            fail(app, image, format!("启动 fsck.erofs 失败：{exc}"));
            return;
        }
    };

    let stdout = child.stdout.take();
    let stderr = child.stderr.take();
    let app_out = app.clone();
    let reader = std::thread::spawn(move || {
        if let Some(stream) = stdout {
            for line in BufReader::new(stream).lines().map_while(Result::ok) {
                emit_log(&app_out, line);
            }
        }
    });
    let app_err = app.clone();
    let err_reader = std::thread::spawn(move || {
        if let Some(stream) = stderr {
            for line in BufReader::new(stream).lines().map_while(Result::ok) {
                emit_log(&app_err, line);
            }
        }
    });
    let status = child.wait();
    let _ = reader.join();
    let _ = err_reader.join();

    match status {
        Ok(code) => {
            let exit = code.code().unwrap_or(-1);
            emit_log(app, format!("进程退出码：{exit}。"));
            if exit == 0 {
                emit_log(&app.clone(), format!("{name} 解析完成。"));
            } else {
                fail(app, image, format!("fsck.erofs 退出码 {exit}"));
            }
        }
        Err(exc) => fail(app, image, format!("等待 fsck.erofs 失败：{exc}")),
    }
    let _ = app.emit("erofs://env", env_status());
}

fn fail(app: &AppHandle, image: &Path, reason: String) {
    let name = image
        .file_name()
        .map(|value| value.to_string_lossy().to_string())
        .unwrap_or_default();
    emit_log(app, format!("{name} 解析失败：{reason}"));
    let state = app.state::<ErofsState>();
    state.runtime.lock().unwrap().failures.push((name, reason));
}

fn finish_batch(app: &AppHandle) {
    let (total, done, failures) = {
        let state = app.state::<ErofsState>();
        let mut runtime = state.runtime.lock().unwrap();
        let failures = std::mem::take(&mut runtime.failures);
        let total = runtime.total;
        let done = runtime.index;
        runtime.total = 0;
        runtime.index = 0;
        runtime.queue.clear();
        (total, done, failures)
    };
    if total == 0 {
        return;
    }
    let summary = if failures.is_empty() {
        format!("全部完成：{done}/{total}")
    } else {
        let detail = failures
            .iter()
            .map(|(name, reason)| format!("{name}（{reason}）"))
            .collect::<Vec<_>>()
            .join("；");
        format!(
            "解析结束：{done}/{total}，失败 {} 个：{detail}",
            failures.len()
        )
    };
    emit_log(app, summary.clone());
    set_status(app, summary);
    let _ = app.emit("erofs://env", env_status());
}

// ---------------------------------------------------------------------- drag/drop

pub fn handle_drop(app: &AppHandle, paths: Vec<PathBuf>) {
    let (images, rejections, notices) = collect_drop_targets(&paths);
    for reason in &rejections {
        emit_log(app, reason.clone());
    }
    if images.is_empty() {
        if !rejections.is_empty() {
            set_status(app, rejections.join("；"));
        }
        return;
    }
    if find_fsck_erofs().is_none() || find_cygwin_dll().is_none() {
        let reason = "缺少 fsck.erofs 或 cygwin.dll，无法解析拖入的镜像。";
        emit_log(app, reason.to_string());
        set_status(app, reason);
        return;
    }
    if images.len() == 1 {
        emit_log(app, format!("拖入镜像：{}", images[0].display()));
    } else {
        emit_log(app, format!("拖入 {} 个镜像，依次解析。", images.len()));
    }
    let items = images
        .into_iter()
        .map(|image| {
            let output = default_output_dir(&image);
            (image, output)
        })
        .collect();
    start(app.clone(), items);
    for notice in notices {
        emit_log(app, notice);
    }
}

#[cfg(test)]
#[path = "erofs_tests.rs"]
mod tests;
