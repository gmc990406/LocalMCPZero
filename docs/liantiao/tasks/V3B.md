# 联调-V3B-界面改造

> 预估：50 分钟 · 依赖：V3A（须已合入 feature/liantiao）· worktree `%TEMP%\zlt_V3B` · 分支 `liantiao/V3B`（从已合并 V3A 后的 feature/liantiao 建）· 隔离测试端口起点 18970
> 需求：`docs\liantiao\requirements_v3.md` §2.6；后端接口见 `docs\liantiao\reports\V3A.md`；v2 界面基准 `docs\liantiao\prototype.html`、`docs\liantiao\shots\`；共用约定见 `docs\liantiao\tasks\T4.md` 末尾，与本书冲突时以本书为准。

## 工作区
- `--cwd` 已是 `%TEMP%\zlt_V3B`，不要再建 worktree，不切换主仓库检出。
- 编译只输出到 `%TEMP%\zlt_build_V3B`，obj 用 `%TEMP%\zlt_obj_V3B`：
  `dotnet build .\src\ZERO\ZERO.csproj -c Debug -o $env:TEMP\zlt_build_V3B -p:BaseIntermediateOutputPath=$env:TEMP\zlt_obj_V3B\`
- 不要让编译出来的 ZERO 占用 8766 端口或读写生产库；截图自测只用 `--snapshot-main` + 隔离 `ZERO_GOV_DB`（放在 `%TEMP%\zlt_env_V3B`）。

## 要做（§2.6）
1. **「会话」标签页 → 会话卡片列表**：每张卡片显示会话编号/名称、状态（进行中/已关闭/已过期）、剩余时长、参与方（派单方 → 执行方，带「可推送/需手动取」标记）、任务数与各状态计数；卡片上有「关闭会话」按钮（沿用 v2 确认框）。
   - 若 V3A 提供了「需手动取，待用户确认」状态：卡片上显示提示「需要你自己去取结果，或者让 AI 来查」及「确认放行 / 拒绝」按钮（写库意图，由 Python sweep 执行并写审计）。
2. **点卡片 → 切到「任务看板」标签页**并显示该会话任务；看板沿用 v2 设计，**不弹窗**。
3. **看板未选中会话**时什么都不显示，只放一句提示：「请先在会话中选择一个会话」。
4. **「设置」标签页**：去掉写死的派单方/执行方下拉框，改成已登记参与方列表；加代理模式设置（每执行方：跟随系统 / 不用代理 / 自定义 + 地址，默认跟随系统）；门禁口令区域改成「新建协调流程 / 协调码」（生成后只在界面上显示给用户看，倒计时 10 分钟，不写日志）。注意事项文案为「会自动使用本机的代理设置」，不再出现 7890。
5. 去掉界面里 v2 五项自检相关展示（自检进度、重新自检按钮等）；派活时检查失败的原因/修复显示在任务卡详情里。
6. **保持 v2 不变**：侧栏位置（「权限」下方「联调」）、看板详情三段内容、拒收与越权列表、侧栏状态行。

## 进度反馈
- 开工 `task_create(title="联调-V3B-界面改造", plan=…)`；阶段变化 `task_update`；结束 `task_complete`。

## 验收（轻量）
- `dotnet build` 0 错误。
- 冒烟：用 `--snapshot-main` + 隔离 `ZERO_GOV_DB`（预先写入一个带两对参与方、若干任务的会话），截图看会话卡片、设置、看板（选中/未选中）三处，截图放 `docs\liantiao\shots\v3_*.png`。
- 汇报 `docs\liantiao\reports\V3B.md`：改了什么、改了哪些文件、commit、编译与冒烟结果、**怎么在本地试**、未完成项与风险；**最后一行**严格为 `STATUS: DONE`、`STATUS: FAILED` 或 `STATUS: BLOCKED`。拿不准的写进汇报标 BLOCKED；做了假设单列「自行假设」。
- 本地提交：`git add -A; git commit -m "联调-V3B: 界面改造"`。**不 push。**

## 红线（逐字遵守）
不 push；不结束、不覆盖、不重启正在运行的 bin\Debug ZERO，也不碰它的端口；不碰 HOUSE 和 LocalMCP\doc；不碰 PowerShell PID 63508；不碰执行线半成品和 feature/exec-lane、%TEMP%\zlane；不碰 %LOCALAPPDATA%\ZERO 的生产数据；不抢焦点；不结束其他 grok.exe；不打印也不写入任何口令、协调码或密钥。

## 完成定义
- 编译 0 错误、截图冒烟完成；
- 本地提交到 `liantiao/V3B`（不 push）；
- `docs\liantiao\reports\V3B.md` 最后一行是 STATUS；
- task_complete 已带 commit 与冒烟结果。
