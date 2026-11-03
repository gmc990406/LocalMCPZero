# 联调-V3B 汇报：界面改造

分支 `liantiao/V3B`，工作区 `%TEMP%\zlt_V3B`。范围是 `docs/liantiao/requirements_v3.md` §2.6，接口以 `docs/liantiao/reports/V3A.md` 为准。没有 push，没有占用 8766，没有替换或重启 `bin\Debug` 的 ZERO。

提交说明是 `联调-V3B: 界面改造`。报告和这次提交在同一个 commit 里，哈希以 `git rev-parse HEAD` 为准。

## 改了什么

会话页改成卡片列表。每张卡片有会话编号、状态、剩余时长、参与方（派单方 → 执行方）和任务计数。状态字按 V3A：`active` / 旧的 `checking` 显示「进行中」，`awaiting_bind`「待绑定」，`awaiting_confirm`「待确认」，`closed`「已关闭」，`expired`「已过期」。`stopped` 仍显示「已紧急停止」，`check_failed` 仍显示「自检未通过」，免得旧行没有状态。

探测结果打在参与方上：`push` 可推送，`manual` 需手动取，`pending` 探测中。`manual` 且尚未决定时，卡片写「需要你自己去取结果，或者让 AI 来查」，并给出「确认放行 / 拒绝」。按钮按参与方调用 `LiantiaoStore.RequestPartyDecision(sessionId, dispatcherKey, accept)`，只写意图。已经决定，或已经写下确认/拒绝意图时，不再显示按钮，只显示结果（已确认放行、已拒绝，或等待巡检）。点卡片切到任务看板并选出该会话，不弹窗。关闭会话仍用 v2 那句确认框。进行中的卡片保留「延长 30 分钟」。紧急停止是全局开关，放在卡片列表上方，仍走 `GovernanceStore.EmergencyStop`。

看板没选中会话时，任务表、详情和拒收列表都不显示，只留「请先在会话中选择一个会话」。选中后沿用 v2 看板：任务表、详情三段（网页端派了什么、Grok Build 在干什么、交回了什么）、拒收与越权。看板上的会话下拉还在，用来换会话。不再一进看板就自动选中当前会话，否则空态出不来。`fail_reason` / `fail_fix` 有值时出现在详情顶部，空的不显示。三段标题没改。

设置页去掉写死的派单方/执行方下拉。左边是已登记参与方（带探测结果），右边是「新建协调流程 / 协调码」、每个执行方的代理，以及注意事项。代理取值 `system` 跟随系统、`off` 不用代理、`custom` 自定义地址，经 `SetExecutorProxy` / `ExecutorProxy` 读写，默认 `system`。注意事项仍是「会自动使用本机的代理设置」，界面上没有 7890。协调码只留在本页内存里，大字加倒计时；切走、隐藏或过期就清掉。不写日志明文、不写库明文、不进截图。冒烟时没有点「新建协调流程」，格子是占位横线。

五项自检面板、「重新自检」和对应的界面绑定已删。侧栏「权限」下方的「联调」、侧栏状态行、看板三段和拒收列表保持原样。

## 和任务书措辞不一致的地方

按 V3A 汇报实现，不按任务书里的旧说法：

- 会话状态值是 `awaiting_bind`、`awaiting_confirm`、`active`、`closed`、`expired`（另保留旧的 `checking`、`check_failed`、`stopped` 以便读旧行）。
- 探测值是 `push` / `manual` / `pending`，不是单独一种「待用户确认」状态。待确认看会话状态 `awaiting_confirm`，按钮看参与方 `probe=manual` 且 `decision` 为空。
- 代理模式是 `system` / `off` / `custom`。
- 放行和拒绝只写 `confirm_requested` / `reject_requested`，由 Python `sweep` 落库并写审计。

## 改了哪些文件

- `src/ZERO/LiantiaoWindow.xaml`
- `src/ZERO/LiantiaoWindow.xaml.cs`
- `src/ZERO/Services/LiantiaoStore.cs`（`RecentParties`、`ExecutorProxies`；参与方多读出已有的 `confirm_requested` / `reject_requested`。`LiantiaoParty` 和 `LiantiaoExecutorProxy` 挪到命名空间，方便界面引用）
- `docs/liantiao/shots/v3_settings.png`
- `docs/liantiao/shots/v3_session.png`
- `docs/liantiao/shots/v3_board_empty.png`
- `docs/liantiao/shots/v3_board.png`
- `docs/liantiao/reports/V3B.md`

没有改 Python、`server.py`、权限表，也没有改 `tools/liantiao/run_grok_task.ps1`。

## 编译与冒烟

编译 0 错误。12 条警告都是 `App.xaml.cs` 里原有的 CS8604，这次没改那个文件。

`dotnet build .\src\ZERO\ZERO.csproj -c Debug -o %TEMP%\zlt_build_V3B -p:BaseIntermediateOutputPath=%TEMP%\zlt_obj_V3B\`

输出在 `%TEMP%\zlt_build_V3B`。没有让这个 exe 监听端口。

冒烟用 `--snapshot-main`，`ZERO_GOV_DB=%TEMP%\zlt_env_V3B\governance.db`。库里有两个会话：`LT-20261029-02` 为待确认，两对参与方（网页甲 → Grok Build，可推送；网页乙 → codex，需手动取、未决定），四条任务（执行中、排队、失败、完成）。失败任务带了原因和修复建议。另有一条已关闭会话，用来看「已关闭」卡片。窗口 1480×1120，离屏、不激活。

- `v3_settings.png`：已登记参与方和探测标记、代理（跟随系统 / 不用代理 / 自定义）、协调码未生成、注意事项没有 7890。
- `v3_session.png`：两张卡片、状态、剩余时长、任务计数、手动取提示和确认/拒绝、关闭会话。侧栏是「联调待确认…」。
- `v3_board_empty.png`：只有「请先在会话中选择一个会话」。
- `v3_board.png`：选中 `LT-20261029-02` 和 `T-0003`，详情有失败原因和修复建议，三段和拒收列表都在。

没有在快照里点「新建协调流程」，所以图上没有协调码。也没有点关闭确认框、确认放行或拒绝，避免弹窗抢焦点。这三处走的是原来的确认框和 `RequestPartyDecision`。

`%LOCALAPPDATA%\ZERO\settings.json` 的修改时间在冒烟前后没变。生产 `governance.db` 大小仍是 221184，修改时间在这期间变过；当时 `bin\Debug` 的 ZERO 一直开着，本次环境变量指向隔离库。8766 仍由原先进程占用。快照进程已经退出，没有留下 `%TEMP%\zlt_build_V3B\ZERO.exe`。

没有重跑 V3A 的 pytest。这次没有改 Python。

## 怎么在本地试

1. 不要替换、不要重启正在运行的 `bin\Debug` ZERO。本次编译只在 `%TEMP%\zlt_build_V3B`。
2. 看现成截图：`docs\liantiao\shots\v3_settings.png`、`v3_session.png`、`v3_board_empty.png`、`v3_board.png`。
3. 自己再截一张：先设 `ZERO_GOV_DB` 到一个隔离文件（不要指到 `%LOCALAPPDATA%\ZERO`），然后：

`%TEMP%\zlt_build_V3B\ZERO.exe --snapshot-main=某路径.png --page=liantiao --lt-tab=session --width=1480 --height=1120`

看板空态用 `--lt-tab=board`。要选中任务再加 `--lt-task=任务编号`。这个进程不占 8766。
4. 等你自己换上这个版本之后：打开联调。设置里点「新建协调流程」，协调码只在这一页上，10 分钟，切走就没了。会话卡片上对「需手动取」且还没决定的参与方点确认或拒绝，写的是意图，要等 Python 巡检才落审计。点卡片进该会话的任务看板。

## 自行假设

1. 会话表没有单独的名称列，卡片上的名称就是会话编号。
2. 「派单方 → 执行方」的派单方来自 `liantiao_parties`，执行方来自该派单方名下的任务。还没有任务时写「尚未派活」。同一派单方有多个执行方就多行。没有参与方行的旧会话，退回会话上的派单方/执行方字段。
3. 设置里的执行方代理，除了 `liantiao_executors` 和任务里出现过的名字，始终列出 `grok_build`，默认 `system`。派活不填执行方时后端用的就是它。
4. 点了确认或拒绝、巡检还没把 `decision` 写上时，按钮先换成「已请求放行/拒绝，等待巡检」。用的是表上已有的 `confirm_requested` / `reject_requested`，没有新接口。
5. 旧状态 `checking` 在卡片上显示「进行中」。`check_failed` 和 `stopped` 仍用各自的字，不并进「进行中」。
6. 紧急停止留在会话页顶部，不做到每张卡片上。延长只出现在还能延长的会话上。
7. 看板里的会话下拉保留，只是默认不选。点卡片或在下拉里改选，都会定住当前看板会话。

## 未完成与风险

- 离屏快照没有真的用鼠标点卡片、关闭确认框、确认放行和拒绝。点卡片和 `--lt-task` 走同一条看板选中路径。关闭文案与 v2 相同。确认/拒绝只调用 `RequestPartyDecision`。
- 待绑定、已过期、探测中这几种字已经接上样式，这四张图里没有单独造数据去展示。
- 本机若已有系统代理，新执行方默认跟随系统。这是 V3A 的行为，界面只是把模式暴露出来。
- 没有替换正在运行的 ZERO，所以当前桌面上的联调仍是旧界面，直到你自己切换。

STATUS: DONE
