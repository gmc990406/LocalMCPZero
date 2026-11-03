# 联调-V3C 汇报：多会话与关闭权限

分支 `liantiao/V3C`，工作区 `%TEMP%\zlt_V3C`。用户 2026-10-29 16:52 的决定优先于 `docs/liantiao/requirements_v3.md` 和 V3A 的两条自行假设：每次新建协调流程都是独立会话；关闭会话只允许本机界面和该会话已绑定的派单方。接口、字段名、状态值仍以 `docs/liantiao/reports/V3A.md` 和 `V3B.md` 为准，本汇报写明的改动除外。没有 push，没有占用 8766，没有替换或重启 `bin\Debug` 的 ZERO，没有改 `tools/liantiao/run_grok_task.ps1`。

提交说明是 `联调-V3C: 多会话与关闭权限`。报告和这次提交在同一个 commit 里，哈希以 `git rev-parse HEAD` 为准。

## 改了什么

每次「新建协调流程」都插入一条新的 `awaiting_bind` 会话，并只给这个会话一张协调码。不再复用进行中的会话，不再把其他未使用的码标成 `superseded`，也不再返回 `SESSION_BUSY`。两个码可以先后绑定，第二个不会把第一个会话关掉或换掉。各会话各自的到期时间、关闭、参与方和任务。派单方调用 `liantiao_status` / `liantiao_result` / `liantiao_dispatch` / `liantiao_wait` 时，只能看到和操作自己所在会话里自己派的任务。

紧急停止（`ui.stop`）和联调总开关关闭仍由巡检处理全部进行中的会话：停止记为 `stopped` / 「紧急停止」，总开关关闭记为 `closed` / 「联调已关闭」。未完成任务标为中断。关其中一个会话不会动另一个。

关闭权限收紧。允许的只有本机界面（`source` 或 `type` 为 `ui` / `user`），以及该会话 `liantiao_parties` 里的派单方（会话行上留下的 `dispatcher_key` 同样算已绑定）。其他会话的参与方、执行方、未绑定调用方一律拒绝，并写入 `liantiao_rejections`，原因分别是「其他会话的参与方不能关闭本会话」「执行方不能关闭会话」「未绑定的调用方不能关闭会话」。稳定错误码是 `CLOSE_OTHER_SESSION`、`CLOSE_EXECUTOR`、`CLOSE_UNBOUND`。

界面：会话卡片本来就会列出库里的会话，现在可以同时有多张进行中的卡片，各自剩余时长和关闭按钮。页头和侧栏在多于一个进行中会话时显示个数。设置页每点一次「新建协调流程」都调用 `BeginCoordination`，为新会话生成码。码仍只留在本页内存里，大字加倒计时，并写上这张码属于哪个会话编号；切走、隐藏或过期就清掉。不写日志明文、不入库明文。

MCP 工具说明和 `server.py` 的基础说明已改成：可以同时有多个会话；新码不顶掉其他会话、不在已有会话上换码；派单方只操作自己会话里自己的任务；关闭权限如上；紧急停止和总开关关闭作用于全部会话。`Permissions.cs` 的联调说明同步了这段，工具名单没变。

治理库没有加表、没有加列，版本仍是 4。

## 改了哪些文件

- `src/ZERO/Resources/zero_liantiao.py`
- `src/ZERO/Resources/server.py`
- `src/ZERO/Services/LiantiaoStore.cs`
- `src/ZERO/Services/Permissions.cs`
- `src/ZERO/LiantiaoWindow.xaml`
- `src/ZERO/LiantiaoWindow.xaml.cs`
- `src/ZERO/MainWindow.xaml.cs`
- `tests/python/test_liantiao_t2_session.py`
- `tests/python/test_liantiao_v3.py`
- `docs/liantiao/reports/V3C.md`

没有改 `tools/liantiao/run_grok_task.ps1`，没有改 `zero_schema.json`。

## 原有测试里改写的部分

- T2 `test_busy_while_active` 改名为 `test_second_coordination_keeps_the_first`：已有进行中的会话时再新建，得到另一个会话，第一张会话保持 `active`，新码未使用，拒收里没有 `SESSION_BUSY`。
- T2 `test_sources_bind_dispatcher`：三种连接来源各自绑定自己的新会话，不再挤在同一个会话上。无法识别的连接仍不消耗码。
- T2 未绑定调用方关会话的原因改为「未绑定的调用方不能关闭会话」（`CLOSE_UNBOUND`）。`assert_dispatcher` 仍用「非本会话派单方」。
- v3 `test_two_parties_cannot_cross_read`：第二个派单方用 `issue_code` 追加到同一会话，不再靠「新建协调流程」换码。同一会话内仍不能取对方的任务。

新增冒烟在 `tests/python/test_liantiao_v3.py`：`test_v3c_two_sessions_coexist`、`test_v3c_tasks_do_not_cross_sessions`、`test_v3c_close_permission`、`test_v3c_stop_and_switch_end_all`。

## 编译与冒烟

编译 0 错误。12 条警告都是 `App.xaml.cs` 里原有的 CS8604，这次没改那个文件。

`dotnet build .\src\ZERO\ZERO.csproj -c Debug -o %TEMP%\zlt_build_V3C -p:BaseIntermediateOutputPath=%TEMP%\zlt_obj_V3C\`

输出在 `%TEMP%\zlt_build_V3C`。没有让这个 exe 监听端口。

Python（假 grok，`ZVFIX_ENV_ROOT=%TEMP%\zlt_env_V3C`，`ZVFIX_PORT_START=18990`）：

`pytest tests/python/test_liantiao_t1_settings.py tests/python/test_liantiao_t2_session.py tests/python/test_liantiao_t3_dispatch.py tests/python/test_liantiao_t4_tools.py tests/python/test_liantiao_v3.py tests/python/test_liantiao_t6_clients.py`

结果：**41 passed**，14 条 `streamable_http_client` 弃用警告，用时 140.62 秒。

冒烟覆盖：两个协调流程先后绑定且都保持进行中，无 `SESSION_BUSY`，新码不作废旧码；会话 B 的派单方看不到也派不了、取不了会话 A 的任务；会话 B 的参与方、执行方、未绑定调用方关 A 被拒绝且拒收表有三条原因，A 的派单方能关 A，B 仍进行中、B 的排队任务仍是排队；紧急停止把两个会话都标为停止并中断任务，随后总开关关闭把另外两个会话都标为「联调已关闭」并中断任务，已经停止的会话保持停止。

没有打开窗口，没有截图，没有点设置页按钮。卡片列表、页头个数和「本码属于某会话」是代码路径，没有在离屏快照里看过。

## 怎么在本地试

1. 不要替换、不要重启正在运行的 `bin\Debug` ZERO。本次编译只在 `%TEMP%\zlt_build_V3C`。
2. 复跑冒烟：先设 `ZVFIX_ENV_ROOT=%TEMP%\zlt_env_V3C`、`ZVFIX_PORT_START=18990`，用 `%TEMP%\zlt_venv\Scripts\python.exe -m pytest` 跑上面那 6 个文件。
3. 等你自己换上这个版本之后：打开联调，打开总开关。设置里每点一次「新建协调流程」都是一个新会话。页面上只留最近这一张码和它的会话编号，10 分钟，切走就没了。点第二次之前先把码交给网页端，否则上一张码的明文不再显示，但那个待绑定会话还在，码在过期前仍然有效。会话页会同时列出多张进行中的卡片。关掉一张不影响其他张。紧急停止和关掉总开关会结束全部进行中的会话。
4. 网页端仍不能自己生成码。关闭只对已经绑定到该会话的派单方和本机界面放行。

## 自行假设

1. 设置页仍只在内存里保留最近一次协调码的明文，规则同 V3B。再点一次会换成新会话的码，上一张明文从界面消失，库里的哈希仍有效，直到用掉或过期。日志只写会话编号，不写码。
2. `issue_code`（Python）和 `TryIssueCode`（C#）仍可给一个尚未结束的指定会话追加一张码，但不作废任何未使用的码，也不新建会话。设置页按钮不调用它们。同一会话的第二个派单方要靠这个入口；「新建协调流程」永远是新会话。
3. 已绑定但还没放行（待确认、已拒绝）的派单方也可以关闭自己的会话。判断依据是 `liantiao_parties` 里有他的键，或会话行上的 `dispatcher_key` 就是他。
4. 执行方的识别：`type` / `source` / `role` 为 `executor`，或者显示名对得上该会话某条任务的执行方。对不上的普通客户端记为「未绑定的调用方」，同样拒绝。
5. 只有一张未使用协调码时，错误尝试仍累计 5 次后锁定这一张。多张未使用码并存时，错码不记到其中任何一张，避免一次猜错锁死别的会话。
6. `new_passcode` 只作废 `session_id` 为空的旧口令，不动已经绑到会话上的协调码。
7. 并行上限仍是全局的 `liantiao.max_parallel`，不是每个会话各算各的。
8. 页头和侧栏在两个及以上进行中会话时只显示个数，不挑一个会话编号。只有一个时，文案和以前一样。
9. 紧急停止和总开关同时生效时，巡检仍先记「紧急停止」。这是 V3A 的顺序，这次没改。

## 未完成与风险

- 没有在窗口里点「新建协调流程」、关闭确认框或紧急停止。这些按钮分别调用 `BeginCoordination`、`CloseSession` 和原来的 `GovernanceStore.EmergencyStop`。真正落终态的仍是 Python 巡检。
- 再点一次「新建协调流程」后，上一张码不再出现在界面上。用户没抄下来的话，对应的待绑定会话只能等过期，或由本机界面关闭。
- 同一会话加入第二个派单方没有设置页按钮。
- 用普通网页客户端身份来关会话的执行方，拒收原因是「未绑定的调用方不能关闭会话」，不是「执行方不能关闭会话」。请求仍然被拒绝并记入拒收表。
- 没有替换正在运行的 ZERO，所以当前桌面上的联调仍是旧行为，直到你自己切换。

STATUS: DONE
