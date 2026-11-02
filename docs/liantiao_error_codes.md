# 联调错误码

| 错误码 | 说明 |
| --- | --- |
| OPT_PROTECTED | 拒绝用 write_file、edit_file、make_dir 写入 `ZERO-Data/liantiao/opt`（路径先规范化，大小写不敏感，`..` 折回该目录同样拒绝）。该目录只由用户在本机修改。run_command 不拦截，配置被命令改掉时 `zero_version` 对比上次 opt 哈希，返回 `opt_changed: true` 并写一行告警日志。 |
