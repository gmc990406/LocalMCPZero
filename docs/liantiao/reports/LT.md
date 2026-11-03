# 联调-LT 汇报：MCP 事件与 Grok 完成通知

分支 `feature/governance`。先把 `feature/liantiao` 快进合并进来，HEAD 曾是 `58e0c6a`（联调-V3C）。这次在合并结果上加治理库第 5 版。没有 push，没有占用 8766，没有替换或重启 `bin\Debug` 的 ZERO。`bin\Debug` 里的 `ZERO.exe` 时间仍是这次编译之前。没有改 `tools/liantiao/run_grok_task.ps1`，没有动 HOUSE、`LocalMCP\doc`、`feature/exec-lane`。

提交说明是 `联调-LT: MCP 事件与 Grok 完成通知`。报告和这次提交在同一个 commit 里，哈希以 `git rev-parse HEAD` 为准。

## 改了什么

执行结束和验收分开。任务表增加 `acceptance_status`，默认 `PENDING`。派单方用 `liantiao_review` 记录 `PASSED`、`REJECTED` 或 `NEEDS_APPROVAL`。这不改执行状态，也不自动再派修复任务。执行方交回的 `status` 仍是 `DONE`、`FAILED`、`BLOCKED`。`BLOCKED` 单独落成执行状态「阻塞」。进程退出码 0 但没有交回，仍记失败，原因是「未交回结果」。

每个会话的正式任务有上限，默认 50，策略名 `liantiao.max_tasks`。自检不计入。超过上限拒收，稳定错误码 `TASK_LIMIT`。

ChatGPT Work 的 MCP Events：协议版本列表加上 `2026-07-28`，`initialize` 的 capabilities 带 `events`。`server/discover`、`events/list`、`events/subscribe`、`events/unsubscribe` 在鉴权之后、进入原 MCP 解析之前处理，所以未知方法不会被 JSON-RPC 校验丢掉。订阅要先通过签名挑战。回调只允许公网 HTTPS，不跟随重定向，拒绝内网和带账号密码的地址。投递使用 Standard Webhooks，并带 `X-MCP-Subscription-Id`。一次 POST 一个事件。`410`、`413` 和重定向不再重试。队列和订阅写在治理库里，重启还在。会话结束后不再匹配新事件，已经入队的仍发送。

Grok 完成通知是另一条通道。地址和密钥存在 `liantiao_webhook`，不放进策略默认值，调用方读不到密钥。设置页用密码框，留空表示不改已保存的密钥。任务结束后 POST `liantiao_task_done`，字段只有 `event`、`session_id`、`task_id`、`status`、`title`。`status` 只有 `DONE`、`FAILED`、`BLOCKED`。被会话打断的任务在这条通知里记成 `FAILED`。原来的探测回调 `_maybe_push` 还在，没有换成这条签名通道。

执行方提示词写明要调用 `liantiao_progress` 和 `liantiao_submit`，并带上本任务的 `session_id` 和 `task_id`。不要关闭会话，不要猜测协调码。

## 改了哪些文件

- `src/ZERO/Resources/zero_events.py`（新）
- `src/ZERO/Resources/zero_schema.json`
- `src/ZERO/Resources/zero_liantiao.py`
- `src/ZERO/Resources/server.py`
- `src/ZERO/Services/LiantiaoStore.cs`
- `src/ZERO/Services/Permissions.cs`
- `src/ZERO/Services/EnvironmentSetup.cs`
- `src/ZERO/ZERO.csproj`
- `src/ZERO/LiantiaoWindow.xaml`
- `src/ZERO/LiantiaoWindow.xaml.cs`
- `tests/python/test_liantiao_events.py`（新）
- `tests/python/test_liantiao_t1_settings.py`
- `tests/python/test_stage8_history_writer.py`
- `tests/python/zvfix_env.py`
- `docs/liantiao/events.md`
- `docs/liantiao/reports/LT.md`

没有改 `tools/liantiao/run_grok_task.ps1`。

## 编译与冒烟

编译 0 错误。12 条警告都是 `App.xaml.cs` 里原有的 CS8604，这次没改那个文件。

编译时先把 `src\ZERO\obj` 挪到临时目录，再用：

`dotnet build .\src\ZERO\ZERO.csproj -c Debug -o %TEMP%\zlt_build_LT -p:BaseIntermediateOutputPath=%TEMP%\zlt_obj_LT\`

结束后把原来的 `obj` 挪回去。产物在 `%TEMP%\zlt_build_LT\ZERO.exe`。没有让这个 exe 监听端口。直接带 `-o` 而不挪走 `obj` 时，WPF 临时工程会和默认 `obj` 里的 AssemblyInfo 重复，报 CS0579。

Python（`%TEMP%\zlt_venv`，`ZVFIX_ENV_ROOT=%TEMP%\zlt_env_LT`，`ZVFIX_PORT_START=19010`）：

`pytest tests/python/test_liantiao_t1_settings.py tests/python/test_liantiao_t2_session.py tests/python/test_liantiao_t3_dispatch.py tests/python/test_liantiao_t4_tools.py tests/python/test_liantiao_t6_clients.py tests/python/test_liantiao_v3.py tests/python/test_liantiao_events.py tests/python/test_stage3_migration.py tests/python/test_stage8_history_writer.py`

结果：**60 passed**，1 failed，1 skipped，14 条 `streamable_http_client` 弃用警告，用时 128.02 秒。

失败的是 `test_two_clients_idle_and_refresh_default`。它要求隔离库里的 `mcp_clients` 正好两行。这次隔离库是生产治理库的只读备份再复制出来的，里面已经有别的客户端，所以行数不是 2。测试自己连上的 Grok Bot、Grok Build 次数分别是 3 和 2。生产库以只读 URI 打开，没有写入。`test_stage3_migration` 有一条跳过：生产库副本的 `user_version` 仍是 4，不是 v1。正在运行的 ZERO 还是旧程序，库要等换上这一版之后才会升到 v5。

事件冒烟覆盖：Standard Webhooks 签名和密钥轮换双签名、内网与本机地址拒绝、挑战回显和不一致拒绝、订阅幂等、投递头含 `X-MCP-Subscription-Id`、500 退避后停止、410 与 302 不重试、会话之间不串事件、会话结束后已入队的事件仍送出、Grok 正文五个字段且不含密钥、验收不改执行状态也不新增任务、`BLOCKED` 与「未交回结果」、提示词点名两个工具和编号、任务上限。HTTP 2xx 之后验收状态仍是 `PENDING`。

没有打开窗口，没有点设置页按钮。完成通知卡片是代码路径，没有在界面里看过。没有对 grok.com 或 ChatGPT Work 做真实联调，不能把那两份任务书的线上验收说成已经通过。

## 怎么在本地试

1. 不要替换、不要重启正在运行的 `bin\Debug` ZERO。这次的 exe 只在 `%TEMP%\zlt_build_LT`。
2. 复跑冒烟：设 `ZVFIX_ENV_ROOT=%TEMP%\zlt_env_LT`、`ZVFIX_PORT_START=19010`，用 `%TEMP%\zlt_venv\Scripts\python.exe -m pytest` 跑上面那些文件。`test_liantiao_events.py` 不启动 ZERO。
3. 等你自己换上这个版本之后：打开联调设置，填 Grok Webhook 的公网 https 地址和密钥。密钥保存后不再显示。用法见 `docs/liantiao/events.md`。
4. ChatGPT Work 要等客户端按 MCP Events 来订阅。本机接收器通过，不等于 Work 会话已经接通。

## 自行假设

1. Grok 通知的 `status` 只使用 `DONE`、`FAILED`、`BLOCKED`。会话中断和未交回都映射成 `FAILED`。MCP 事件仍用 `task.failed`，错误码可以是 `INTERRUPTED`。
2. 设置页只接受公网 https。Python 在 `ZERO_LIANTIAO_ALLOW_LOCAL_WEBHOOK=1` 时才放行回环地址，供测试使用。
3. 保存 Webhook 时如果域名暂时解析失败，先记下，真正发送时再拒绝落到内网的解析结果。字面内网地址保存时就拒绝。
4. `ttlMs` 为空时用 `liantiao.event_ttl_seconds`（默认 3600，最长 86400），不接受永不过期。
5. 同一回调验证通过后缓存约 10 分钟。这个窗口内刷新订阅不再打一次挑战。
6. 继续下一步只能由派单方再次 `liantiao_dispatch`。ZERO 不因为 `REJECTED` 自动开修复任务。
7. 公网投递沿用执行方已有代理；回环地址不走代理。
8. `tools/liantiao/run_grok_task.ps1` 仍是原来的 Bearer 包装，不是这条 Standard Webhooks 通道。
