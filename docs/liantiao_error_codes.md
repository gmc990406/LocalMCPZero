# 联调错误码

| 错误码 | 说明 |
| --- | --- |
| PASSCODE_INVALID | 协调码错误、过期、已使用、已锁定或绑定超过频率时的统一对外错误码；具体原因只写入数据根下 `liantiao/opt/audit/passcode-YYYYMM.jsonl`（字段 ts、actor、session、result、reason），不回给调用方，也不记录码值或码的哈希。 |
| TOOL_NAME_UNKNOWN | 派单工具名无法映射到已观测的 Grok 内置工具目录。返回未知名字和可用名字，拒派。 |
| TOOL_FILTER_IGNORED | 执行方调用了白名单外的工具（含工具名和次数）。默认只告警；`<数据根>/liantiao/opt/enforcement.json` 的 `tool_filter` 可为 `warn`（默认）、`reject`（任务失败）或 `off`。文件缺失或读不了按 `warn`。 |
