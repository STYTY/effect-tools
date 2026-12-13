//! 路径约定：与 Python 版 `effect_tools.toolkit` 保持一致。
//!
//! * 数据目录：`%LOCALAPPDATA%\effect-tools`，可用 `EFFECT_TOOLS_DATA` 覆盖；
//! * 安装/便携目录：可执行文件所在目录（开发时是 `target\debug`）；
//! * 工具根目录：先安装目录下的 `tools`（随包分发，不可移除），再数据目录下的 `tools`
//!   （用户导入，可移除）。同名时先扫描到的优先。

use std::path::{Path, PathBuf};

pub const DATA_ENV: &str = "EFFECT_TOOLS_DATA";
pub const PYTHON_ENV: &str = "EFFECT_TOOLS_PYTHON";
pub const TOOLS_SUBDIR: &str = "tools";

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum Origin {
    Payload,
    Local,
}

#[derive(Clone, Debug)]
pub struct ToolRoot {
    pub path: PathBuf,
    pub origin: Origin,
}

pub fn home_dir() -> PathBuf {
    std::env::var_os("USERPROFILE")
        .or_else(|| std::env::var_os("HOME"))
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from("."))
}

pub fn data_dir() -> PathBuf {
    if let Some(value) = std::env::var_os(DATA_ENV) {
        if !value.is_empty() {
            return PathBuf::from(value);
        }
    }
    if let Some(value) = std::env::var_os("LOCALAPPDATA") {
        if !value.is_empty() {
            return PathBuf::from(value).join("effect-tools");
        }
    }
    home_dir().join(".effect-tools")
}

pub fn exe_dir() -> PathBuf {
    std::env::current_exe()
        .ok()
        .and_then(|path| path.parent().map(Path::to_path_buf))
        .unwrap_or_else(|| PathBuf::from("."))
}

/// 安装/便携目录。打包后就是 exe 所在目录；开发时是 `target\debug`。
pub fn payload_dir() -> PathBuf {
    exe_dir()
}

pub fn tool_roots() -> Vec<ToolRoot> {
    let payload_tools = payload_dir().join(TOOLS_SUBDIR);
    let data_tools = data_dir().join(TOOLS_SUBDIR);
    if payload_tools == data_tools {
        return vec![ToolRoot {
            path: data_tools,
            origin: Origin::Local,
        }];
    }
    vec![
        ToolRoot {
            path: payload_tools,
            origin: Origin::Payload,
        },
        ToolRoot {
            path: data_tools,
            origin: Origin::Local,
        },
    ]
}

/// `fsck.erofs` / `cygwin*.dll` 的候选目录：程序目录、程序目录下的 `bin`，
/// 以及（仅开发构建）仓库里的 `resources\bin`，方便不打包直接验证。
pub fn binary_dirs() -> Vec<PathBuf> {
    let base = exe_dir();
    let mut dirs = vec![base.clone(), base.join("bin")];
    if cfg!(debug_assertions) {
        dirs.push(
            PathBuf::from(env!("CARGO_MANIFEST_DIR"))
                .join("resources")
                .join("bin"),
        );
    }
    dirs
}

pub fn reminders_path() -> PathBuf {
    data_dir().join("reminders.json")
}

/// 旧版（PySide6）提醒工具用 QStandardPaths 的 AppDataLocation，
/// 即 `%APPDATA%\STYTY\effect-tools-reminder\reminders.json`。首次启动时迁移一次。
pub fn legacy_reminders_path() -> Option<PathBuf> {
    let appdata = std::env::var_os("APPDATA")?;
    Some(
        PathBuf::from(appdata)
            .join("STYTY")
            .join("effect-tools-reminder")
            .join("reminders.json"),
    )
}
