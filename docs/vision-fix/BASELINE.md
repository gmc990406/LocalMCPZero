# ZERO 视觉系统修复 · 阶段 0 基线（BASELINE）

> 第一批 P0（阶段 0–2）。记录时间：2026-10-28。所有测量均在隔离实例或只读快照上完成，未改动、未重启运行中的 ZERO。

## 1. 代码基线

| 项 | 值 |
|---|---|
| 修复分支 | `feature/vision-fix`（worktree：`%TEMP%\zvfix`） |
| 起点提交 | `6c1d41b67e23fd7f8a2af3258ea003c0cd5caa53` docs(readme): 更新至 v1.3.0 功能说明与界面截图 |
| 主工作区 | `Desktop\test\LocalMCP` @ `6c1d41b` [feature/governance]（未切换、未修改） |
| 开始时 worktree 状态 | 干净（仅新增 `tests/`） |
| 工具链 | Python 3.12.10（隔离 venv：`%TEMP%\zvfix_venv`，含 mcp、pytest）；.NET SDK 9.0.304 |

### 运行中实例与仓库脚本一致性（只读比较）

运行目录：`src\ZERO\bin\Debug\net9.0-windows\runtime`（mtime 2026-10-27 18:09）

| 文件 | 仓库 SHA256 前 16 位 | 运行目录 | 结论 |
|---|---|---|---|
| server.py | D4EA613F6AF7F655 | 07542FD910CFD1CD | 仅换行符不同（逐行比较 0 行差异） |
| zero_ui.py | FA6B5DA81230C27B | 1F891BC6289A3FAD | 仅换行符不同（逐行比较 0 行差异） |
| zero_gov.py | 04D05758085ED56B | 相同 | 一致 |
| zero_schema.json | AAD7CDFEA43A0FD9 | 相同 | 一致 |

结论：线上运行的就是 6c1d41b 的脚本，下面的基线可直接代表生产行为。

## 2. 进程与端口（只列名称/PID，不读取命令行与 Token）

| PID | 父 PID | 进程 | 说明 | 处理 |
|---|---|---|---|---|
| 35740 | 6088 | ZERO.exe | 运行中的 ZERO（bin\Debug） | 不触碰 |
| 31616 | 35740 | python.exe | 生产 MCP，监听 127.0.0.1:8766 | 不触碰 |
| 32396 | 35740 | cloudflared.exe | 生产隧道 | 不触碰 |
| 30232 | 12936 | python.exe | http.server 127.0.0.1:8790 | 不触碰 |
| 36816 | 37496 | python.exe | http.server :8765 | 不触碰 |
| 10848 / 37644 | 19352 / 30316 | python.exe | 其他用户 Python 进程（未读取命令行，可能含 redmine_mcp） | 不触碰 |

隔离实例端口从 18766 起（代码中硬性拒绝 8766）。

## 3. 隔离环境

- 入口：`tests/python/zvfix_env.py`（`Isolated` 类）；手动启动：`tests/isolated/start_isolated.ps1`。
- 端口 ≠ 8766；Token 每次运行用 `secrets.token_hex(24)` 在内存生成，只经环境变量传给子进程，从不写文件、不打印；手动启动时取 `$env:ZVFIX_TOKEN`。
- 数据：用 SQLite 在线备份 API（源库 `mode=ro`）把 `%LOCALAPPDATA%\ZERO` 的 governance/memory/history 复制到 `%TEMP%\zvfix_env\<name>\data`；测试策略（无头浏览器、只允许 localhost、不暂停、高限速）只写入副本。
- 运行目录：复制 `src/ZERO/Resources` 下 4 个脚本到 `%TEMP%\zvfix_env\<name>\runtime` 后启动（与 EnvironmentSetup 部署方式一致）；进程 `CREATE_NO_WINDOW`，不弹窗、不抢焦点。
- 停止：先对本实例 profile 的 DevToolsActivePort 发送 CDP `Browser.close` 优雅关闭无头浏览器，再按 PID 结束本实例 Python。

## 4. 错误基线（改动前，隔离实例 18766，`tests/python/baseline_probe.py --label before`）

产物：`tests/artifacts/baseline_before.json`（不入库）。

| 调用 | MCP isError | 返回内容 | history.ok | ui_actions | 问题 |
|---|---|---|---|---|---|
| screenshot {monitor:0} | false | 「截屏失败：cannot unpack non-iterable function object」，0 张图片 | 1 | — | F01：`_capture` 同名覆盖，截屏必失败且记为成功 |
| screenshot {monitor:99} | false | 同上 | 1 | — | 非法参数没有明确反馈 |
| browser_open {browser_session:"geo-phase2-human"} | false | `{"ok":false,"code":"BROWSER_SESSION_NOT_FOUND"}`，无解释、无「留空新建」指引 | 1 | — | 失败记为成功；自定义别名无引导 |
| browser_open {url} | false | ok:true，返回随机 browser_session | 1 | open ok=1 | 正常 |
| browser_action {wait,#does-not-exist,1s}（未传 browser_session） | false | `BROWSER_CLOSED 浏览器没有打开` | 1 | 无记录 | 新 MCP 会话找不到刚打开的浏览器；失败记为成功 |
| ui_wait {title:不存在, 1s} | false | `{"ok":false,"code":"TIMEOUT"}` | 1 | — | F02：超时以 JSON 文本返回，记为成功 |

附带发现：服务被结束后，基线运行打开的无头 Edge（profile 位于隔离目录）残留为孤儿进程。已用 CDP `Browser.close` 优雅关闭（`tests/python/close_test_browsers.py`），之后 `%TEMP%\zvfix_env` 相关进程数为 0。生产环境中 ZERO 用 Job Object 停止 Python，子进程会一起结束，但隔离测试需要自行清理，所以已把这一步加进 `Isolated.stop()`。

## 5. 客户端实际发送的会话标识（只读快照，近 7 天聚合）

脚本：`tests/python/measure_sessions.py`（只输出聚合，不输出正文或 Token）。

| 指标 | 值 |
|---|---|
| 调用总数 | 2371 |
| 带 ZERO 签发 `mcp-session-id`（`zs-` 前缀）的调用 | 1644，分布在 1407 个不同会话中（平均 1.17 次调用/会话） |
| 带上游聊天 ID（`openai:`，来自 `x-openai-session` / `_meta`）的调用 | 732 |
| `x-zero-conversation-id` / `zero/conversation_id` | 0 |

按客户端（近 7 天的会话数）：Cursor 1229 个，只有 mcp-session；notion-mcp-client 172 个，只有 mcp-session；mcp 0.1.0 20 个；openai-mcp（含 Codex）10 个，带 upstream。

**结论（影响阶段 2 设计）**：Cursor、Notion 等主流客户端几乎每次调用都新建 MCP 会话，因此用 `mcp-session-id` 绑定浏览器不可靠。这正是 browser_open 之后 browser_action 报「浏览器没有打开」、AI 开始自编 `geo-phase2-human` 之类别名的根因。阶段 2 的做法：浏览器在 browser_open 时创建，之后必须用 ZERO 签发的 opaque `browser_session` 显式续用；没有可靠会话时，错误信息要明确要求回传该句柄。

## 6. 风险

1. 生产实例与隧道就是当前工作通道，所以所有验证只在隔离端口和隔离数据上进行；T014/T015 用隔离子进程和假隧道模拟。
2. 真实前台 UI 操作（点击、键入）会打扰正在使用电脑的用户，需要前台的测试项标 NOT_RUN 并写明原因。
3. 截屏验证读取的是真实桌面像素（只读、不抢焦点）。产物 PNG 只留在 `tests/artifacts`（已 .gitignore）。
