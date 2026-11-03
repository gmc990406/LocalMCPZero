# 联调-V3A 汇报：后端改造

分支 `liantiao/V3A`，工作区 `%TEMP%\zlt_V3A`。范围是 `docs/liantiao/requirements_v3.md` §2.1–2.5、§2.7。界面 §2.6 留给 V3B。没有 push，没有运行编译出来的 ZERO.exe，没有改 `tools/liantiao/run_grok_task.ps1`。

## 改了什么

协调码取代门禁口令。本机「重新生成」会新建会话（已有进行中的会话则在同一会话上换一张码）并生成 6 位协调码。有效期仍用 `liantiao.passcode_minutes`（默认 10 分钟）。库里只存 `sha256(salt十六进制 + ":" + 协调码)`，明文不进日志、历史、测试输出。绑定到会话后，同一会话可以连续派多个任务。总开关、会话时长、紧急停止、手动关闭沿用 v2。网页端没有自取协调码的工具。

接收能力探测。`liantiao_bind` 带上回调地址后，ZERO 向该地址 POST `{"type":"liantiao_probe","session_id","nonce"}`（超时 8 秒）。对方必须用 `liantiao_probe_ack` 原样回传编号，才记为 `push` 并立刻放行。任务进入终态后，向回调 POST `{"type":"liantiao_done","session_id","task_id","state","status"}`，失败只吞掉，不拖垮服务。编号不符、回调失败、超时或没给回调，记为 `manual`，返回和界面数据都提示「需要你自己去取结果，或者让 AI 来查」。放行要等用户确认；拒绝则不放行。确认和拒绝写入 `confirm_requested` / `reject_requested`，由 Python `sweep` 执行并记入 `zero_ui._audit`。探测编号同样只存加盐哈希。

多参与方。一个会话可登记多对派单方。派单方按 MCP 客户端信息识别（`clientInfo`、连接标识、`x-zero-conversation-id` 等）。执行方是派活时的 `executor`。第一期真正能启动的只有 Grok Build；其他执行方会插入一条 `failed` 任务并写明原因，不拖垮同会话的其他任务。任务属于「会话 + 这一对派单方→执行方」。只有派活的派单方能取该任务结果。执行方交回仍须带任务编号和会话编号，不符走 `LT.reject`。`liantiao.dispatcher` / `liantiao.executor` 策略键还在，但不再限制派活。

去掉放行前五项自检。绑定并且探测通过，或用户确认后，即可派活。`open_session` 现在只是绑定，不再跑自检。巡检遇到 `recheck_requested` 只清标志。派活时再检查执行方：找不到程序、未登录（只看凭据文件是否存在）、自定义代理地址为空、解析出的代理端口连不上，这个任务直接 `failed`，任务卡写 `fail_reason` 和 `fail_fix`。直连（跟随系统但本机没有代理，或设为不用代理）不探测公网。工作目录不存在或不在工作根目录内，仍然拒收、不建任务。

代理。启动本地 agent 时先读 WinINET `HKCU\Software\Microsoft\Windows\CurrentVersion\Internet Settings` 的 `ProxyEnable` / `ProxyServer`（含 `http=…;https=…`，优先 https），再读 `HTTPS_PROXY` / `HTTP_PROXY`（及小写）。都没有就直连。每个执行方在 `liantiao_executors` 里设 `system`（跟随系统，默认）/ `off`（不用代理）/ `custom`（自定义地址）。已去掉写死的 `http://127.0.0.1:7890`。子进程会带上解析结果，并设置 `NO_PROXY=localhost,127.0.0.1`。`liantiao.proxy` 策略键保留，默认改成空字符串，启动时不再读它。

MCP。去掉 `liantiao_open`。历史脱敏键为 `passcode`、`code`、`nonce`。工具说明写明：联调默认禁止；必须由用户在对话里亲口说出协调码；AI 不得猜测、复用或从别处获取；绑定后先探测，能接收就放行，不能接收就提示用户、确认后才放行；不在会话内不得派活、不得取结果。

界面只改了文案和状态字，没有重做布局。自检面板控件还留着，V3B 再收。

## 新 MCP 工具

权限串（`server.py` 的 `PERM_TOOLS` 与 `Permissions.cs` 一致）：

`liantiao_bind · liantiao_probe_ack · liantiao_confirm · liantiao_dispatch · liantiao_status · liantiao_result · liantiao_wait · liantiao_close · liantiao_progress · liantiao_submit`

| 工具 | 参数 | 说明 |
| --- | --- | --- |
| `liantiao_bind` | `code`，`callback_url=""` | 绑定协调码并开始探测。`code` 会脱敏。不能用来生成协调码。 |
| `liantiao_probe_ack` | `session_id`，`nonce` | 原样回传探测编号。`nonce` 会脱敏。相符则 `probe=push` 并放行。 |
| `liantiao_confirm` | `session_id`，`accept=false` | 仅本机界面身份可调用。网页端派单方会被拒绝。空派单方键表示该会话全部参与方。真正落库的是确认意图，巡检执行。 |
| `liantiao_dispatch` | `session_id`，`title`，`prompt`，`workdir`，`acceptance=""`，`executor=""` | `executor` 为空则用 `grok_build`。执行方不可用时该任务 `failed` 并带回原因和修复。 |
| `liantiao_status` | 原有参数 | 不给任务编号时只列出调用方自己的任务。 |
| `liantiao_result` | 原有参数 | 只有派活的那个派单方能取该任务结果。 |
| `liantiao_wait` | 原有参数 | 仍在 MCP 超时前返回，上限 100 秒，每 2 秒查一次。 |
| `liantiao_close` | 原有参数 | 本机界面或任一已绑定派单方可关闭整个会话。 |
| `liantiao_progress` / `liantiao_submit` | 原有参数 | 必须带任务编号和会话编号。 |

已从工具表、并行分类和写工具名单中去掉 `liantiao_open`。

## 表和策略

治理库版本升到 4。`governance.steps` 里原有 v3 步骤未改，只在后面追加 v4：

- `liantiao_passcodes` 增加 `session_id`（旧口令行默认空字符串，绑定不会消耗这种行）。
- `liantiao_tasks` 增加 `fail_reason`、`fail_fix`。
- 新表 `liantiao_parties`：一个会话里每个派单方一行。`probe` 为 `pending` / `push` / `manual`。另有回调地址、探测哈希、截止时间、`released`、`confirm_requested`、`reject_requested`、`decision`（空 / `confirmed` / `rejected`）。
- 新表 `liantiao_executors`：`proxy_mode` 默认 `system`，`proxy_url` 默认空。

会话新增状态 `awaiting_bind`、`awaiting_confirm`。旧的 `checking` / `active` / `check_failed` 仍被当成进行中，避免旧行读不出来。`liantiao.proxy` 默认值改为空字符串。`liantiao.dispatcher`、`liantiao.executor` 仍保留，不参与限制。

C# 侧：`LiantiaoStore.BeginCoordination` 生成会话和协调码；`NewPasscode` 仍返回 `(code, expires)`，内部转调它，所以现有「重新生成」按钮能编译。`RequestPartyDecision(sessionId, dispatcherKey, accept)` 只写意图，且必须带派单方键。`SetExecutorProxy` / `ExecutorProxy` 读写执行方代理。

## 改了哪些文件

- `src/ZERO/Resources/zero_schema.json`
- `src/ZERO/Resources/zero_liantiao.py`
- `src/ZERO/Resources/server.py`
- `src/ZERO/Resources/zero_clients.py`
- `src/ZERO/Services/LiantiaoStore.cs`
- `src/ZERO/Services/Permissions.cs`
- `src/ZERO/Services/ClientsStore.cs`
- `src/ZERO/LiantiaoWindow.xaml`（只改文案）
- `src/ZERO/LiantiaoWindow.xaml.cs`（文案和待绑定/待确认状态字；延长按钮包含新状态）
- `src/ZERO/MainWindow.xaml.cs`（侧栏「联调待绑定…」「联调待确认…」）
- `tests/python/test_liantiao_t1_settings.py`
- `tests/python/test_liantiao_t2_session.py`
- `tests/python/test_liantiao_t3_dispatch.py`
- `tests/python/test_liantiao_t4_tools.py`
- `tests/python/test_liantiao_v3.py`（新）
- `docs/liantiao/reports/V3A.md`

## 原有测试里删掉或改写的部分

- 删掉 T2 `test_proxy_failure_blocks_release`。它测的是放行前五项自检，以及「代理 127.0.0.1:7890 必须可用」。v3 改为派活时检查，并由 `test_liantiao_v3.py` 覆盖代理解析和执行方失败。
- 删掉 T3 `test_selfcheck_fetch_releases_and_hides_result`。自检不再是放行条件。
- T2 `test_busy_while_active` 改为：已有进行中的会话时，再次生成协调码仍是同一会话，旧的未使用码作废，不再返回 `SESSION_BUSY`。
- T2 重新自检：标志被清掉，不再重写 `check_json`，状态保持 `awaiting_confirm`。因为这个状态仍算进行中，开下一个会话前会先关闭当前会话。
- T2 会话关闭后再派活，原因是「会话已结束」。
- T3 环境变量断言改为对照 `liantiao_executors.proxy_url`，并把该执行方设为自定义到本机正在监听的端口。假 grok 的睡眠从 1.5 秒调到 12 秒，避免第二条任务还在准备 git worktree 时第一条已经退出、被记成「未交回结果」。
- T4 规则断言和绑定流程改成 `liantiao_bind` + `liantiao_probe_ack`。历史里 `"code"` 必须是 `"***"`。
- T1 迁移目标改为 v4；v3 的建表语句未改。`new_passcode` / `consume_passcode` 仍给没有 `session_id` 的旧口令测试用。

## 编译与测试

编译（0 错误，12 个警告，都是 `App.xaml.cs` 里原有的 CS8604，本次未改该文件）：

`dotnet build .\src\ZERO\ZERO.csproj -c Debug -o %TEMP%\zlt_build_V3A -p:BaseIntermediateOutputPath=%TEMP%\zlt_obj_V3A\`

输出 `ZERO.dll` 到 `%TEMP%\zlt_build_V3A`。没有运行这个 exe。

Python（假 grok，`ZVFIX_ENV_ROOT=%TEMP%\zlt_env_V3A`，`ZVFIX_PORT_START=18950`）：

`pytest tests/python/test_liantiao_t1_settings.py tests/python/test_liantiao_t2_session.py tests/python/test_liantiao_t3_dispatch.py tests/python/test_liantiao_t4_tools.py tests/python/test_liantiao_v3.py tests/python/test_liantiao_t6_clients.py`

结果：**37 passed**，14 条 `streamable_http_client` 弃用警告，用时 121.92 秒。

v3 冒烟覆盖：生成协调码并绑定、同一张码再用失败且库中无明文；探测回传正确编号后可派活；回调失败时为手动取、未确认不能派活、确认后可派活且审计有记录；同一会话两名派单方不能取对方结果；不支持的执行方只让该任务失败并写明原因，另一条任务仍在排队或执行；代理解析覆盖系统代理（含 `http=…;https=…`）、环境变量和直连。测试没有写用户的 HKCU 代理注册表。

## 怎么在本地试

1. 不要替换、不要重启正在运行的 `bin\Debug` ZERO。本次编译只在 `%TEMP%\zlt_build_V3A`。
2. 复跑冒烟：先设 `ZVFIX_ENV_ROOT=%TEMP%\zlt_env_V3A`、`ZVFIX_PORT_START=18950`，用 `%TEMP%\zlt_venv\Scripts\python.exe -m pytest` 跑上面那 6 个文件。涉及 Grok Build 的路径用 `tests/python/fake_grok.cmd`。
3. 等你自己切换到新版本之后：打开联调页，打开总开关，点「重新生成」。页面上的码就是协调码，10 分钟内有效，用过作废。在对话里亲口说出这张码，让网页端调用 `liantiao_bind`。回调能收到探测并回传，即可派活；不能接收时，页面会停在「待确认放行」。确认按钮由 V3B 做。在此之前，界面可以调用 `LiantiaoStore.RequestPartyDecision(sessionId, dispatcherKey, accept)`，Python 巡检会执行。
4. 执行方代理默认跟随系统。要固定某个执行方，写 `liantiao_executors`（`system` / `off` / `custom`）。不要再指望 `127.0.0.1:7890` 这个默认值。

## 自行假设

1. 同时只有一个进行中的会话。已有会话时再次生成协调码，是在该会话上换码，并作废尚未使用的旧码，不返回 `SESSION_BUSY`，也不另开第二个会话。第二个派单方用新码加入同一会话。
2. 用户确认走「C# 写意图、Python `sweep` 执行」。MCP `liantiao_confirm` 拒绝非界面调用，网页端不能自己放行。Python 里派单方键为空时作用于该会话全部参与方；C# `RequestPartyDecision` 必须带具体派单方键，空键返回 false。V3B 按钮应按参与方调用 C#。
3. 探测编号按密钥同样只存哈希，并在历史里脱敏。它不是协调码，但同样不能出现在日志、MCP 响应和本汇报里。
4. 直连不探测公网。所谓网络不通，只指解析出来的代理端口连不上，或自定义地址为空。
5. 派单方→执行方记在任务行上，不另建第三张表。`liantiao_parties` 只登记派单方。执行方代理在 `liantiao_executors`，默认 `system`。`liantiao.proxy` 保留但启动时不用。
6. 错误码仍用 `PASSCODE_*`，中文原因改成「协调码」。
7. 任一已绑定派单方或本机界面都可以关闭整个会话。
8. 状态列表只含调用方自己的任务。不是本会话成员：原因「非本会话派单方」。同会话但不是这条任务的派单方：原因「非本任务派单方」（码 `NOT_TASK_OWNER`）。
9. 回调地址为空仍会消耗协调码，并把探测记为 `manual`。协议不是 http/https 则 `BAD_ARGUMENT`，不消耗码。
10. `recheck_requested` 只清除，不再跑五项自检。旧的自检函数还在文件里，但不在放行路径上。
11. 会话状态 `awaiting_confirm` 同时覆盖「探测尚未完成」和「需要手动取、尚未确认」。具体看参与方的 `probe`。
12. 工作目录错误仍然拒收且不插入任务。执行方在工作目录合法之后才不可用，才会插入失败任务。

## 未完成与风险

- 确认/拒绝按钮、多参与方列表、探测结果展示是 V3B。自检面板的控件还在 XAML 里，不再驱动放行。
- 本机若开着系统代理，新执行方默认会走它。代理端口连不上时，只有这一条任务失败。测试里把 `grok_build` 设成 `off` 或指向正在监听的本机端口。
- 回环地址（127.0.0.1 / localhost / ::1）的探测和完成通知不走代理，避免本机系统代理把回环请求变成 502。其他回调走默认 urllib（含环境变量代理）。
- 探测等待上限 45 秒，HTTP 超时 8 秒。迟到的回传不能把已经落到 `manual` 的结果再改成 `push`。
- 治理库从 v3 升到 v4 只加列和新表。回退到不认识 v4 的旧程序时，旧程序看到 `user_version >= target` 会跳过迁移，新表会被忽略。
- 没有替换正在运行的 ZERO，所以当前桌面上的联调仍是 v2，直到你自己切换。

提交：`f554c031061ba6038337aa951434662561be29df`（`f554c03`），说明 `联调-V3A: 后端改造`。

STATUS: DONE
