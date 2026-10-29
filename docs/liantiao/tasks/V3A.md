# 联调-V3A-后端改造

> 预估：70 分钟 · 依赖：v2（T1–T7，已在 feature/liantiao 的 87a4f1a）· worktree `%TEMP%\zlt_V3A` · 分支 `liantiao/V3A` · 隔离测试端口起点 18950
> 需求：`docs\liantiao\requirements_v3.md` §2.1–2.5、§2.7（**不含界面 §2.6**，界面由 V3B 做）；v2 基线需求 `docs\liantiao\requirements.md`；v2 共用约定见 `docs\liantiao\tasks\T4.md` 末尾「共用约定」（模块、存储、跨进程、拒收、权限、测试方式），本任务沿用，与本书冲突时以本书为准。

## 目标
在 v2 代码上把联调后端改成：协调码绑定会话、接收能力探测、多参与方、派活时检查、代理自动获取，并同步 MCP 工具说明。没提到的保持 v2 不变。

## 工作区
- 你被包装脚本启动时 `--cwd` 已是 `%TEMP%\zlt_V3A`（分支 `liantiao/V3A`，从 feature/liantiao 建好），不要再建 worktree，不要切换主仓库检出。
- 编译只输出到 `%TEMP%\zlt_build_V3A`，obj 用 `%TEMP%\zlt_obj_V3A`：
  `dotnet build .\src\ZERO\ZERO.csproj -c Debug -o $env:TEMP\zlt_build_V3A -p:BaseIntermediateOutputPath=$env:TEMP\zlt_obj_V3A\`
  不要运行编译出来的 ZERO.exe。
- Python 测试：`$env:ZVFIX_ENV_ROOT="$env:TEMP\zlt_env_V3A"; $env:ZVFIX_PORT_START=18950`，虚拟环境 `%TEMP%\zlt_venv`（不存在时按 T4.md 共用约定创建）。涉及 Grok Build 的测试一律用假 grok，不真跑、不花钱。

## 要做
1. **协调码取代门禁口令（§2.1）**
   - 新建协调流程 = 新建会话并生成协调码；协调码一次性、限时 10 分钟（沿用 `liantiao.passcode_minutes`），用过即作废；只存加盐哈希，不存明文。
   - 网页端报出协调码后绑定到**会话**（不是单任务）；绑定后同一会话可连续派多个任务，不用每次报码。
   - 总开关、会话时长、紧急停止、手动关闭规则沿用 v2。
   - 表结构变化在 `zero_schema.json` 的 `governance.steps` 追加新步骤（v4…），不改已有 v3 步骤；C#（SchemaMigrator/LiantiaoStore）与 Python 两侧同步。旧口令表可保留不用。
2. **接收能力探测（§2.2）**
   - 绑定时网页端提供回调地址；ZERO 向回调地址发一条带随机编号（nonce）的测试消息，对方必须通过 MCP 原样回传该编号才算「可推送」。不能只凭对方自称。
   - 可推送：直接放行；任务结束时 ZERO 主动向回调地址推送完成通知。
   - 不可推送 / 编号不符 / 超时：MCP 返回与界面数据里提示「需要你自己去取结果，或者让 AI 来查」；**用户确认后才放行**，用户拒绝则不放行；确认/拒绝写入审计（`zero_ui._audit`）。用户确认的意图按 v2 跨进程约定由 C# 写库、Python `sweep` 执行（界面按钮由 V3B 做，你提供库字段/状态与 Python 处理）。
   - 参与方记录上保存探测结果：`push`（可推送）/ `manual`（需手动取）/ 待探测。
3. **多参与方（§2.3）**
   - 一个会话可登记多对「派单方 → 执行方」。不写死名单：派单方按 MCP 客户端上报信息（clientInfo name/version、连接标识、`x-zero-conversation-id` 等，参照 `zero_clients.py`）识别并登记；执行方按派活时指定的执行方登记。
   - 第一期能真正启动的执行方仍只有 Grok Build，但结构（表/接口）可登记任意参与方；对不支持的执行方派活 → 该任务失败并写原因。
   - 去掉 `liantiao.dispatcher` / `liantiao.executor` 的写死下拉依赖（策略键可保留兼容，但不再作为限制）。
   - 防串细到每一对：任务属于会话 + 具体派单方→执行方对；只有派活的派单方能取结果；执行方交回必须带任务编号 + 会话编号；不符一律拒收并记录（沿用 `LT.reject`）。
4. **去掉放行前五项自检（§2.4）**
   - 删掉 v2 的会话开启自检流程与自检任务（`is_selfcheck` 相关放行逻辑）；会话绑定（+ 探测/用户确认）后即可派活。
   - 改为**派活时检查**执行方：找不到程序、未登录（凭据文件）、网络不通等 → 该任务直接 `failed`，任务卡写明原因与修复办法，不影响同会话其他任务。
5. **代理自动获取（§2.5）**
   - 启动本地 agent 时：先读 Windows 系统代理（WinINET 注册表 `HKCU\Software\Microsoft\Windows\CurrentVersion\Internet Settings` 的 ProxyEnable/ProxyServer，处理 `http=…;https=…` 形式），再读 `HTTPS_PROXY`/`HTTP_PROXY` 环境变量；都没有就直连，不报错。
   - 每个执行方可设 跟随系统 / 不用代理 / 自定义（自定义带地址），默认跟随系统；存治理库（策略或参与方表，二选一，写清楚）。
   - 删掉写死 `http://127.0.0.1:7890` 的默认值与「代理 127.0.0.1:7890 必须可用」类注意事项文案，改成「会自动使用本机的代理设置」（界面文案若在 C# 资源里也一并改文字，不改布局）。
   - **不要改** `tools\liantiao\run_grok_task.ps1`（总指挥正在用它启动你）。
6. **MCP 工具说明与规则（§2.7）**
   - 调整工具：如 `liantiao_open(passcode)` 改为绑定协调码（例如 `liantiao_bind(code, callback_url)`）、新增探测回传（例如 `liantiao_probe_ack(session_id, nonce)`）、用户确认放行；dispatch 增加执行方参数；去掉自检相关说明。名称自定，但要在汇报里列清楚，并同步 `server.py` 的 `PERM_TOOLS`、`Permissions.cs`、`_PARALLEL_KIND`、历史脱敏键（协调码参数必须脱敏）。
   - 工具说明写入规则：联调默认禁止；必须由用户在对话里亲口说出协调码才能绑定会话，AI 不得猜测、复用协调码，也不得从别处获取；绑定后先做接收能力探测，能接收就放行，不能接收就提示用户、用户确认后才放行；不在会话内的请求不得派活、不得取结果。
   - 新建协调流程（生成协调码）只能由本机用户在 ZERO 界面/本地操作触发，不提供给网页端自取协调码的途径。

## 进度反馈
- 开工 `task_create(title="联调-V3A-后端改造", plan=…)`；阶段变化 `task_update`；结束 `task_complete`（带 commit 与测试摘要；失败 `failed=true`）。

## 验收（轻量）
- `dotnet build` 0 错误（命令见上）。
- Python 冒烟：新建/改 `tests\python\test_liantiao_v3*.py`，至少覆盖：生成协调码→绑定会话→码再用失败；探测成功（回传正确编号→可推送）与失败（需手动取→未确认不能派活→确认后可派活，审计有记录）；同会话两对参与方互不能取对方结果；执行方不可用时任务失败带原因且不影响其他任务；代理解析（系统代理/环境变量/直连三种）。原有 v2 测试中与自检/口令相关而失效的，改成 v3 行为或删掉并在汇报说明。
- 汇报 `docs\liantiao\reports\V3A.md`：改了什么、改了哪些文件、新 MCP 工具清单与参数、表/策略变化、commit、编译与测试结果、**怎么在本地试**、未完成项与风险；**最后一行**严格为 `STATUS: DONE`、`STATUS: FAILED` 或 `STATUS: BLOCKED`。拿不准需要用户决定的事写进汇报并标 BLOCKED，不要自行假设；若做了假设，在汇报里单列「自行假设」。
- 本地提交：`git add -A; git commit -m "联调-V3A: 后端改造"`。**不 push。**
- 口令/协调码明文不得进日志、汇报、仓库、测试输出。

## 风险与提示
- V3B（界面）会在你合并后改 `MainWindow.*`/`Liantiao*` 界面；你只在 C# 侧改存储/模型（如 `LiantiaoStore.cs`）和必要的文案，不重做布局。若必须改界面才能编译通过，做最小改动并在汇报说明。
- `liantiao_wait` 仍须在 MCP 超时前返回（上限 100 秒）。
- 推送回调用 Python 标准库或已有依赖，超时短（≤10 秒），失败不拖垮服务。

## 红线（逐字遵守）
不 push；不结束、不覆盖、不重启正在运行的 bin\Debug ZERO，也不碰它的端口；不碰 HOUSE 和 LocalMCP\doc；不碰 PowerShell PID 63508；不碰执行线半成品和 feature/exec-lane、%TEMP%\zlane；不碰 %LOCALAPPDATA%\ZERO 的生产数据；不抢焦点；不结束其他 grok.exe；不打印也不写入任何口令、协调码或密钥。

## 完成定义
- 编译 0 错误、冒烟测试通过；
- 本地提交到 `liantiao/V3A`（不 push）；
- `docs\liantiao\reports\V3A.md` 已写好且最后一行是 STATUS；
- task_complete 已带 commit 与测试输出作为证据。
