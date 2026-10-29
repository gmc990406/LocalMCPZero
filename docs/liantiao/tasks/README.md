# ZERO「联调」第一期 · 任务书总览

- 需求：`docs/liantiao/requirements.md`（v2，用户 2026-10-29 12:04 已确认）
- 界面基准：`docs/liantiao/prototype.html`、`docs/liantiao/shots/`（settings / session / session_fail / board / board_done）
- 基线分支：`feature/liantiao`（从 `feature/governance` 拉出），每个任务在 `%TEMP%\zlt_<编号>` worktree、`liantiao/<编号>` 分支上做，只本地提交，不 push。
- 启动方式：总指挥用包装脚本无界面派给 Grok Build（记忆 #120），进程退出后脚本自动发完成通知（记忆 #121 方案 A）：

```powershell
# 先建好任务的 worktree（脚本不建）
git -C C:\Users\Administrator\Desktop\test\LocalMCP worktree add $env:TEMP\zlt_T1 -b liantiao/T1 feature/liantiao
# 后台启动（用 start_job，不要前台跑）
powershell -NoProfile -ExecutionPolicy Bypass -File $env:TEMP\zlt\tools\liantiao\run_grok_task.ps1 `
  -TaskId T1 -TaskFile $env:TEMP\zlt\docs\liantiao\tasks\T1.md -WorkDir $env:TEMP\zlt_T1
# 通知链路自测（不跑 grok）
powershell -NoProfile -ExecutionPolicy Bypass -File $env:TEMP\zlt\tools\liantiao\run_grok_task.ps1 -SelfTest
```

## 任务清单

| 编号 | 职责 | 预估 | 依赖 | 主要改动 |
|---|---|---|---|---|
| T1 | 设置后端 | 30 分钟 | — | zero_schema.json v3 表与策略默认值、zero_liantiao.py 骨架与接线、门禁口令（只存哈希）、LiantiaoStore.cs、单元测试 |
| T2 | 会话与自检 | 60 分钟 | T1 | 开启/关闭/到期/延长、LT-yyyyMMdd-NN、五项自检（原因+修复）、拒收与越权、审计 |
| T6 | 已接入列表 | 60 分钟 | T1 | zero_clients.py、_sniff 记录、ClientsStore.cs、总览「已接入」卡片（在线/空闲/断开、手动刷新、定时刷新默认关、最近工具名） |
| T3 | 派发与执行 | 90 分钟 | T1、T2 | 独立 worktree/分支、无界面 Grok Build、退出必记（退出码/用时/花费）、排队、防串任务、会话结束标「中断」、写任务池、自检第 4/5 项 |
| T5 | 联调界面 | 90 分钟 | T2、T3、T6 | 侧栏「权限」下方「联调」、设置/会话/任务看板、详情三段、拒收与越权、侧栏状态行 |
| T4 | MCP 工具 | 45 分钟 | T2、T3 | liantiao_open/dispatch/status/result/wait/close + 执行方 progress/submit，工具说明写规则，权限同步，端到端测试 |
| T7 | 合并编译与验收 | 约 60 分钟 | T1–T6 | 我们自己做，只是说明，不派给 Grok Build |

## 依赖与并行（并行上限 2）

```
T1 ──┬── T2 ──┬── T3 ──┬── T4 ──┐
     │        │        └── T5 ──┼── T7
     └── T6 ──┘─────────────────┘
```

| 批次 | 并行运行 | 批次用时（取最长） | 开始前要做的合并 |
|---|---|---|---|
| 1 | T1 | 30 分钟 | — |
| 2 | T2 ‖ T6 | 60 分钟 | T1 合入 feature/liantiao |
| 3 | T3 | 90 分钟 | T2、T6 合入 |
| 4 | T4 ‖ T5 | 90 分钟（T4 约 45 分钟先结束） | T3 合入 |
| 5 | T7（我们） | 约 60 分钟 | T4、T5 合入 |

- Grok Build 净时长合计约 6 小时 15 分钟（30+60+60+90+90+45），按上表并行后关键路径约 **4.5 小时**，加 T7 约 **5.5 小时**；每批之间合并/检查约 10 分钟。
- 并行的两个任务刻意分开了文件：T2 改 `zero_liantiao.py`，T6 改 `zero_clients.py` 与总览；T4 改 `server.py`/`Permissions.cs`/`zero_liantiao.py`，T5 改 `MainWindow.*`/`LiantiaoWindow.*`/`LiantiaoStore.cs`。
- 每个任务的隔离测试端口起点不同（T1 18810、T2 18830、T6 18850、T3 18870、T5 18890、T4 18910、T7 18930），测试数据目录 `%TEMP%\zlt_env_<编号>`，并行不会撞车。
- 保底检查（记忆 #121）：每个任务按预估时间 +30 分钟查一次 `docs\liantiao\reports\<编号>.md` 与任务池，之后每 30 分钟一次。

## 每个任务的交付

- 本地提交到 `liantiao/<编号>`；
- `docs/liantiao/reports/<编号>.md`，最后一行 `STATUS: DONE|FAILED|BLOCKED`；
- ZERO 任务池：`联调-<编号>-<职责>`，task_complete 带 commit 与测试输出；
- 完成通知：包装脚本 POST `{task_id, exit_code, report_path, duration_sec, pid, output_path}`，地址和密钥只来自用户环境变量 `ZERO_GROK_WEBHOOK_URL` / `ZERO_GROK_WEBHOOK_KEY`。

## 红线（每份任务书里都有原文）

不 push；不结束、不覆盖、不重启正在运行的 bin\Debug ZERO，也不碰它的端口；不碰 HOUSE 和 LocalMCP\doc；不碰 PowerShell PID 63508；不碰执行线半成品和 feature/exec-lane；不碰 %LOCALAPPDATA%\ZERO 的生产数据；不抢焦点；不打印也不写入任何口令或密钥。
