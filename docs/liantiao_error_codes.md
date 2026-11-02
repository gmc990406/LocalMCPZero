# 联调错误码

| 错误码 | 说明 |
| --- | --- |
| TOOL_NAME_UNKNOWN | 派单工具名无法映射到已观测的 Grok 内置工具目录。返回未知名字和可用名字，拒派。 |
| TOOL_FILTER_IGNORED | 执行方调用了白名单外的工具（含工具名和次数）。默认只告警；`<数据根>/liantiao/opt/enforcement.json` 的 `tool_filter` 可为 `warn`（默认）、`reject`（任务失败）或 `off`。文件缺失或读不了按 `warn`。 |
