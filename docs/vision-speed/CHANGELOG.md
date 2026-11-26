# ZERO 视觉工作台提速 · 变更说明（feature/vision-speed）

需求：`zero_vision_speed_requirements_20261125_v1.md`（v1 定稿，BR-1～26、AC-1～27）。分三步提交：P0 计时基线 → P1 低风险提速 → P2 `visual_batch`。

## 限速口径（务必先读）

- **单步 `visual_step` 仍受 `ui.max_actions_per_min`（默认每分钟 30 次）限制**，与 `ui_action` / `browser_action` 共用这个旧键；旧键默认值不变。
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
