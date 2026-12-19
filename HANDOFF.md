# CD2-v13 开发交接 · 2026-12-19

Windows 定制版基于上游 v2.9.2（3347acc）。开发分支 `cd2-desktop`，`origin` 为 448868/link-downloader，`upstream` 为 MoyerZhang-Claude/link-downloader。先看 `git status -sb` 和 `git log -3 --oneline`。只在项目目录内开发和隔离测试。

## 当前约定

- 兼顾多平台下载和 115 备份。保留 Google Drive。CD2 只用令牌根目录，首页自动上传只影响新任务。上游更新只提示，避免覆盖定制版。
- 本地与云端共享平台和作者 UID 路径。多 P 加序号，标题保留作品 ID 与清晰度。默认内封封面与软字幕，关闭额外 JPG 和弹幕。查重和整理限于视频分区。
- 云盘备份清除记录可恢复，保留查重、清单和容量管理依据。已开始写入的任务先核对。超限永久删除默认关闭。不要用真实令牌、用户文件或配置做自动化测试。
- 主要入口为 `app/core/manager.py`（下载）、`app/task_events.py` 与 `app/pan_ui.py`（完成事件）、`app/cloud_ui.py`（入队）、`app/cd2.py`（传输）、`app/backup.py`（列表）、`app/archive*.py`（归档）、`app/manifest.py`（清单）。
- 固定用 `tools/build_cd2.py` 构建到 `dist/CD2`，只留当前版本。测试和打包步骤见[开发说明](使用文档/开发说明.md)。不提交个人配置、凭据和构建产物。

## 继续开发

先看[本版变更](发布说明/CD2-v13.md)和[云盘排查](CD2.md)。模拟服务能验证队列和清单，真实 115 仍需单独验证。跨设备完整恢复和同作品最优版本的自动选择尚未实现。
