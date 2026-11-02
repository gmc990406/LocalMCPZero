# ZERO 集中存储与历史清理交付记录

日期：2026-10-30
维护任务：85c7f39f9d38
源码：C:\Users\Administrator\Desktop\test\LocalMCP

## 当前结果

代码已实现并构建，已把 ZERO.next.exe 及其四个配套文件放到现有 ZERO.exe 同目录。25 个共用依赖均与当前安装逐一 SHA256 相同。当前提供 MCP 连接的旧 ZERO 没有被停止或替换；新规则在切换到新版本后生效。

统一根目录为程序旁的 ZERO-Data。当前绝对路径：
C:\Users\Administrator\Desktop\test\LocalMCP\src\ZERO\bin\Debug\net9.0-windows\ZERO-Data

## 历史文件清点与处置

依据 ZERO 工具历史核对了 4,882 次调用及 171 个现存显式路径，仅处理能证明属于本软件和相关任务的内容。
- 29 组内容集中搬迁，合计 1,347,147,042 字节（约 1.25 GiB）。
- 8 组已结束测试/重复部署删除，合计 202,832,113 字节（约 193 MiB）。
- 有用的脚本、测试证据、任务书、桌面说明、旧发布包及历史资料按用途保留。
- 原有业务项目和用户未提交的源码没有重置、覆盖或提交。

清点、逐文件操作清单和 Git 测试分支处理记录位于 ZERO-Data/deliverables/maintenance/85c7f39f9d38：
inventory.json、cleanup_manifest.json、owned_git_test_cleanup.json。
本次验证新产生的临时实例和构建中间文件另由 verification_cleanup.json 记录；最终测试 XML、页面截图、完整发布包和源码继续保留。

以下内容当前继续保护，不能声称已把电脑上的相关文件全部清空：
- %LOCALAPPDATA%\ZERO 的当前数据库、后台任务和日志：旧服务仍在使用。
- 程序旁原 runtime/logs 及 C:\Users\Administrator\notion-work：切换时迁移。
- %TEMP%\zlt：观察到 Notepad++ 打开相关内容，未强制关闭、保存或移动。
- D:\Code\Ztgeo、D:\Code\Ztgeo_pg、桌面“无锡权籍”等业务代码：保留原位置。

## 目录职责

| 目录 | 内容 |
| --- | --- |
| system | 配置、历史、权限、治理及存储目录数据库 |
| runtime | 内嵌 Python 模块和程序运行环境 |
| tools | ZERO 维护的 Git 等工具 |
| work | 每个来源/任务的脚本、工作区及构建工作 |
| temp | 缓存、下载中间文件、浏览器配置及测试临时文件 |
| captures | 屏幕截图、UI 观察截图 |
| logs | 后台任务输出、联调日志、程序日志和诊断记录 |
| deliverables | 正式成果、验收报告、保留发布包 |
| backups | 修改前备份、迁移后的旧数据及历史归档 |
| recycle | 可恢复回收区 |

普通文件、命令和后台任务的默认工作目录由 ZERO 分配；TEMP/TMP/TMPDIR、Python/pip、Node 包管理器缓存、测试产物和通过 ZERO_BUILD_ROOT 控制的 .NET 构建目录均指向托管范围。用户明确指定的现有业务仓库继续原地工作。

全权限命令或接入的本地 agent 如显式指定其他绝对路径，仍能写出托管目录。当前方案通过默认目录、子进程环境和服务端 AI 规则统一管理，不是操作系统级写入隔离。要严格禁止所有任意写入，需要进一步限制执行器文件系统权限；第三方软件自己的全局配置和系统日志也不在 ZERO 可完全接管范围内。

## AI 维护规则与管理页面

服务端规则要求 AI 使用 ZERO 分配的任务目录，保留有用代码/成果、登记来源和任务、清理自身可重建缓存，禁止随机创建无人管理目录。文件写入登记来源；任务进程和截图操作带使用中保护。

主窗口和托盘新增“数据管理”：
- 查看目录占用、用途、来源、任务与状态，筛选和打开位置。
- 标记保留或可清理；先回收、可恢复，再明确永久清除。
- 系统、运行环境、工具、外部业务代码和运行中文件受到保护。
- 父目录清理不能绕过已保留子项；目录联接/符号链接不会被递归删除。
- 预览与执行之间文件发生变化会拒绝旧确认值。

新增 MCP 工具 data_list、data_register、data_maintain，与页面共用同一维护后端。清理逻辑在本地执行，不要求模型逐个文件轮询。

## 迁移与切换

新程序首次启动使用 SQLite 在线备份并校验数据库，保留配置和连接凭据，复制旧 jobs/截图/日志等，修正复制数据库里的旧任务和截图路径。已有新文件不会被旧文件覆盖。旧 notion-work 的已知默认配置会改为 ZERO-Data/work/default。

确认新服务就绪后尝试把已停用的旧目录集中到 backups；其他旧实例、占用文件或校验失败时继续保护。也可从“数据管理 → 整理旧数据”重试。整理属于归档，不会把旧正式数据直接删除。

切换步骤：
1. 正常退出旧 ZERO，包括托盘；先结束仍需要保留的正在运行任务。
2. 启动同目录的 ZERO.next.exe，等待运行环境准备和旧数据迁移。
3. 检查现有客户端连接、历史和数据管理页面；旧版本仍可保留用于回退，但新旧版本不应并行写各自历史库。
4. 旧编辑器中的 %TEMP%\zlt 内容在用户保存并关闭后再整理。

本次未强制重启、未改变现有客户端的 MCP 连接配置，也没有通过新实例占用当前服务端口。新程序旁的目录必须可写；失败会明确报错，不再悄悄退回分散的 AppData 目录。

## 验证

- Python 全套回归：89 passed（包含 14 个集中存储相关用例）。
- C# StorageHarness：通过。覆盖配置/token、SQLite WAL 备份、截图与任务路径迁移、源文件保留、幂等和隔离运行。
- WPF 最终构建：0 错误。
- 数据管理页面离屏渲染成功，加载后截图已目视检查。
- git diff --check：通过；仓库原有未提交变更保留。
- 发现并修复托管目录位于开发仓库内时误继承父 Git 仓库的问题；仅清除了本次已知测试 worktree 和分支，未重置业务仓库。

证据：
ZERO-Data/deliverables/maintenance/85c7f39f9d38/verification.json
ZERO-Data/deliverables/maintenance/85c7f39f9d38/data-page.png
ZERO-Data/deliverables/test-evidence/storage-update/final-all.xml
ZERO-Data/deliverables/maintenance/85c7f39f9d38/staged-release.json
ZERO-Data/deliverables/releases/storage-20261030

源码修改前备份：
ZERO-Data/backups/storage-update-85c7f39f9d38

关联的 Git 准备、2 分钟等待轮询和长任务超时改进见 docs/ZERO_LONG_TASK_UPDATE_20261030.md。
