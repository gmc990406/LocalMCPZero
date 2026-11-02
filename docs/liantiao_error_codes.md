# 联调错误码

PASSCODE_INVALID：协调码错误、过期、已使用、已锁定或绑定超过频率时的统一对外错误码；具体原因只写入数据根下 `liantiao/opt/audit/passcode-YYYYMM.jsonl`（字段 ts、actor、session、result、reason），不回给调用方，也不记录码值或码的哈希。
