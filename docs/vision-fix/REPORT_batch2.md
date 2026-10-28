# 第二批（P1）第一段报告：阶段 3–5

分支 `feature/vision-fix`（工作树 `%TEMP%\zvfix`），只做了本地提交，没有推送。所有测试都在隔离环境中运行：
- 环境目录 `%TEMP%\zvfix_a_env`，端口从 18767 起
- 构建输出 `%TEMP%\zvfix_build_b`
- 治理库用 `ZERO_GOV_DB` 指向隔离副本

运行中的 ZERO 35740、MCP 31616 和 cloudflared 都没有碰。窗口截图只用了离屏快照（`--snapshot-vision`，位置 Left=-4000，不激活窗口，也不占任务栏）。

## 1. 提交

| 阶段 | 提交 | 内容 |
|---|---|---|
| 3 | adf6f85 | 视觉会话状态机（13 态）、心跳与租约分离、带证据的显式完成、事件审计（reason/trigger/source/actor + revision）、新鲜度 30 s/120 s、迁移 1→2（备份 + integrity_check，不 DROP）、功能开关；用例 T017–T021、X2 |
| A2 | 20ecb3c | GovernanceWindow 视觉提示文案更正（:408） |
| 4 | 156b53c | UiaProvider 后台原生消息执行（不抢焦点）；Web GIS Leaflet 夹具；用例 T006–T008、T022–T028 |
| 5a | e3633be | VisualSessionStore（只读加载 + 带 revision 校验的暂停/恢复/取消）、VisionNotifier（聚合去重） |
| 5b | ad1c1df | VisualTasksPanel + VisionWindow 改版（「AI 视觉任务」分区置顶） |
| 5c | 3235404 | MainWindow 接入通知；用 VisionNotifier 取代 `_knownVisionPids` |
| 5d | e26f1ad | App 命令行入口（`--snapshot-vision` 扩展、`--vision-ctl`、`--selftest-vision-notifier`）；test_stage5_panel.py |
| 回归 | 见 §6 | T015 测试时序与断言修正（s2util.py、test_stage2_cancel.py） |

各阶段改动的文件：
- **阶段 3**：`server.py`、`zero_gov.py`、`zero_schema.json`、`zero_visual.py`、`EnvironmentSetup.cs`、`SchemaMigrator.cs`、`ZERO.csproj`；测试文件 `zvfix_env.py`、`s3util.py`、`win_fixture.py`、`test_stage3_visual.py`、`test_stage3_migration.py`、`test_addendum_x2.py`。
  - 说明：zero_visual.py 的 `beat()`/`runtime_health()` 心跳，以及 `visual_finish` 中 VERIFICATION_FAILED 的判定顺序调整，也随阶段 3 一起提交了。
- **阶段 4**：`Services/UiaProvider.cs`、`tests/fixtures/*`（webgis）、`test_stage4_uia.py`、`test_stage4_webgis.py`。
- **阶段 5**：`Services/VisualSessionStore.cs`、`Services/VisionNotifier.cs`、`VisualTasksPanel.xaml(.cs)`、`VisionWindow.xaml(.cs)`、`MainWindow.xaml.cs`、`App.xaml.cs`、`tests/python/test_stage5_panel.py`。

## 2. 关于阶段 4 的如实说明

阶段 4 的大部分能力在产品里已经有了：快照与差异、后台 UIA、CDP Web GIS、最小化时返回 CAPTURE_UNAVAILABLE / WAITING_FOR_FOREGROUND、重试上限、有副作用的动作不重放。这一阶段新增的主要是夹具（Win32 测试窗口、Leaflet 页面）和用例。

产品代码只改了一处，即 **UiaProvider 的焦点修复**。原来对 Win32 Button 调用 UIA `InvokePattern.Invoke` 时，会把目标窗口切到前台（T007/T022 曾因此失败）。现在的做法：
- 目标窗口不在前台时：
  - 标准按钮（BS_PUSHBUTTON / DEFPUSHBUTTON）改为向父窗口发送 `WM_COMMAND`；
  - 非只读、非密码的 Edit 改用 `WM_SETTEXT`。
  - 两者都通过 `SendMessageTimeout(SMTO_ABORTIFHUNG, 5 s)` 发送，超时返回 TARGET_HUNG。
- 其他控件仍走 UIA。
- 返回结果新增 `method`（`native_message` / `uia`）和 `foreground_changed` 两个字段。

## 3. 用例结果（证据都在 `tests/artifacts/`，该目录已被 gitignore，不提交）

| 用例 | 结果 | 证据 |
|---|---|---|
| T017–T021 | PASS | t017_start.json、t018_timeline.json / t018_observe.png、t019_verification_failed.json、t020_disconnect.json、t021_restart.json |
| X2（过期 / 宽限期） | PASS | x2_expiry.json、x2_grace_expired.json |
| 迁移 1→2（合成库 / 真实库副本 / 失败回滚） | PASS | stage3_migration_*.json（见 §4） |
| T006 | PASS | t006_helper_hang.json |
| T007 / T025（最小化时只用 UIA） | PASS | t007_t025_minimized.json |
| T008（无效目标返回稳定错误码） | PASS | t008_invalid.json |
| T022（后台 invoke 不抢焦点） | PASS | t022_background.json：`foreground_unchanged=true`；物理按键在后台时返回 WAITING_FOR_FOREGROUND，会话进入 waiting_user |
| T023（移动 / 平移 / 最小化后坐标失效） | PASS | t023_*.json |
| T024（窗口重开后句柄不复用） | PASS | t024_reopen.json |
| T026（Web GIS canvas 真实输入） | PASS | t026_webgis.json、t026_webgis_final.png |
| T027（UIA 重试上限→等待用户；浏览器崩溃后视觉恢复） | PASS | t027_uia_retry_cap.json、t027_browser_crash.json |
| T028（紧急停止） | PASS | t028_emergency_stop.json |
| T039（面板状态 / revision 与数据库一致） | PASS | stage5_t039*.json/png |
| T040（暂停 / 恢复 / 取消；旧 revision 返回 REVISION_CONFLICT；其他会话不受影响） | PASS | stage5_t040*.json/png、stage5_ctl_*.json |
| T041（3000 会话 + 2000 事件下异步加载与虚拟化） | PASS | stage5_t041.json：list_items 500（「全部」页上限 500），已实现行 10，时间线已实现 8；最长 UI 阻塞 37.2 ms，20 次切换中调度最大间隔 47 ms |
| T042（托盘通知聚合去重、点击跳转会话） | PASS | stage5_t042_notifier.json（14 个自测项全部通过）、stage5_t042_click.json/png |
| T045（失联 / 服务停止时绝不显示为已完成） | PASS | stage5_t045_lost.*：显示疑似失联、最后活动、当前状态未知；stage5_t045_down.*：所有未结束会话显示「未知 / 等待重接」并带「上次已知」，顶部统计显示「MCP 未知 / 等待重接」 |
| T029–T038、T043、T044 | NOT_RUN | 属于阶段 6–7 |

## 4. 迁移证据（stage3_migration_live_copy.json，对生产库的副本执行）

- 备份文件为 `governance.db.bak-v1`，备份的 integrity_check 结果为 ok。迁移后 user_version 从 1 变为 2，quick_check 结果为 ok。
- 原有 9 张表的行数前后完全一致：tasks 16、events 55、settings 5、grants 1、ui_actions 110、scan_runs 8。新增了 3 张表：visual_sessions、visual_events、visual_observations。迁移不包含任何 DROP。
- 失败回滚用例（stage3_migration_rollback.json）：迁移中途失败后，user_version 仍为 1，表和行数都没变。

## 5. 面板截图

截图通过离屏快照生成，不抢焦点，使用隔离库：
- `tests/artifacts/stage5_vision_1280.png`：size-m 档，页面宽 988
- `tests/artifacts/stage5_vision_1500.png`：size-l 档，页面宽 1180

另外，T039–T045 每个状态也各有一张截图（`stage5_t0xx*.png`）。截图窗口以外的区域是透明的，这是快照方式造成的，不是界面问题。

## 6. 回归

完整回归 `pytest tests/python` 的结果是 63 passed、1 failed（regression_batch2_leg1.txt）。失败的是 **T015(a)**，原因是测试断言写得太严，不是产品退化：
- 隧道在 `Start-Sleep 4` 期间断开时，服务端检测到断开的时机存在竞争：
  - 如果命令已经跑完，结果文案是「工具已执行完毕但不计为完成」；
  - 如果命令还没跑完，就走 X3 引入的取消路径，提前结束整个命令树，结果为 `tool_outcome=stopped_early`，文案是「未执行完毕」。
- 两种情况都满足 ok=0、CLIENT_DISCONNECTED、没有任何 ok=1 记录，所以都不算完成。
- 处理：断言改为两种文案都接受，产品代码没动。

### 6.1 T015 复跑

只放宽断言后，单独复跑仍然失败了 3/3，但失败原因不同：客户端拿到了成功结果。原因是测试本身的时序问题：
- 测试在调用发出 1.5 s 后切断隧道。
- 如果客户端初始化较慢，切断发生在 tools/call 发出之前，这个调用就会走一条新连接，于是正常完成。

修正方法：
- FakeTunnel 在转发 tools/call 请求时置位 `call_seen`；
- `_drop_during` 等到 `call_seen` 置位后再过 1.0 s 才切断。

修正后单独连跑 3 次 test_stage2_cancel.py，结果都是 2 passed（stage2_cancel_rerun1–3.txt）。t015_tunnel_drop.json 中：
- `CLIENT_DISCONNECTED`，`tool_outcome=stopped_early`；
- 客户端收到的是 ExceptionGroup（断开），而不是成功结果；
- ui_wait 在断开 2.1 s 后停止。

结论：除 T015 外的 63 项都通过；T015 修正后单独运行通过。完整回归在 T015 修正后没有再跑一遍，阶段 7 会重跑。

## 7. 待确认问题 / 阻塞

1. **保留期默认值「待用户确认」**。当前 zero_schema.json 中的值：
   - `visual.retention.abandoned_hours=24`：疑似失联、等待用户、暂停状态超过 24 小时会标记为「已超时/疑似遗弃」；
   - `visual.retention.screenshot_days=7`；
   - `visual.retention.screenshot_max_mb=1024`；
   - 事件和会话记录不自动删除。
2. 原生消息路径只覆盖标准 Win32 Button 和 Edit。其他控件在后台时仍走 UIA：
   - 某些 UIA 提供程序在 Invoke 时会自行激活窗口。返回结果中的 `foreground_changed` 会如实标出这种情况，T022 用 Win32 夹具覆盖了这一点。
   - 是否要把 `foreground_changed=true` 当作失败（会话转入 waiting_user），请确认。
3. T041 中「全部（24 小时）」页最多显示 500 条，更早的记录要通过筛选或诊断查看。这个上限是否合适，请在 UI 评审时一并确认。
4. 调试 T022 时，诊断脚本在修复前有一次把隔离夹具窗口切到了前台（UIA 原有行为）。该夹具窗口由测试创建，并已关闭；修复后的全部运行中，前台窗口都没有变化。

## 8. 阶段 6–7 计划

- **阶段 6**：
  - server.py `_base_instructions`（约第 2118 / 2150 行）：补充视觉会话的使用约定。必须先 visual_start，用 observe/step/verify 推进，只能用带证据的 visual_finish 结束；遇到 waiting_user 时应询问用户，不能重放有副作用的动作。
  - 统一各错误返回中的 `next_actions`，覆盖 T043、T044。
  - 更正 Permissions.cs:32 的文案。
- **阶段 7**：
  - 运行 T029–T038。
  - 30 分钟连续运行，检查内存、句柄、线程和数据库增长。
  - 过载测试：多会话加 helper 挂起。
  - Debug 和 Release 两种构建（输出到 %TEMP%）。
  - 迁移复验（再取一份真实库副本）。
  - 产出 RESULT.md，整理全部用例的 PASS/FAIL 和证据。
