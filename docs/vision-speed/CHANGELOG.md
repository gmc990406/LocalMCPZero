# ZERO 视觉工作台提速 · 变更说明（feature/vision-speed）

需求：`zero_vision_speed_requirements_20261125_v1.md`（v1 定稿，BR-1～26、AC-1～27）。分三步提交：P0 计时基线 → P1 低风险提速 → P2 `visual_batch`。

## 限速口径（务必先读）

- **单步 visual_step 仍受 ui.max_actions_per_min（默认每分钟 30 次）限制**，与 `ui_action` / `browser_action` 共用这个旧键；旧键默认值不变。
- **多步操作优先使用 visual_batch**：一次最多 10 步、每步带 expected、失败即停。`visual_batch` 按步计数，不受旧键限制，走两个新键：
  - `ui.max_side_effect_actions_per_min`（默认 120）：batch 中有副作用的步骤；
  - `ui.max_observe_per_min`（默认 0 = 不限）：`visual_observe` 和 batch 中无副作用的步骤（scroll_into_view / scroll / wait / expand / collapse / canvas_wheel）。
- batch 执行前一次性预占整批额度，不足时整批拒绝：`RATE_LIMITED`，带 `retry_after_s`（所有 `RATE_LIMITED` 都新增 `retry_after_s`；原有 `retry_after` 字段语义不变）。
- 截图仍受 `ui.max_captures_per_min`（默认 40）；失败后自动补图被截图限速时只返回 `capture.code="RATE_LIMITED"`，不让调用失败。

## 默认值调整（BR-3 清单）

| 项 | 改前 | 改后 | 恢复旧行为 |
|---|---|---|---|
| `visual_observe.include` | `status,tree,screenshot` | `status,tree`（验证失败后 / 控件树读不到时自动补图，`auto_capture_reason`） | 显式传 `include="status,tree,screenshot"` |
| `visual_observe.tree_format` | （只有完整树） | `compact`：可交互节点 + 祖先骨架 | `tree_format="full"` |
| `visual_observe.max_items` | 200 | 80 | `max_items=200` |
| 截图宽度 | 1280 | `screenshot_width=1024` | `screenshot_width=1280` |
| PNG 压缩级别（视觉会话） | zlib 6 | zlib 1 | — |
| `visual_step.after_state` | — | `summary`（动作后摘要，通常不必再 observe） | `after_state="none"` |
| 验证轮询 | 固定 250ms | 立即检查 + 退避 50→250ms | — |
| Helper `act` 动作后固定等待 | 150ms | 0（立即刷新元素状态） | — |
| Helper `wait` 轮询 | 固定 250ms | 退避 30→250ms，并检查停止标志文件 | — |
| 网页 click/press 后固定等待 | 300ms | 无导航时立即返回；有导航时等 readyState（退避） | — |
| 画布动作后等待 | 250ms | 50ms | — |
| 物理点击间隔 | 30ms + 每次 60ms | 10ms | — |
| 物理键入 | 每字符 5ms | 每 64 字符一次 SendInput | — |
| `metadata_json.steps` 保留 | 50 | 60 | — |

## 新增 / 变化

- **`timings_ms`（P0）**：`visual_observe`、`visual_step`、`visual_batch` 返回分段耗时（§6.4 全部字段 + `action`），同一份计时写进 `visual_events.detail_json` / `visual_observations.detail_json`。计时截至最后一次落库事务之前；`counters.db_write_tx` 已把这次事务计入。`helper_internal` 是 Helper 进程内耗时（`helper_roundtrip` 的一部分，只作参考）。
- **`visual_observe`**：新增 `tree_format`、`tree_depth`、`diff_since`（上次 observation_id 或 `auto`；基准超过 60 秒、窗口变化或服务重启后回落为完整精简树，`diff.fallback=true`）、`screenshot_width`、`region="x,y,w,h"`、`region_element`、`image_format=png|jpeg`（JPEG 质量 85）。返回新增 `tree_format`、`diff`、`diff_fallback`、`auto_capture_reason`、`timings_ms`。
- **`visual_step`**：新增 `after_state`（`summary` / `none`）、`side_effect`（`auto` / `none` / `reversible` / `irreversible`）。成功路径 2 个写事务（开始：acting + 窗口锁；结束：解锁 + 审计 + 验证/最终状态 + after_state 观察记录）。验证失败自动补图（`capture.reason="verify_failed"`）。
- **`visual_batch`（P2）**：见工具说明。逐步前置校验（紧急停止直读、会话状态、窗口身份/几何），失败即停，`not_executed` 列出未执行步骤；有副作用步骤绝不自动重放；`batch_id` 幂等；`irreversible` 只能放最后一步（`IRREVERSIBLE_NOT_LAST`）；缺 expected 的有副作用步骤整批拒绝（`EXPECTED_REQUIRED`）；整批默认超时 60 秒、上限 120 秒，每步默认 5 秒。写事务：批开始 1 次 + 每步 1 次 + 批结束 1 次。
- **紧急停止 1 秒内生效**：Python 侧绕过 2 秒策略缓存直读 `ui.stop`（节流 100ms），并检查停止标志文件 `ZERO-Data/runtime/ui_stop.flag`；WPF 紧急停止按钮先写标志文件再写库，解除时先写库再删文件；Helper 的 `wait` / `batch` 每轮检查该文件，进行中的条件等待立即结束；已发出的单个 UIA 调用不强行中断，会话转 `paused`。
- **Helper（C#）**：新命令 `capture`（裁剪 / 缩放 / PNG·JPEG 编码写文件）、`batch`（动作 + 条件等待在 Helper 内连续执行，子步前检查停止标志与窗口身份）；`tree` 支持 `format="compact"`；`act` 可返回 `fingerprint`（轻量树指纹 + 焦点，用于 `after_state.tree_changed`）；每个响应带 `helper_ms`。
- **Helper 预热**：服务启动后后台 ping 第一个 Helper（`MCP_HELPER_WARM=0` 关闭）。
- **治理中心**：策略页 `ui.max_actions_per_min` 说明改为「作用于 ui_action / browser_action / 单步 visual_step」，新增两个分级限速键。

## 部署注意

- 需要同时更新 ZERO.exe（Helper 新命令、紧急停止标志文件）和 Resources 下的 Python 脚本；只更新 Python 时 batch 会自动退回逐个 `act` + Python 侧验证，`capture` 退回 Python 截图。
- 用户治理库里若已保存过 `ui.max_actions_per_min`，其值保持不变；两个新键首次使用默认值。

---

# 第二轮提速（R2，feature/vision-speed）

需求：`zero_vision_speed_r2_requirements_20261130_v1.md`（v1，BR-1～24、AC-1～32）。目标：费用核算任务全程 ≤ 8 次模型调用、墙钟 ≤ 120 秒，不超时、不 RETRY_EXHAUSTED、不进入 waiting_user、不抢前台，报告真实落盘。

## 限速与上限口径更新

- `visual_batch` 步数上限不再是固定 10：**只读批最多 30 步、含副作用的批最多 20 步**，由治理策略 `visual.batch_max_steps_readonly`（默认 30）和 `visual.batch_max_steps_side_effect`（默认 20）配置；超限返回 `BAD_ARGUMENT`，带 `limit_key` / `limit`。
- `ui.max_actions_per_min`（默认 30，作用于 ui_action / browser_action / 单步 visual_step）语义不变；两个分级键（`ui.max_side_effect_actions_per_min` 120、`ui.max_observe_per_min` 0=不限）不变。

## 新增 / 变化

| 编号 | 内容 |
|---|---|
| F1 读取链 | 读控件文字依次尝试 ValuePattern → TextPattern → WM_GETTEXT（非编辑类控件读 Name），结果带 `read_via`；整条链读不出返回 `READ_UNSUPPORTED`。 |
| F2 快速失败 | 不支持的模式 / 读取在 300 ms 内返回错误码 + `suggestion`，不再等满条件超时。 |
| F3 白名单 | `PATTERN_UNSUPPORTED` / `READ_UNSUPPORTED` / `READ_ONLY` / `BACKGROUND_UNSUPPORTED` 是确定性错误：不重试、不累加 `retry_count`、不转 waiting_user、不补图；返回 `suggestion`、`resume_from_step`、`duplicate_report`（同一步重复提交时提示）。真正的超时（元素找不到 / 条件不满足）仍按原规则计重试。 |
| F4 换行 | `set_value` 把字面 `\n`、`\\n`（双重转义）、`\r\n` 统一成控件需要的 CRLF，已是 CRLF 不翻倍；`newline=crlf|lf|cr`；`raw=true` 一字不改；返回 `newline_applied`、`written_length`、首尾预览。 |
| F5 预热 | 服务启动时同步 ping Helper（原来是后台线程），`visual_start` 返回 `helper_warmed` / `helper_warm_ms`。 |
| F6 launch | `visual_start(launch={command, args, cwd, timeout})` 或批内 `launch` 动作：独立于 run_command 作业树启动并绑定主窗口，不抢前台。notepad / calc 可只写名字（经典记事本、UWP 计算器会采用实际窗口）；其它程序必须绝对路径并写审计；禁止系统安全进程（lsass / winlogon / csrss / services / smss / wininit …）和 ZERO 自身；子进程环境剥离 `MCP_` / `ZERO_` 变量。生命周期：完成 / 失败保留窗口；取消、紧急停止时只结束本会话直接启动的进程；`launched` 列表进入会话状态。 |
| F7 save_text / save_as | 服务端读回控件文字并直接写盘、读回校验（`verified`、`bytes_written`、`char_length`、`read_via`）。默认目录 `ZERO-Data\output\visual\<会话>\`；`path` 必须在允许范围内（该目录、本包「测试输出」、`visual.save_roots`）；禁止 ZERO-Data 其它位置、`%LOCALAPPDATA%\ZERO`、Windows 目录、含 `.git` 的源码目录和 `..` 逃逸（`PATH_NOT_ALLOWED`）；已存在报 `FILE_EXISTS`（`overwrite=true` 才覆盖）；读取被截断时拒绝保存（`READ_TRUNCATED`）。只能放在批的最后一步。 |
| F8 observe | `visual_batch(observe="diff"|"none"|"full")`：默认返回批前后控件变化（约 40 个节点封顶，不截图）；失败时附 `error_subtree`。 |
| F9 上限配置 | 见上。 |
| F10 timing_ledger | 每个 visual_* 返回带 `timing_ledger`：`wall_ms`（包装层）、`server_ms`、`since_prev_call_ms`（同会话上次调用结束到本次开始的间隔，即模型思考 + 网络）；同时追加写入会话输出目录 `timing_ledger.jsonl`。 |
| F11 acted_via | 每个动作结果带 `acted_via`：`invoke_pattern` / `value_pattern` / `wm_settext` / `wm_command_click` / `toggle_pattern` / `legacy_default_action` / `server_file_write` / `wm_close` …，说明走了哪条通道。 |
| F12 fallback_ignored | 步骤里的 `fallback` 只定义不执行，返回 `fallback_ignored=true`。 |
| BR-24 close_launched | 批内 `close_launched`（`pid`、可选 `force`）：只关闭本会话 launch 登记的 pid（WM_CLOSE，必要时 1.5 秒后强制结束直接启动的进程），否则 `LAUNCH_PID_NOT_OWNED`；只能放最后一步。 |

## 前台与 UWP 程序（实测发现）

- UWP 程序（Windows 计算器）启动和被 Invoke 时会**自己激活窗口**，不受 `SW_SHOWNOACTIVATE` / 后台 UIA 影响（经典 Win32 程序，例如记事本，不会）。ZERO 不调用任何抢前台的接口；做法是**如实记录并还给原窗口**：launch 返回 `foreground_restored`，`visual_step` / `visual_batch` 在 `foreground_changed=true` 且批 / 步结束时目标仍在前台、原前台窗口还在时，用 `SwitchToThisWindow` 把前台还给原窗口（`foreground_restored=true`）。目标本来就在前台、用户中途自己切走、原窗口已最小化 / 关闭时都不动前台。执行过程中（批执行的约 1～2 秒内）计算器窗口仍可能短暂在前台。
- 标准计算器是逐步立即计算、没有乘除优先级：`1280×3+560×2+420` 会得到 9220；验收脚本和测试指令改用 `1280×3+560+560+420`（20 步，正好是含副作用批的上限）。

## 部署注意

- 同样需要同时更新 ZERO.exe（Helper 新增 `read`、`ping` 预热、`acted_via`）和 Resources 下的 Python 脚本。
- 新增策略键 `visual.batch_max_steps_readonly`、`visual.batch_max_steps_side_effect`、`visual.save_roots`（分号分隔的绝对路径，默认空）。
