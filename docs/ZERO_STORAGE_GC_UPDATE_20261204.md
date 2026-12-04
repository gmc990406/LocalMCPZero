# ZERO v1.5.0 存储管理与后台自动清理升级说明

日期：2026-12-04  
版本：v1.5.0

## 背景与痛点

在 v1.4.0 及之前版本中，`ZERO-Data` 存储管理存在以下问题：
1. **会话空壳爆炸**：每次会话预建 6 个子目录并写 7 条数据库记录，空会话长期累积导致 `storage.db` 膨胀过万条。
2. **扫描与批处理性能瓶颈**：`scan()` 对重叠父子目录逐条递归 `measure()` 导致 `data_list` 超时；WPF「数据管理」批量操作按项循环启动 Python 子进程。
3. **缺少自动生命周期**：临时/缓存、视觉截图、历史日志、已结束联调 worktree、回收区、记忆回收站与 `output/` 旧发布包均不会自动清理。
4. **目录联接阻塞清理与虚高体积**：`work/` 中过期测试/联调目录若包含指向外部目录的 Junction/Symlink，会被整目录跳过，导致 Windows 资源管理器反复累加外部目录体积。
5. **MCP 清理繁琐**：AI 清理单个临时文件需走多步手动预览与回收流程。

---

## 核心改动

### 1. 统一高速存储与自动清理引擎（`src/ZERO/Resources/zero_storage.py`）
- **单遍自底向上扫描**：改用 `os.scandir` 单遍树汇总（受保护目录 `system / runtime / tools` 带 5 分钟大小缓存），将 `output / reports / liantiao / cache / library` 纳入统一统计，`liantiao/opt` 纳入受保护红线；扫描时自动清理磁盘已失效的僵尸目录库记录。
- **会话目录减负**：`scope()` 仅登记会话根目录（1 条记录替代 7 条），`discover_task_outputs()` 仅登记非空产物，空占位子目录不再阻塞父目录回收。
- **单次批处理接口**：新增 `batch_retain`、`batch_preview`（自动父子去重）、`batch_change`、`cleanup_session`。
- **统一自动清理引擎（`run_gc`）**：策略持久化在 `ZERO-Data/system/gc_policy.json`，**默认开启后台自动清理**（每 30 分钟运行一次），最近一次结果保存在 `ZERO-Data/system/gc_last_run.json`：

| 清理维度 | 策略键 | 默认值 | 行为说明 |
| --- | --- | --- | --- |
| 后台自动清理总开关 | `enabled` | `true` | 启动 2 分钟后首次运行，随后按 `interval_minutes`（默认 30 分钟）周期执行 |
| 过期空会话 | `empty_session_hours` | `24` 小时 | 清理 `work/sessions` 下 0 文件空会话目录及空属主目录 |
| 临时/缓存/构建 | `temp_days` | `3` 天 | 直接清理 `temp/`、`cache/` 及会话内 `temp/cache/build` 过期项 |
| 视觉截图 | `captures_days` / `captures_max_mb` | `7` 天 / `512` MB | 按天或总量上限裁剪 `captures/`、`output/visual/` 并回写 `visual_observations.pruned_at` |
| 历史日志 | `logs_days` | `7` 天 | 清理 `logs/` 下过期日志（保护宿主活跃的 `ZERO.log`） |
| 联调/测试 Worktree | `worktree_days` | `7` 天 | 清理已结束/失败/中断的联调 worktree 与过期 `work/` 测试目录；遇到符号链接/目录联接时**仅安全摘除联接壳本身**，绝不进入或修改外部目标 |
| `output/` 与旧发布包 | `output_days` / `output_keep_latest` | `14` 天 / `2` 个 | 同系列版本压缩包（如 `GeoWorkspaceStudio-v*.zip`）始终保留最新 N 个，其余旧包自动清理；非压缩未保留旧文件超期清理 |
| 回收区自动清空 | `recycle_days` | `7` 天 | 超过保留天的 `recycle/` 项目自动永久清除 |
| 记忆回收站 | `memory_trash_days` | `14` 天 | 自动永久清除 `memory.db` 中超期软删除记忆及版本，保留不含正文的 `purge` 审计事件 |
| 目录库卫生 | 内置 | 自动 | 清理超期 `purged` 与失效记录，`events` 表保留最近 5,000 条 |

- **永久保护红线**：`system / runtime / tools / deliverables / backups / liantiao/opt`、外部业务代码仓库、`work/` 保留子目录（`sessions / default / jobs / legacy / maintenance`）、活跃进程租约与 `ZERO.log`、`waiting_user / suspected_disconnected` 视觉会话证据、`running / queued` 联调任务、置顶/受保护记忆与历史对话。

### 2. 简化 MCP 清理入口（`src/ZERO/Resources/server.py`）
- 保留 `data_list`、`data_register`、`data_maintain` 完全兼容。
- 新增 `data_cleanup(scope="session"|"gc"|"recycle", dry_run=True)`：
  - `scope="session"`：一键清理当前会话 `temp/cache/build`；
  - `scope="gc"`：按当前策略预览或执行全量 GC；
  - `scope="recycle"`：一键清空回收区。

### 3. 后台调度与 WPF 数据管理界面（`MainWindow.xaml.cs`、`StorageService.cs`、`DataWindow.xaml/.cs`）
- `MainWindow` 启动时挂载后台自动清理定时器，异步执行并将清理结果写入 `AppLog`。
- `DataWindow` 改为单次批量调用，新增后台自动清理开关、各类保留天数与发布包保留数配置条、**保存策略** 与 **一键智能清理**（先展示分类预览再确认执行）。

---

## 验证记录
- `tests/python/test_storage.py`：**19/19 通过**（涵盖策略持久化、空会话/临时/日志/回收区/视觉截图/联调 worktree/记忆回收站 GC、真实 Windows Junction 安全摘除且外部目标完好无损、`output/` 版本包保留、单次批处理与真实隔离 MCP 端到端测试）。
- `build.ps1 -Mode Release`：单文件自包含 `release/v1.5.0/ZERO.exe` 构建通过。
