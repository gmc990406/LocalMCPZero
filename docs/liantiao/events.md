# 联调事件：Grok 完成通知与 ChatGPT MCP Events

这份说明对应治理库第 5 版。执行结束和验收通过是两件事。交回 `DONE`、进程退出码 0、Webhook 收到 HTTP 2xx，都只表示执行或投递结束，不表示验收通过。

签名密钥只留在本机治理库的 `liantiao_webhook` 或 `mcp_event_subscriptions`。不进仓库，不进事件正文，界面保存后不再显示。

## Grok Automation

1. 在 Grok 里做一个 Automation，触发器选 Webhook，复制它给出的地址和签名密钥。
2. 打开 ZERO 联调设置，在「Grok 完成通知」里粘贴地址和密钥，点「保存通知」。地址必须是公网 `https`，不能带账号密码，也不能是本机或内网。密钥框留空再保存，会保留原来的密钥。点「清除」会同时清掉地址和密钥。
3. 用户仍要在对话里亲口说出协调码。网页端绑定并放行之后才能派活。执行方只在任务工作目录里干活，用 `liantiao_progress` 汇报，结束时用 `liantiao_submit` 交回。`status` 只能是 `DONE`、`FAILED` 或 `BLOCKED`。执行方不能关闭会话。
4. 任务进入结束状态后，ZERO 向这个地址 POST 一次。正文只有这五个字段：

```json
{"event":"liantiao_task_done","session_id":"LT-...","task_id":"...","status":"DONE","title":"..."}
```

`status` 只有 `DONE`、`FAILED`、`BLOCKED`。会话把任务打断、进程退出但没有交回，都记成 `FAILED`。请求头是 `webhook-id`、`webhook-timestamp`、`webhook-signature`，按 Standard Webhooks 签名。更换密钥后的几分钟内，签名头会同时带上新旧两把密钥。

5. Automation 收到后可以再调用 `liantiao_result` 取完整报告，并用 `liantiao_review` 写下 `PASSED`、`REJECTED` 或 `NEEDS_APPROVAL`。验收不改执行状态，也不会自动再派一个修复任务。要继续，就由派单方再次调用 `liantiao_dispatch`。每个会话的正式任务默认最多 50 个（`liantiao.max_tasks`，范围 1–200）。自检任务不计入。

## ChatGPT Work 的 MCP Events

ZERO 的 MCP 会声明协议版本 `2026-07-28`，并在 `initialize` 的 capabilities 里带上 `events`。已登录的调用方可以：

- `server/discover`：返回 `resultType=complete`，以及 tools 和 events。
- `events/list`：列出 `task.started`、`task.progress`、`task.completed`、`task.failed`、`task.blocked`。
- `events/subscribe`：只支持 webhook。密钥必须是 `whsec_` 开头，解码后 24–64 字节。回调必须是公网 HTTPS，不跟随重定向。订阅前 ZERO 会 POST 一条 `{"type":"verification","challenge":"..."}`，对方要原样回显 `challenge` 并返回 2xx。同一订阅再次调用是刷新，不是再插一行。
- `events/unsubscribe`：只停自己的订阅，重复调用也成功。

过滤条件只有 `session_id` 和 `task_id`。不能订阅还没放行给自己的会话。事件正文很小，完成、失败、阻塞里用 `result_ref` 指向任务编号，完整报告仍走 `liantiao_result`。进度大约 15 秒收一条。一次 POST 只带一个事件。

投递头包含 `webhook-id`、`webhook-timestamp`、`webhook-signature` 和 `X-MCP-Subscription-Id`。`410` 和 `413` 不再重试，3xx 也不再重试。其他失败按退避重试，默认最多 5 次（`liantiao.event_attempts`，范围 1–8）。订阅默认 1 小时到期（`liantiao.event_ttl_seconds`），最长 24 小时。不传 `ttlMs` 用这个默认值，不会变成永不过期。

会话结束后不再为它产生新事件。结束前已经入队的那一条仍会送出。

## 本地限制

设置页不接受 `http://127.0.0.1`。自动化测试才设置 `ZERO_LIANTIAO_ALLOW_LOCAL_WEBHOOK=1`，并且只放行 `127.0.0.1`、`localhost`、`::1`。公网回调若走代理，沿用该执行方已经配置的代理；本机地址不走代理。

这里不能代替一次真实的 ChatGPT Work 会话或 grok.com Webhook。本地接收器能证明签名、重试和隔离，不能证明网页端已经验收。
