# 第三方组件声明

effect-tools（Rust + Tauri 重写版）本体以 MIT 许可证发布。

## 运行时与打包

| 组件 | 用途 | 许可证 |
| --- | --- | --- |
| Tauri / WRY / TAO（含 `tray-icon`、`muda`） | 窗口、WebView 宿主、托盘与菜单 | Apache-2.0 或 MIT |
| Windows WebView2 Runtime | 渲染界面（系统组件，随 Windows 提供） | Microsoft 分发条款 |
| Rust 标准库与 crates 依赖（`serde`、`serde_json`、`chrono`、`sha2`、`zip`、`windows-sys` 等） | 序列化、时间、摘要、压缩包、Win32 调用 | MIT / Apache-2.0 |
| `tauri-plugin-dialog` | 原生文件/文件夹选择框 | Apache-2.0 或 MIT |

## EROFS 运行库（随包分发的第三方程序）

EROFS 解析器调用外部的 `fsck.erofs.exe` 完成解包：

| 组件 | 来源 | 许可证 |
| --- | --- | --- |
| `fsck.erofs.exe` | `affggh/erofs-utils-cygwin`（EROFS 工具集） | GPL-2.0 系列 |
| `cygwin1.dll` 及相关 Cygwin 运行库 | Cygwin | GPL / LGPL / Cygwin runtime 条款 |

这两部分是独立的第三方程序，本仓库不修改它们，只在运行时调用；商业使用与付费分发是允许的，
但再分发时必须保留其声明与许可证全文，并履行 GPL/LGPL 的源码与再分发义务。
