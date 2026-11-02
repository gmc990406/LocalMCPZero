# 联调错误码

| 错误码 | 说明 |
| --- | --- |
| ACCEPT_CMD_REJECTED | 验收命令未通过校验。必须是 argv 列表，不能走 shell（禁止管道、重定向、`&&`、`;`）；程序须在白名单内（默认 dotnet、python、pytest、node、`npm test`、git 的 status/diff/log/show）；路径须留在工作区内，不能使用 `..` 或越界绝对路径；超时默认 300 秒，最大 900 秒。`<数据根>/liantiao/opt/enforcement.json` 的 `accept_cmd` 默认为 `reject`，也可设 `warn` 或 `off`。缺少验收命令由同文件的 `accept_cmd_required` 控制，本批默认 `warn`。 |
