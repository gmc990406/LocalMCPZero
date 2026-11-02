# 联调错误码

| 错误码 | 说明 |
| --- | --- |
| EXECUTOR_MCP_PROD_ROUTE | 派单前 MCP 生产路由双防线未通过。argv 缺少 `--deny MCPTool(*)`，或任务工作区 `.grok/config.toml` 缺失、条目没有 url/command、或未 `enabled = false`，或打开 `liantiao.preflight_inspect` 时 `grok inspect --json` 的 `mcpServers` 不为空。该任务失败，不启动执行进程。 |
