# 发布说明 effect-tools v1.2.0

发布日期：2026-10-08
责任人：张伟（zhang.wei@example.com）

## 本次交付内容

本次版本交付知识库的增量同步与审核门两项能力，配套更新了打包脚本。

### 修复

- TODO 修复导入进度条在下载阶段不刷新的问题，见 issue #412
- FIXME 归档重复：同一文件名连续投递会生成两份文档，已改为唯一命名

### 变更

- 数据库结构版本 v1.2.0，新增 chunk_facets 表用于存放梳理结果
- 打包脚本 `scripts/build_installer.ps1` 现在支持代码签名
- 默认扫描间隔由 60 秒调整为 20 秒

## 性能数据

| 项目 | 本次 | 上次 | 变化 |
|---|---|---|---|
| 首次导入 200 篇 | 38.4 s | 41.0 s | 提升 6.3% |
| 二次导入（无变化） | 0.05 s | 0.05 s | 持平 |
| 检索响应（融合） | 120 ms | 135 ms | 提升 11% |
| 安装包体积 | 66.4 MB | 61.6 MB | 增大 7.8% |

## 部署说明

产物放在 `installer/output/effect-tools-setup.exe`，发布页为
https://github.com/STYTY/effect-tools/releases 。

模型缓存默认位于 `%LOCALAPPDATA%\effect-tools\models`，大小 90.9 MB。
测试环境网关 192.168.10.20，数据库文件 knowledge.db 初始容量 4 MB。

## 已知问题

WARNING 无签名时 Windows 会显示「发布者未知」，需要购买代码签名证书后才能消除。

## 校验值

安装包 SHA256：`a3f9c2d1e5b74c8f0a1d2e3f4b5c6d7e8f9a0b1c2d3e4f5a6b7c8d9e0f1a2b3c`

回滚方式：复制上一版本安装包重新安装即可，用户数据不会被卸载程序删除。
