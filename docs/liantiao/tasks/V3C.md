# 联调-V3C-多会话与关闭权限

> 预估：60 分钟 · 依赖：V3A、V3B（均已合入 feature/liantiao）· worktree `%TEMP%\zlt_V3C` · 分支 `liantiao/V3C`（从已合并 V3B 后的 feature/liantiao 建）· 隔离测试端口起点 18990
> 需求：`docs\liantiao\requirements_v3.md`，以及下面「用户决定」（用户 2026-10-29 16:52 拍板，推翻 V3A 的两条自行假设，优先于需求文档和 V3A 汇报）；共用约定见 `docs\liantiao\tasks\T4.md` 末尾，与本书冲突时以本书为准。

## 先读
1. **先读 `docs\liantiao\reports\V3A.md` 和 `docs\liantiao\reports\V3B.md`**，接口、字段名、状态值以它们为准；本书改动的部分除外。

## 工作区
- `--cwd` 已是 `%TEMP%\zlt_V3C`，不要再建 worktree，不切换主仓库检出。
- 编译只输出到 `%TEMP%\zlt_build_V3C`，obj 用 `%TEMP%\zlt_obj_V3C`：
  `dotnet build .\src\ZERO\ZERO.csproj -c Debug -o $env:TEMP\zlt_build_V3C -p:BaseIntermediateOutputPath=$env:TEMP\zlt_obj_V3C\`
- 隔离测试：端口从 18990 起（`ZVFIX_PORT_START=18990`），环境目录 `%TEMP%\zlt_env_V3C`（`ZVFIX_ENV_ROOT`），Python 用 `%TEMP%\zlt_venv\Scripts\python.exe`；截图只用 `--snapshot-main` + 隔离 `ZERO_GOV_DB`。不占 8766，不读写生产库。
- **不许改 `tools/liantiao/run_grok_task.ps1`。**

## 用户决定（要做）
### 1. 同时多个会话
- 每次「新建协调流程」都新建一个独立会话，并生成该会话自己的协调码。
- 用新码不能顶掉其他会话；不再返回 `SESSION_BUSY`；不再在已有会话上换码。
- 各会话各自计时、各自关闭、各自的参与方和任务，互不串任务（派单方只能看到/操作自己所在会话的任务）。
- 紧急停止仍作用于全部会话；联调总开关关闭时，所有会话都中断。
- 界面：会话卡片列表能同时显示多个进行中的会话；设置页「新建协调流程 / 协调码」每点一次为新会话生成码（码只在内存、界面显示，规则同 V3B）。

### 2. 关闭会话的权限
- 只允许：本机界面；该会话内已绑定的派单方。
- 一律拒绝：其他会话的参与方、执行方、未绑定的调用方。被拒绝的请求写进 `liantiao_rejections`（带原因）。

### 范围
- 前后端都改（Python 后端/`server.py` 相关工具、C# `LiantiaoStore`/界面）；同步调整测试 `tests/python/test_liantiao_*.py`（删除或改写依赖 SESSION_BUSY、单会话换码的用例，新增下面冒烟用例）；更新 MCP 工具说明（工具 description/文档里关于单会话、换码、关闭权限的描述）。
- 治理库如需改结构，只新增表或列，不删不改已有列；迁移版本号顺延。

## 进度反馈
- 开工 `task_create(title="联调-V3C-多会话与关闭权限", plan=…)`；阶段变化 `task_update`；结束 `task_complete`。

## 验收（轻量）
- `dotnet build` 0 错误。
- 冒烟（隔离环境，pytest 即可）：
  1. 两个会话并存：先后新建两个协调流程，两个码各自绑定成功，第二个不顶掉第一个，无 SESSION_BUSY。
  2. 互不串任务：会话 A 的派单方派的任务，会话 B 的派单方看不到也操作不了。
  3. 关闭权限：会话 A 的已绑定派单方能关 A；会话 B 的参与方、执行方、未绑定调用方关 A 被拒绝，且 `liantiao_rejections` 有记录；关 A 不影响 B。
  4. 紧急停止/总开关关闭时两个会话都中断。
- `tests/python/test_liantiao_*.py` 全部通过。
- 汇报 `docs\liantiao\reports\V3C.md`：改了什么、改了哪些文件、commit、编译与冒烟结果、**怎么在本地试**、未完成项与风险；**最后一行**严格为 `STATUS: DONE`、`STATUS: FAILED` 或 `STATUS: BLOCKED`。拿不准的写进汇报标 BLOCKED；做了假设单列「自行假设」。
- 本地提交：`git add -A; git commit -m "联调-V3C: 多会话与关闭权限"`。**不 push。**

## 红线（逐字遵守）
不 push；不结束、不覆盖、不重启正在运行的 bin\Debug ZERO，也不碰它的端口；不碰 HOUSE 和 LocalMCP\doc；不碰 PowerShell PID 63508；不碰执行线半成品和 feature/exec-lane、%TEMP%\zlane；不碰 %LOCALAPPDATA%\ZERO 的生产数据；不碰 ZtgeoGISDesktop；不改 tools/liantiao/run_grok_task.ps1；不抢焦点；不强杀进程，不结束其他 grok.exe；不打印也不写入任何口令、协调码或密钥。

## 完成定义
- 编译 0 错误、冒烟与 pytest 通过；
- 本地提交到 `liantiao/V3C`（不 push）；
- `docs\liantiao\reports\V3C.md` 最后一行是 STATUS；
- task_complete 已带 commit 与冒烟结果。
