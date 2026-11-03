# ZERO 视觉系统修复 — 第一批（P0，阶段 0–2）执行记录与证据

> 按 `07_进度与证据模板.md` 格式填写。本批范围只有 P0 的阶段 0–2，P1（阶段 3 及以后）**未开始**。
> 本报告不代表"全部完成"：T006–T008 不在本批范围，T017 以后未执行，T035 推迟到第二批。

## 0. 基线记录

- 任务开始时间：2026-10-28 上午（阶段 0 提交 `0c13902`）
- 负责人/AI：代码助手（执行子代理），由总指挥转达用户确认的任务
- 主机/分支/当前 commit：Administrator 主机；独立 worktree `%TEMP%\zvfix`，分支 `feature/vision-fix`，基于 `6c1d41b`（docs(readme): 更新至 v1.3.0…）
- 是否存在其他 AI 并行开发：是。主工作树 `Desktop\test\LocalMCP`（feature/governance）由其他会话使用，本批**未切换、未修改**主工作树
- git status（剔除敏感信息）：阶段 2 提交后 worktree 干净（`tests/artifacts/` 已被 .gitignore 第 31 行忽略）
- ZERO 运行进程与 PID：ZERO.exe PID 35740（生产，**未触碰**）
- Python MCP/隧道状态：生产 MCP python PID 31616（127.0.0.1:8766）、cloudflared PID 32396，全程在线，**未重启/未部署**；8790（PID 30232）、8765（PID 36816）、redmine_mcp、python 10848/37644 均未触碰
- 当前服务版本/资源哈希：见 `docs/vision-fix/BASELINE.md`；包内文件与桌面原件已在阶段 0 核对一致
- 预计需要用户允许的窗口/服务中断：无。全部测试在隔离实例（独立端口/数据目录/浏览器 profile）中以后台/无头方式运行，不抢焦点
- 生产数据库备份：未触碰（只在隔离数据目录 `zvfix_env` 下建临时 governance.db）

## 1. 阶段汇总

| 阶段 | 初始状态 | 实际开始 | 最后提交 | 当前测试 | 已完成效果 | 遗留 |
|---|---|---|---|---|---|---|
| P0 基线 | NOT_STARTED | 2026-10-28 | `0c13902` | 基线探测/会话测量脚本可运行 | 隔离测试环境（`tests\isolated\start_isolated.ps1 -Port 18766`）、基线文档、会话标识测量 | 无 |
| P0 截图和错误语义 | NOT_STARTED | 2026-10-28 | `bb4c769` | 17 passed（T001–T005） | F01/F02 截图修复；失败不再记成成功；统一失败 JSON（03 号文件格式） | 无 |
| P0 浏览器及连接恢复 | NOT_STARTED | 2026-10-28 | `3764aa9` | 全量回归 25 passed（含阶段 1） | 浏览器会话句柄与归属、崩溃受控恢复、会话隔离、MCP/隧道自愈监督器、客户端断开不计完成、取消释放锁 | T014 的 MainWindow 实机集成未端到端运行（见下） |
| P1 视觉状态机 | NOT_STARTED | — | — | — | — | 第二批 |
| P1 用户干预恢复 | NOT_STARTED | — | — | — | — | 第二批 |
| P1 WPF 监控面板 | NOT_STARTED | — | — | — | — | 第二批 |
| P1 AI 视觉引导 | NOT_STARTED | — | — | — | — | 第二批 |
| 最终压力/故障验收 | NOT_STARTED | — | — | — | — | 第二批（含 T035） |

## 2. 单项变更记录

### 变更 S0：基线与隔离环境（阶段 0）
- 涉及文件：`.gitignore`、`docs/vision-fix/BASELINE.md`、`tests/isolated/start_isolated.ps1`、`tests/python/{baseline_probe,close_test_browsers,measure_sessions,start_isolated,zvfix_env}.py`
- 设计：`zvfix_env.Isolated(name)` 启动独立 MCP 实例（独立端口、数据目录、随机 token 只在内存/环境变量中，不落日志），测试结束优雅停止自己启动的进程（按精确 PID）
- 结果：PASS；本地 commit `0c13902`；推送 NO；部署 NO

### 变更 S1：截图与失败判定（阶段 1，F01/F02）
- 涉及文件：`src/ZERO/Resources/server.py`、`src/ZERO/Resources/zero_ui.py`、`src/ZERO/Services/UiaProvider.cs`、`tests/python/{conftest,stub_uia_helper,test_stage1_vision,test_t001_no_duplicate_toplevel}.py`
- 设计：截图函数去重、失败统一返回 `{ok,code,message,trace_id,retryable,retry_after_ms,next_actions,elapsed_ms,data}`，`_governed` 对失败记录 history ok=0 并抛 ToolError
- 测试 ID：T001–T005；命令：`python -m pytest tests\python -q -p no:cacheprovider`；日志：`tests\artifacts\pytest_stage1.txt`（17 passed）
- 构建：`dotnet build … --artifacts-path %TEMP%\zvfix_build`，0 警告 0 错误
- 结果：PASS；本地 commit `bb4c769`；推送 NO；部署 NO

### 变更 S2：浏览器会话、崩溃恢复、取消与自愈（阶段 2）
- 涉及文件：`src/ZERO/GovernanceWindow.xaml.cs`、`src/ZERO/MainWindow.xaml.cs`、`src/ZERO/Resources/{server.py,zero_schema.json,zero_ui.py}`、新增 `src/ZERO/Services/ServiceSupervisor.cs`；测试 `tests/python/{s2util,test_stage2_browser,test_stage2_cancel,test_stage2_t011,test_stage2_t014}.py`、`tests/supervisor_harness/{Program.cs,SupervisorHarness.csproj}`（13 文件，+1453/−72）
- 设计与代码改变：
  - **browser_session**：不透明 32 位十六进制句柄；自定义名称会得到解释（"…32 位句柄，不能自定义名称。留空…"）并可新建；过期/缺失给出明确提示
  - **归属**：仅在可靠身份（`zero:` / `openai:` 前缀会话）之间做归属绑定，不一致时返回 `BROWSER_BUSY`
  - **崩溃**：DevTools WS 断开 → 先标记 crashed 再清 ws（消除 BROWSER_CLOSED 竞态）；`cmd()` 超时时若浏览器进程已退出则返回崩溃错误而非 CDP_TIMEOUT；同一句柄 `browser_open` 在 `browser.auto_recovery=1` 时受控恢复（600 s 内最多 3 次，超限 retryable=False）；为 0 时回退旧行为 `restarted`
  - **不自动重放**：中断提示统一为"…执行中断/进行中的操作已中断，可能已部分生效；ZERO 不会自动重放"
  - **启动失败**：逐个候选记录诊断（文件不存在 / 启动后立即退出 exit N），stderr 脱敏，清理临时 profile，回退下一个候选
  - **客户端断开**：ASGI receive 监视器检测断开，记录"失联"（code CLIENT_DISCONNECTED，status suspected_disconnected，ok=0），通过 contextvar 取消事件终止 zero_ui 等待循环和 Helper 调用，释放锁
  - **自愈**：`ServiceSupervisor`（C#）指数退避 BaseDelay·2^(n-1) 上限 MaxDelay、single-flight、窗口内 MaxRestarts 后 GaveUp、探测需连续 ProbeFailures 次失败；`McpProbe.PingAsync` 带认证 JSON-RPC ping；MainWindow 接入 HealServerCoreAsync/HealTunnelCoreAsync，受 `mcp.health_recovery` 开关控制
- 兼容影响：新增开关默认开启，置 0 即回退旧行为；schema 只新增字段
- 安全检查：健康端点仅 127.0.0.1 且需认证；日志/stderr 中 Bearer/token 脱敏（T011 验证 `Authorization: *** ***`）；浏览器仍受 allowlist 约束；未写入任何凭据
- 测试环境：隔离实例（`Isolated("stage2_browser")` 等），localhost 自建测试页，Edge 无头/离屏，不抢焦点
- 运行命令：
  - 构建：`dotnet build src\ZERO\ZERO.csproj -c Debug --artifacts-path "$env:TEMP\zvfix_build"` → 已成功生成，0 个警告，0 个错误
  - 回归：`python -m pytest tests\python -q -p no:cacheprovider -W ignore::DeprecationWarning` → **25 passed, 1 warning in 276.66s**
- 日志位置：`tests\artifacts\pytest_stage2.txt`、`tests\artifacts\` 下各 T0xx 证据、`%TEMP%\zvfix_tools\build_stage2b.txt`
- 本地 commit：`3764aa9`；推送 NO；部署并重启 NO

## 3. 测试结果

| 测试 | 结果 | 实测证据 |
|---|---|---|
| T001–T005 | PASS | 阶段 1，17 passed（`pytest_stage1.txt`），阶段 2 全量回归仍通过 |
| T006–T008 | NOT_RUN | 不在本批范围 |
| T009 localhost E2E | PASS | 读取文本"你好，零号"，PNG 截图有效，关闭后 profile 已删除，history ok=1 |
| T010 自定义会话名 | PASS | 别名得到解释并给出新句柄；无句柄、过期句柄提示正确 |
| T011 启动失败诊断与清理 | PASS | attempts=[文件不存在, 启动后立即退出 exit 7]；stderr 脱敏为 `Authorization: *** ***`；残留 profile 0；另一实例回退到 msedge.exe 成功 |
| T012 崩溃后受控恢复 | PASS | Browser.crash 后恢复代数 2/3/4，第 4 次超限 retryable=False；开关置 0 时为旧行为 `restarted`；调用中崩溃不再表现为 CDP_TIMEOUT |
| T013 会话隔离 | PASS | cookie 互不可见；他人句柄返回 BROWSER_BUSY；B 会话延迟 1.36 s |
| T014 MCP 自愈 | PASS（组件级） | 8 项检查：退避 1,2,4,8,16,30,30 s；崩溃循环 200/400/700 ms 后 GaveUp；single-flight；探测阈值；真实 MCP ping good/bad/no-server |
| T015 隧道故障不计完成 | PASS | 经 FakeTunnel 断开：run_command 记录 CLIENT_DISCONNECTED"工具已执行完毕但不计为完成"；ui_wait 1.69 s 内停止 |
| T016 取消后无残留锁 | PASS | 记录"失联" ok=0；lock_wait 1.11 s；ui/browser 池 active 0 |
| T017 及以后 | NOT_RUN | 第二批；T035 明确推迟到第二批 |

性能：全量 25 项 276.66 s。

## 4. 服务故障记录

本批没有生产服务故障；全部故障均为测试内人为注入（Browser.crash、假浏览器 exit 7、FakeTunnel drop、监督器模拟崩溃），在隔离实例中完成。

## 5. 交付说明

- commit：`0c13902`（阶段 0）、`bb4c769`（阶段 1）、`3764aa9`（阶段 2），以及本报告提交；全部仅本地提交
- 是否推送：NO；是否部署：NO；生产 ZERO / MCP / cloudflared 未重启
- HOUSE：未读写；`LocalMCP\doc`：未修改；`.agents/`、`UI设计Demo/`、`bin\Debug`、`runtime\`：未触碰；其他 AI 的未跟踪文件未改
- 回滚：
  - 运行时：`browser.auto_recovery=0`（浏览器恢复回旧行为）、`mcp.health_recovery=0`（关闭自愈监督）
  - 代码：`git revert 3764aa9`（阶段 2）/ `git revert bb4c769`（阶段 1），无需改写历史
- 用户操作指引：本批没有要用户操作的步骤；合并/部署需用户另行批准

### 局限与风险
1. **T014 只验证到组件级**：监督器逻辑与真实 MCP ping 已用 harness 验证；MainWindow 中 HealServerCoreAsync/HealTunnelCoreAsync 只编译通过，未在运行中的 ZERO.exe 内端到端运行（需要第二个带托盘 UI 的 ZERO 实例，会抢焦点/与生产实例冲突）。建议部署前在维护窗口验证。
2. 回归日志有 1 条 PytestUnhandledThreadExceptionWarning：来源是测试工具 `s2util.FakeTunnel` 停止时 `serve_forever` 被取消（CancelledError），属于测试侧，不影响产品代码与结果。
3. 阶段 1 测试遗留的 4 个 `stub_uia_helper.py` 桩进程（PID 2836、14560、17504、37000，09:52 启动）仍在运行，约 10:52 会自行退出；按红线未强制结束。
4. 首轮全量回归时 T012 在负载下出现调用中 CDP_TIMEOUT（Browser.crash 写崩溃转储时挂起），已通过产品修复（超时时检查进程退出）和测试轮询等待 crashed 状态解决，复跑 25 passed。

## 6. 接班 AI 交接

- 当前分支/commit：`feature/vision-fix` @ 本报告提交（代码 `3764aa9`）
- 本地提交清单：`0c13902`、`bb4c769`、`3764aa9`、报告提交
- 下一项工作：第二批 P1（视觉状态机、用户干预恢复、WPF 监控面板、AI 视觉引导）、T035、MainWindow 自愈实机验证
- 上一步验收未通过项：无（T006–T008 不在范围，NOT_RUN）
- 保持不变的设计决定：取消走 contextvar；断开不计完成；代理不建槽位；别名只解释不接受；仅可靠身份之间做归属绑定；不自动重放；监督器有界；开关回滚
- 不能触碰的路径：HOUSE 全部、ZERO\doc、其他 AI 文件、主工作树 `Desktop\test\LocalMCP`
- 正在使用的服务和不能中断的任务：ZERO 35740、MCP 31616（8766）、cloudflared 32396、http.server 8790/8765、redmine_mcp、python 10848/37644
- 构建/隔离测试路径：构建 `--artifacts-path %TEMP%\zvfix_build`（harness 为 `%TEMP%\zvfix_build_harness`）；隔离实例 `tests\isolated\start_isolated.ps1 -Port 18766`；证据 `tests\artifacts`（已忽略）
- 恢复到哪个阶段：阶段 2 已完成并提交，从阶段 3（P1）开始

## 7. 追加（A1/A3，提交 aacb73c）

范围：按 vision_fix_addendum_20261028 执行 A1（会话识别）与 A3（并入阶段 2 的运行状态与进程树清理）。A2（治理任务过期）属于第二批，本次未做。

### 7.1 A1 会话识别：结论与改动
- 发现：Cursor 隧道这类客户端每次工具调用都会重新 initialize，ZERO 签发的 zs- 会话标识每次都不同，没有可用的稳定标识；旧版仍把它当作“已识别”，任务归属和续期因此不可靠。
- 改动（server.py）：
  - 新增 `_SessionTracker`（上限 4096）记录每个 zs- 会话承载的调用次数；DELETE 时结束会话。
  - `_actor()` 按优先级取标识：上游会话（x-openai-session / _meta openai/session）→ 客户端提供的 `x-zero-conversation-id` 或 `_meta.zero/conversation_id` → zs- 会话（同一会话承载第 2 次调用起才算已识别）→ 无（`unbound:<请求id>`，标记未识别）。
  - `zero_runtime_status`、`task_create` 如实返回 `session_identified` / `session_source`；未识别时附带说明和续期提示（定期 task_update），绝不显示为已识别。
  - 会话标签只显示哈希（如 `zero:#eebc23497d89`），不回显原值。
- 未改：历史记录的分组方式保持原样。

### 7.2 A3 运行状态与进程树
- `waiting` 只统计排队阶段：拿到执行槽或失败就立即减 1，单独的 inflight 计数负责清理会话信号量。
- `zero_runtime_status` 新增：每个执行中调用的工具名、会话、已运行毫秒数、排队毫秒数；各池的 queue_wait_ms（count/avg/max/last）、resource_busy、queue_full。状态查询本身不进调度器。
- `run_command`：Windows 上用 Job Object 包住命令（POSIX 上用进程组）。命令正常结束、超时、客户端断开时都会结束整棵进程树，并在输出中注明清理了多少个遗留子进程。
- 测试清理（zvfix_env.stop）：停止前先记下实例的后代进程，先等 8 秒让它们自行退出，只有仍存活时才按确切 PID + 创建时间结束；结果写入 artifacts/cleanup_<name>.json。

### 7.3 自测证据（tests/artifacts，已被 git 忽略）
- X1（test_addendum_x1.py，4 项通过）：
  - 同一 MCP 会话连续 20 次调用：zs- 标识不变，session_calls 2→20，任务 activity_calls=20，lease 自动延长。
  - 每次重新 initialize 但带 x-zero-conversation-id：标识为 `zero:#…`，source=conversation，identified=true，activity_calls=20，原值不回显。
  - 每次重新 initialize 且无标识：5 个不同的 zs-，session_identified=false，activity_calls=0，task_create 返回 session_notice 和续期提示。
  - 完全没有会话头：source=none，identified=false。
- X3（test_addendum_x3.py，6 项通过）：
  - 恰好 1 个调用执行中时 waiting=0。
  - 排队场景只计排队数，RESOURCE_BUSY 计数正确。
  - run_command 启动孙进程后约 4.0 秒返回，孙进程已不在。
  - 超时用例约 6 秒结束，子进程已不在。
  - 结束后各池 active=0、waiting=0。
  - 测试实例停止后没有残留后代：所有 cleanup_*.json 中 stopped_by_pid=[]、still_alive=[]，进程全部自行退出。
- 全量回归（tests/python，独立实例，端口 18767 起）：35 passed，用时 279 秒（artifacts/pytest_addendum2.txt）。
  - 首轮有 1 项失败：test_t004_http_recording_unknown_tool。原因是“未执行调用”的历史在响应发出后才异步写入，负载高时晚于测试查询。单独重跑 3/3 通过。
  - 修复：测试改为最多轮询 5 秒，产品逻辑未改。

### 7.4 与测试工程师实例的隔离
- 开始时发现 QA 实例在 18766（数据 %TEMP%\zvfix_qa，构建 %TEMP%\zvfix_build_harness）。本次未停止、未重启、未覆盖它。
- QA 后来在 10:54 用 env3\qa_manual 重新启动了 18766，最后活动时间是 10:54:11。11:09 检查时 18766 已无监听，原 QA 进程也已不在。
- 我的清理只作用于自己实例的后代快照（stopped_by_pid 全部为空），不会涉及 QA 进程。
- 我的数据在 %TEMP%\zvfix_a_env，构建在 %TEMP%\zvfix_build_a 和 %TEMP%\zvfix_build_harness_a。
- 运行中的 ZERO 35740、MCP 31616、cloudflared 32396、http.server 30232/36816 均未触碰，仍在运行。旧 stub 2836/14560/17504/37000 未处理。

### 7.5 测试工程师如何验证
- 手动实例：`$env:ZVFIX_TOKEN='<自备 24 位以上>'; powershell -File tests\isolated\start_isolated.ps1 -Port 18767 -Name a`。之后调用 zero_runtime_status 查看 session_identified、pools 和 active_calls。
- 自动测试：
  - 先设置环境变量：`$env:ZVFIX_ENV_ROOT="$env:TEMP\zvfix_qa_a"; $env:ZVFIX_PORT_START='18767'; $env:ZVFIX_HARNESS_OUT="$env:TEMP\zvfix_build_harness_qa_a"`
  - 再运行：`%TEMP%\zvfix_venv\Scripts\python.exe -m pytest tests/python -v -p no:cacheprovider`（只跑追加项：`tests/python/test_addendum_x1.py tests/python/test_addendum_x3.py`）

### 7.6 风险 / 待办
- 现在运行的 ZERO（35740）仍是旧版本，需要重新部署才能生效（本次未部署）。
- 对每次都重新 initialize、且不带 x-zero-conversation-id 的客户端，任务不会自动续期，只能如实标为未识别，靠 task_update 续期。要彻底解决，需要客户端或隧道传入会话标识。
- 历史分组未改。A2 未做（第二批）。
- Job Object 依赖 ctypes。如果作业创建或加入失败，目前不会写日志，孙进程也不会被清理，但调用仍会在约 2 秒内返回。
- 进程启动后到加入作业之间有极短的窗口，这期间派生的子进程不在作业内。
