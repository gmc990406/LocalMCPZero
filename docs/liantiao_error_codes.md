# 联调错误码

| 错误码 | 说明 |
| --- | --- |
| PASSCODE_INVALID | 协调码错误、过期、已使用、已锁定或绑定超过频率时的统一对外错误码；具体原因只写入数据根下 `liantiao/opt/audit/passcode-YYYYMM.jsonl`（字段 ts、actor、session、result、reason），不回给调用方，也不记录码值或码的哈希。 |
| TOOL_NAME_UNKNOWN | 派单工具名无法映射到已观测的 Grok 内置工具目录。返回未知名字和可用名字，拒派。 |
| TOOL_FILTER_IGNORED | 执行方调用了白名单外的工具（含工具名和次数）。默认只告警；`<数据根>/liantiao/opt/enforcement.json` 的 `tool_filter` 可为 `warn`（默认）、`reject`（任务失败）或 `off`。文件缺失或读不了按 `warn`。 |
| OPT_PROTECTED | 拒绝用 write_file、edit_file、make_dir 写入 `ZERO-Data/liantiao/opt`（路径先规范化，大小写不敏感，`..` 折回该目录同样拒绝）。该目录只由用户在本机修改。run_command 不拦截，配置被命令改掉时 `zero_version` 对比上次 opt 哈希，返回 `opt_changed: true` 并写一行告警日志。 |
| EXECUTOR_MCP_PROD_ROUTE | 派单前 MCP 生产路由双防线未通过。argv 缺少 `--deny MCPTool(*)`，或任务工作区 `.grok/config.toml` 缺失、条目没有 url/command、或未 `enabled = false`，或打开 `liantiao.preflight_inspect` 时 `grok inspect --json` 的 `mcpServers` 不为空。该任务失败，不启动执行进程。 |
| ACCEPT_CMD_REJECTED | 验收命令未通过校验。必须是 argv 列表，不能走 shell（禁止管道、重定向、`&&`、`;`）；程序须在白名单内（默认 dotnet、python、pytest、node、`npm test`、git 的 status/diff/log/show）；路径须留在工作区内，不能使用 `..` 或越界绝对路径；超时默认 300 秒，最大 900 秒。`<数据根>/liantiao/opt/enforcement.json` 的 `accept_cmd` 默认为 `reject`，也可设 `warn` 或 `off`。缺少验收命令由同文件的 `accept_cmd_required` 控制，本批默认 `warn`。 |
