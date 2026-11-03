"""联调：协调码绑定会话、接收能力探测、多参与方、派活时检查、代理自动获取。

协调码只以 sha256(小写 salt 十六进制 + ":" + 协调码) 的十六进制写入治理库，明文不进日志、不进文件。
算法与 Services/LiantiaoStore.cs 的 BeginCoordination 一致。
会话状态只在本模块收尾；界面只写意图（extend_requested / confirm_requested / reject_requested / state=closed 且 closed_at 为空）。
登录检查不读取凭据内容。探测编号同样只存哈希。
"""
from __future__ import annotations

import datetime
import hashlib
import hmac
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from urllib.parse import urlparse

import zero_gov as G
import zero_task_runtime as TR
import zero_grok_capabilities as GC
import zero_accept as ZA

try:
    import winreg
except ImportError:
    winreg = None

NS: dict = {}

# 越界回落 schema 默认值。上下限与 LiantiaoStore 保持一致。
_PARALLEL = (1, 8)
_SESSION_MINUTES = (10, 720)
_PASSCODE_MINUTES = (1, 10080)     # 最长 7 天；再大视为配置错误
_ONLINE_MINUTES = (1, 10080)
_REFRESH_SECONDS = (0, 604800)     # 0 = 定时刷新关闭
_LOCK_AFTER = 5
# 绑定限频：滑动窗口。环境变量可覆盖，不写入治理库。
_PASSCODE_WINDOW_SEC = 60
_PASSCODE_ACTOR_MAX = 5
_PASSCODE_GLOBAL_MAX = 20
_PASSCODE_WINDOW_ENV = "ZERO_LIANTIAO_PASSCODE_WINDOW_SEC"
_PASSCODE_ACTOR_ENV = "ZERO_LIANTIAO_PASSCODE_ACTOR_MAX"
_PASSCODE_GLOBAL_ENV = "ZERO_LIANTIAO_PASSCODE_GLOBAL_MAX"


# 派单方与执行方工具。协调码只能由本机界面生成，这里没有“新建协调流程”工具。
TOOLS = (
    "liantiao_bind", "liantiao_probe_ack", "liantiao_confirm",
    "liantiao_dispatch", "liantiao_status", "liantiao_result",
    "liantiao_wait", "liantiao_close", "liantiao_progress", "liantiao_submit",
    "liantiao_review", "liantiao_plan_create", "liantiao_plan_status", "liantiao_dispatch_next",
    "liantiao_capabilities", "liantiao_verify",
)
_WAIT_CAP = 120
_WAIT_DEFAULT = 100  # Leave transport headroom; 120 is opt-in for clients with longer deadlines.
_WAIT_POLL = 2.0
_SUBMIT_STATUS = {"DONE", "FAILED", "BLOCKED"}
_MANUAL_MSG = "需要你自己去取结果，或者让 AI 来查"
_PROBE_SEC = 45
_HTTP_SEC = 8
# 需求 §2.7，加上多会话和关闭权限。每条工具说明都带上，避免模型只读到其中一个工具就漏掉规则。
_RULES = (
    "使用规则：联调默认禁止；必须由用户在对话里亲口说出协调码才能绑定会话；"
    "AI 不得猜测、复用协调码，也不得从别处获取；协调码一次有效；"
    "每次新建协调流程都是一个独立会话，新码不会顶掉其他会话，也不会在已有会话上换码；"
    "可以同时有多个会话，各会话各自计时、各自关闭；派单方只能看到和操作自己所在会话里自己的任务；"
    "绑定后先做接收能力探测，能接收就放行，不能接收就提示用户、用户确认后才放行；"
    "不在会话内的请求不得派活、不得取结果；执行方交回必须带任务编号和会话编号；"
    "关闭会话只允许本机界面和该会话里已经绑定的派单方，其他会话的参与方、执行方和未绑定的调用方一律拒绝并记入拒收；"
    "紧急停止和关闭联调总开关会中断全部进行中的会话。"
    "执行结束不等于验收通过；派单方用 liantiao_review 记录 PASSED、REJECTED 或 NEEDS_APPROVAL。"
    "协调码错误、过期、已使用或被锁定时，对外只返回 PASSCODE_INVALID。"
    "派单指定工具白名单时，名称按大小写和常见别名映射到已观测的 Grok 内置工具；对不上返回 TOOL_NAME_UNKNOWN"
    "（含未知名字和可用名字）并拒派。白名单模式下不向执行方暴露 search_tool 和 use_tool。"
    "执行方若仍调用白名单外的工具，记 TOOL_FILTER_IGNORED：默认只告警不失败，"
    "liantiao/opt/enforcement.json 的 tool_filter 可改为 reject 或 off。"
    "ZERO-Data/liantiao/opt 受保护，write_file、edit_file、make_dir 写入会返回 OPT_PROTECTED。"
    "派给执行方之前会核对 MCP 生产路由双防线，核对不过则该任务失败，错误码 EXECUTOR_MCP_PROD_ROUTE。"
    "accept_cmd 只能是 argv 列表，不经 shell；程序须在白名单内，路径须留在工作区内，超时不超过 900 秒。"
    "违规默认拒绝，错误码 ACCEPT_CMD_REJECTED。缺少验收命令时只告警。"
    "任务以 DONE 交回后，ZERO 在该提交的导出副本里零 token 重跑一次；liantiao_verify 可再手动重跑。"
)
_DOCS = {
    "liantiao_bind": "用用户在本次对话里亲口说出的协调码绑定该码所属的会话，并提供回调地址做接收能力探测。每个协调码只属于一个会话，一次有效。新的协调流程不会顶掉其他会话。错误信息不会回显协调码。不能用本工具新建协调流程、自取协调码，或在已有会话上换码。",
    "liantiao_probe_ack": "把回调地址收到的探测编号原样回传。编号相符才算可推送；不相符或超时则需要用户确认后才能派活。",
    "liantiao_confirm": "本机用户确认或拒绝放行。网页端派单方调用会被拒绝。真正生效的是界面写入的确认意图，由巡检执行。",
    "liantiao_dispatch": "向已放行的本会话派活。支持 context_mode=NEW/AUTO/RESUME/FORK 和 context_from_task；相同权限范围且前置任务验收通过才允许恢复。executor 指定执行方，空则用 Grok Build。返回任务编号。workdir 必须在联调工作根目录内。accept_cmd 是验收命令的 argv 列表（或 JSON 数组字符串），不经 shell；违规时错误码 ACCEPT_CMD_REJECTED。执行方当时不可用时，这个任务失败并写明原因，不影响同会话或其他会话的任务。派单方不能向自己没绑定的会话派活。",
    "liantiao_status": "查看本会话或单个任务的进度。不给 task_id 时只列出本派单方在本会话的任务。其他会话的任务看不到，也不能操作。",
    "liantiao_result": "取回本派单方在本会话自己派的任务结果（汇报、改动文件、STATUS）。其他派单方和其他会话的任务取不到。",
    "liantiao_wait": "长轮询等到任务终态，结束即返回。默认 100 秒；客户端请求期限超过 120 秒时可设 120。每 2 秒检查，不占调度名额；本轮超时不停止任务，ready=false 时继续等待。默认仅返回精简状态，progress_cursor 用于增量进度；details=true 才返回完整日志。",
    "liantiao_close": "关闭本会话。只允许本机界面，以及该会话里已经绑定的派单方。其他会话的参与方、执行方和未绑定的调用方会被拒绝，并写入拒收记录。未完成任务标为中断。不影响其他会话。",
    "liantiao_progress": "执行方汇报进度。必须同时带会话编号和任务编号，对不上会被拒收。执行方不能关闭会话。",
    "liantiao_submit": "执行方交回结果。必须同时带会话编号和任务编号。status 只能是 DONE、FAILED 或 BLOCKED。执行方不能关闭会话。交回只表示执行结束，不表示验收通过。",
    "liantiao_review": "派单方记录验收结论。decision 只能是 PASSED、REJECTED 或 NEEDS_APPROVAL。任务必须已经结束。这不会改执行状态，也不会自动再派一个修复任务。",
    "liantiao_plan_create": "登记一个总计划和有依赖的子任务。步骤可设 context_mode=NEW/AUTO/RESUME/FORK；默认 AUTO 仅复用验收通过的单一依赖任务会话。子任务会排队，但只有前置任务验收通过后才会启动。不会因为退出码或交回就把验收标成通过。",
    "liantiao_plan_status": "查看总计划的状态、子任务执行状态、事件投递和验收。这三件事分开，投递成功不等于做完，做完也不等于验收通过。",
    "liantiao_dispatch_next": "启动下一条依赖已满足且授权仍有效的子任务。前置未验收、等待用户或会话已失效时不会派。子任务若带 accept_cmd，派单时已校验，DONE 后会独立重跑。",
    "liantiao_capabilities": "只读查询版本、执行策略和工具能力。不传 session_id 时返回最小视图（version、enforcement、当前可见工具名和数量），不需要会话，也不报错。传入已放行会话时返回 Grok CLI 能力，并带 expires_at（ISO8601，含时区）。默认返回统计，detail=true 才返回近期运行日志观测到的工具名；名称不是实时完整工具目录。网页 AI 选择工具，ZERO 校验权限。",
    "liantiao_verify": "手动重跑该任务的验收命令。在 git archive 导出的提交副本里执行，不调用模型。返回 rc、passed、duration_s、commit、ts 和 stdout/stderr 尾部。任务须已以 DONE 交回。",
}
# 业务层有的拒绝用中文原因当 code。工具边界收成稳定错误码，message 仍是给人看的原因。
_STABLE = {
    "会话编号不匹配": "SESSION_MISMATCH",
    "会话未放行": "SESSION_NOT_RELEASED",
    "非本会话派单方": "NOT_DISPATCHER",
    "任务不存在": "NOT_FOUND",
    "任务已结束": "TASK_FINISHED",
    "缺少标题": "BAD_ARGUMENT",
    "缺少任务原文": "BAD_ARGUMENT",
    "进度为空": "BAD_ARGUMENT",
    "缺少 STATUS": "BAD_ARGUMENT",
    "STATUS 无效": "STATUS_INVALID",
    "验收结论无效": "REVIEW_INVALID",
    "会话任务已达上限": "TASK_LIMIT",
    "自检任务不能当正式结果取走": "SELFCHECK_NOT_RESULT",
    "非本任务派单方": "NOT_TASK_OWNER",
    "紧急停止": "EMERGENCY_STOP",
    "联调总开关已关闭": "LIANTIAO_DISABLED",
    "未配置工作根目录": "WORKROOT_MISSING",
    "工作目录不存在": "WORKDIR_MISSING",
    "工作目录不在工作根目录内": "WORKDIR_DENIED",
    "自检任务尚未完成": "NOT_READY",
    "前置任务尚未验收通过": "DEPENDS_NOT_PASSED",
    "调用方不是这个任务的执行方": "EXECUTOR_UNBOUND",
    "同一任务不能改成另一个 STATUS": "SUBMIT_CONFLICT",
    "MCP 工具缺失": "EXECUTOR_MCP_TOOLS_MISSING",
    "MCP 连不上": "EXECUTOR_MCP_UNREACHABLE",
    "MCP 生产路由未切断": "EXECUTOR_MCP_PROD_ROUTE",
}
_HINTS = {
    "LIANTIAO_DISABLED": ["请用户在 ZERO 中打开联调总开关后再试"],
    "PASSCODE_WRONG": ["请用户在对话中重新说出 ZERO 界面上的协调码，不要猜测或复用旧协调码"],
    "PASSCODE_USED": ["协调码已使用：请用户在 ZERO 再生成一张协调码并在对话中告知"],
    "PASSCODE_EXPIRED": ["协调码已过期：请用户在 ZERO 重新生成协调码并在对话中告知"],
    "PASSCODE_NONE": ["请用户在 ZERO 新建协调流程，并把协调码在对话中告知后再调用 liantiao_bind"],
    "PASSCODE_INVALID": ["请用户在 ZERO 界面确认协调码仍然有效，并在对话中重新说出后再调用 liantiao_bind"],
    "SESSION_UNBOUND": ["请在请求头提供 x-zero-conversation-id，或保持同一个 MCP 会话后再绑定"],
    "SESSION_MISMATCH": ["用 liantiao_status 确认会话编号后再试"],
    "CLOSE_OTHER_SESSION": ["只能关闭自己已经绑定的那个会话"],
    "CLOSE_EXECUTOR": ["执行方不能关闭会话，请该会话的派单方或本机界面关闭"],
    "CLOSE_UNBOUND": ["未绑定的调用方不能关闭会话。请用户在 ZERO 界面关闭，或先绑定该会话"],
    "SESSION_NOT_RELEASED": ["绑定后先完成接收能力探测；不能接收时请用户在 ZERO 确认后再派活"],
    "NOT_RELEASED": ["需要你自己去取结果，或者让 AI 来查。请用户在 ZERO 确认放行后再派活"],
    "PROBE_PENDING": ["用 liantiao_probe_ack 原样回传回调里收到的探测编号"],
    "RELEASE_REJECTED": ["用户已拒绝放行，这个派单方不能派活"],
    "NOT_USER": ["请用户在 ZERO 界面确认或拒绝放行，网页端不能代为确认"],
    "SESSION_CLOSED": ["会话已结束：需要用户在 ZERO 新建协调流程后再绑定"],
    "SESSION_EXPIRED": ["会话已到期：请用户新建协调流程后再 liantiao_bind"],
    "NOT_DISPATCHER": ["只有本会话里绑定的派单方可以查询或取回自己的任务"],
    "NOT_TASK_OWNER": ["只有派活的那个派单方可以取这个任务的结果"],
    "NOT_READY": ["任务尚未结束：用 liantiao_status 查看进度，或 liantiao_wait 等待"],
    "NOT_FOUND": ["用 liantiao_status 确认任务编号后再试"],
    "TASK_FINISHED": ["任务已结束：用 liantiao_result 取回结果，不要重复交回"],
    "SELFCHECK_NOT_RESULT": ["自检任务请用 liantiao_result 走自检取回；正式结果请对正式任务调用"],
    "EMERGENCY_STOP": ["用户已紧急停止：等待用户在 ZERO 中解除后再派活"],
    "WORKROOT_MISSING": ["请用户在 ZERO 联调设置中填写工作根目录"],
    "WORKDIR_MISSING": ["确认 workdir 是已存在的目录后再派活"],
    "WORKDIR_DENIED": ["把 workdir 改到联调工作根目录之内"],
    "BAD_ARGUMENT": ["按工具说明补全参数后重试"],
    "STATUS_INVALID": ["status 只能是 DONE、FAILED 或 BLOCKED"],
    "REVIEW_INVALID": ["decision 只能是 PASSED、REJECTED 或 NEEDS_APPROVAL"],
    "TASK_LIMIT": ["这个会话的任务数已到上限。先结束会话，或让用户调高 liantiao.max_tasks"],
    "TIMEOUT": ["用 liantiao_status 查看当前进度，需要的话再调用 liantiao_wait"],
    "CANCELLED": ["先用 liantiao_status 确认状态，不要假定任务已完成"],
    "CHECK_MISSING": ["这个会话没有可取回的自检结果"],
    "REVISION_CONFLICT": ["稍后重试这一次调用"],
    "REJECTED": ["按 message 处理；不在有效会话内不要派活或取结果"],
    "DEPENDS_NOT_PASSED": ["先用 liantiao_review 把前置任务标为 PASSED，再 liantiao_dispatch_next"],
    "EXECUTOR_UNBOUND": ["用本任务的 task_nonce 交回，或由派这个任务的派单方交回"],
    "SUBMIT_CONFLICT": ["任务已经交过另一种 STATUS。用 liantiao_result 查看，不要改口"],
    "EXECUTOR_MCP_TOOLS_MISSING": ["确认本机 Grok 的用户级 MCP 名是 zero，并且能看到 liantiao_progress 和 liantiao_submit"],
    "EXECUTOR_MCP_UNREACHABLE": ["确认 ZERO 正在运行，并且 zero 指向这次启动的 127.0.0.1 地址"],
    "OPT_PROTECTED": ["liantiao/opt 只能由用户在本机修改，不要用 write_file、edit_file 或 make_dir 写入"],
    "EXECUTOR_MCP_PROD_ROUTE": ["确认派单参数包含 --deny MCPTool(*)，并且任务工作区 .grok/config.toml 里每个 MCP 服务器都写了 url 或 command，同时 enabled = false"],
    "PLAN_NOT_FOUND": ["用 liantiao_plan_status 确认计划编号"],
    "WAITING_USER": ["这一步要用户处理。处理完再 liantiao_dispatch_next"],
    "WAITING_REVIEW": ["用 liantiao_review 验收已结束的步骤，通过后再派下一步"],
    "TOOL_NAME_UNKNOWN": ["用 liantiao_capabilities 查看可用工具名，改成目录里的规范名或常见别名后重派"],
    "TOOL_FILTER_IGNORED": ["执行方调用了白名单以外的工具。收紧任务说明，或检查 liantiao/opt/enforcement.json 的 tool_filter"],
    "ACCEPT_CMD_REJECTED": ["验收命令必须是 argv 列表，程序在白名单内，路径留在工作区内，超时不超过 900 秒"],
}


def register(mcp, ns: dict) -> list:
    """照 zero_visual.register 登记工具并返回工具名。

    只有带 JOB_DIR 的服务命名空间才挂执行引擎。测试里的轻量 register 不带 mcp，
    返回空列表，避免在没有服务时去注册工具。
    历史、调度和严格任务模式由 server.py 在权限过滤之后用 _governed 统一包装。
    这里不再包一层，否则同一次调用会占两次调度名额。
    """
    NS.clear()
    NS.update(ns or {})
    NS["mcp"] = mcp
    if ns and "JOB_DIR" in ns:
        register_check("mini_task", _engine_mini)
    if mcp is None or not hasattr(mcp, "tool"):
        return []
    ro, note, rw = ns.get("RO"), ns.get("NOTE"), ns.get("RW")
    if ro is None or note is None or rw is None:
        return []
    for fn in (liantiao_status, liantiao_wait, liantiao_plan_status, liantiao_capabilities):
        mcp.tool(annotations=ro)(_with_rules(fn))
    for fn in (liantiao_bind, liantiao_probe_ack, liantiao_confirm, liantiao_result, liantiao_close, liantiao_progress, liantiao_review):
        mcp.tool(annotations=note)(_with_rules(fn))
    for fn in (liantiao_dispatch, liantiao_submit, liantiao_plan_create, liantiao_dispatch_next, liantiao_verify):
        mcp.tool(annotations=rw)(_with_rules(fn))
    return list(TOOLS)


def _with_rules(fn):
    fn.__doc__ = _DOCS[fn.__name__] + "\n" + _RULES
    return fn


def _caller() -> dict:
    fn = NS.get("_actor")
    if callable(fn):
        try:
            got = fn()
            if isinstance(got, dict):
                return got
        except Exception:
            pass
    return {"type": "ai", "display": "未知连接", "key": "", "source": "none"}


def _cancelled() -> bool:
    fn = NS.get("call_cancelled")
    if not callable(fn):
        return False
    try:
        return bool(fn())
    except Exception:
        return False


def _hints(code: str) -> list:
    return list(_HINTS.get(code) or _HINTS["REJECTED"])


def _scrubbed(text: str, secret: str = "") -> str:
    message = str(text or "")[:500]
    if secret and len(secret) >= 4:
        message = message.replace(secret, "***")
    fn = NS.get("scrub")
    if callable(fn):
        try:
            message = str(fn(message))
        except Exception:
            pass
    if secret and len(secret) >= 4 and secret in message:
        message = message.replace(secret, "***")
    return message


def _human(raw: str, reason: str, detail: str, code: str) -> str:
    """挑一句给人看的话。错误码本身不当 message，口令也不会被拼进来。"""
    text = ""
    if reason and reason not in (code,) and not re.fullmatch(r"[A-Z][A-Z0-9_]{2,}", reason):
        text = reason
    elif detail and not re.fullmatch(r"[A-Z][A-Z0-9_]{2,}", detail):
        text = detail
    else:
        text = {
            "LIANTIAO_DISABLED": "联调总开关已关闭",
            "PASSCODE_WRONG": "协调码错误",
            "PASSCODE_USED": "协调码已使用",
            "PASSCODE_EXPIRED": "协调码已过期",
            "PASSCODE_NONE": "没有有效的协调码",
            "PASSCODE_INVALID": "协调码无效",
            "NOT_RELEASED": _MANUAL_MSG,
            "PROBE_PENDING": "接收能力探测尚未完成",
            "RELEASE_REJECTED": "用户已拒绝放行",
            "NOT_USER": "请用户在 ZERO 界面确认或拒绝",
            "EXECUTOR_MCP_PROD_ROUTE": "MCP 生产路由双防线未通过",
        }.get(code, "已拒绝")
    if detail and text and detail not in text and any(k in text for k in ("目录", "工作", "代理")):
        text = f"{text}：{detail}"
    return text


def _fail(result: dict, secret: str = "") -> None:
    """业务字典里的拒绝变成 GovError，由 _governed 收成 ok/code/message/next_actions。"""
    if not isinstance(result, dict) or result.get("ok"):
        return
    raw = str(result.get("code") or "")
    reason = str(result.get("reason") or "")
    detail = str(result.get("detail") or "")
    code = _STABLE.get(raw) or _STABLE.get(reason) or raw or "REJECTED"
    if not re.fullmatch(r"[A-Z][A-Z0-9_]{2,}", code):
        code = "REJECTED"
    data = None
    if "unknown_tools" in result or "available_tools" in result:
        data = {
            "unknown_tools": list(result.get("unknown_tools") or []),
            "available_tools": list(result.get("available_tools") or []),
        }
    raise G.GovError(code, _scrubbed(_human(raw, reason, detail, code), secret), _hints(code), data)


def _dump(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=1, default=str)


def _task_fields(view: dict) -> dict:
    out = dict(view)
    if out.get("id") and out.get("session_id"):
        out["task_id"] = out["id"]
    return out


def liantiao_bind(code: str, callback_url: str = "") -> str:
    """用协调码绑定会话并开始接收能力探测。"""
    secret = "" if code is None else str(code)
    got = bind_session(_caller(), secret, callback_url)
    _fail(got, secret)
    released = bool(got.get("released"))
    probe = got.get("probe") or ""
    if released:
        message = "已绑定，可以接收完成通知，可以直接派活"
        nxt = ["用 liantiao_dispatch 派活"]
    elif probe == "pending":
        message = "已绑定，探测已发到回调地址。请用 liantiao_probe_ack 原样回传编号，不能只说自己能接收。"
        nxt = ["从回调消息里取出编号，调用 liantiao_probe_ack"]
    else:
        message = _MANUAL_MSG
        nxt = ["请用户在 ZERO 确认放行后再派活；用户拒绝则不能派活"]
    body = {
        "ok": True,
        "session_id": got.get("id") or "",
        "id": got.get("id") or "",
        "state": got.get("state") or "",
        "released": released,
        "probe": probe,
        "message": message,
        "next_actions": nxt,
    }
    return _dump(body)


def liantiao_probe_ack(session_id: str, nonce: str) -> str:
    """回传探测编号。"""
    secret = "" if nonce is None else str(nonce)
    got = probe_ack(_caller(), session_id, secret)
    _fail(got, secret)
    released = bool(got.get("released"))
    body = {
        "ok": True,
        "session_id": got.get("id") or str(session_id or "").strip(),
        "state": got.get("state") or "",
        "released": released,
        "probe": got.get("probe") or "",
        "message": "可以推送，已放行" if released else (got.get("message") or _MANUAL_MSG),
        "next_actions": ["用 liantiao_dispatch 派活"] if released else ["请用户在 ZERO 确认放行后再派活"],
    }
    return _dump(body)


def liantiao_confirm(session_id: str, accept: bool = False) -> str:
    """本机用户确认或拒绝放行。网页端调用会被拒绝。"""
    got = confirm_release(_caller(), session_id, bool(accept))
    _fail(got)
    return _dump({
        "ok": True,
        "session_id": got.get("id") or str(session_id or "").strip(),
        "released": bool(got.get("released")),
        "state": got.get("state") or "",
        "message": "已确认放行" if got.get("released") else "已拒绝放行",
    })


def liantiao_dispatch(session_id: str, title: str, prompt: str, workdir: str, acceptance: str = "", executor: str = "",
                      continue_after_session: bool = True, plan_id: str = "", depends: str = "",
                      idempotency_key: str = "", max_runtime_sec: int = 0,
                       context_mode: str = "", context_from_task: str = "", tools_json: str = "",
                       accept_cmd: str = "", accept_timeout: int = 0) -> str:
    """派活。"""
    got = dispatch(
        _caller(), session_id, title, prompt, workdir, acceptance, executor,
        continue_after_session=bool(continue_after_session), plan_id=plan_id, depends=depends,
        idempotency_key=idempotency_key, max_runtime_sec=max_runtime_sec,
        context_mode=context_mode, context_from_task=context_from_task, tools_json=tools_json,
        accept_cmd=accept_cmd, accept_timeout=accept_timeout,
    )
    _fail(got)
    failed = (got.get("state") or "") == "failed"
    reason = got.get("fail_reason") or ""
    fix = got.get("fail_fix") or ""
    if failed:
        message = "这个任务失败了：" + reason if reason else "这个任务失败了"
        nxt = [fix] if fix else ["看任务卡上的原因和修复办法，修好后重新派一个任务"]
    else:
        message = "已派活"
        nxt = ["用 liantiao_status 查看进度", "用 liantiao_wait 等到结束，再用 liantiao_result 取回"]
    warning = str(got.get("accept_warning") or "")
    if warning:
        message = message + "。" + warning
        nxt = [warning, *nxt]
    body = {
        "ok": True,
        "task_id": got.get("id") or "",
        "id": got.get("id") or "",
        "session_id": str(session_id or "").strip(),
        "state": got.get("state") or "",
        "gov_task_id": got.get("gov_task_id") or "",
        "executor": got.get("executor") or "",
        "fail_reason": reason,
        "fail_fix": fix,
        "visible_tools": list(got.get("visible_tools") or []),
        "visible_tool_count": int(got.get("visible_tool_count") or 0),
        "message": message,
        "next_actions": nxt,
    }
    if warning:
        body["accept_warning"] = warning
    return _dump(body)


def _take_status(actor, sid: str, task_id: str) -> dict:
    got = get_status(actor, sid, task_id)
    if not got.get("ok") or str(task_id or "").strip():
        return got
    gov = _gov()
    if not gov:
        return got
    with G.ro(gov) as c:
        sess = c.execute(
            "SELECT state, check_json FROM liantiao_sessions WHERE id=?",
            (str(sid or "").strip(),),
        ).fetchone()
    if not sess:
        return got
    items, _via = _parse_checks(sess["check_json"])
    got["state"] = sess["state"] or ""
    got["released"] = sess["state"] == "active"
    got["checks"] = items
    got["session_id"] = str(sid or "").strip()
    return got


def liantiao_status(session_id: str, task_id: str = "") -> str:
    """查进度。"""
    got = _take_status(_caller(), session_id, task_id)
    _fail(got)
    if str(task_id or "").strip():
        body = _task_fields(got)
        body["message"] = "任务进度"
    else:
        body = dict(got)
        body["message"] = "会话进度"
        body["tasks"] = [_task_fields(item) for item in got.get("tasks") or []]
    body["ok"] = True
    return _dump(body)


def _take_result(actor, sid: str, task_id: str) -> dict:
    return get_result(actor, str(sid or "").strip(), str(task_id or "").strip())


def liantiao_result(session_id: str, task_id: str) -> str:
    """取结果。只有派活的派单方能取到。"""
    got = _take_result(_caller(), session_id, task_id)
    _fail(got)
    body = _task_fields(got)
    body["ok"] = True
    body["message"] = "已取回结果"
    if not body.get("ready", True):
        body["next_actions"] = ["任务尚未结束：用 liantiao_wait 或稍后再 liantiao_result"]
    return _dump(body)


def _bounded_timeout(timeout_sec) -> int:
    try:
        n = int(timeout_sec)
    except (TypeError, ValueError):
        n = _WAIT_DEFAULT
    if n < 0:
        n = 0
    if n > _WAIT_CAP:
        n = _WAIT_CAP
    return n


def _pause(seconds: float) -> bool:
    """睡到秒数用完。中途被取消则返回 False。"""
    end = time.monotonic() + max(0.0, seconds)
    while time.monotonic() < end:
        if _cancelled():
            return False
        time.sleep(min(0.2, end - time.monotonic()))
    return not _cancelled()


def _wait_fields(view: dict, cursor: int = 0, details: bool = False) -> dict:
    if details:
        return _task_fields(view)
    keys = ("id", "session_id", "state", "state_label", "status", "acceptance_status",
            "report_code", "fail_reason", "fail_fix", "plan_id", "event_delivery")
    body = {key: view.get(key) for key in keys if key in view}
    body["task_id"] = view.get("id", "")
    progress = view.get("progress") or []
    cursor = max(0, int(cursor or 0))
    # Cursor counts all events; only a short suffix enters model context.
    body["progress"] = progress[cursor:][-5:]
    body["report_available"] = bool(view.get("report"))
    if view.get("state") in ("done", "failed", "blocked", "interrupted"):
        body["next_actions"] = ["用 liantiao_result 获取最终报告，再 liantiao_review 验收"]
    return body


def liantiao_wait(session_id: str, task_id: str, timeout_sec: int = _WAIT_DEFAULT,
                  progress_cursor: int = 0, details: bool = False) -> str:
    """等到任务结束或超时。不占调度名额。"""
    timeout = _bounded_timeout(timeout_sec)
    deadline = time.monotonic() + timeout
    last = None
    while True:
        if _cancelled():
            raise G.GovError("CANCELLED", "等待已取消", _hints("CANCELLED"))
        last = _take_status(_caller(), session_id, task_id)
        _fail(last)
        state = str(last.get("state") or "")
        if state in ("done", "failed", "blocked", "interrupted"):
            body = _wait_fields(last, progress_cursor, details)
            body.update({
                "ok": True, "ready": True, "timed_out": False, "message": "任务已结束",
                "state": state, "progress_cursor": _progress_cursor(last), "next_poll_after": 0,
            })
            return _dump(body)
        if time.monotonic() >= deadline:
            body = _wait_fields(last, progress_cursor, details)
            body.update({
                "ok": True, "ready": False, "timed_out": True, "message": "等待超时，任务尚未结束",
                "next_actions": ["用 liantiao_status 查看进度，需要的话再调用 liantiao_wait"],
                "state": state or "running",
                "progress_cursor": _progress_cursor(last),
                "next_poll_after": int(_WAIT_POLL),
            })
            return _dump(body)
        if not _pause(min(_WAIT_POLL, deadline - time.monotonic())):
            raise G.GovError("CANCELLED", "等待已取消", _hints("CANCELLED"))


def liantiao_close(session_id: str) -> str:
    """关闭会话。"""
    got = close_session(_caller(), session_id, "手动关闭")
    _fail(got)
    return _dump({
        "ok": True,
        "session_id": got.get("id") or str(session_id or "").strip(),
        "id": got.get("id") or "",
        "state": got.get("state") or "",
        "message": "会话已关闭，未完成任务已中断",
    })


def liantiao_progress(session_id: str, task_id: str, text: str, task_nonce: str = "") -> str:
    """执行方汇报进度。"""
    got = report_progress(_caller(), session_id, task_id, text, task_nonce)
    _fail(got)
    return _dump({
        "ok": True,
        "session_id": str(session_id or "").strip(),
        "task_id": got.get("id") or str(task_id or "").strip(),
        "state": got.get("state") or "",
        "message": "已记下进度",
    })


def liantiao_submit(session_id: str, task_id: str, report: str, changed_files: str = "", status: str = "",
                    task_nonce: str = "") -> str:
    """执行方交回结果。"""
    status_u = str(status or "").strip().upper()
    actor = _caller()
    if status_u not in _SUBMIT_STATUS:
        reject(actor, "submit_result", "STATUS 无效", str(task_id or "").strip())
        _fail({"ok": False, "code": "STATUS_INVALID", "reason": "STATUS 无效", "detail": str(task_id or "").strip()})
    got = submit_result(actor, session_id, task_id, report, changed_files, status_u, task_nonce)
    _fail(got)
    return _dump({
        "ok": True,
        "session_id": str(session_id or "").strip(),
        "task_id": got.get("id") or str(task_id or "").strip(),
        "state": got.get("state") or "",
        "status": got.get("status") or status_u,
        "message": "已交回，最终状态在执行进程退出后落定",
    })


def liantiao_review(session_id: str, task_id: str, decision: str, note: str = "") -> str:
    """派单方记录验收。不改变执行状态，也不自动派修复任务。"""
    got = review_result(_caller(), session_id, task_id, decision, note)
    _fail(got)
    return _dump({
        "ok": True,
        "session_id": str(session_id or "").strip(),
        "task_id": got.get("task_id") or str(task_id or "").strip(),
        "acceptance_status": got.get("acceptance_status") or "",
        "verify": _verify_summary(str(task_id or "").strip()),
        "message": "已记录验收结论。执行状态没有改变。",
    })


def liantiao_verify(task_id: str) -> str:
    """手动重跑验收命令。不调用模型。"""
    got = verify_accept(_caller(), task_id)
    _fail(got)
    verify = got.get("verify") or {}
    passed = bool(verify.get("passed"))
    return _dump({
        "ok": True,
        "task_id": got.get("task_id") or str(task_id or "").strip(),
        "verify": verify,
        "message": "验收命令已通过" if passed else "验收命令未通过",
    })


def sweep(log=None):
    """执行库里的意图：确认或拒绝放行、探测超时、到期、总开关关闭、紧急停止、界面关闭收尾、延长。

    没有治理库、或这一轮没有可做的事，返回 None（与 T1 的占位契约一致）。
    """
    gov = _gov()
    if not gov:
        return None
    try:
        _ready(gov)
        _sweep_body(gov, log)
    except Exception as exc:
        _log(log, f"联调巡检失败：{type(exc).__name__}")
    return None


def _bounds(key: str) -> tuple[int, int]:
    return {
        "liantiao.max_parallel": _PARALLEL,
        "liantiao.session_minutes": _SESSION_MINUTES,
        "liantiao.passcode_minutes": _PASSCODE_MINUTES,
        "clients.online_minutes": _ONLINE_MINUTES,
        "clients.auto_refresh_seconds": _REFRESH_SECONDS,
        "liantiao.max_tasks": (1, 200),
        "liantiao.event_ttl_seconds": (60, 86400),
        "liantiao.event_attempts": (1, 8),
    }[key]


def _fallback_int(key: str) -> int:
    lo, hi = _bounds(key)
    try:
        v = int(str(G.DEFAULTS.get(key, "0")).strip(), 10)
    except ValueError:
        v = lo
    return v if lo <= v <= hi else lo


def _as_int(raw, key: str) -> int:
    default = _fallback_int(key)
    if isinstance(raw, bool) or raw is None:
        return default
    text = str(raw).strip()
    if not re.fullmatch(r"[+-]?\d+", text):
        return default
    v = int(text, 10)
    lo, hi = _bounds(key)
    return v if lo <= v <= hi else default


def _text(pol: dict, key: str, empty_ok: bool) -> str:
    default = str(G.DEFAULTS.get(key, "") or "")
    if key not in pol or pol.get(key) is None:
        raw = default
    else:
        raw = str(pol.get(key))
    text = raw.strip()
    if text:
        return text
    return "" if empty_ok else default


def settings(pol: dict | None) -> dict:
    """读联调与已接入列表的策略。非法值回落 zero_schema.json 的默认值。"""
    pol = pol or {}
    return {
        "enabled": G.pbool(pol, "liantiao.enabled"),
        "dispatcher": _text(pol, "liantiao.dispatcher", False),
        "executor": _text(pol, "liantiao.executor", False),
        "max_parallel": _as_int(pol.get("liantiao.max_parallel", G.DEFAULTS.get("liantiao.max_parallel")), "liantiao.max_parallel"),
        "session_minutes": _as_int(pol.get("liantiao.session_minutes", G.DEFAULTS.get("liantiao.session_minutes")), "liantiao.session_minutes"),
        "passcode_minutes": _as_int(pol.get("liantiao.passcode_minutes", G.DEFAULTS.get("liantiao.passcode_minutes")), "liantiao.passcode_minutes"),
        "workroot": _text(pol, "liantiao.workroot", True),
        "grok_exe": _text(pol, "liantiao.grok_exe", False),
        "proxy": _text(pol, "liantiao.proxy", True),
        "online_minutes": _as_int(pol.get("clients.online_minutes", G.DEFAULTS.get("clients.online_minutes")), "clients.online_minutes"),
        "auto_refresh_seconds": _as_int(pol.get("clients.auto_refresh_seconds", G.DEFAULTS.get("clients.auto_refresh_seconds")), "clients.auto_refresh_seconds"),
    }


def enabled() -> bool:
    """总开关。未登记治理库时按默认关闭。"""
    gov = NS.get("G")
    db = NS.get("GOV_DB")
    if not (gov and db):
        return False
    return bool(gov.pbool(gov.get_policy(db), "liantiao.enabled"))


def _hash(salt_hex: str, code: str) -> str:
    return hashlib.sha256(f"{salt_hex}:{code}".encode("utf-8")).hexdigest()


def _eq(got: str, expect: str) -> bool:
    got_b = (got or "").encode("ascii", "ignore")
    exp_b = (expect or "").encode("ascii", "ignore")
    if len(got_b) != len(exp_b):
        hmac.compare_digest(got_b, got_b)
        return False
    return hmac.compare_digest(got_b, exp_b)


def _ready(gov: str):
    G.migrate(gov, "governance")


def new_passcode(gov: str):
    """生成 6 位旧口令。库里只写 salt 与哈希。

    只把尚未绑定会话的旧口令（session_id 为空）记为 superseded。
    不碰进行中会话的协调码，避免一条旧口令把其他会话的码顶掉。
    返回 (明文, 到期 unix 秒)。
    """
    _ready(gov)
    minutes = int(settings(G.get_policy(gov))["passcode_minutes"])
    code = f"{secrets.randbelow(1_000_000):06d}"
    salt_hex = secrets.token_bytes(16).hex()
    digest = _hash(salt_hex, code)
    now = time.time()
    expires = now + minutes * 60
    with G.tx(gov) as c:
        c.execute(
            "UPDATE liantiao_passcodes SET used_at=?, used_by='superseded' "
            "WHERE used_at IS NULL AND IFNULL(session_id,'')=''",
            (now,),
        )
        c.execute(
            "INSERT INTO liantiao_passcodes(salt, hash, created_at, expires_at, attempts) VALUES(?,?,?,?,0)",
            (salt_hex, digest, now, expires),
        )
    return code, expires


def _consume_passcode_c(c, text: str, who_text: str, now: float) -> tuple[bool, str]:
    """在调用方的写事务里校验并消费口令。失败原因与 consume_passcode 相同。"""
    rows = c.execute(
        "SELECT id, salt, hash, expires_at, used_at, attempts FROM liantiao_passcodes ORDER BY id DESC"
    ).fetchall()
    if not rows:
        return False, "PASSCODE_NONE"
    matched = None
    for row in rows:
        digest = _hash(row["salt"] or "", text)
        if _eq(digest, (row["hash"] or "").lower()) and matched is None:
            matched = row
    if matched is not None:
        if matched["used_at"]:
            return False, "PASSCODE_USED"
        if float(matched["expires_at"] or 0) <= now:
            return False, "PASSCODE_EXPIRED"
        c.execute(
            "UPDATE liantiao_passcodes SET used_at=?, used_by=? WHERE id=? AND used_at IS NULL",
            (now, who_text, matched["id"]),
        )
        if c.execute("SELECT changes()").fetchone()[0] == 0:
            return False, "PASSCODE_USED"
        return True, ""
    target = next((row for row in rows if not row["used_at"]), None)
    if target is not None:
        attempts = int(target["attempts"] or 0) + 1
        if attempts >= _LOCK_AFTER:
            c.execute(
                "UPDATE liantiao_passcodes SET attempts=?, used_at=?, used_by='locked' WHERE id=? AND used_at IS NULL",
                (attempts, now, target["id"]),
            )
        else:
            c.execute("UPDATE liantiao_passcodes SET attempts=? WHERE id=?", (attempts, target["id"]))
    return False, "PASSCODE_WRONG"


def consume_passcode(gov: str, code, who) -> tuple[bool, str]:
    """校验并消费口令。成功 (True, "")；失败原因是 PASSCODE_WRONG / PASSCODE_EXPIRED / PASSCODE_USED / PASSCODE_NONE。

    同一条未使用口令累计错误 5 次后作废（used_by=locked）。比较用 hmac.compare_digest。
    """
    text = "" if code is None else str(code).strip()
    who_text = "" if who is None else str(who)[:200]
    _ready(gov)
    with G.tx(gov) as c:
        return _consume_passcode_c(c, text, who_text, time.time())


# ======================= 会话、自检、拒收 =======================
_LIVE = ("awaiting_bind", "awaiting_confirm", "checking", "active", "check_failed")
_TERMINAL = ("closed", "expired", "stopped")
_RECHECK = ("checking", "check_failed")
_HARD_CHECKS = ("grok_exe", "grok_login", "proxy", "mini_task")
_CHECK_SPEC = (
    ("grok_exe", "找到 Grok Build"),
    ("grok_login", "本地 Grok Build 已登录"),
    ("proxy", "代理连通"),
    ("mini_task", "最小任务执行并写回"),
    ("fetch_back", "网页端可取回结果"),
)
_CHECK_NAMES = dict(_CHECK_SPEC)
_CREDENTIAL_FILES = ("auth.json", "credentials.json", "credentials", ".credentials")
_MAX_SESSION_SEC = 12 * 3600
_EXTEND_SEC = 30 * 60
_MUTABLE = {
    "state", "expires_at", "closed_at", "close_reason", "check_json",
    "recheck_requested", "extend_requested",
}
_REASON_TEXT = {
    "LIANTIAO_DISABLED": "联调总开关已关闭",
    "SESSION_BUSY": "已有进行中的联调会话",
    "SESSION_UNBOUND": "无法识别连接，需要保持同一 MCP 会话",
    "PASSCODE_WRONG": "协调码错误",
    "PASSCODE_EXPIRED": "协调码已过期",
    "PASSCODE_USED": "协调码已使用",
    "PASSCODE_NONE": "没有有效的协调码",
    "PASSCODE_INVALID": "协调码无效",
    "PASSCODE_LOCKED": "协调码已锁定",
    "REVISION_CONFLICT": "会话刚被修改，请重试",
    "SESSION_CLOSED": "会话已结束",
    "SESSION_EXPIRED": "会话已到期",
    "CHECK_MISSING": "会话还没有自检结果",
}

_CHECK_FN: dict = {}
_END_HOOKS: list = []


def _gov() -> str:
    db = NS.get("GOV_DB")
    return str(db) if db else ""


def _log(log, msg: str):
    fn = log if callable(log) else NS.get("log")
    if not callable(fn):
        return
    try:
        fn(str(msg)[:500])
    except Exception:
        return


def _norm_actor(actor) -> dict:
    actor = actor or {}
    key = "" if actor.get("key") is None else str(actor.get("key"))
    display = str(actor.get("display") or "未知连接").strip()[:80] or "未知连接"
    source = str(actor.get("source") or "none").strip()[:40] or "none"
    kind = str(actor.get("type") or "").strip()[:40]
    name = str(actor.get("client_name") or display).strip()[:80] or display
    version = str(actor.get("client_version") or "").strip()[:40]
    out = {
        "key": key, "display": display, "source": source, "type": kind,
        "client_name": name, "client_version": version,
    }
    if "identified" in actor:
        flag = actor.get("identified")
        if isinstance(flag, str):
            out["identified"] = flag.strip().lower() not in ("0", "false", "no", "off", "")
        else:
            out["identified"] = bool(flag)
    return out


def conn_tag(key: str) -> str:
    """连接标签：# 加 sha256(派单方 key) 的前 4 位十六进制。不回显 key 本身。"""
    digest = hashlib.sha256((key or "").encode("utf-8")).hexdigest()
    return "#" + digest[:4]


def _source_label(actor: dict) -> str:
    return f"{actor['display']} {conn_tag(actor['key'])}".strip()


def _is_ui(actor: dict) -> bool:
    return actor.get("source") in ("ui", "user") or actor.get("type") in ("ui", "user")


def _same_dispatcher(actor: dict, row) -> bool:
    key = actor.get("key") or ""
    bound = row["dispatcher_key"] or ""
    return bool(key) and key == bound


def _audit(tool: str, target: str, action: str, ok: bool, detail: str = ""):
    """写 ui_actions。UI 模块不可用或没有请求上下文时跳过，不拖垮拒收记录。"""
    ui = NS.get("UI")
    fn = getattr(ui, "_audit", None) if ui else None
    if not callable(fn):
        return
    try:
        fn(str(tool)[:80], str(target)[:300], str(action)[:100], bool(ok), str(detail)[:1000])
    except Exception:
        return


def _reject_c(c, actor: dict, action: str, reason: str, detail: str = ""):
    c.execute(
        "INSERT INTO liantiao_rejections(ts, source, conn_tag, action, reason, detail) VALUES(?,?,?,?,?,?)",
        (time.time(), _source_label(actor)[:200], conn_tag(actor["key"]),
         str(action)[:100], str(reason)[:200], str(detail)[:1000]),
    )


def reject(actor, action: str, reason: str, detail: str = "") -> dict:
    """写拒收表，并尽量写一条失败审计。审计失败时拒收记录仍然保留。"""
    actor = _norm_actor(actor)
    gov = _gov()
    if not gov:
        return {"ok": False, "code": "LIANTIAO_DISABLED", "reason": "LIANTIAO_DISABLED", "detail": "没有治理库"}
    _ready(gov)
    with G.tx(gov) as c:
        _reject_c(c, actor, action, reason, detail)
    _audit(action or "liantiao", "", "reject", False, f"{reason} {detail}".strip())
    return {"ok": True, "reason": reason}


def _denied(code: str, detail: str = "", sid: str = "") -> dict:
    text = detail or _REASON_TEXT.get(code, code)
    return {"ok": False, "code": code, "reason": code, "detail": text, "id": sid, "released": False}


def _cas(c, sid: str, rev: int, fields: dict) -> bool:
    cols = [k for k in fields if k in _MUTABLE]
    if not cols:
        return False
    sql = "UPDATE liantiao_sessions SET " + ", ".join(f"{k}=?" for k in cols)
    sql += ", revision=revision+1 WHERE id=? AND revision=?"
    c.execute(sql, [fields[k] for k in cols] + [sid, int(rev)])
    return c.execute("SELECT changes()").fetchone()[0] == 1


def _next_id(c, now_local: datetime.datetime) -> str:
    day = now_local.strftime("%Y%m%d")
    prefix = f"LT-{day}-"
    best = 0
    for row in c.execute("SELECT id FROM liantiao_sessions WHERE id LIKE ?", (prefix + "%",)):
        tail = str(row["id"])[len(prefix):]
        if tail.isdigit():
            best = max(best, int(tail))
    return f"{prefix}{best + 1:02d}"


def _item(key: str, ok: bool, reason: str, fix: str, ms: int = 0) -> dict:
    return {
        "key": key,
        "name": _CHECK_NAMES.get(key, key),
        "ok": bool(ok),
        "reason": str(reason or "")[:400],
        "fix": str(fix or "")[:400],
        "ms": max(0, int(ms)),
    }


_CMD_META = re.compile(r"[\s\"*?()&|<>^!]")


def _argv(exe: str, args: list) -> list:
    path = str(exe)
    if Path(path).suffix.lower() in {".cmd", ".bat"}:
        parts = []
        for part in [path, *(str(item) for item in args)]:
            # cmd.exe 会展开未加引号的 * 和括号。MCPTool(*) 必须作为一整段传给假 grok。
            if _CMD_META.search(part):
                parts.append('"' + part.replace('"', '""') + '"')
            else:
                parts.append(part)
        return ["cmd.exe", "/d", "/c", " ".join(parts)]
    return [path, *args]


def _run(exe: str, args: list, timeout: float):
    """启动可执行文件。超时或无法启动时返回 None。不把输出写进日志。"""
    if not exe:
        return None
    try:
        if not Path(exe).is_file():
            return None
    except OSError:
        return None
    kw = {"capture_output": True, "timeout": timeout, "stdin": subprocess.DEVNULL}
    if os.name == "nt":
        kw["creationflags"] = 0x08000000
    try:
        return subprocess.run(_argv(exe, args), **kw)
    except (OSError, subprocess.TimeoutExpired):
        return None


def _help_text(exe: str) -> str:
    proc = _run(exe, ["--help"], 5)
    if proc is None:
        return ""
    raw = (proc.stdout or b"") + b"\n" + (proc.stderr or b"")
    return raw.decode("utf-8", "replace")[:32000]


def _advertised_status(help_text: str):
    """帮助里是否有不发请求的登录状态命令。login/logout 会发起登录或清凭据，不算。"""
    low = help_text.lower()
    if re.search(r"\bwhoami\b", low):
        return ["whoami"]
    if re.search(r"\bauth\s+status\b", low):
        return ["auth", "status"]
    return None


def _grok_home() -> Path:
    base = os.environ.get("USERPROFILE") or str(Path.home())
    return Path(base) / ".grok"


def _credential_hit() -> str:
    """凭据文件名；没有则空字符串。只调用 is_file，不打开文件。"""
    root = _grok_home()
    for name in _CREDENTIAL_FILES:
        try:
            if (root / name).is_file():
                return name
        except OSError:
            continue
    return ""


def _check_exe(pol: dict) -> dict:
    t0 = time.perf_counter()
    path = str(pol.get("grok_exe") or "")
    ok = False
    try:
        ok = bool(path) and Path(path).is_file()
    except OSError:
        ok = False
    ms = int((time.perf_counter() - t0) * 1000)
    if ok:
        return _item("grok_exe", True, f"已找到 {path}", "", ms)
    shown = path or "（未配置）"
    return _item("grok_exe", False, f"找不到 Grok Build：{shown}",
                 "安装 Grok Build，或在联调设置中把 grok.exe 改成实际路径", ms)


def _login_by_file(ms: int) -> dict:
    name = _credential_hit()
    if name:
        return _item("grok_login", True, f"判定方式：凭据文件存在（{name}，未读取内容）", "", ms)
    return _item("grok_login", False, "判定方式：凭据文件不存在（未读取内容）",
                 "在终端运行 grok 并完成登录", ms)


def _check_login(exe: str) -> tuple[dict, str]:
    """先看 grok --help 有没有 whoami / auth status。没有，或该命令无响应，就只判断凭据文件是否存在。"""
    t0 = time.perf_counter()
    cmd = _advertised_status(_help_text(exe))
    if cmd:
        proc = _run(exe, cmd, 3)
        ms = int((time.perf_counter() - t0) * 1000)
        if proc is not None:
            label = " ".join(cmd)
            if proc.returncode == 0:
                return _item("grok_login", True, f"判定方式：grok {label}（未记录输出）", "", ms), "command"
            return _item(
                "grok_login", False, f"判定方式：grok {label} 未通过（未记录输出）",
                "在终端运行 grok 并完成登录", ms,
            ), "command"
    ms = int((time.perf_counter() - t0) * 1000)
    return _login_by_file(ms), "credential_file"


def _proxy_endpoint(proxy: str):
    text = (proxy or "").strip()
    if not text:
        return None
    if "://" not in text:
        text = "http://" + text
    try:
        parsed = urlparse(text)
    except ValueError:
        return None
    if not parsed.hostname or not parsed.port:
        return None
    return parsed.hostname, int(parsed.port)


def _refused(exc: BaseException) -> bool:
    if isinstance(exc, ConnectionRefusedError):
        return True
    if getattr(exc, "winerror", None) in (10061, 1225):
        return True
    return getattr(exc, "errno", None) in (111, 10061)


def _check_proxy(proxy: str) -> dict:
    t0 = time.perf_counter()
    ep = _proxy_endpoint(proxy)
    if not ep:
        ms = int((time.perf_counter() - t0) * 1000)
        return _item("proxy", False, f"代理地址无法解析：{proxy or '（未配置）'}",
                     "检查该执行方的代理地址，或改成跟随系统、不用代理", ms)
    host, port = ep
    fix = "检查本机代理是否已启动，或把该执行方设为不用代理"
    try:
        with socket.create_connection((host, port), timeout=3):
            pass
        ms = int((time.perf_counter() - t0) * 1000)
        return _item("proxy", True, f"{host}:{port} 已连通", "", ms)
    except TimeoutError:
        ms = int((time.perf_counter() - t0) * 1000)
        return _item("proxy", False, f"{host}:{port} 连接超时", fix, ms)
    except OSError as exc:
        ms = int((time.perf_counter() - t0) * 1000)
        if _refused(exc):
            return _item("proxy", False, f"{host}:{port} 连接被拒绝", fix, ms)
        return _item("proxy", False, f"{host}:{port} 连接失败", fix, ms)


def register_check(key: str, fn) -> None:
    """替换某一项自检。本期只开放 mini_task，T3 在这里接上真实执行引擎。"""
    if key != "mini_task":
        return
    if fn is None:
        _CHECK_FN.pop(key, None)
    elif callable(fn):
        _CHECK_FN[key] = fn


def _default_mini(_session_id: str) -> dict:
    return {"ok": False, "reason": "执行引擎未接入", "fix": "接入执行引擎后重新自检"}


def _check_mini(session_id: str) -> dict:
    t0 = time.perf_counter()
    fn = _CHECK_FN.get("mini_task") or _default_mini
    try:
        got = fn(session_id) or {}
    except Exception:
        got = {"ok": False, "reason": "最小任务执行失败", "fix": "接入执行引擎后重新自检"}
    if not isinstance(got, dict):
        got = {"ok": False, "reason": "最小任务执行失败", "fix": "接入执行引擎后重新自检"}
    ms = int((time.perf_counter() - t0) * 1000)
    ok = bool(got.get("ok"))
    reason = got.get("reason") or ("已写回" if ok else "最小任务未通过")
    return _item("mini_task", ok, reason, got.get("fix") or "", ms)


def _check_fetch(ok: bool = False) -> dict:
    if ok:
        return _item("fetch_back", True, "派单方已取回自检结果", "", 0)
    return _item("fetch_back", False, "等待派单方取回自检结果", "由本会话派单方取回自检任务结果", 0)


def run_checks(session_id: str) -> tuple[list, str]:
    gov = _gov()
    pol = settings(G.get_policy(gov)) if gov else settings(None)
    exe = _check_exe(pol)
    login, via = _check_login(str(pol.get("grok_exe") or ""))
    proxy = _check_proxy(str(pol.get("proxy") or ""))
    return [exe, login, proxy, _check_mini(session_id), _check_fetch(False)], via


def _judge(items: list) -> str:
    by = {it["key"]: it for it in items}
    if any(not by.get(k, {}).get("ok") for k in _HARD_CHECKS):
        return "check_failed"
    if not by.get("fetch_back", {}).get("ok"):
        return "checking"
    return "active"


def _parse_checks(raw) -> tuple[list, str]:
    try:
        doc = json.loads(raw or "{}")
    except (TypeError, json.JSONDecodeError):
        return [], ""
    if isinstance(doc, list):
        items, via = doc, ""
    elif isinstance(doc, dict):
        items, via = doc.get("items") or [], str(doc.get("login_via") or "")
    else:
        return [], ""
    out = []
    for it in items:
        if not isinstance(it, dict) or not it.get("key"):
            continue
        key = str(it["key"])
        try:
            ms = int(it.get("ms") or 0)
        except (TypeError, ValueError):
            ms = 0
        out.append(_item(key, bool(it.get("ok")), it.get("reason") or "", it.get("fix") or "", ms))
    return out, via


def _dump_checks(items: list, via: str) -> str:
    return json.dumps(
        {"items": items, "checked_at": time.time(), "login_via": via},
        ensure_ascii=False, separators=(",", ":"),
    )


def _merge_fetch(old_items: list, new_items: list) -> list:
    """重新自检写回时，保留刚刚已经被取回的第 5 项，避免覆盖并发的 mark_fetch_ok。"""
    prev = next((it for it in old_items if it.get("key") == "fetch_back" and it.get("ok")), None)
    if not prev:
        return new_items
    return [prev if it.get("key") == "fetch_back" else it for it in new_items]


def _read_state(gov: str, sid: str) -> str:
    with G.ro(gov) as c:
        row = c.execute("SELECT state FROM liantiao_sessions WHERE id=?", (sid,)).fetchone()
    return row["state"] if row else ""


def _store_checks(gov: str, sid: str, items: list, via: str, trigger: str) -> str | None:
    saved = None
    for _ in range(4):
        with G.tx(gov) as c:
            row = c.execute(
                "SELECT state, revision, expires_at, closed_at, check_json FROM liantiao_sessions WHERE id=?",
                (sid,),
            ).fetchone()
            if not row:
                return None
            if row["closed_at"] is not None or row["state"] in _TERMINAL:
                return row["state"]
            if row["state"] not in _RECHECK:
                return row["state"]
            if float(row["expires_at"] or 0) <= time.time():
                return row["state"]
            old_items, old_via = _parse_checks(row["check_json"])
            merged = _merge_fetch(old_items, items)
            new_state = _judge(merged)
            blob = _dump_checks(merged, via or old_via)
            if _cas(c, sid, int(row["revision"]), {"state": new_state, "check_json": blob}):
                saved = (row["state"], new_state)
                break
    if not saved:
        return None
    old, new_state = saved
    _audit("liantiao_session", sid, new_state, new_state == "active", f"{trigger} {old}→{new_state}")
    return new_state


def _live_row(c):
    marks = ",".join("?" * len(_LIVE))
    return c.execute(
        f"SELECT id FROM liantiao_sessions WHERE state IN ({marks}) ORDER BY opened_at DESC LIMIT 1",
        _LIVE,
    ).fetchone()


def _mint_code(now: float, minutes: int) -> tuple[str, str, str, float]:
    code = f"{secrets.randbelow(1_000_000):06d}"
    salt_hex = secrets.token_bytes(16).hex()
    return code, salt_hex, _hash(salt_hex, code), now + minutes * 60


def _insert_code(c, sid: str, now: float, minutes: int) -> tuple[str, float]:
    """为这个会话追加一张协调码。不把其他会话或本会话尚未使用的码标成 superseded。明文只随返回值离开，不写日志。"""
    code, salt_hex, digest, expires = _mint_code(now, minutes)
    c.execute(
        "INSERT INTO liantiao_passcodes(salt, hash, created_at, expires_at, attempts, session_id) VALUES(?,?,?,?,0,?)",
        (salt_hex, digest, now, expires, sid),
    )
    return code, expires


def _open_awaiting(c, now: float, sess_minutes: int) -> str:
    sid = _next_id(c, datetime.datetime.now())
    exp = now + sess_minutes * 60
    c.execute(
        "INSERT INTO liantiao_sessions(id, state, dispatcher, executor, dispatcher_key, dispatcher_display,"
        " conn_tag, opened_at, expires_at, closed_at, close_reason, check_json, recheck_requested,"
        " extend_requested, revision) VALUES(?,?,?,?,?,?,?,?,?,NULL,'','{}',0,0,1)",
        (sid, "awaiting_bind", "", "", "", "", "", now, exp),
    )
    return sid


def begin_coordination(gov: str):
    """本机新建协调流程：每次都新建一个 awaiting_bind 会话，并只给它签发一张协调码。

    不复用已有会话，不返回 SESSION_BUSY，也不作废其他会话尚未使用的码。
    返回 (会话编号, 明文, 到期 unix 秒)。明文不得写入日志。
    """
    _ready(gov)
    pol = settings(G.get_policy(gov))
    now = time.time()
    with G.tx(gov) as c:
        sid = _open_awaiting(c, now, int(pol["session_minutes"]))
        code, expires = _insert_code(c, sid, now, int(pol["passcode_minutes"]))
    return sid, code, expires


def issue_code(gov: str, session_id: str):
    """给一个尚未结束的会话再追加一张协调码，不新建会话，也不作废任何未使用的码。

    界面「新建协调流程」不走这里。会话不存在或已结束时返回 None。
    """
    _ready(gov)
    sid = str(session_id or "").strip()
    pol = settings(G.get_policy(gov))
    now = time.time()
    with G.tx(gov) as c:
        row = c.execute("SELECT state, closed_at FROM liantiao_sessions WHERE id=?", (sid,)).fetchone()
        if not row or row["state"] in _TERMINAL or row["closed_at"] is not None:
            return None
        return _insert_code(c, sid, now, int(pol["passcode_minutes"]))


def _cell(row, name: str, default=""):
    try:
        val = row[name]
    except (IndexError, KeyError):
        return default
    return default if val is None else val


_PASS_SQL = (
    "SELECT id, salt, hash, expires_at, used_at, used_by, attempts, session_id "
    "FROM liantiao_passcodes ORDER BY id DESC"
)
# 限频按治理库分开计，同一进程里的多个库不会互相占额度。
_PASS_LOCK = threading.Lock()
_AUDIT_LOCK = threading.Lock()
_PASS_ACTOR_HITS: dict = {}
_PASS_GLOBAL_HITS: dict = {}
_AUDIT_REASONS = frozenset({
    "bound", "disabled", "bad_argument", "session_unbound", "unidentified",
    "session_closed", "session_expired", "rate_limited",
    "passcode_wrong", "passcode_expired", "passcode_used", "passcode_none", "locked",
})
_PASSCODE_AUDIT = {
    "PASSCODE_WRONG": "passcode_wrong",
    "PASSCODE_EXPIRED": "passcode_expired",
    "PASSCODE_USED": "passcode_used",
    "PASSCODE_NONE": "passcode_none",
    "PASSCODE_LOCKED": "locked",
}


def _passcode_limits() -> tuple[int, int, int]:
    """窗口秒数、每调用方次数、全局次数。环境变量优先于常量。"""
    def pick(name: str, default: int) -> int:
        raw = os.environ.get(name, "").strip()
        if re.fullmatch(r"[1-9]\d{0,5}", raw):
            return int(raw)
        return default if default > 0 else 1

    return (
        pick(_PASSCODE_WINDOW_ENV, _PASSCODE_WINDOW_SEC),
        pick(_PASSCODE_ACTOR_ENV, _PASSCODE_ACTOR_MAX),
        pick(_PASSCODE_GLOBAL_ENV, _PASSCODE_GLOBAL_MAX),
    )


def _rate_scope(gov: str) -> str:
    try:
        return os.path.normcase(os.path.abspath(gov))
    except (OSError, ValueError):
        return str(gov or "")


def _caller_limit_key(actor: dict) -> str:
    """限频桶用规范化后的调用方身份，不使用协调码。"""
    return "|".join((
        str(actor.get("key") or ""),
        str(actor.get("source") or ""),
        str(actor.get("type") or ""),
    ))


def _passcode_rate_blocked(gov: str, actor: dict, now: float) -> bool:
    """滑动窗口已满则拒绝。放行的尝试才计入窗口。"""
    window, actor_max, global_max = _passcode_limits()
    scope = _rate_scope(gov)
    caller = _caller_limit_key(actor)
    with _PASS_LOCK:
        gkey = scope
        akey = scope + "\0" + caller
        global_hits = [t for t in _PASS_GLOBAL_HITS.get(gkey, []) if now - t < window]
        actor_hits = [t for t in _PASS_ACTOR_HITS.get(akey, []) if now - t < window]
        if len(global_hits) >= global_max or len(actor_hits) >= actor_max:
            _PASS_GLOBAL_HITS[gkey] = global_hits
            _PASS_ACTOR_HITS[akey] = actor_hits
            return True
        global_hits.append(now)
        actor_hits.append(now)
        _PASS_GLOBAL_HITS[gkey] = global_hits
        _PASS_ACTOR_HITS[akey] = actor_hits
        return False


def _data_root() -> Path | None:
    """ZERO-Data 根（批 1 各子任务共用，合并时统一成一个定义）。

    顺序：ZERO_DATA_ROOT 环境变量 → 服务命名空间 STORAGE.root → NS.DATA_ROOT →
    从 JOB_DIR/MCP_JOBDIR 推断。都没有就返回 None，由调用方决定退路。
    """
    env = str(os.environ.get("ZERO_DATA_ROOT") or "").strip()
    if env:
        return Path(env).resolve()
    storage = NS.get("STORAGE")
    root = getattr(storage, "root", None) if storage is not None else None
    if root:
        return Path(str(root)).resolve()
    data = NS.get("DATA_ROOT")
    if data:
        return Path(str(data)).resolve()
    job = NS.get("JOB_DIR") or os.environ.get("MCP_JOBDIR") or ""
    if not job:
        return None
    job_path = Path(str(job)).resolve()
    for parent in (job_path, *job_path.parents):
        if parent.name.casefold() == "zero-data":
            return parent
    if job_path.parent.name.casefold() == "work":
        return job_path.parent.parent
    return job_path.parent


def _passcode_audit(actor: dict, session: str, result: str, reason: str) -> None:
    """追加一行绑定审计。失败只记日志，不影响绑定结果。不写码值，也不写码的哈希。"""
    try:
        reason_text = reason if reason in _AUDIT_REASONS else "other"
        actor_text = str((actor or {}).get("key") or "").replace("\r", " ").replace("\n", " ")[:200]
        session_text = str(session or "").replace("\r", " ").replace("\n", " ")[:80]
        rec = {
            "ts": round(time.time(), 3),
            "actor": actor_text,
            "session": session_text,
            "result": "ok" if result == "ok" else "denied",
            "reason": reason_text,
        }
        line = json.dumps(rec, ensure_ascii=False, separators=(",", ":"))
        month = datetime.datetime.now().strftime("%Y%m")
        root = _data_root()
        if root is None:
            # 没有 STORAGE / ZERO_DATA_ROOT / JOB_DIR：不写到模块目录，只记日志。
            _log(None, "协调码审计跳过：未找到 ZERO-Data 根")
            return
        folder = Path(root) / "liantiao" / "opt" / "audit"
        path = folder / f"passcode-{month}.jsonl"
        with _AUDIT_LOCK:
            folder.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
    except Exception as exc:
        _log(None, f"协调码审计写入失败：{type(exc).__name__}")


def _bind_out(actor: dict, result: dict, reason: str, session: str = "") -> dict:
    outcome = "ok" if isinstance(result, dict) and result.get("ok") else "denied"
    who = actor if isinstance(actor, dict) else {}
    _passcode_audit(who, session, outcome, reason)
    return result


def _public_passcode() -> dict:
    """码错误、过期、已用、锁定、限频对外都是这一条，不带内部原因。"""
    return {
        "ok": False, "code": "PASSCODE_INVALID", "reason": "PASSCODE_INVALID",
        "detail": "协调码无效", "id": "", "released": False,
    }


def _match_passcode(rows, text: str):
    """常量时间比较全部候选。命中第一张后仍把剩下的哈希算完。"""
    matched = None
    sample = "" if text is None else str(text)
    for row in rows:
        digest = _hash(row["salt"] or "", sample)
        if _eq(digest, (row["hash"] or "").lower()) and matched is None:
            matched = row
    return matched


def _coord_rows(c):
    rows = c.execute(_PASS_SQL).fetchall()
    return [row for row in rows if str(_cell(row, "session_id"))]


def _session_fate(c, sid: str, now: float) -> str:
    """会话已结束或已到期时返回原因，否则返回空字符串。不改库。"""
    if not sid:
        return "SESSION_CLOSED"
    sess = c.execute(
        "SELECT state, closed_at, expires_at FROM liantiao_sessions WHERE id=?", (sid,),
    ).fetchone()
    if not sess or sess["state"] in _TERMINAL or sess["closed_at"] is not None:
        return "SESSION_CLOSED"
    if float(sess["expires_at"] or 0) <= now:
        return "SESSION_EXPIRED"
    return ""


def _peek_session_block(gov: str, text: str, now: float) -> tuple[str, str]:
    """码能对上、且会话已结束或已到期时返回 (原因, 会话编号)。只读，不消耗码。"""
    sample = "" if text is None else str(text).strip()
    if not sample:
        return "", ""
    with G.ro(gov) as c:
        matched = _match_passcode(_coord_rows(c), sample)
        if matched is None:
            return "", ""
        sid = str(_cell(matched, "session_id"))
        fate = _session_fate(c, sid, now)
        if fate:
            return fate, sid
    return "", ""


def _take_code_c(c, text: str, who_text: str, now: float) -> tuple[bool, str, str]:
    """在当前写事务里校验并作废协调码。会话已结束或已到期时不改 used_at。

    成功返回 (True, "", 会话编号)。失败返回 (False, 内部原因, 会话编号或空)。
    同一条未使用码错满 _LOCK_AFTER 次后作废（used_by=locked），原因是 PASSCODE_LOCKED。
    条件更新保证并发下同一张码只有一次把 used_at 从空写成已用。
    session_id 为空的旧口令行不参与。
    """
    coord = _coord_rows(c)
    if not coord:
        return False, "PASSCODE_NONE", ""
    matched = _match_passcode(coord, text)
    if matched is not None:
        sid = str(_cell(matched, "session_id"))
        if matched["used_at"]:
            why = "PASSCODE_LOCKED" if str(_cell(matched, "used_by")) == "locked" else "PASSCODE_USED"
            return False, why, sid
        if float(matched["expires_at"] or 0) <= now:
            return False, "PASSCODE_EXPIRED", sid
        fate = _session_fate(c, sid, now)
        if fate:
            return False, fate, sid
        c.execute(
            "UPDATE liantiao_passcodes SET used_at=?, used_by=? WHERE id=? AND used_at IS NULL",
            (now, who_text, matched["id"]),
        )
        if c.execute("SELECT changes()").fetchone()[0] == 0:
            return False, "PASSCODE_USED", sid
        return True, "", sid
    # 多张未使用的协调码并存时，错码不能算到其中任意一张上，否则会锁死别的会话。
    unused = [row for row in coord if not row["used_at"]]
    target = unused[0] if len(unused) == 1 else None
    if target is not None:
        attempts = int(target["attempts"] or 0) + 1
        sid = str(_cell(target, "session_id"))
        if attempts >= _LOCK_AFTER:
            c.execute(
                "UPDATE liantiao_passcodes SET attempts=?, used_at=?, used_by='locked' WHERE id=? AND used_at IS NULL",
                (attempts, now, target["id"]),
            )
            if c.execute("SELECT changes()").fetchone()[0] == 0:
                return False, "PASSCODE_USED", sid
            return False, "PASSCODE_LOCKED", sid
        c.execute("UPDATE liantiao_passcodes SET attempts=? WHERE id=?", (attempts, target["id"]))
        return False, "PASSCODE_WRONG", sid
    return False, "PASSCODE_WRONG", ""


def _callback_ok(url: str) -> bool:
    if not url:
        return True
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def _promote(c, sid: str) -> str:
    """有放行的参与方则会话进入 active；已绑定但都没放行则 awaiting_confirm。终态不动。"""
    row = c.execute("SELECT state, revision, closed_at FROM liantiao_sessions WHERE id=?", (sid,)).fetchone()
    if not row or row["state"] in _TERMINAL or row["closed_at"] is not None:
        return row["state"] if row else ""
    released = c.execute(
        "SELECT COUNT(*) AS n FROM liantiao_parties WHERE session_id=? AND released=1", (sid,),
    ).fetchone()["n"]
    parties = c.execute(
        "SELECT COUNT(*) AS n FROM liantiao_parties WHERE session_id=?", (sid,),
    ).fetchone()["n"]
    if int(released or 0) > 0:
        new = "active"
    elif int(parties or 0) > 0:
        new = "awaiting_confirm"
    else:
        new = "awaiting_bind"
    if row["state"] != new:
        _cas(c, sid, int(row["revision"]), {"state": new})
    return new


def _upsert_party(c, sid: str, actor: dict, url: str, probe: str, salt: str, digest: str, deadline, now: float) -> None:
    c.execute(
        "INSERT INTO liantiao_parties(session_id, dispatcher_key, dispatcher_name, dispatcher_version,"
        " dispatcher_display, conn_tag, callback_url, probe, nonce_salt, nonce_hash, probe_deadline,"
        " released, confirm_requested, reject_requested, decision, created_at, updated_at)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,0,0,0,'',?,?)"
        " ON CONFLICT(session_id, dispatcher_key) DO UPDATE SET"
        " dispatcher_name=excluded.dispatcher_name, dispatcher_version=excluded.dispatcher_version,"
        " dispatcher_display=excluded.dispatcher_display, conn_tag=excluded.conn_tag,"
        " callback_url=excluded.callback_url, probe=excluded.probe, nonce_salt=excluded.nonce_salt,"
        " nonce_hash=excluded.nonce_hash, probe_deadline=excluded.probe_deadline, released=0,"
        " confirm_requested=0, reject_requested=0, decision='', updated_at=excluded.updated_at",
        (sid, actor["key"], actor["client_name"][:80], actor["client_version"][:40],
         actor["display"], conn_tag(actor["key"]), url[:500], probe, salt, digest, deadline, now, now),
    )


def _bind_view(sid: str, state: str, released: bool, probe: str, tag: str, message: str = "") -> dict:
    return {
        "ok": True, "id": sid, "state": state, "released": bool(released), "probe": probe,
        "conn_tag": tag, "code": "", "detail": "", "message": message,
    }


def _mark_manual(gov: str, sid: str, key: str) -> None:
    now = time.time()
    with G.tx(gov) as c:
        c.execute(
            "UPDATE liantiao_parties SET probe='manual', nonce_salt='', nonce_hash='', updated_at=?"
            " WHERE session_id=? AND dispatcher_key=? AND probe='pending'",
            (now, sid, key),
        )


def _read_party(gov: str, sid: str, key: str):
    with G.ro(gov) as c:
        return c.execute(
            "SELECT * FROM liantiao_parties WHERE session_id=? AND dispatcher_key=?",
            (sid, key),
        ).fetchone()


def bind_session(actor, code, callback_url: str = "") -> dict:
    """用协调码把当前连接登记为会话的派单方，并向回调地址发探测。

    顺序：身份 → identified 为 false 直接拒绝 → 会话已结束或已到期则拒绝 → 限频 →
    同一事务里校验并作废协调码 → 绑定。
    未识别、会话已结束或已到期都不消耗码，也不计入错误次数。
    码错误、过期、已用、锁定和限频对外都是 PASSCODE_INVALID。
    """
    actor = _norm_actor(actor)
    gov = _gov()
    if not gov:
        return _bind_out(actor, _denied("LIANTIAO_DISABLED", "没有治理库"), "disabled")
    _ready(gov)
    if not enabled():
        detail = _REASON_TEXT["LIANTIAO_DISABLED"]
        reject(actor, "bind_session", "LIANTIAO_DISABLED", detail)
        return _bind_out(actor, _denied("LIANTIAO_DISABLED", detail), "disabled")
    url = "" if callback_url is None else str(callback_url).strip()
    if not _callback_ok(url):
        reject(actor, "bind_session", "回调地址无效", "")
        denied = {"ok": False, "code": "BAD_ARGUMENT", "reason": "回调地址无效", "detail": "", "id": "", "released": False}
        return _bind_out(actor, denied, "bad_argument")
    if actor["source"] == "none" or not actor["key"]:
        detail = "无法识别连接，需要保持同一 MCP 会话（请在请求头提供 x-zero-conversation-id，或保持同一个 MCP 会话后再绑定）"
        reject(actor, "bind_session", "SESSION_UNBOUND", detail)
        return _bind_out(actor, _denied("SESSION_UNBOUND", detail), "session_unbound")
    if not actor.get("identified", True):
        detail = "无法确认调用方身份，需要保持同一 MCP 会话（请在请求头提供 x-zero-conversation-id，或保持同一个 MCP 会话后再绑定）"
        reject(actor, "bind_session", "SESSION_UNBOUND", detail)
        return _bind_out(actor, _denied("SESSION_UNBOUND", detail), "unidentified")

    now = time.time()
    text = "" if code is None else str(code).strip()
    fate, fate_sid = _peek_session_block(gov, text, now)
    if fate == "SESSION_CLOSED":
        reject(actor, "bind_session", "会话已结束", fate_sid)
        denied = {"ok": False, "code": "SESSION_CLOSED", "reason": "会话已结束", "detail": fate_sid, "id": fate_sid, "released": False}
        return _bind_out(actor, denied, "session_closed", fate_sid)
    if fate == "SESSION_EXPIRED":
        reject(actor, "bind_session", "SESSION_EXPIRED", fate_sid)
        return _bind_out(actor, _denied("SESSION_EXPIRED", "会话已到期", fate_sid), "session_expired", fate_sid)
    if _passcode_rate_blocked(gov, actor, now):
        with G.tx(gov) as c:
            _reject_c(c, actor, "bind_session", "rate_limited", "")
        _audit("bind_session", "", "reject", False, "rate_limited")
        return _bind_out(actor, _public_passcode(), "rate_limited")

    nonce = secrets.token_hex(16) if url else ""
    salt = secrets.token_bytes(16).hex() if url else ""
    digest = _hash(salt, nonce) if url else ""
    deadline = now + _PROBE_SEC if url else None
    probe = "pending" if url else "manual"
    denied = None
    denied_reason = ""
    denied_sid = ""
    bound = None
    with G.tx(gov) as c:
        ok, why, sid = _take_code_c(c, text, _source_label(actor)[:200], now)
        if not ok:
            if why == "SESSION_CLOSED":
                _reject_c(c, actor, "bind_session", "会话已结束", sid)
                denied = {"ok": False, "code": "SESSION_CLOSED", "reason": "会话已结束", "detail": sid, "id": sid, "released": False}
                denied_reason, denied_sid = "session_closed", sid
            elif why == "SESSION_EXPIRED":
                _reject_c(c, actor, "bind_session", "SESSION_EXPIRED", sid)
                denied = _denied("SESSION_EXPIRED", "会话已到期", sid)
                denied_reason, denied_sid = "session_expired", sid
            else:
                detail = _REASON_TEXT.get(why, "协调码无效")
                _reject_c(c, actor, "bind_session", why, detail)
                denied = _public_passcode()
                denied_reason = _PASSCODE_AUDIT.get(why, "passcode_wrong")
                denied_sid = sid
        else:
            sess = c.execute("SELECT * FROM liantiao_sessions WHERE id=?", (sid,)).fetchone()
            if not sess or sess["state"] in _TERMINAL or sess["closed_at"] is not None:
                _reject_c(c, actor, "bind_session", "会话已结束", sid)
                denied = {"ok": False, "code": "SESSION_CLOSED", "reason": "会话已结束", "detail": sid, "id": sid, "released": False}
                denied_reason, denied_sid = "session_closed", sid
            elif float(sess["expires_at"] or 0) <= now:
                _reject_c(c, actor, "bind_session", "SESSION_EXPIRED", sid)
                denied = _denied("SESSION_EXPIRED", "会话已到期", sid)
                denied_reason, denied_sid = "session_expired", sid
            else:
                if not (sess["dispatcher_key"] or ""):
                    c.execute(
                        "UPDATE liantiao_sessions SET dispatcher=?, dispatcher_key=?, dispatcher_display=?, conn_tag=?,"
                        " revision=revision+1 WHERE id=? AND dispatcher_key=''",
                        (actor["client_name"][:80], actor["key"], actor["display"], conn_tag(actor["key"]), sid),
                    )
                _upsert_party(c, sid, actor, url, probe, salt, digest, deadline, now)
                state = _promote(c, sid)
                bound = (sid, state, conn_tag(actor["key"]))
    if denied is not None:
        _audit("bind_session", denied.get("id") or "", "reject", False, f"{denied['code']} {denied.get('detail') or ''}")
        return _bind_out(actor, denied, denied_reason, denied_sid)
    sid, state, tag = bound
    _audit("liantiao_party", sid, "bind", True, "已绑定派单方")
    if not url:
        return _bind_out(actor, _bind_view(sid, state, False, "manual", tag, _MANUAL_MSG), "bound", sid)
    posted = _post_json(url, {"type": "liantiao_probe", "session_id": sid, "nonce": nonce})
    party = _read_party(gov, sid, actor["key"])
    if party is not None and (party["probe"] or "") == "push":
        view = _bind_view(sid, _read_state(gov, sid) or state, True, "push", tag, "可以推送，已放行")
        return _bind_out(actor, view, "bound", sid)
    if not posted:
        _mark_manual(gov, sid, actor["key"])
        _audit("liantiao_probe", sid, "manual", False, "回调没有接受探测")
        view = _bind_view(sid, _read_state(gov, sid) or "awaiting_confirm", False, "manual", tag, _MANUAL_MSG)
        return _bind_out(actor, view, "bound", sid)
    return _bind_out(actor, _bind_view(sid, state, False, "pending", tag, "探测已发出，请原样回传编号"), "bound", sid)


def probe_ack(actor, session_id, nonce) -> dict:
    """派单方回传探测编号。相符才标为可推送并放行。编号不符则改为需手动取，且不再接受迟到的正确编号。"""
    actor = _norm_actor(actor)
    sid = str(session_id or "").strip()
    got = "" if nonce is None else str(nonce).strip()
    gov = _gov()
    if not gov:
        return _denied("LIANTIAO_DISABLED", "没有治理库", sid)
    _ready(gov)
    if actor["source"] == "none" or not actor["key"]:
        detail = "无法识别连接，需要保持同一 MCP 会话"
        reject(actor, "probe_ack", "SESSION_UNBOUND", detail)
        return _denied("SESSION_UNBOUND", detail, sid)
    now = time.time()
    outcome = None
    with G.tx(gov) as c:
        sess = c.execute("SELECT * FROM liantiao_sessions WHERE id=?", (sid,)).fetchone()
        if not sess:
            _reject_c(c, actor, "probe_ack", "会话编号不匹配", sid)
            outcome = ("deny", "SESSION_MISMATCH", "会话编号不匹配")
        elif sess["state"] in _TERMINAL or sess["closed_at"] is not None:
            _reject_c(c, actor, "probe_ack", "会话已结束", sid)
            outcome = ("deny", "SESSION_CLOSED", "会话已结束")
        else:
            party = c.execute(
                "SELECT * FROM liantiao_parties WHERE session_id=? AND dispatcher_key=?",
                (sid, actor["key"]),
            ).fetchone()
            if not party:
                _reject_c(c, actor, "probe_ack", "非本会话派单方", sid)
                outcome = ("deny", "NOT_DISPATCHER", "非本会话派单方")
            elif (party["decision"] or "") == "rejected":
                _reject_c(c, actor, "probe_ack", "RELEASE_REJECTED", sid)
                outcome = ("deny", "RELEASE_REJECTED", "用户已拒绝放行")
            elif (party["probe"] or "") == "push" and int(party["released"] or 0) == 1:
                outcome = ("push",)
            else:
                fresh = (party["nonce_hash"] or "") and (not party["probe_deadline"] or float(party["probe_deadline"]) >= now)
                digest = _hash(party["nonce_salt"] or "", got) if fresh else ""
                if fresh and _eq(digest, (party["nonce_hash"] or "").lower()):
                    c.execute(
                        "UPDATE liantiao_parties SET probe='push', released=1, nonce_salt='', nonce_hash='',"
                        " updated_at=? WHERE id=?",
                        (now, party["id"]),
                    )
                    state = _promote(c, sid)
                    outcome = ("acked", state)
                else:
                    c.execute(
                        "UPDATE liantiao_parties SET probe='manual', nonce_salt='', nonce_hash='', updated_at=? WHERE id=?",
                        (now, party["id"]),
                    )
                    state = _promote(c, sid)
                    outcome = ("manual", state, "编号不符" if fresh else "探测已超时")
    if outcome is None:
        return _denied("REVISION_CONFLICT", sid=sid)
    if outcome[0] == "deny":
        _audit("probe_ack", sid, "reject", False, outcome[2])
        return {"ok": False, "code": outcome[1], "reason": outcome[2], "detail": sid, "id": sid, "released": False}
    if outcome[0] == "push":
        return _bind_view(sid, _read_state(gov, sid) or "active", True, "push", conn_tag(actor["key"]), "可以推送，已放行")
    if outcome[0] == "acked":
        _audit("liantiao_probe", sid, "push", True, "接收能力探测通过")
        return _bind_view(sid, outcome[1], True, "push", conn_tag(actor["key"]), "可以推送，已放行")
    _audit("liantiao_probe", sid, "manual", False, outcome[2])
    return _bind_view(sid, outcome[1], False, "manual", conn_tag(actor["key"]), _MANUAL_MSG)


def request_release(gov: str, session_id: str, dispatcher_key: str, accept: bool) -> bool:
    """只写下确认或拒绝意图。真正放行由 sweep 执行。dispatcher_key 为空时作用于该会话的全部参与方。"""
    _ready(gov)
    sid = str(session_id or "").strip()
    key = "" if dispatcher_key is None else str(dispatcher_key)
    col = "confirm_requested" if accept else "reject_requested"
    other = "reject_requested" if accept else "confirm_requested"
    now = time.time()
    with G.tx(gov) as c:
        if key:
            c.execute(
                f"UPDATE liantiao_parties SET {col}=1, {other}=0, updated_at=? WHERE session_id=? AND dispatcher_key=?",
                (now, sid, key),
            )
        else:
            c.execute(
                f"UPDATE liantiao_parties SET {col}=1, {other}=0, updated_at=? WHERE session_id=?",
                (now, sid),
            )
        return c.execute("SELECT changes()").fetchone()[0] > 0


def confirm_release(actor, session_id, accept: bool = False) -> dict:
    """本机用户确认或拒绝。网页端派单方会被拒绝，不能自己放行。"""
    actor = _norm_actor(actor)
    sid = str(session_id or "").strip()
    gov = _gov()
    if not gov:
        return _denied("LIANTIAO_DISABLED", "没有治理库", sid)
    _ready(gov)
    if not _is_ui(actor):
        detail = "请用户在 ZERO 界面确认或拒绝"
        reject(actor, "confirm_release", "NOT_USER", detail)
        return _denied("NOT_USER", detail, sid)
    if not request_release(gov, sid, "", bool(accept)):
        return _fail_call("会话编号不匹配", sid)
    sweep()
    with G.ro(gov) as c:
        sess = c.execute("SELECT state FROM liantiao_sessions WHERE id=?", (sid,)).fetchone()
        party = c.execute(
            "SELECT 1 FROM liantiao_parties WHERE session_id=? AND released=1 LIMIT 1", (sid,),
        ).fetchone()
    released = party is not None and bool(accept)
    return {
        "ok": True, "id": sid, "state": sess["state"] if sess else "",
        "released": released, "code": "", "detail": "",
    }


def open_session(actor, passcode) -> dict:
    """旧入口。v3 不再在这里建会话或跑自检；没有回调地址时记为需手动取。"""
    return bind_session(actor, passcode, "")


def register_session_end(fn):
    """注册会话结束钩子。默认没有钩子，on_session_end 什么也不做。T3 用它把未完成任务标为中断。"""
    if callable(fn) and fn not in _END_HOOKS:
        _END_HOOKS.append(fn)
    return fn


def on_session_end(sid: str) -> None:
    """会话进入 closed / expired / stopped 后调用。未完成任务标为中断，再跑钩子。

    关闭原因是「会话到期」时，创建时勾了「允许会话结束后继续」的任务不停。
    紧急停止、总开关和手动关闭仍然全部停下。
    """
    reason = ""
    gov = _gov()
    if gov:
        try:
            with G.ro(gov) as c:
                row = c.execute(
                    "SELECT state, close_reason FROM liantiao_sessions WHERE id=?", (sid,),
                ).fetchone()
            if row:
                reason = str(row["close_reason"] or "")
                if not reason and str(row["state"] or "") == "expired":
                    reason = "会话到期"
        except Exception:
            reason = ""
    try:
        _interrupt_session(sid, reason)
    except Exception:
        _log(None, f"联调会话结束中断任务失败：{sid}")
    for fn in list(_END_HOOKS):
        try:
            fn(sid)
        except Exception:
            _log(None, f"联调会话结束钩子失败：{sid}")


def _executor_actor(actor: dict) -> bool:
    for field in ("type", "source", "role"):
        if str(actor.get(field) or "").strip().lower() == "executor":
            return True
    return False


def _named_executor(c, actor: dict, sid: str) -> bool:
    """调用方显示名对得上本会话某条任务的执行方时，按执行方拒绝关闭。空名不当执行方。"""
    raw = str(actor.get("client_name") or actor.get("display") or "").strip()
    if not raw:
        return False
    canon = _canon_executor(raw)
    rows = c.execute("SELECT executor FROM liantiao_tasks WHERE session_id=?", (sid,)).fetchall()
    for item in rows:
        text = str(item["executor"] or "").strip()
        if text and _canon_executor(text) == canon:
            return True
    return False


def _close_block(c, actor: dict, row) -> tuple[str, str] | None:
    """允许关闭时返回 None。否则返回 (稳定错误码, 写入拒收表的原因)。

    允许的只有本机界面，以及该会话里已经绑定的派单方（parties 行，或会话上留下的派单方键）。
    """
    if _is_ui(actor):
        return None
    key = actor.get("key") or ""
    sid = row["id"]
    if key and key == (row["dispatcher_key"] or ""):
        return None
    if key:
        hit = c.execute(
            "SELECT 1 FROM liantiao_parties WHERE session_id=? AND dispatcher_key=? LIMIT 1",
            (sid, key),
        ).fetchone()
        if hit:
            return None
        other = c.execute(
            "SELECT 1 FROM liantiao_parties WHERE dispatcher_key=? AND session_id<>? LIMIT 1",
            (key, sid),
        ).fetchone()
        if other:
            return "CLOSE_OTHER_SESSION", "其他会话的参与方不能关闭本会话"
    if _executor_actor(actor) or _named_executor(c, actor, sid):
        return "CLOSE_EXECUTOR", "执行方不能关闭会话"
    return "CLOSE_UNBOUND", "未绑定的调用方不能关闭会话"


def close_session(actor, sid, reason: str = "手动关闭") -> dict:
    """本机界面或本会话已绑定的派单方可以关闭。其他调用一律拒收。只结束这一个会话。"""
    actor = _norm_actor(actor)
    sid = str(sid or "").strip()
    why = (reason or "手动关闭").strip()[:200] or "手动关闭"
    gov = _gov()
    if not gov:
        return _denied("LIANTIAO_DISABLED", "没有治理库", sid)
    _ready(gov)
    outcome = None
    for _ in range(3):
        with G.tx(gov) as c:
            row = c.execute("SELECT * FROM liantiao_sessions WHERE id=?", (sid,)).fetchone()
            if not row:
                _reject_c(c, actor, "close_session", "会话编号不匹配", sid)
                outcome = ("deny", "SESSION_MISMATCH", "会话编号不匹配")
                break
            blocked = _close_block(c, actor, row)
            if blocked:
                _reject_c(c, actor, "close_session", blocked[1], sid)
                outcome = ("deny", blocked[0], blocked[1])
                break
            if row["state"] in _TERMINAL:
                outcome = ("terminal", row["state"])
                break
            fields = {
                "state": "closed", "close_reason": why, "closed_at": time.time(),
                "recheck_requested": 0, "extend_requested": 0,
            }
            if _cas(c, sid, int(row["revision"]), fields):
                outcome = ("closed",)
                break
    if outcome is None or outcome[0] not in ("deny", "terminal", "closed"):
        return _denied("REVISION_CONFLICT", sid=sid)
    if outcome[0] == "deny":
        _audit("close_session", sid, "reject", False, f"{outcome[2]} {sid}")
        return {"ok": False, "code": outcome[1], "reason": outcome[2], "detail": sid, "id": sid, "released": False}
    if outcome[0] == "terminal":
        return {"ok": False, "code": "SESSION_CLOSED", "reason": "会话已结束", "detail": outcome[1], "id": sid, "state": outcome[1], "released": False}
    on_session_end(sid)
    _audit("liantiao_session", sid, "closed", True, why)
    return {"ok": True, "id": sid, "state": "closed", "released": False, "code": "", "detail": why}


def _party_gate(party) -> tuple[str, str] | None:
    """已放行返回 None。否则返回 (错误码, 给人看的原因)。"""
    if party is None:
        return "NOT_DISPATCHER", "非本会话派单方"
    if (party["decision"] or "") == "rejected":
        return "RELEASE_REJECTED", "用户已拒绝放行"
    if int(party["released"] or 0) == 1:
        return None
    if (party["probe"] or "") == "pending":
        return "PROBE_PENDING", "接收能力探测尚未完成"
    return "NOT_RELEASED", _MANUAL_MSG


def assert_dispatcher(actor, sid) -> dict:
    """派活门禁：会话未结束，且当前派单方这一对已经放行。未放行是拒收，不产生失败任务。"""
    actor = _norm_actor(actor)
    sid = str(sid or "").strip()
    gov = _gov()
    if not gov:
        return _denied("LIANTIAO_DISABLED", sid=sid)
    _ready(gov)
    denied = None
    tag = ""
    state = ""
    with G.tx(gov) as c:
        row = c.execute("SELECT * FROM liantiao_sessions WHERE id=?", (sid,)).fetchone()
        if not row:
            _reject_c(c, actor, "assert_dispatcher", "会话编号不匹配", sid)
            denied = ("SESSION_MISMATCH", "会话编号不匹配")
        elif row["state"] in _TERMINAL or row["closed_at"] is not None:
            _reject_c(c, actor, "assert_dispatcher", "会话已结束", sid)
            denied = ("SESSION_CLOSED", "会话已结束")
        elif float(row["expires_at"] or 0) <= time.time():
            _reject_c(c, actor, "assert_dispatcher", "SESSION_EXPIRED", sid)
            denied = ("SESSION_EXPIRED", "会话已到期")
        else:
            party = c.execute(
                "SELECT * FROM liantiao_parties WHERE session_id=? AND dispatcher_key=?",
                (sid, actor["key"] or ""),
            ).fetchone()
            if party is None and row["state"] == "active" and _same_dispatcher(actor, row):
                tag = row["conn_tag"] or ""
                state = row["state"] or "active"
            else:
                gate = _party_gate(party)
                if gate:
                    _reject_c(c, actor, "assert_dispatcher", gate[1], sid)
                    denied = gate
                else:
                    tag = (party["conn_tag"] if party else "") or row["conn_tag"] or ""
                    state = row["state"] or ""
    if denied:
        _audit("assert_dispatcher", sid, "reject", False, f"{denied[1]} {sid}")
        return {"ok": False, "code": denied[0], "reason": denied[1], "detail": sid, "id": sid, "released": False}
    return {"ok": True, "id": sid, "state": state or "active", "released": True, "conn_tag": tag, "code": "", "detail": ""}


def mark_fetch_ok(session_id: str) -> dict:
    """派单方取回自检结果后把第 5 项标为通过。五项都过则放行。"""
    sid = str(session_id or "").strip()
    gov = _gov()
    if not gov or not sid:
        return _denied("CHECK_MISSING", "会话还没有自检结果", sid)
    _ready(gov)
    updated = None
    for _ in range(4):
        with G.tx(gov) as c:
            row = c.execute("SELECT * FROM liantiao_sessions WHERE id=?", (sid,)).fetchone()
            if not row:
                return _denied("SESSION_MISMATCH", "会话编号不匹配", sid)
            if row["state"] in _TERMINAL or row["closed_at"] is not None:
                return {
                    "ok": False, "code": "SESSION_CLOSED", "reason": "会话已结束",
                    "detail": row["state"], "id": sid, "state": row["state"], "released": False,
                }
            if float(row["expires_at"] or 0) <= time.time():
                return _denied("SESSION_EXPIRED", "会话已到期", sid)
            items, via = _parse_checks(row["check_json"])
            if not items:
                return _denied("CHECK_MISSING", "会话还没有自检结果", sid)
            items = [_check_fetch(True) if it["key"] == "fetch_back" else it for it in items]
            new_state = _judge(items)
            if _cas(c, sid, int(row["revision"]), {"state": new_state, "check_json": _dump_checks(items, via)}):
                updated = (row["state"], new_state, items)
                break
    if not updated:
        return _denied("REVISION_CONFLICT", sid=sid)
    old, new_state, items = updated
    if old != new_state:
        _audit("liantiao_session", sid, new_state, new_state == "active", f"fetch_back {old}→{new_state}")
    else:
        _audit("liantiao_session", sid, "fetch_back", True, "派单方已取回自检结果")
    return {"ok": True, "id": sid, "state": new_state, "released": new_state == "active", "checks": items, "code": "", "detail": ""}


def _extend_expiry(row, now: float) -> tuple[float, str]:
    opened = float(row["opened_at"] or now)
    exp = float(row["expires_at"] or now)
    cap = opened + _MAX_SESSION_SEC
    if exp >= cap - 0.001:
        return exp, "已达 12 小时上限"
    return min(exp + _EXTEND_SEC, cap), "延长 30 分钟"


def _end_fields(state: str, reason: str, now: float) -> dict:
    return {
        "state": state, "close_reason": reason, "closed_at": now,
        "recheck_requested": 0, "extend_requested": 0,
    }


def _apply_party_intents(c, now: float) -> list:
    """先处理用户确认/拒绝，再让探测超时落到需手动取。确认赢过同一轮里的超时。"""
    events = []
    rows = c.execute(
        "SELECT * FROM liantiao_parties WHERE confirm_requested=1 OR reject_requested=1"
    ).fetchall()
    for row in rows:
        sess = c.execute("SELECT state, closed_at FROM liantiao_sessions WHERE id=?", (row["session_id"],)).fetchone()
        if not sess or sess["state"] in _TERMINAL or sess["closed_at"] is not None:
            c.execute(
                "UPDATE liantiao_parties SET confirm_requested=0, reject_requested=0, updated_at=? WHERE id=?",
                (now, row["id"]),
            )
            continue
        if int(row["confirm_requested"] or 0):
            probe = "push" if (row["probe"] or "") == "push" else "manual"
            c.execute(
                "UPDATE liantiao_parties SET released=1, decision='confirmed', probe=?, confirm_requested=0,"
                " reject_requested=0, nonce_salt='', nonce_hash='', updated_at=? WHERE id=?",
                (probe, now, row["id"]),
            )
            _promote(c, row["session_id"])
            events.append(("confirm", row["session_id"]))
        elif int(row["reject_requested"] or 0):
            c.execute(
                "UPDATE liantiao_parties SET released=0, decision='rejected', confirm_requested=0,"
                " reject_requested=0, updated_at=? WHERE id=?",
                (now, row["id"]),
            )
            _promote(c, row["session_id"])
            events.append(("reject", row["session_id"]))
    return events


def _expire_probes(c, now: float) -> list:
    rows = c.execute(
        "SELECT id, session_id FROM liantiao_parties WHERE probe='pending'"
        " AND probe_deadline IS NOT NULL AND probe_deadline<?",
        (now,),
    ).fetchall()
    touched = []
    for row in rows:
        c.execute(
            "UPDATE liantiao_parties SET probe='manual', nonce_salt='', nonce_hash='', updated_at=?"
            " WHERE id=? AND probe='pending'",
            (now, row["id"]),
        )
        if c.execute("SELECT changes()").fetchone()[0]:
            touched.append(row["session_id"])
    return touched


def _sweep_body(gov: str, log):
    pol = G.get_policy(gov)
    st = settings(pol)
    stop = G.pbool(pol, "ui.stop")
    now = time.time()
    ended = []
    extended = []
    party_events = []
    expired_probes = []
    marks = ",".join("?" * (len(_LIVE) + 1))
    with G.tx(gov) as c:
        rows = c.execute(
            f"SELECT * FROM liantiao_sessions WHERE state IN ({marks})",
            (*_LIVE, "closed"),
        ).fetchall()
        for row in rows:
            sid = row["id"]
            rev = int(row["revision"] or 1)
            state = row["state"]
            if state == "closed":
                if row["closed_at"] is None and _cas(c, sid, rev, {"closed_at": now}):
                    ended.append((sid, "closed", row["close_reason"] or "手动关闭"))
                continue
            if state not in _LIVE:
                continue
            if stop:
                if _cas(c, sid, rev, _end_fields("stopped", "紧急停止", now)):
                    ended.append((sid, "stopped", "紧急停止"))
                continue
            if not st["enabled"]:
                if _cas(c, sid, rev, _end_fields("closed", "联调已关闭", now)):
                    ended.append((sid, "closed", "联调已关闭"))
                continue
            if float(row["expires_at"] or 0) <= now:
                if _cas(c, sid, rev, _end_fields("expired", "会话到期", now)):
                    ended.append((sid, "expired", "会话到期"))
                continue
            fields = {}
            note = ""
            if int(row["extend_requested"] or 0) > 0:
                new_exp, note = _extend_expiry(row, now)
                fields["expires_at"] = new_exp
                fields["extend_requested"] = 0
            if int(row["recheck_requested"] or 0) > 0:
                fields["recheck_requested"] = 0
            if not fields:
                continue
            if not _cas(c, sid, rev, fields):
                continue
            if "expires_at" in fields:
                extended.append((sid, note))
        party_events = _apply_party_intents(c, now)
        expired_probes = _expire_probes(c, now)
    for sid, state, reason in ended:
        on_session_end(sid)
        _audit("liantiao_session", sid, state, True, reason)
    for sid, note in extended:
        _audit("liantiao_session", sid, "extend", True, note)
    for kind, sid in party_events:
        _audit("liantiao_party", sid, kind, kind == "confirm", "用户确认放行" if kind == "confirm" else "用户拒绝放行")
    for sid in expired_probes:
        _audit("liantiao_probe", sid, "manual", False, "接收探测超时")
    if ended or extended or party_events:
        _log(log, f"联调巡检：结束 {len(ended)}，延长 {len(extended)}，确认 {sum(1 for k, _s in party_events if k == 'confirm')}")
    try:
        _maintain_tasks(gov)
    except Exception as exc:
        _log(log, f"联调任务调度失败：{type(exc).__name__}")


# ======================= 派发与执行 =======================
_SELFCHECK_TEXT = "LIANTIAO_SELFCHECK_OK"
_SELFCHECK_SEC = 120
_LEASE_MINUTES = 7 * 24 * 60
_TAIL = 4000
_NOWIN = 0x08000000
_NEWGRP = 0x00000200
_SUSPEND = 0x00000004
_STILL_ACTIVE = 259

_RUN_LOCK = threading.Lock()
_RUNS: dict = {}
_HALT: set = set()
_GOV: dict = {}
_FORMAT: dict = {}


def _fail_call(reason: str, detail: str = "", tid: str = "") -> dict:
    return {
        "ok": False, "code": reason, "reason": reason, "detail": detail,
        "id": tid, "released": False,
    }


def _maintain_tasks(gov: str) -> None:
    _ingest_task_reports(gov)
    _settle_submitted(gov)
    _recover_orphans(gov)
    _beat_alive(gov)
    _enforce_runtime(gov)
    if _dispatch_blocked(gov):
        return
    start_next()


def _dispatch_blocked(gov: str) -> str:
    pol = G.get_policy(gov)
    if G.pbool(pol, "ui.stop"):
        return "紧急停止"
    if not settings(pol)["enabled"]:
        return "联调总开关已关闭"
    return ""


def _workroot() -> str:
    gov = _gov()
    pol = settings(G.get_policy(gov)) if gov else settings(None)
    # The application owns a single immutable storage tree next to ZERO.exe.
    # Keep arbitrary work directories out of the authorized dispatch root.
    data_root = str(os.environ.get("ZERO_DATA_ROOT") or "").strip()
    if data_root:
        root = Path(data_root).resolve() / "work"
        root.mkdir(parents=True, exist_ok=True)
        return str(root)
    text = str(pol.get("workroot") or "").strip()
    if text:
        return text
    raw = NS.get("WORKSPACE")
    if raw:
        return str(raw)
    return str(os.environ.get("MCP_WORKSPACE") or "").strip()


def _job_dir() -> Path:
    raw = NS.get("JOB_DIR") or ""
    if not raw:
        raise RuntimeError("没有任务目录")
    path = Path(str(raw))
    (path / "liantiao" / "wt").mkdir(parents=True, exist_ok=True)
    return path


def _inside(child: Path, root: Path) -> bool:
    try:
        c = os.path.normcase(os.path.abspath(str(child)))
        r = os.path.normcase(os.path.abspath(str(root)))
    except OSError:
        return False
    if c == r:
        return True
    return c.startswith(r.rstrip("\\/") + os.sep)


def _phase(state: str) -> str:
    return {
        "queued": "排队", "running": "执行中", "done": "完成",
        "failed": "失败", "blocked": "阻塞", "interrupted": "中断",
    }.get(state, state)


def _prog(text: str) -> dict:
    return {"t": round(time.time(), 3), "text": str(text)[:500]}


def _append_progress(raw, text: str) -> str:
    try:
        items = json.loads(raw or "[]")
    except json.JSONDecodeError:
        items = []
    if not isinstance(items, list):
        items = []
    items.append(_prog(text))
    if len(items) > 200:
        items = items[-200:]
    return json.dumps(items, ensure_ascii=False, separators=(",", ":"))


def _progress_list(raw) -> list:
    try:
        items = json.loads(raw or "[]")
    except json.JSONDecodeError:
        return []
    if not isinstance(items, list):
        return []
    out = []
    for it in items:
        if isinstance(it, dict):
            out.append({"t": it.get("t"), "text": str(it.get("text") or "")})
    return out


def _changed(raw) -> list:
    try:
        data = json.loads(raw or "[]")
    except json.JSONDecodeError:
        return []
    return data if isinstance(data, list) else []


def _files_json(value) -> str:
    if value is None:
        items: list = []
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            items = []
        elif text.startswith("["):
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError:
                parsed = [text]
            items = parsed if isinstance(parsed, list) else [str(parsed)]
        else:
            items = [line.strip() for line in text.splitlines() if line.strip()]
    elif isinstance(value, (list, tuple)):
        items = list(value)
    else:
        items = [str(value)]
    out = []
    for it in items[:200]:
        if isinstance(it, str):
            out.append(it[:500])
        elif isinstance(it, dict):
            path = str(it.get("path") or it.get("file") or "")
            flag = str(it.get("status") or it.get("change") or "")
            out.append(f"{flag} {path}".strip()[:500])
        else:
            out.append(str(it)[:500])
    return json.dumps(out, ensure_ascii=False, separators=(",", ":"))


def _fetch(gov: str, tid: str):
    with G.ro(gov) as c:
        return c.execute("SELECT * FROM liantiao_tasks WHERE id=?", (tid,)).fetchone()


def _session_state(gov: str, sid: str) -> str:
    with G.ro(gov) as c:
        row = c.execute("SELECT state FROM liantiao_sessions WHERE id=?", (sid,)).fetchone()
    return row["state"] if row else ""


def _count_running(gov: str) -> int:
    with G.ro(gov) as c:
        return int(c.execute("SELECT COUNT(*) FROM liantiao_tasks WHERE state='running'").fetchone()[0])


def _parallel(gov: str) -> int:
    return int(settings(G.get_policy(gov))["max_parallel"])


def _next_task_id(c) -> str:
    best = 0
    for row in c.execute("SELECT id FROM liantiao_tasks"):
        m = re.fullmatch(r"T-(\d+)", str(row["id"] or ""))
        if m:
            best = max(best, int(m.group(1)))
    return f"T-{best + 1:04d}"


def _output_format(exe: str) -> str:
    """帮助里有 streaming-json / stream-json 时用它，方便从输出尾部取摘要。否则用 json。"""
    key = str(exe or "")
    cached = _FORMAT.get(key)
    if cached:
        return cached
    low = _help_text(key).lower()
    if "streaming-json" in low:
        fmt = "streaming-json"
    elif "stream-json" in low:
        fmt = "stream-json"
    else:
        fmt = "json"
    _FORMAT[key] = fmt
    return fmt


def _local_only() -> bool:
    """隔离实例和测试显式设置。正式环境不设这个变量，交回仍走 MCP。"""
    return str(os.environ.get("ZERO_LIANTIAO_LOCAL_ONLY") or "").strip() == "1"


# 固定区到此结束。后面的交接槽位、任务号、命令路径和检查点都算动态区。
_PREFIX_END = "----- ZERO 固定区结束 -----\n"
# 项目级覆盖要写传输字段，只写 enabled=false 会回落到用户级 MCP。
_MCP_OVERRIDE_SERVERS = ("zero", "codegraph")
_DENY_MCP = "MCPTool(*)"


def _prompt_prefix(sid: str, *, bridge: bool) -> str:
    """同一会话、同一执行者工具配置下逐字不变。不要写入任务号、时间、随机数或带任务号的路径。"""
    prog, sub = _qualified_tools()
    sid_s = str(sid or "")
    if bridge:
        transport = (
            f"本地助手不可用时才使用 MCP 工具 {prog}，即 liantiao_progress(session_id, task_id, text, task_nonce)。\n"
            f"本地助手已成功保存结果后，不需要再调用 {sub}（liantiao_submit）。\n"
        )
        helper = (
            ("使用 ZERO 已准备的本地结果助手交回；不需要网络、MCP 配置或 Git 登录。\n" if _local_only() else
             "优先使用 ZERO 已准备的本地结果助手；不需要网络、MCP 配置或 Git 登录。\n")
            + "先完成业务任务。简单结果无需再创建报告文件，直接运行动态区中的本地助手命令。\n"
            "若没有文件改动则省略 --changed-path。长报告才写 ZERO_REPORT.md，然后运行动态区中的报告命令。\n"
            "失败或阻塞时改用 FAILED 或 BLOCKED；可多次使用 --changed-path 附改动文件，不要为了交回结果搜索助手源码或全局配置。\n"
            "进度汇报使用动态区中的进度命令。\n"
            "看到 ZERO_REPORT_SAVED 后立即结束本次执行，不再探索连接方式。不要读取全局凭证、不要修改 Grok 配置。\n"
            "上下文文件内的任务凭证由助手处理，不要复制到报告或日志。结果文件由 ZERO 自动接收并校验。\n"
            "本地结果助手负责写入 JSON 信封与校验；不要自行寻找令牌或编写网络请求。信封不是验收通过。\n"
        )
    else:
        transport = (
            f"过程中调用 ZERO 的 MCP 工具 {prog}，也就是 liantiao_progress(session_id, task_id, text, task_nonce) 汇报进度。\n"
            f"结束时必须调用 {sub}，也就是 liantiao_submit(session_id, task_id, report, changed_files, status, task_nonce)。\n"
        )
        helper = (
            "进度和交回都带上 task_nonce。凭证只放在工具参数里，不要写进汇报正文，不要写进日志。\n"
            "若 MCP 交回失败，把同一份结果写成 JSON 信封：session_id、task_id、status、report、changed_files、checksum、completed_at、nonce。"
            "先写临时文件，再改成正式文件名。信封不是验收通过。\n"
        )
    if _local_only():
        transport = "进度和结果只通过本地结果助手交回。不要调用 MCP 工具。\n"
        if not bridge:
            helper = "本地结果助手负责写入 JSON 信封与校验；不要自行寻找令牌或编写网络请求。信封不是验收通过。\n"
    return (
        "交回规则：你是这个任务的执行方。只在当前工作目录里干活，不要关闭会话，不要新建或猜测协调码。\n"
        f"{helper}"
        f"{transport}"
        "status 只能是 DONE、FAILED 或 BLOCKED。交回只表示执行结束，不表示验收通过。\n"
        "汇报进度和交回结果时必须同时带上任务编号和会话编号，对不上会被拒收。\n"
        f"本会话 session_id={sid_s}。\n"
        f"{_PREFIX_END}"
    )


def _prompt_dynamic(tid: str, sid: str, title: str, prompt: str, acceptance: str, nonce: str = "", context: Path | None = None, *, handoff_body: str = "", handoff_ref: str = "", checkpoint: str = "") -> str:
    """末尾动态区。交接内容留给 NEW 注入全文，交接引用留给 RESUME 注入路径和提交号。空槽位也保留标题。"""
    lines = [
        "交接内容：",
        str(handoff_body or "").rstrip(),
        "",
        "交接引用：",
        str(handoff_ref or "").rstrip(),
        "",
        f"任务编号：{tid}",
        f"本任务 session_id={sid} task_id={tid}。",
    ]
    if nonce:
        lines.append(f"task_nonce={nonce}")
    lines.append(f"汇报文件名：{tid}.md")
    if context is not None:
        helper = Path(TR.__file__).resolve()
        command = subprocess.list2cmdline([sys.executable, str(helper), "--context", str(context.resolve())])
        amp = "& " if os.name == "nt" else ""
        lines.extend([
            "直接运行：",
            f"{amp}{command} --status DONE --summary \"完成且已验证\" --changed-path \"改动文件的绝对路径\"",
            "然后运行：",
            f"{amp}{command} --status DONE --report-file ZERO_REPORT.md",
            f"进度汇报：{amp}{command} --progress \"正在执行的步骤\"",
        ])
    lines.extend(["", f"# {title}", "", str(prompt or "").rstrip(), "", "# 验收要求", "", str(acceptance or "").rstrip(), ""])
    if str(checkpoint or "").strip():
        lines.extend([str(checkpoint).rstrip(), ""])
    return "\n".join(lines)


def _prompt_text(tid: str, sid: str, title: str, prompt: str, acceptance: str, nonce: str = "", context: Path | None = None, *, handoff_body: str = "", handoff_ref: str = "", checkpoint: str = "") -> str:
    prefix = _prompt_prefix(sid, bridge=context is not None)
    dynamic = _prompt_dynamic(
        tid, sid, title, prompt, acceptance, nonce, context,
        handoff_body=handoff_body, handoff_ref=handoff_ref, checkpoint=checkpoint,
    )
    return prefix + dynamic


def _prompt_hash_file(tid: str) -> Path | None:
    root = _data_root()
    if root is None:
        return None
    name = str(tid or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", name):
        name = re.sub(r"[^A-Za-z0-9_.-]", "_", name)[:80] or "task"
    return root / "liantiao" / "opt" / "prompt_hash" / f"{name}.json"


def _save_prefix_hash(tid: str, prefix: str) -> None:
    path = _prompt_hash_file(tid)
    if path is None:
        return
    TR.atomic_json(path, {
        "tid": str(tid),
        "prefix_sha256": hashlib.sha256(prefix.encode("utf-8")).hexdigest(),
        "prefix_chars": len(prefix),
        "ts": time.time(),
    })


def _load_prefix_sha256(tid: str) -> str:
    try:
        path = _prompt_hash_file(tid)
        if path is None or not path.is_file():
            return ""
        data = json.loads(path.read_text(encoding="utf-8"))
        return str(data.get("prefix_sha256") or "") if isinstance(data, dict) else ""
    except Exception:
        return ""


def _policy_raw() -> dict:
    gov = _gov()
    if not gov:
        return {}
    try:
        return G.get_policy(gov)
    except Exception:
        return {}


def _mcp_override_servers(policy: dict | None = None) -> list[str]:
    names: list[str] = []
    for name in _MCP_OVERRIDE_SERVERS:
        if name not in names:
            names.append(name)
    raw = policy if policy is not None else _policy_raw()
    extra = str(raw.get("liantiao.mcp_disable_servers") or "")
    for part in re.split(r"[,，;\s]+", extra):
        item = part.strip()
        if item and item not in names and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]{0,63}", item):
            names.append(item)
    return names


def _mcp_override_toml(names: list[str]) -> str:
    blocks = []
    for name in names:
        if name == "zero":
            blocks.append('[mcp_servers.zero]\nurl = "http://127.0.0.1:9/mcp"\nenabled = false')
        else:
            blocks.append(f'[mcp_servers.{name}]\ncommand = "zero_mcp_disabled"\nenabled = false')
    return "\n".join(blocks) + "\n"


def _git_worktree_root(path: Path) -> Path:
    cur = path.resolve()
    if cur.is_file():
        cur = cur.parent
    for parent in (cur, *cur.parents):
        if (parent / ".git").exists():
            return parent
    return cur


def _write_mcp_override(wt_root: Path, policy: dict | None = None) -> Path:
    dest = wt_root / ".grok" / "config.toml"
    dest.parent.mkdir(parents=True, exist_ok=True)
    text = _mcp_override_toml(_mcp_override_servers(policy))
    dest.write_text(text, encoding="utf-8", newline="\n")
    return dest


def _check_mcp_override(path: Path, policy: dict | None = None) -> tuple[bool, str]:
    if not path.is_file():
        return False, "SEC-3(b) 任务工作区缺少 .grok/config.toml"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return False, "SEC-3(b) 无法读取 .grok/config.toml"
    parts = re.split(r"(?m)^\[mcp_servers\.([A-Za-z_][A-Za-z0-9_-]*)\][ \t]*$", text)
    if len(parts) < 3:
        return False, "SEC-3(b) .grok/config.toml 没有 mcp_servers 条目"
    found: dict[str, bool] = {}
    seq = parts[1:]
    for index in range(0, len(seq) - 1, 2):
        name, body = seq[index], seq[index + 1]
        has_transport = re.search(r"(?m)^[ \t]*(?:url|command)[ \t]*=[ \t]*\S", body) is not None
        disabled = re.search(r"(?m)^[ \t]*enabled[ \t]*=[ \t]*false[ \t]*$", body) is not None
        if not has_transport or not disabled:
            return False, f"SEC-3(b) .grok/config.toml 的 {name} 缺少 url 或 command，或未 enabled = false"
        found[name] = True
    missing = [name for name in _mcp_override_servers(policy) if name not in found]
    if missing:
        return False, "SEC-3(b) .grok/config.toml 缺少服务器 " + ",".join(missing)
    return True, ""


def _is_fake_grok(exe: str) -> bool:
    return Path(str(exe or "")).name.lower().startswith("fake_grok")


def _inspect_enabled(policy: dict | None) -> bool:
    raw = policy if policy is not None else _policy_raw()
    return str(raw.get("liantiao.preflight_inspect") or "").strip().lower() in {"1", "true", "yes", "on"}


def _inspect_mcp_servers(exe: str, cwd: Path) -> tuple[bool, str]:
    kw = {"capture_output": True, "timeout": 20, "stdin": subprocess.DEVNULL, "cwd": str(cwd)}
    if os.name == "nt":
        kw["creationflags"] = _NOWIN
    try:
        proc = subprocess.run(_argv(exe, ["inspect", "--json"]), **kw)
    except (OSError, subprocess.TimeoutExpired):
        return False, "SEC-3(c) grok inspect --json 未能执行"
    if proc.returncode != 0:
        return False, "SEC-3(c) grok inspect --json 未通过"
    try:
        data = json.loads((proc.stdout or b"").decode("utf-8", "replace") or "{}")
    except json.JSONDecodeError:
        return False, "SEC-3(c) grok inspect --json 不是 JSON"
    servers = data.get("mcpServers") if isinstance(data, dict) else None
    if servers != []:
        return False, "SEC-3(c) grok inspect 的 mcpServers 不为空"
    return True, ""


def _preflight_mcp_route(exe: str, logical_args: list, wt: Path, policy: dict | None = None) -> tuple[bool, str]:
    """真 grok 与 fake_grok 都要过 (a)(b)。(c) 只在 liantiao.preflight_inspect 打开且不是 fake_grok 时跑。"""
    try:
        deny_at = list(logical_args).index("--deny")
    except ValueError:
        deny_at = -1
    if deny_at < 0 or deny_at + 1 >= len(logical_args) or logical_args[deny_at + 1] != _DENY_MCP:
        return False, "SEC-3(a) argv 缺少 --deny MCPTool(*)"
    root = _git_worktree_root(wt)
    ok, why = _check_mcp_override(root / ".grok" / "config.toml", policy)
    if not ok:
        return False, why
    if _is_fake_grok(exe) or not _inspect_enabled(policy):
        return True, ""
    return _inspect_mcp_servers(exe, root)


def _refuse_prod_route(gov: str, row, why: str) -> None:
    note = f"EXECUTOR_MCP_PROD_ROUTE：{why}"
    _terminal_locked(gov, row, "failed", note, None, None, 0.0)
    _set_report_code(gov, row["id"], "EXECUTOR_MCP_PROD_ROUTE")


def _git(repo: str, args: list, timeout: float = 30):
    flags = _NOWIN if os.name == "nt" else 0
    return subprocess.run(
        [TR.ensure_git(), "-C", repo, *args],
        capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL, creationflags=flags,
    )


def _catalog_dir():
    if NS.get("STORAGE") is not None:
        return NS["STORAGE"].root / "logs" / "liantiao"
    if NS.get("JOB_DIR"):
        return Path(NS["JOB_DIR"]).parent.parent / "logs" / "liantiao"
    return Path("__no_logs__")


_DISCOVERY_TOOLS = {"search_tool", "use_tool"}


def _validated_tools_json(gov: str, value):
    exe = str(settings(G.get_policy(gov)).get("grok_exe") or "")
    raw = GC.check_tool_request(value, GC.observed_catalog(_catalog_dir()), GC.cli_info(exe))
    if not _local_only():
        return raw
    try:
        names = json.loads(raw or "[]")
    except json.JSONDecodeError:
        return raw
    if not isinstance(names, list):
        return raw
    kept = [name for name in names if name not in _DISCOVERY_TOOLS]
    return json.dumps(kept, ensure_ascii=False)


def _unknown_tool_result(exc) -> dict:
    unknown = list(getattr(exc, "unknown", []) or [])
    available = list(getattr(exc, "available", []) or [])
    return {
        "ok": False,
        "code": "TOOL_NAME_UNKNOWN",
        "reason": "未知工具：" + ",".join(unknown) + "。可用：" + ",".join(available),
        "unknown_tools": unknown,
        "available_tools": available,
        "detail": ",".join(unknown),
        "id": "",
        "released": False,
    }


def _visible_fields(tools_json) -> dict:
    try:
        names = GC.executor_visible_tools(GC.selected_tools(tools_json or "[]"))
    except ValueError:
        names = []
    return {"visible_tools": names, "visible_tool_count": len(names)}


def _with_visible(got: dict, tools_json) -> dict:
    if isinstance(got, dict) and got.get("ok"):
        got.update(_visible_fields(tools_json))
    return got


def _context_checkpoint(parent, mode: str, pol: dict) -> str:
    """Zero-model-cost bounded checkpoint; not a claim of native compaction."""
    result = ["# ZERO 已验收前序任务检查点",
              f"来源：{parent['id']}；模式：{mode}；验收：PASSED"]
    report = str(parent["report"] or "")[:1800].replace(chr(0), "")
    if report:
        result.append("上一步结果：\n" + report)
    try:
        paths = _changed(parent["changed_files_json"])
    except (ValueError, TypeError):
        paths = []
    if paths:
        result.append("文件线索：\n" + "\n".join(str(p)[:220] for p in paths[:15]))
    gp = G.get_policy(_gov())
    try:
        threshold = max(50000, min(1000000, int(gp.get("liantiao.context_token_warning") or 250000)))
    except (ValueError, TypeError):
        threshold = 250000
    if gp.get("liantiao.context_watch", "1") != "0" and int(_cell(parent, "total_tokens") or 0) >= threshold:
        result.append("上下文预警：上一步累计处理 Token 超过阈值（不等于上下文窗口占用率）。"
                      "若 Grok 当前支持原生 compact，可尝试使用；不支持则依据 ZERO 摘要和文件检查点工作。"
                      "不要反复搜索指令，也不能报告未经证实的压缩成功。")
    return "\n".join(result) + "\n"


def _version_blob(record: bool = False) -> dict:
    fallback = {
        "ok": False, "git_commit": "unknown", "build_time": "", "git_dirty": None,
        "scripts": {}, "opt": {}, "opt_hash": "", "opt_changed": False,
        "enforcement": {"default": "warn"}, "enforcement_default": True,
    }
    try:
        import zero_version as ZV
    except Exception:
        return fallback
    storage = NS.get("STORAGE")
    root = getattr(storage, "root", None) if storage is not None else None
    try:
        return ZV.version_info(root, record=record)
    except Exception:
        return fallback


def _visible_tool_summary() -> dict:
    mcp = NS.get("mcp")
    names: list[str] = []
    manager = getattr(mcp, "_tool_manager", None) if mcp is not None else None
    if manager is not None and hasattr(manager, "list_tools"):
        try:
            names = sorted({str(tool.name) for tool in manager.list_tools() if getattr(tool, "name", "")})
        except Exception:
            names = []
    return {"names": names, "count": len(names)}


def _session_expires_iso(gov: str, sid: str) -> str:
    if not gov or not sid:
        return ""
    with G.ro(gov) as c:
        row = c.execute("SELECT expires_at FROM liantiao_sessions WHERE id=?", (sid,)).fetchone()
    if not row:
        return ""
    try:
        value = float(row["expires_at"] or 0)
    except (TypeError, ValueError):
        return ""
    if value <= 0:
        return ""
    return datetime.datetime.fromtimestamp(value, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def liantiao_capabilities(session_id: str = "", detail: bool = False) -> str:
    sid = str(session_id or "").strip()
    if not sid:
        info = _version_blob(record=False)
        return _dump({
            "ok": True,
            "view": "minimal",
            "version": info,
            "enforcement": info.get("enforcement") or {"default": "warn"},
            "enforcement_default": bool(info.get("enforcement_default", True)),
            "tools": _visible_tool_summary(),
        })
    gate = assert_dispatcher(_caller(), sid)
    _fail(gate)
    gov = _gov()
    exe = str(settings(G.get_policy(gov)).get("grok_exe") or "")
    body = {"ok": True, "session_id": sid, **GC.snapshot(exe, _catalog_dir(), bool(detail))}
    body["expires_at"] = _session_expires_iso(gov, sid)
    return _dump(body)

_CONTEXT_MODES = {"NEW", "AUTO", "RESUME", "FORK"}


def _context_mode(value, default="NEW") -> str:
    mode = str(value or default).strip().upper()
    if mode not in _CONTEXT_MODES:
        raise ValueError("context_mode 只能是 NEW、AUTO、RESUME 或 FORK")
    return mode


def _valid_grok_session(value: str) -> str:
    try:
        return str(uuid.UUID(str(value)))
    except (TypeError, ValueError, AttributeError):
        return ""


def _context_parent(gov: str, row):
    """Only a single accepted predecessor in this same authorization/work line can be inherited."""
    explicit = str(_cell(row, "context_from_task") or "").strip()
    deps = _depends_list(_cell(row, "depends_json", "[]"))
    if explicit:
        if deps and explicit not in deps:
            return None
        parent_id = explicit
    elif len(deps) == 1:
        parent_id = deps[0]
    else:
        return None
    parent = _fetch(gov, parent_id)
    if not parent or str(parent["id"]) == str(row["id"]):
        return None
    for key in ("session_id", "dispatcher_key", "executor"):
        if str(parent[key] or "") != str(row[key] or ""):
            return None
    if Path(str(parent["workdir"])).resolve() != Path(str(row["workdir"])).resolve():
        return None
    plan = str(_cell(row, "plan_id") or "")
    if plan != str(_cell(parent, "plan_id") or ""):
        return None
    if parent["state"] != "done" or str(_cell(parent, "acceptance_status") or "") != "PASSED":
        return None
    wt = Path(str(parent["worktree"] or ""))
    if not wt.is_dir() or not _inside(wt, _job_dir()):
        return None
    # Never let two concurrent tasks use the same persistent worktree.
    with G.ro(gov) as c:
        other = c.execute(
            "SELECT 1 FROM liantiao_tasks WHERE state='running' AND worktree=? LIMIT 1",
            (str(wt),),
        ).fetchone()
    return None if other else parent


def _context_choice(gov: str, row):
    requested = _context_mode(_cell(row, "context_mode", "NEW"))
    parent = _context_parent(gov, row)
    sid = _valid_grok_session(_cell(parent, "grok_session_id") or "") if parent is not None else ""
    if requested in ("RESUME", "FORK") and not sid:
        raise RuntimeError("CONTEXT_UNAVAILABLE：前置任务必须验收通过且拥有有效 Grok Session ID")
    effective = ("RESUME" if sid else "NEW") if requested == "AUTO" else requested
    return effective, parent, (sid if effective in ("RESUME", "FORK") else "")


def _grok_end_metadata(path: str) -> dict:
    """Find the last Grok end event; usage is for the invocation, not lifetime guesses."""
    result = {}
    for line in _read_tail(path, 2_000_000).splitlines():
        if not line.startswith("{"):
            continue
        try:
            item = json.loads(line)
        except (ValueError, TypeError):
            continue
        if not isinstance(item, dict) or item.get("type") != "end":
            continue
        usage = item.get("usage") or {}
        if not isinstance(usage, dict):
            usage = {}
        def bounded(name):
            val = usage.get(name)
            return int(val) if isinstance(val, (int, float)) and not isinstance(val, bool) and val >= 0 else 0
        result = {
            "grok_session_id": _valid_grok_session(item.get("sessionId")),
            "input_tokens": bounded("input_tokens"),
            "cache_read_tokens": bounded("cache_read_input_tokens"),
            "output_tokens": bounded("output_tokens"),
            "total_tokens": bounded("total_tokens"),
            "model_calls": max(0, int(item.get("num_turns") or 0)),
        }
    return result


_USAGE_FIELDS = (
    "input_tokens", "output_tokens", "cache_read_input_tokens",
    "cache_creation_input_tokens", "reasoning_tokens",
)
_FILTER_MODES = ("warn", "reject", "off")


def _bounded_token(val) -> int:
    if isinstance(val, bool) or not isinstance(val, (int, float)) or val < 0:
        return 0
    return int(val)


def _json_lines(path: str):
    """Yield JSON objects from a grok .out log. Non-JSON lines are skipped."""
    if not path:
        return
    p = Path(path)
    try:
        if not p.is_file():
            return
        fh = p.open("r", encoding="utf-8", errors="replace")
    except OSError:
        return
    try:
        with fh:
            for raw in fh:
                line = raw.strip().lstrip("\ufeff")
                if not line or line[0] != "{":
                    continue
                try:
                    item = json.loads(line)
                except (ValueError, TypeError):
                    continue
                if isinstance(item, dict):
                    yield item
    except OSError:
        return


def _usage_bucket(item: dict) -> dict:
    """Token fields of one usage event. reasoning_tokens are already inside output_tokens."""
    nested = item.get("usage")
    bucket = nested if isinstance(nested, dict) else item
    return {name: _bounded_token(bucket.get(name)) for name in _USAGE_FIELDS}


def _usage_events(path: str) -> list:
    """Every type=usage line. Missing token fields are 0. An end event is not a usage event."""
    return [_usage_bucket(item) for item in _json_lines(path) if item.get("type") == "usage"]


def _first_call_input_tokens(path: str):
    """input_tokens of the first usage event, or None when the log has none. Not derived from cost."""
    for item in _json_lines(path):
        if item.get("type") == "usage":
            return _usage_bucket(item)["input_tokens"]
    return None


def _event_tool_name(obj: dict) -> str:
    if not isinstance(obj, dict):
        return ""
    for key in ("toolName", "tool_name", "name"):
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    tool = obj.get("tool")
    if isinstance(tool, str) and tool.strip():
        return tool.strip()
    if isinstance(tool, dict):
        for key in ("toolName", "tool_name", "name"):
            val = tool.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return ""


def _invocation_keys(item: dict):
    """Actual tool invocations. tool_call_update and available_commands are not calls."""
    kind = str(item.get("type") or "")
    if kind == "tool_call":
        name = _event_tool_name(item)
        if name:
            yield str(item.get("toolCallId") or item.get("id") or ""), name
        return
    if kind in ("tool_call_update", "available_commands", "usage", "end", "text", "thought", "plan", "error"):
        return
    content = item.get("content")
    message = item.get("message")
    if isinstance(message, dict) and not isinstance(content, list):
        content = message.get("content")
    if not isinstance(content, list):
        return
    for part in content:
        if not isinstance(part, dict) or part.get("type") not in ("tool_use", "tool_call"):
            continue
        name = _event_tool_name(part)
        if not name:
            continue
        yield str(part.get("id") or part.get("toolCallId") or ""), name


def _called_tool_counts(path: str) -> dict:
    counts = {}
    seen = set()
    seq = 0
    for item in _json_lines(path):
        for key, name in _invocation_keys(item):
            if not key:
                seq += 1
                key = f"anon:{seq}:{name}"
            if key in seen:
                continue
            seen.add(key)
            counts[name] = counts.get(name, 0) + 1
    return counts


def _tool_filter_mode() -> str:
    """warn (default) / reject / off. Missing, unreadable, or unknown values stay warn."""
    root = _data_root()
    if root is None:
        return "warn"
    path = root / "liantiao" / "opt" / "enforcement.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return "warn"
        mode = str(data.get("tool_filter") or "warn").strip().lower()
    except (OSError, ValueError, TypeError, UnicodeError):
        return "warn"
    return mode if mode in _FILTER_MODES else "warn"


def _whitelist_violations(row, path: str) -> dict:
    """Calls whose names are outside the stored whitelist. No whitelist means no filter."""
    try:
        allowed = GC.selected_tools(_cell(row, "tools_json") or "[]")
    except ValueError:
        return {}
    if not allowed:
        return {}
    allowed_set = set(allowed)
    bad = {}
    for name, count in _called_tool_counts(path).items():
        canon = GC.canonical_tool_name(name, allowed)
        if canon in allowed_set:
            continue
        bad[name] = bad.get(name, 0) + int(count)
    return bad


def _filter_ignored_note(counts: dict) -> str:
    parts = [f"{name}={counts[name]}" for name in sorted(counts)]
    return "TOOL_FILTER_IGNORED: " + ", ".join(parts)


def _task_warnings(row) -> list:
    if _tool_filter_mode() == "off":
        return []
    counts = _whitelist_violations(row, str(_cell(row, "output_path") or ""))
    if not counts:
        return []
    return [{
        "code": "TOOL_FILTER_IGNORED",
        "tools": [{"name": name, "count": counts[name]} for name in sorted(counts)],
        "message": _filter_ignored_note(counts),
    }]


def _prepare_tree(row, pol: dict) -> tuple[Path, str, Path, Path]:
    job = _job_dir()
    workdir = str(row["workdir"])
    tid = row["id"]
    sid = row["session_id"]
    mode, parent, grok_session = _context_choice(_gov(), row)
    if mode == "RESUME":
        # Same working tree AND same Grok dialogue; no new Git worktree or copy.
        wt = Path(parent["worktree"]).resolve()
        branch = str(parent["branch"] or "")
        if not wt.is_dir() or not _inside(wt, job):
            raise RuntimeError("CONTEXT_UNAVAILABLE：先前工作区不存在")
        relative = Path(".")
    else:
        # New/forked dialogues still inherit the accepted predecessor's file snapshot.
        source = Path(parent["worktree"]) if parent is not None else Path(workdir)
        _exe, repo, snapshot, relative = TR.prepare_snapshot(source, tid)
        wt = job / "liantiao" / "wt" / tid
        branch = f"liantiao-run/{sid}/{tid}"
        if wt.exists():
            raise RuntimeError("worktree 目录已存在")
        added = _git(str(repo), ["worktree", "add", str(wt), "-b", branch, snapshot], timeout=120)
        if added.returncode != 0:
            err = (added.stderr or b"").decode("utf-8", "replace").strip().splitlines()
            raise RuntimeError((err[-1] if err else "git worktree add 失败")[:180])
    context = job / "liantiao" / f"{tid}.context.json"
    TR.atomic_json(context, {
        "task_id": tid, "session_id": sid, "nonce": str(_cell(row, "submit_nonce") or ""),
        "result_path": str(_envelope_path(tid).resolve()),
        "progress_path": str((_envelope_path(tid).parent / f"{tid}.progress.json").resolve()),
    })
    prompt = job / "liantiao" / f"{tid}.prompt.md"
    # 检查点只接在动态区末尾。交接槽位本批留空，空与非空都不改固定区。
    checkpoint = _context_checkpoint(parent, mode, pol) if parent is not None else ""
    task_text = _prompt_text(tid, sid, row["title"], row["prompt"], row["acceptance"],
                             str(_cell(row, "submit_nonce") or ""), context, checkpoint=checkpoint)
    prefix = _prompt_prefix(sid, bridge=True)
    if not task_text.startswith(prefix):
        raise RuntimeError("提示词固定区被动态内容插入")
    prompt.write_text(task_text, encoding="utf-8")
    try:
        _save_prefix_hash(tid, prefix)
    except Exception:
        pass
    policy = _policy_raw()
    root = _git_worktree_root(wt)
    _write_mcp_override(root, policy)
    try:
        TR.ensure_snapshot_excludes(TR.ensure_git(), root)
    except Exception:
        pass
    output_dir = (NS["STORAGE"].root / "logs" / "liantiao") if NS.get("STORAGE") is not None else (job / "liantiao")
    output_dir.mkdir(parents=True, exist_ok=True)
    return wt / relative, branch, prompt, output_dir / f"{tid}.out", mode, grok_session, (parent["id"] if parent is not None else "")


class _Job:
    """本模块自己的作业对象。服务进程里若已有 server._TreeJob，优先用那一个。"""

    def __init__(self):
        self.h = None
        self.k = None
        if os.name != "nt":
            return
        import ctypes
        from ctypes import wintypes
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CreateJobObjectW.restype = wintypes.HANDLE
        k.OpenProcess.restype = wintypes.HANDLE
        self.k = k
        self.h = k.CreateJobObjectW(None, None)
        if not self.h:
            return

        class _IO(ctypes.Structure):
            _fields_ = [(n, ctypes.c_ulonglong) for n in ("r", "w", "o", "rt", "wt", "ot")]

        class _Basic(ctypes.Structure):
            _fields_ = [("a", ctypes.c_longlong), ("b", ctypes.c_longlong), ("LimitFlags", wintypes.DWORD),
                        ("minws", ctypes.c_size_t), ("maxws", ctypes.c_size_t), ("apl", wintypes.DWORD),
                        ("aff", ctypes.c_size_t), ("pc", wintypes.DWORD), ("sc", wintypes.DWORD)]

        class _Ext(ctypes.Structure):
            _fields_ = [("Basic", _Basic), ("Io", _IO), ("pml", ctypes.c_size_t), ("jml", ctypes.c_size_t),
                        ("ppmu", ctypes.c_size_t), ("pjmu", ctypes.c_size_t)]

        info = _Ext()
        info.Basic.LimitFlags = 0x2000
        k.SetInformationJobObject(ctypes.c_void_p(self.h), 9, ctypes.byref(info), ctypes.sizeof(info))

    def add(self, pid: int) -> bool:
        if not self.h or not self.k:
            return False
        import ctypes
        hp = self.k.OpenProcess(0x0001 | 0x0100, False, int(pid))
        if not hp:
            return False
        try:
            return bool(self.k.AssignProcessToJobObject(ctypes.c_void_p(self.h), ctypes.c_void_p(hp)))
        finally:
            self.k.CloseHandle(ctypes.c_void_p(hp))

    def kill(self):
        if self.h and self.k:
            import ctypes
            self.k.TerminateJobObject(ctypes.c_void_p(self.h), 1)

    def close(self):
        if self.h and self.k:
            import ctypes
            self.k.CloseHandle(ctypes.c_void_p(self.h))
            self.h = None


def _new_job():
    cls = NS.get("_TreeJob")
    if cls is not None:
        try:
            return cls()
        except Exception:
            pass
    return _Job()


def _resume(proc) -> bool:
    import ctypes
    ntdll = ctypes.WinDLL("ntdll")
    return ntdll.NtResumeProcess(ctypes.c_void_p(int(proc._handle))) == 0


def _canon_executor(name: str) -> str:
    text = str(name or "").strip()
    if not text:
        return "grok_build"
    folded = text.lower().replace(" ", "_").replace("-", "_")
    if folded in {"grok_build", "grokbuild"}:
        return "grok_build"
    return text[:80]


def _normalize_proxy(value: str) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    if "://" not in text:
        return "http://" + text
    return text


def parse_proxy_server(raw: str) -> str:
    """解析 WinINET ProxyServer。裸 host:port 补上 http://；http=…;https=… 优先 https。"""
    text = str(raw or "").strip()
    if not text:
        return ""
    if "=" in text:
        https = ""
        http = ""
        for chunk in text.split(";"):
            if "=" not in chunk:
                continue
            key, val = chunk.split("=", 1)
            key = key.strip().lower()
            val = val.strip()
            if key == "https" and val:
                https = val
            elif key == "http" and val and not http:
                http = val
        return _normalize_proxy(https or http)
    return _normalize_proxy(text)


def read_system_proxy() -> str:
    """读当前用户的 WinINET 代理。ProxyEnable 为 0 或读不到时返回空，不改注册表。"""
    if winreg is None or os.name != "nt":
        return ""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Internet Settings") as key:
            try:
                enable, _typ = winreg.QueryValueEx(key, "ProxyEnable")
            except OSError:
                enable = 0
            if int(enable or 0) == 0:
                return ""
            try:
                server, _typ = winreg.QueryValueEx(key, "ProxyServer")
            except OSError:
                return ""
            return parse_proxy_server(str(server or ""))
    except OSError:
        return ""


def executor_proxy(gov: str, name: str) -> dict:
    """执行方代理。没有记录时默认跟随系统。"""
    canon = _canon_executor(name)
    _ready(gov)
    row = None
    try:
        with G.ro(gov) as c:
            row = c.execute(
                "SELECT proxy_mode, proxy_url FROM liantiao_executors WHERE name=?", (canon,),
            ).fetchone()
    except Exception:
        row = None
    if not row:
        return {"name": canon, "proxy_mode": "system", "proxy_url": ""}
    mode = str(row["proxy_mode"] or "system").strip().lower()
    if mode not in {"system", "off", "custom"}:
        mode = "system"
    return {"name": canon, "proxy_mode": mode, "proxy_url": str(row["proxy_url"] or "")}


def set_executor_proxy(gov: str, name: str, mode: str, url: str = "") -> None:
    canon = _canon_executor(name)
    mode_s = str(mode or "system").strip().lower()
    if mode_s not in {"system", "off", "custom"}:
        mode_s = "system"
    _ready(gov)
    with G.tx(gov) as c:
        c.execute(
            "INSERT INTO liantiao_executors(name, proxy_mode, proxy_url, updated_at) VALUES(?,?,?,?)"
            " ON CONFLICT(name) DO UPDATE SET proxy_mode=excluded.proxy_mode,"
            " proxy_url=excluded.proxy_url, updated_at=excluded.updated_at",
            (canon, mode_s, str(url or "")[:500], time.time()),
        )


def resolve_proxy(gov: str, executor: str) -> str:
    """跟随系统：先 WinINET，再 HTTPS_PROXY / HTTP_PROXY。不用代理或都没有则返回空（直连）。"""
    row = executor_proxy(gov, executor)
    mode = row["proxy_mode"]
    if mode == "off":
        return ""
    if mode == "custom":
        return _normalize_proxy(row["proxy_url"])
    found = read_system_proxy()
    if found:
        return found
    for key in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy"):
        val = str(os.environ.get(key) or "").strip()
        if val:
            return _normalize_proxy(val)
    return ""


def _post_json(url: str, body: dict, timeout: float = _HTTP_SEC) -> bool:
    """短超时 POST。本机回调不走代理，避免系统代理把 127.0.0.1 转成 502。失败只返回 False。"""
    raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url, data=raw, headers={"Content-Type": "application/json; charset=utf-8"}, method="POST",
    )
    host = (urlparse(url).hostname or "").lower().strip("[]")
    try:
        if host in {"127.0.0.1", "localhost", "::1"}:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            resp_cm = opener.open(req, timeout=timeout)
        else:
            resp_cm = urllib.request.urlopen(req, timeout=timeout)
        with resp_cm as resp:
            code = int(getattr(resp, "status", 0) or resp.getcode() or 0)
            try:
                resp.read(512)
            except Exception:
                pass
            return 200 <= code < 400
    except Exception:
        return False


def _notify_later(url: str, payload: dict) -> None:
    if not url:
        return

    def run():
        try:
            _post_json(url, payload, _HTTP_SEC)
        except Exception:
            return

    threading.Thread(target=run, name="liantiao-push", daemon=True).start()


def _maybe_push(gov: str, sid: str, tid: str, state: str, status: str) -> None:
    try:
        with G.ro(gov) as c:
            task = c.execute(
                "SELECT dispatcher_key, is_selfcheck, status FROM liantiao_tasks WHERE id=?", (tid,),
            ).fetchone()
            if not task or int(task["is_selfcheck"] or 0):
                return
            party = c.execute(
                "SELECT probe, callback_url FROM liantiao_parties WHERE session_id=? AND dispatcher_key=?",
                (sid, task["dispatcher_key"] or ""),
            ).fetchone()
        if not party or (party["probe"] or "") != "push":
            return
        url = str(party["callback_url"] or "")
        if not url:
            return
        _notify_later(url, {
            "type": "liantiao_done",
            "session_id": sid,
            "task_id": tid,
            "state": state,
            "status": status or str(task["status"] or ""),
        })
    except Exception:
        return


def _executor_ready(gov: str, executor: str) -> tuple[bool, str, str]:
    canon = _canon_executor(executor)
    if canon != "grok_build":
        return False, f"第一期只能启动 Grok Build，不支持执行方 {canon}", "派活时把 executor 设为 grok_build"
    pol = settings(G.get_policy(gov))
    exe = _check_exe(pol)
    if not exe["ok"]:
        return False, exe["reason"], exe["fix"]
    login, _via = _check_login(str(pol.get("grok_exe") or ""))
    if not login["ok"]:
        return False, login["reason"], login["fix"]
    pref = executor_proxy(gov, canon)
    if pref["proxy_mode"] == "custom" and not str(pref["proxy_url"] or "").strip():
        return False, "自定义代理地址是空的", "填写该执行方的代理地址，或改成跟随系统、不用代理"
    proxy = resolve_proxy(gov, canon)
    if proxy:
        item = _check_proxy(proxy)
        if not item["ok"]:
            return False, "网络不通：" + item["reason"], item["fix"]
    if _local_only():
        if not Path(TR.__file__).is_file():
            return False, "本地结果助手不可用", "确认本机带有 zero_task_runtime.py 后再派活"
        _save_mcp_health(gov, "本地回传可用", "ZERO_LIANTIAO_LOCAL_ONLY：任务使用本地结果助手", _mcp_fingerprint())
        return True, "", ""
    if _skip_mcp(str(pol.get("grok_exe") or "")):
        return True, "", ""
    ok, why, fix, progress_name, submit_name = _mcp_probe(gov)
    if not ok:
        if not Path(TR.__file__).is_file():
            return False, why, fix
        _save_mcp_health(gov, "本地回传可用", "MCP 接入未通过；任务改用本地结果助手", _mcp_fingerprint())
        return True, "", ""
    if progress_name:
        NS["mcp_tool_progress"] = progress_name
    if submit_name:
        NS["mcp_tool_submit"] = submit_name
    return True, "", ""


def _apply_child_proxy(env: dict, proxy: str) -> None:
    keys = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy")
    if proxy:
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            env[key] = proxy
        env.pop("ALL_PROXY", None)
        env.pop("all_proxy", None)
    else:
        for key in keys:
            env.pop(key, None)
    env["NO_PROXY"] = "localhost,127.0.0.1"
    env["no_proxy"] = "localhost,127.0.0.1"


def _spawn_args(prompt: Path, wt: Path, fmt: str, *, context_mode: str = "NEW", grok_session: str = "", tools_json: str = "") -> list:
    args = [
        "--prompt-file", str(prompt), "--cwd", str(wt), "--output-format", fmt,
        "--no-subagents", "--always-approve",
    ]
    tools = sorted(set(GC.selected_tools(tools_json)))
    if tools:
        args.extend(["--tools", ",".join(tools)])
    if context_mode in ("RESUME", "FORK"):
        session = _valid_grok_session(grok_session)
        if not session:
            raise RuntimeError("CONTEXT_UNAVAILABLE：Grok 会话 ID 不可用")
        args.extend(["--resume", session])
        if context_mode == "FORK":
            args.append("--fork-session")
    args.extend(["--deny", _DENY_MCP])
    return args


def _popen(pol: dict, prompt: Path, wt: Path, out_path: Path, fmt: str, executor: str = "", *, context_mode: str = "NEW", grok_session: str = "", tools_json: str = ""):
    exe = str(pol.get("grok_exe") or "")
    logical = _spawn_args(prompt, wt, fmt, context_mode=context_mode, grok_session=grok_session, tools_json=tools_json)
    argv = _argv(exe, logical)
    env = os.environ.copy()
    env.pop("MCP_TOKEN", None)
    storage = NS.get("STORAGE")
    if storage is not None:
        scope = storage.scope("grok_build", out_path.stem)
        env = storage.environment(scope)
        env.pop("MCP_TOKEN", None)
        env["ZERO_TASK_DIR"] = str(wt)
    env["PATH"] = str(Path(TR.ensure_git()).parent) + os.pathsep + env.get("PATH", "")
    _apply_child_proxy(env, resolve_proxy(_gov(), executor or "grok_build"))
    fh = open(out_path, "wb")
    job = _new_job()
    flags = 0
    if os.name == "nt":
        flags = _NOWIN | _NEWGRP
        if getattr(job, "h", None):
            flags |= _SUSPEND
    try:
        proc = subprocess.Popen(
            argv, cwd=str(wt), stdin=subprocess.DEVNULL, stdout=fh, stderr=subprocess.STDOUT,
            env=env, creationflags=flags,
        )
    except Exception:
        fh.close()
        try:
            job.close()
        except Exception:
            pass
        raise
    if os.name == "nt" and flags & _SUSPEND:
        job.add(proc.pid)
        if not _resume(proc):
            _kill_run({"proc": proc, "job": job})
            fh.close()
            try:
                job.close()
            except Exception:
                pass
            raise OSError("无法恢复已挂起的执行进程")
    elif getattr(job, "h", None):
        job.add(proc.pid)
    if storage is not None:
        storage.register(wt, "worktree", owner="grok_build", task=out_path.stem, purpose="联调隔离代码", retain=True)
        storage.lease(wt, proc.pid)
        storage.register(out_path, "log", owner="grok_build", task=out_path.stem, purpose="联调执行日志", retain=False)
        storage.lease(out_path, proc.pid)
    return proc, job, fh


def _kill_run(run: dict) -> None:
    proc = run.get("proc")
    job = run.get("job")
    if job is not None:
        try:
            job.kill()
        except Exception:
            pass
    if proc is not None and proc.poll() is None:
        try:
            proc.terminate()
        except Exception:
            pass
    if proc is not None and proc.poll() is None and os.name == "nt" and proc.pid:
        try:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                capture_output=True, timeout=10, stdin=subprocess.DEVNULL, creationflags=_NOWIN,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass


def _cleanup_run(tid: str) -> None:
    run = _RUNS.pop(tid, None)
    if not run:
        return
    fh = run.get("fh")
    if fh is not None:
        try:
            fh.close()
        except Exception:
            pass
    job = run.get("job")
    if job is not None:
        try:
            job.close()
        except Exception:
            pass


def _pid_alive(pid: int) -> bool:
    if not pid or pid <= 0:
        return False
    if os.name != "nt":
        try:
            os.kill(pid, 0)
        except OSError:
            return False
        return True
    import ctypes
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenProcess.restype = ctypes.c_void_p
    h = k.OpenProcess(0x1000, False, int(pid))
    if not h:
        return False
    try:
        code = ctypes.c_ulong()
        if not k.GetExitCodeProcess(ctypes.c_void_p(h), ctypes.byref(code)):
            return False
        return int(code.value) == _STILL_ACTIVE
    finally:
        k.CloseHandle(ctypes.c_void_p(h))


def _read_tail(path: str, limit: int) -> str:
    if not path:
        return ""
    p = Path(path)
    try:
        if not p.is_file():
            return ""
        size = p.stat().st_size
        with p.open("rb") as fh:
            if size > limit:
                fh.seek(size - limit)
            data = fh.read(limit)
    except OSError:
        return ""
    return data.decode("utf-8", "replace")


def _cost_of(path: str):
    text = _read_tail(path, 2_000_000)
    if not text:
        return None
    totals, costs, usd = [], [], []

    def walk(obj):
        if isinstance(obj, dict):
            for key, bucket in (("total_cost_usd", totals), ("cost_usd", costs), ("costUSD", usd)):
                val = obj.get(key)
                if isinstance(val, (int, float)) and not isinstance(val, bool):
                    bucket.append(float(val))
            for val in obj.values():
                walk(val)
        elif isinstance(obj, list):
            for val in obj:
                walk(val)

    blobs = []
    try:
        blobs.append(json.loads(text))
    except json.JSONDecodeError:
        pass
    for line in text.splitlines():
        line = line.strip()
        if not line or line[0] not in "{[":
            continue
        try:
            blobs.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    for blob in blobs:
        walk(blob)
    if totals:
        return totals[-1]
    if costs:
        return costs[-1]
    if usd:
        return usd[-1]
    return None


# 内置默认价格。opt/prices.json 不存在时 estimate_cost 用这张表，不把文件写进 opt。
# cache_creation 未校准，数字与 input 相同。output 已含 reasoning，不另计。
DEFAULT_PRICES_DOCUMENT = {
    "_comment": "Default content for opt/prices.json; user-editable. USD per 1M tokens. Not written automatically.",
    "currency": "USD",
    "unit": "per_1m_tokens",
    "models": {
        "grok-4.7-build": {
            "input": 0.68,
            "cache_read": 0.17,
            "cache_creation": 0.68,
            "output": 2.04,
        }
    },
    "notes": {
        "input": "input_tokens exclude cache_read tokens",
        "output": "output_tokens already include reasoning_tokens; reasoning is not billed separately",
        "cache_creation": "UNCALIBRATED: no non-zero cache_creation in any log; defaulted to input price",
    },
}
_PRICE_KEYS = ("input", "cache_read", "cache_creation", "output")


def default_prices_document() -> dict:
    return json.loads(json.dumps(DEFAULT_PRICES_DOCUMENT))


def _price_root(root):
    if root is not None:
        return Path(root)
    storage = NS.get("STORAGE")
    if storage is not None and getattr(storage, "root", None):
        return Path(storage.root)
    return None


def _model_prices(doc) -> dict:
    base = dict(DEFAULT_PRICES_DOCUMENT["models"]["grok-4.7-build"])
    chosen = None
    if isinstance(doc, dict):
        models = doc.get("models")
        if isinstance(models, dict) and models:
            picked = models.get("grok-4.7-build")
            if isinstance(picked, dict):
                chosen = picked
            else:
                chosen = next((item for item in models.values() if isinstance(item, dict)), None)
        elif "input" in doc:
            chosen = doc
    if not isinstance(chosen, dict):
        return base
    for key in _PRICE_KEYS:
        val = chosen.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool) and val >= 0:
            base[key] = float(val)
    return base


def load_prices(root=None) -> tuple[dict, str]:
    """返回 (单价, source)。source 为 file 或 default。不创建 prices.json。"""
    base_root = _price_root(root)
    path = None if base_root is None else Path(base_root) / "liantiao" / "opt" / "prices.json"
    if path is not None and path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            data = None
        if isinstance(data, dict):
            return _model_prices(data), "file"
    return _model_prices(DEFAULT_PRICES_DOCUMENT), "default"


def _usage_num(usage, names: tuple[str, ...]) -> float:
    if not isinstance(usage, dict):
        return 0.0
    for name in names:
        val = usage.get(name)
        if isinstance(val, (int, float)) and not isinstance(val, bool) and val >= 0:
            return float(val)
    return 0.0


def estimate_cost(usage, root=None) -> float:
    """按价格表估算美元费用。reasoning 已含在 output 里，不重复加。不改 _cost_of，也不写 opt。"""
    prices, _source = load_prices(root)
    inp = _usage_num(usage, ("input_tokens", "input"))
    cache_read = _usage_num(usage, ("cache_read_input_tokens", "cache_read_tokens", "cache_read"))
    cache_creation = _usage_num(usage, ("cache_creation_input_tokens", "cache_creation_tokens", "cache_creation"))
    output = _usage_num(usage, ("output_tokens", "output"))
    usd = (
        inp * prices["input"]
        + cache_read * prices["cache_read"]
        + cache_creation * prices["cache_creation"]
        + output * prices["output"]
    ) / 1_000_000
    return float(usd)


def _output_tail(path: str, fmt: str = "") -> str:
    raw = _read_tail(path, 65536)
    if not raw:
        return ""
    if fmt in ("streaming-json", "stream-json"):
        bits = []
        for line in raw.splitlines()[-40:]:
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            text = obj.get("text") or obj.get("result") or ""
            if not text and isinstance(obj.get("message"), dict):
                content = obj["message"].get("content")
                if isinstance(content, str):
                    text = content
                elif isinstance(content, list):
                    text = "".join(str(part.get("text") or "") for part in content if isinstance(part, dict))
            if text:
                bits.append(str(text))
        if bits:
            return "\n".join(bits)[-_TAIL:]
    return raw[-_TAIL:]


def _remember(tid: str, gid: str, token: str, actor: dict) -> None:
    _GOV[tid] = {"gid": gid, "token": token, "actor": actor}


def _gov_pair(tid: str) -> tuple[str, str, dict]:
    info = _GOV.get(tid) or {}
    gid = str(info.get("gid") or "")
    token = str(info.get("token") or "")
    actor = info.get("actor") or {"key": "", "display": "联调", "source": "system", "type": "ai"}
    if gid and token:
        return gid, token, actor
    gov = _gov()
    if not gov:
        return gid, token, actor
    with G.ro(gov) as c:
        row = c.execute("SELECT gov_task_id FROM liantiao_tasks WHERE id=?", (tid,)).fetchone()
        if not row or not row["gov_task_id"]:
            return gid, token, actor
        gid = gid or str(row["gov_task_id"])
        task = c.execute("SELECT lease_token, state FROM governance_tasks WHERE id=?", (gid,)).fetchone()
    if task and task["state"] in ("leased", "running", "abandoned") and task["lease_token"]:
        token = token or str(task["lease_token"])
    return gid, token, actor


def _gov_note(tid: str, phase: str, note: str) -> None:
    gov = _gov()
    gid, token, actor = _gov_pair(tid)
    if not (gov and gid and token):
        return
    try:
        G.task_update(gov, gid, token, NS.get("MODE") or "full", actor, phase, None, str(note)[:500], _LEASE_MINUTES)
    except Exception:
        _log(None, f"联调任务池更新失败：{tid}")


def _gov_finish(tid: str, result: str, failed: bool) -> None:
    gov = _gov()
    gid, token, actor = _gov_pair(tid)
    _GOV.pop(tid, None)
    if not (gov and gid and token):
        return
    try:
        G.task_complete(gov, gid, token, NS.get("MODE") or "full", actor, str(result)[:500], "", bool(failed))
    except Exception:
        _log(None, f"联调任务池收尾失败：{tid}")


def _gov_open(actor: dict, sid: str, tid: str, title: str) -> tuple[str, str]:
    gov = _gov()
    if not gov:
        return "", ""
    try:
        row, _created = G.task_create(
            gov, "liantiao", f"联调-{tid}-{title}", actor, "all",
            {"session_id": sid, "task_id": tid},
            self_claim=True, lease_minutes=_LEASE_MINUTES, plan=["排队", "执行", "交回"],
        )
    except Exception:
        _log(None, f"联调任务池登记失败：{tid}")
        return "", ""
    _remember(tid, row["id"], row["lease_token"], actor)
    return row["id"], row["lease_token"]


def _terminal_locked(gov: str, row, state: str, note: str, exit_code, cost, duration, finished: float | None = None) -> bool:
    tid = row["id"]
    finished = time.time() if finished is None else finished
    progress = _append_progress(row["progress_json"], note)
    with G.tx(gov) as c:
        c.execute(
            "UPDATE liantiao_tasks SET state=?, exit_code=?, duration_sec=?, cost_usd=?, finished_at=?,"
            " progress_json=?, revision=revision+1 WHERE id=? AND state IN ('queued','running')",
            (state, exit_code, duration, cost, finished, progress, tid),
        )
        changed = c.execute("SELECT changes()").fetchone()[0] == 1
    if not changed:
        return False
    if state in ("failed", "blocked", "interrupted"):
        try:
            with G.tx(gov) as c:
                c.execute(
                    "UPDATE liantiao_tasks SET fail_reason=CASE WHEN fail_reason='' THEN ? ELSE fail_reason END,"
                    " fail_fix=CASE WHEN fail_fix='' THEN ? ELSE fail_fix END,"
                    " report=CASE WHEN report='' THEN ? ELSE report END WHERE id=?",
                    (str(note)[:400], "查看任务进度里的原因，修好后重新派一个任务",
                     f"原因：{note}\n修复：查看任务进度里的原因，修好后重新派一个任务", tid),
                )
        except Exception:
            pass
    _gov_note(tid, _phase(state), note)
    _gov_finish(tid, note, state != "done")
    _maybe_push(gov, str(row["session_id"] or ""), tid, state, str(row["status"] or ""))
    _emit_terminal(gov, tid)
    return True


def _emit_terminal(gov: str, tid: str) -> None:
    try:
        import zero_events as ZE
        ZE.on_terminal(gov, tid)
    except Exception:
        _log(None, "联调事件入队失败")


def _emit_started(gov: str, tid: str) -> None:
    try:
        import zero_events as ZE
        ZE.on_started(gov, tid)
    except Exception:
        _log(None, "联调事件入队失败")


def _emit_progress(gov: str, tid: str, text: str) -> None:
    try:
        import zero_events as ZE
        ZE.on_progress(gov, tid, text)
    except Exception:
        _log(None, "联调事件入队失败")


def _mark_running(gov: str, row, wt: Path, branch: str, out_path: Path, pid: int, started: float) -> None:
    progress = _append_progress(row["progress_json"], "已启动")
    deadline = 0.0  # Reserved for post-submission process cleanup, not execution timeout.
    with G.tx(gov) as c:
        c.execute(
            "UPDATE liantiao_tasks SET state='running', worktree=?, branch=?, output_path=?, pid=?, started_at=?,"
            " progress_json=?, last_heartbeat_at=?, result_deadline=?, revision=revision+1"
            " WHERE id=? AND state='queued'",
            (str(wt), branch, str(out_path), int(pid), started, progress, started, deadline, row["id"]),
        )
        if c.execute("SELECT changes()").fetchone()[0] != 1:
            raise RuntimeError("任务状态已变化")


def _launch_locked(tid: str, force: bool) -> None:
    if tid in _HALT:
        return
    gov = _gov()
    if not gov:
        return
    row = _fetch(gov, tid)
    if not row or row["state"] != "queued":
        return
    if not force:
        if _dispatch_blocked(gov) or not _session_runnable(gov, row):
            return
        if not _depends_met(gov, row):
            return
        if _count_running(gov) >= _parallel(gov):
            return
    pol = settings(G.get_policy(gov))
    try:
        wt, branch, prompt, out_path, context_mode, grok_session, source_task = _prepare_tree(row, pol)
    except Exception as exc:
        _terminal_locked(gov, row, "failed", f"无法准备执行环境：{exc}", None, None, 0.0)
        return
    fmt = _output_format(str(pol.get("grok_exe") or ""))
    try:
        tool_choice = str(_cell(row, "tools_json") or "[]")
        spawn_kw = {} if context_mode == "NEW" and not GC.selected_tools(tool_choice) else {
            "context_mode": context_mode, "grok_session": grok_session, "tools_json": tool_choice,
        }
        logical = _spawn_args(prompt, wt, fmt, **spawn_kw)
        route_ok, route_why = _preflight_mcp_route(str(pol.get("grok_exe") or ""), logical, wt, _policy_raw())
        if not route_ok:
            _refuse_prod_route(gov, row, route_why)
            return
        proc, job, fh = _popen(pol, prompt, wt, out_path, fmt, str(row["executor"] or "grok_build"), **spawn_kw)
    except Exception as exc:
        _terminal_locked(gov, row, "failed", f"无法启动执行进程：{type(exc).__name__}", None, None, 0.0)
        return
    started = time.time()
    try:
        _mark_running(gov, row, wt, branch, out_path, proc.pid, started)
        with G.tx(gov) as c:
            c.execute("UPDATE liantiao_tasks SET context_effective=?, resume_from_task=? WHERE id=?",
                      (context_mode, str(source_task or ""), tid))
    except Exception:
        _kill_run({"proc": proc, "job": job})
        try:
            fh.close()
        except Exception:
            pass
        try:
            job.close()
        except Exception:
            pass
        fresh = _fetch(gov, tid) or row
        if fresh["state"] in ("queued", "running"):
            _terminal_locked(gov, fresh, "failed", "无法写入执行状态", None, None, 0.0)
        return
    _RUNS[tid] = {"proc": proc, "job": job, "fh": fh, "out": str(out_path), "started": started, "fmt": fmt}
    _gov_note(tid, "执行中", "已启动")
    _emit_started(gov, tid)
    threading.Thread(target=_run_task, args=(tid, gov), name=f"liantiao-{tid}", daemon=True).start()


def _run_task(tid: str, gov: str = "") -> None:
    """后台线程：等到进程退出，再记退出码、用时和花费。库路径绑在拉起时。"""
    run = _RUNS.get(tid) or {}
    proc = run.get("proc")
    code = None
    try:
        if proc is not None:
            code = proc.wait()
    except Exception:
        code = proc.returncode if proc is not None else None
    finally:
        _finalize(tid, code, gov, proc)


def _schedule_accept(gov: str, tid: str) -> None:
    """DONE 之后在锁外重跑验收命令，避免占住执行锁。"""
    if not gov or not tid:
        return
    threading.Thread(target=_accept_auto, args=(str(gov), str(tid)), name=f"accept-{tid}", daemon=True).start()


def _accept_auto(gov: str, tid: str) -> None:
    try:
        row = _fetch(gov, tid)
        if not row or row["state"] != "done" or str(row["status"] or "").strip().upper() != "DONE":
            return
        if int(row["is_selfcheck"] or 0):
            return
        ZA.auto_once(row)
    except Exception:
        _log(None, f"验收重跑失败：{tid}")


def _verify_summary(tid: str):
    try:
        return ZA.summary(str(tid or ""))
    except Exception:
        return None


def _accept_gate(workdir, accept_cmd, accept_timeout) -> dict:
    try:
        return ZA.gate(accept_cmd, workdir, accept_timeout)
    except Exception:
        return {
            "action": "reject", "reason": "验收命令无法校验", "warning": "",
            "argv": None, "timeout": ZA.DEFAULT_TIMEOUT, "runnable": False, "block": "验收命令无法校验",
        }


def _accept_rejected(decision: dict) -> dict:
    reason = str(decision.get("reason") or "验收命令被拒绝")
    return {
        "ok": False, "code": "ACCEPT_CMD_REJECTED", "reason": reason,
        "detail": reason, "id": "", "released": False,
    }


def _with_accept(result: dict, decision: dict | None) -> dict:
    if not isinstance(result, dict) or not decision:
        return result
    if result.get("ok") and result.get("id"):
        try:
            ZA.persist(str(result.get("id") or ""), decision)
        except Exception:
            pass
        warning = str(decision.get("warning") or "")
        if warning:
            result["accept_warning"] = warning
    return result


def verify_accept(actor, task_id: str) -> dict:
    """手动重跑。调用方必须是本任务派单方或本机界面。"""
    actor = _norm_actor(actor)
    task_id = str(task_id or "").strip()
    gov = _gov()
    if not gov:
        return _denied("LIANTIAO_DISABLED", "没有治理库", task_id)
    row = _fetch(gov, task_id)
    if not row:
        reject(actor, "verify_accept", "任务不存在", task_id)
        return _fail_call("任务不存在", task_id)
    if not (_is_ui(actor) or _task_owned(actor, row)):
        reject(actor, "verify_accept", "非本任务派单方", task_id)
        return _fail_call("非本任务派单方", task_id)
    if int(row["is_selfcheck"] or 0):
        reject(actor, "verify_accept", "自检任务不能当正式结果取走", task_id)
        return _fail_call("自检任务不能当正式结果取走", task_id)
    if row["state"] != "done" or str(row["status"] or "").strip().upper() != "DONE":
        return {
            "ok": False, "code": "NOT_READY", "reason": "任务尚未以 DONE 交回",
            "detail": task_id, "id": task_id, "released": False,
        }
    got = ZA.rerun(row)
    if not got.get("ok"):
        reason = str(got.get("reason") or "缺少验收命令")
        return {
            "ok": False, "code": got.get("code") or "ACCEPT_CMD_REJECTED", "reason": reason,
            "detail": task_id, "id": task_id, "released": False,
        }
    return {"ok": True, "task_id": task_id, "verify": got.get("verify") or {}, "code": "", "detail": ""}


def _finalize(tid: str, code, gov: str = "", proc=None) -> None:
    bound = gov or _gov()
    verify_tid = ""
    with _RUN_LOCK:
        if not bound:
            _cleanup_run(tid)
            return
        current = _RUNS.get(tid)
        if proc is not None and current is not None and current.get("proc") is not proc:
            return
        gov = bound
        row = _fetch(gov, tid)
        if not row or row["state"] not in ("queued", "running"):
            _cleanup_run(tid)
            return
        out = row["output_path"] or (_RUNS.get(tid) or {}).get("out") or ""
        cost = _cost_of(str(out))
        started = float(row["started_at"] or 0) or float((_RUNS.get(tid) or {}).get("started") or 0)
        now = time.time()
        duration = round(max(0.0, now - started), 3) if started else 0.0
        status = str(row["status"] or "").strip().upper()
        if tid in _HALT:
            reason = str(_cell(row, "fail_reason") or "")
            if reason.startswith("超过最长运行时间"):
                state, note = "failed", reason
                _set_report_code(gov, tid, "EXECUTION_FAILED")
            else:
                state, note = "interrupted", reason or "任务已取消或会话结束，任务中断"
        else:
            status = str(row["status"] or "").strip().upper()
            if not status:
                env = _load_envelope(tid, row)
                if env:
                    _apply_envelope(gov, tid, env)
                    row = _fetch(gov, tid) or row
                    status = str(row["status"] or "").strip().upper()
                    _set_report_code(gov, tid, "REPORT_PENDING")
            if status == "DONE":
                state, note = "done", "已交回 STATUS=DONE"
            elif status == "BLOCKED":
                state, note = "blocked", "已交回 STATUS=BLOCKED"
            elif status:
                state, note = "failed", f"已交回 STATUS={status}"
                _set_report_code(gov, tid, "EXECUTION_FAILED")
            elif code == 0:
                state, note = "failed", "REPORT_CHANNEL_FAILED：未交回结果"
                _set_report_code(gov, tid, "REPORT_CHANNEL_FAILED")
            else:
                shown = "未知" if code is None else str(code)
                state, note = "failed", f"进程退出码 {shown}"
                _set_report_code(gov, tid, "EXECUTION_FAILED")
        meta = _grok_end_metadata(str(out))
        if meta:
            with G.tx(gov) as c:
                c.execute(
                    "UPDATE liantiao_tasks SET grok_session_id=?, input_tokens=?, cache_read_tokens=?,"
                    " output_tokens=?, total_tokens=?, model_calls=? WHERE id=?",
                    (meta["grok_session_id"], meta["input_tokens"], meta["cache_read_tokens"],
                     meta["output_tokens"], meta["total_tokens"], meta["model_calls"], tid),
                )
        filter_mode = _tool_filter_mode()
        violations = {} if filter_mode == "off" else _whitelist_violations(row, str(out))
        if violations and filter_mode == "reject" and tid not in _HALT:
            ignored = _filter_ignored_note(violations)
            if state == "done":
                state, note = "failed", ignored
            else:
                state = "failed"
                if ignored not in note:
                    note = (note + "；" + ignored) if note else ignored
            _set_report_code(gov, tid, "TOOL_FILTER_IGNORED")
        elif status == "DONE" and str(row["report"] or "").strip():
            _set_report_code(gov, tid, "REPORT_RECEIVED")
        changed = _terminal_locked(gov, row, state, note, code, cost, duration, now)
        _refresh_plan_for_task(gov, tid)
        _cleanup_run(tid)
        _HALT.discard(tid)
        if changed and state == "done" and status == "DONE" and not int(row["is_selfcheck"] or 0):
            verify_tid = tid
    if verify_tid:
        _schedule_accept(bound, verify_tid)
    if _gov() == bound:
        start_next()


def _interrupt_session(sid: str, reason: str = "") -> None:
    """queued / running 标为中断，并结束仍在本进程里跟踪的进程树。不自动续跑。

    reason 为「会话到期」时，continue_after_session=1 的任务留下。其他原因全部停下。
    """
    gov = _gov()
    sid = str(sid or "").strip()
    if not gov or not sid:
        return
    _ready(gov)
    keep = reason == "会话到期"
    with _RUN_LOCK:
        with G.ro(gov) as c:
            rows = list(c.execute(
                "SELECT * FROM liantiao_tasks WHERE session_id=? AND state IN ('queued','running')",
                (sid,),
            ))
        for row in rows:
            if keep and int(_cell(row, "continue_after_session") or 0) == 1:
                continue
            tid = row["id"]
            _HALT.add(tid)
            try:
                with G.tx(gov) as c:
                    c.execute("UPDATE liantiao_tasks SET cancel_requested=1, fail_reason=? WHERE id=?",
                              ((reason or "会话结束") + "，任务中断", tid))
            except Exception:
                pass
            run = _RUNS.get(tid)
            if run:
                _kill_run(run)
                continue
            fresh = _fetch(gov, tid) or row
            if fresh["state"] in ("queued", "running"):
                _terminal_locked(gov, fresh, "interrupted", "会话结束，任务中断", fresh["exit_code"], None, 0.0)


def _recover_orphans(gov: str) -> None:
    """重启后：running 但进程已不在，或会话已经结束却还挂着的任务，标为中断。不按进程名结束任何进程。"""
    verify_ids = []
    with _RUN_LOCK:
        with G.ro(gov) as c:
            rows = list(c.execute("SELECT * FROM liantiao_tasks WHERE state IN ('queued','running')"))
        for row in rows:
            tid = row["id"]
            if tid in _RUNS:
                continue
            sess = _session_state(gov, row["session_id"])
            dead = row["state"] == "running" and not _pid_alive(int(row["pid"] or 0))
            cont = int(_cell(row, "continue_after_session") or 0) == 1
            ended = (sess in _TERMINAL or not sess) and not (sess == "expired" and cont)
            if row["state"] == "queued" and sess == "expired" and cont:
                continue
            if not dead and not ended:
                continue
            if row["state"] == "queued" and not ended:
                continue
            _HALT.add(tid)
            if dead:
                env = _load_envelope(tid, row)
                if env or str(row["status"] or "").strip():
                    if env and not str(row["status"] or "").strip():
                        _apply_envelope(gov, tid, env)
                        row = _fetch(gov, tid) or row
                    status = str(row["status"] or "").strip().upper()
                    if status == "DONE":
                        mapped, note = "done", "已从结果信封恢复 STATUS=DONE"
                    elif status == "BLOCKED":
                        mapped, note = "blocked", "已从结果信封恢复 STATUS=BLOCKED"
                    elif status:
                        mapped, note = "failed", f"已从结果信封恢复 STATUS={status}"
                    else:
                        mapped, note = "interrupted", "进程已不在，任务中断"
                    _terminal_locked(gov, row, mapped, note, row["exit_code"], None, float(row["duration_sec"] or 0))
                    if mapped == "done" and status == "DONE" and not int(row["is_selfcheck"] or 0):
                        verify_ids.append(tid)
                    _set_report_code(gov, tid, "REPORT_PENDING" if status else "NEEDS_RECONCILIATION")
                    _refresh_plan_for_task(gov, tid)
                    continue
                note = "进程已不在，任务中断"
                _terminal_locked(gov, row, "interrupted", note, row["exit_code"], None, float(row["duration_sec"] or 0))
                _set_report_code(gov, tid, "NEEDS_RECONCILIATION")
                try:
                    with G.tx(gov) as c:
                        c.execute(
                            "UPDATE liantiao_tasks SET fail_reason=? WHERE id=? AND (fail_reason='' OR fail_reason IS NULL OR fail_reason='进程已不在，任务中断')",
                            ("进程已不在，任务中断 NEEDS_RECONCILIATION", tid),
                        )
                except Exception:
                    pass
                continue
            note = "会话结束，任务中断"
            _terminal_locked(gov, row, "interrupted", note, row["exit_code"], None, float(row["duration_sec"] or 0))
    for tid in verify_ids:
        _schedule_accept(gov, tid)


def start_next() -> list:
    """有空位就按创建顺序启动排队中的正式任务。自检任务由引擎直接拉起。"""
    gov = _gov()
    if not gov:
        return []
    started = []
    with _RUN_LOCK:
        if _dispatch_blocked(gov):
            return []
        slots = _parallel(gov) - _count_running(gov)
        if slots <= 0:
            return []
        with G.ro(gov) as c:
            rows = c.execute(
                "SELECT t.id FROM liantiao_tasks t JOIN liantiao_sessions s ON s.id=t.session_id "
                "WHERE t.state='queued' AND t.is_selfcheck=0 AND ("
                " s.state='active' OR (s.state='expired' AND IFNULL(t.continue_after_session,0)=1)"
                ") ORDER BY t.created_at, t.id LIMIT 50",
            ).fetchall()
        launched = 0
        for row in rows:
            if launched >= slots:
                break
            tid = row["id"]
            before = _count_running(gov)
            _launch_locked(tid, False)
            if _count_running(gov) > before:
                launched += 1
                started.append(tid)
    return started


def _owner_released(c, sess, owner) -> bool:
    if sess["state"] in _TERMINAL or sess["closed_at"] is not None:
        return False
    key = (owner or {}).get("key") or ""
    if key:
        party = c.execute(
            "SELECT released, decision FROM liantiao_parties WHERE session_id=? AND dispatcher_key=?",
            (sess["id"], key),
        ).fetchone()
        if party is not None:
            return int(party["released"] or 0) == 1 and (party["decision"] or "") != "rejected"
    return sess["state"] == "active" and (not key or (sess["dispatcher_key"] or "") == key)


def _create_task(sid: str, title: str, prompt: str, workdir: str, acceptance: str, selfcheck: bool,
                 executor=None, fail=None, owner=None, extra=None, launch: bool = True) -> dict:
    gov = _gov()
    owner_n = _norm_actor(owner) if owner else None
    reason, fix = ("", "")
    if fail:
        reason, fix = str(fail[0] or "")[:400], str(fail[1] or "")[:400]
    with G.tx(gov) as c:
        sess = c.execute("SELECT * FROM liantiao_sessions WHERE id=?", (sid,)).fetchone()
        if not sess:
            return _fail_call("会话编号不匹配", sid)
        if selfcheck and sess["state"] not in ("checking", "check_failed", "active"):
            return _fail_call("会话未放行", sid)
        if not selfcheck and not _owner_released(c, sess, owner_n):
            return _fail_call("会话未放行", sid)
        tid = _next_task_id(c)
        now = time.time()
        dkey = (owner_n or {}).get("key") or (sess["dispatcher_key"] or "")
        if executor:
            exec_name = str(executor)[:80]
        else:
            exec_name = (sess["executor"] or "") or "grok_build"
        actor = owner_n or {
            "key": dkey,
            "display": (sess["dispatcher_display"] or "联调")[:80],
            "source": "system" if selfcheck else "chat",
            "type": "ai",
        }
        state = "failed" if fail else "queued"
        status = "FAILED" if fail else ""
        report = f"原因：{reason}\n修复：{fix}" if fail else ""
        progress = _append_progress("[]", report if fail else "已入队")
        finished = now if fail else None
        c.execute(
            "INSERT INTO liantiao_tasks(id, session_id, gov_task_id, title, prompt, workdir, acceptance, worktree, branch,"
            " state, is_selfcheck, dispatcher_key, executor, pid, exit_code, duration_sec, cost_usd, report,"
            " changed_files_json, status, output_path, progress_json, created_at, started_at, finished_at, revision,"
            " fail_reason, fail_fix)"
            " VALUES(?,?,?,?,?,?,?,'','',?,?,?,?,NULL,NULL,NULL,NULL,?,'[]',?,'',?,?,NULL,?,1,?,?)",
            (tid, sid, "", title[:200], prompt[:100000], workdir[:1000], acceptance[:20000],
             state, 1 if selfcheck else 0, dkey, exec_name, report, status, progress, now, finished,
             reason, fix),
        )
        spec = extra or {}
        nonce = "" if selfcheck else secrets.token_hex(16)
        depends_json = spec.get("depends_json") or "[]"
        if not isinstance(depends_json, str):
            depends_json = json.dumps(depends_json, ensure_ascii=False)
        try:
            max_rt = int(spec.get("max_runtime_sec") or 0)
        except (TypeError, ValueError):
            max_rt = 0
        if max_rt < 0:
            max_rt = 0
        c.execute(
            "UPDATE liantiao_tasks SET submit_nonce=?, continue_after_session=?, plan_id=?, depends_json=?,"
            " idempotency_key=?, max_runtime_sec=?, report_code=?, context_mode=?, context_from_task=?, tools_json=? WHERE id=?",
            (nonce, 1 if spec.get("continue_after_session") else 0,
             str(spec.get("plan_id") or "")[:80], depends_json[:4000],
             str(spec.get("idempotency_key") or "")[:120], max_rt,
             "" if fail else "REPORT_PENDING", _context_mode(spec.get("context_mode"), "NEW"),
              str(spec.get("context_from_task") or "")[:80], str(spec.get("tools_json") or "[]"), tid),
        )
    gid, _token = _gov_open(actor, sid, tid, title)
    if gid:
        with G.tx(gov) as c:
            c.execute("UPDATE liantiao_tasks SET gov_task_id=? WHERE id=?", (gid, tid))
    if fail:
        _gov_note(tid, "失败", reason or "执行方不可用")
        _gov_finish(tid, reason or "执行方不可用", True)
        _maybe_push(gov, sid, tid, "failed", "FAILED")
        _emit_terminal(gov, tid)
    else:
        _gov_note(tid, "排队", "已入队")
        if launch:
            if selfcheck:
                _launch_one(tid, True)
            else:
                start_next()
    row = _fetch(gov, tid)
    return {
        "ok": True, "id": tid, "state": row["state"] if row else state,
        "gov_task_id": gid, "code": "", "detail": "", "executor": exec_name,
        "fail_reason": reason, "fail_fix": fix,
    }


_QUAL_PROGRESS = "zero__liantiao_progress"
_QUAL_SUBMIT = "zero__liantiao_submit"
_MCP_LOCK = threading.Lock()
_MCP_CACHE = {"fp": "", "at": 0.0, "ok": False, "why": "", "fix": "", "progress": "", "submit": ""}


def _reset_mcp_cache() -> None:
    _MCP_CACHE.update({"fp": "", "at": 0.0, "ok": False, "why": "", "fix": "", "progress": "", "submit": ""})


def _progress_cursor(view: dict) -> int:
    progress = view.get("progress") if isinstance(view, dict) else None
    return len(progress) if isinstance(progress, list) else 0


def _qualified_tools() -> tuple[str, str]:
    return (
        str(NS.get("mcp_tool_progress") or _QUAL_PROGRESS),
        str(NS.get("mcp_tool_submit") or _QUAL_SUBMIT),
    )


def _skip_mcp(exe: str) -> bool:
    if _local_only():
        return True
    name = Path(str(exe or "")).name.lower()
    if name.startswith("fake_grok"):
        return True
    return not str(os.environ.get("MCP_PORT") or "").strip() or not str(os.environ.get("MCP_TOKEN") or "").strip()


def _mcp_fingerprint() -> str:
    port = str(os.environ.get("MCP_PORT") or "").strip()
    token = str(os.environ.get("MCP_TOKEN") or "").strip()
    return hashlib.sha256(f"{port}\n{token}".encode()).hexdigest()[:16]


def _mcp_post(url: str, payload: dict, headers: dict):
    raw = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=raw, headers=headers, method="POST")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=_HTTP_SEC) as resp:
        body = resp.read(256 * 1024)
        hdrs = {str(k).lower(): v for k, v in resp.headers.items()}
        return int(getattr(resp, "status", 0) or resp.getcode() or 0), hdrs, body


def _parse_tool_names(body: bytes) -> list:
    text = body.decode("utf-8", "replace")
    if "\ndata:" in "\n" + text:
        chunks = [line[5:].strip() for line in text.splitlines() if line.startswith("data:")]
        text = chunks[-1] if chunks else ""
    try:
        data = json.loads(text or "{}")
    except json.JSONDecodeError:
        return []
    tools = ((data.get("result") or {}) if isinstance(data, dict) else {}).get("tools") or []
    names = []
    if isinstance(tools, list):
        for item in tools:
            if isinstance(item, dict) and item.get("name"):
                names.append(str(item["name"]))
    return names


def _pick_tool(names: list, bare: str) -> str:
    for name in names:
        if name == bare or name.endswith("__" + bare) or name.endswith("/" + bare):
            return name
    return ""


def _save_mcp_health(gov: str, state: str, detail: str, fingerprint: str) -> None:
    if not gov:
        return
    try:
        with G.tx(gov) as c:
            c.execute(
                "INSERT INTO liantiao_mcp_health(id, state, detail, checked_at, fingerprint) VALUES(1,?,?,?,?)"
                " ON CONFLICT(id) DO UPDATE SET state=excluded.state, detail=excluded.detail,"
                " checked_at=excluded.checked_at, fingerprint=excluded.fingerprint",
                (state[:40], detail[:200], time.time(), fingerprint[:64]),
            )
    except Exception:
        return


def _mcp_probe(gov: str = "") -> tuple[bool, str, str, str, str]:
    """核对当前进程环境里的回环 MCP。不读、不写 Grok 配置，也不把地址写进日志。"""
    port = str(os.environ.get("MCP_PORT") or "").strip()
    token = str(os.environ.get("MCP_TOKEN") or "").strip()
    if not port or not token:
        return True, "", "", "", ""
    fp = _mcp_fingerprint()
    now = time.time()
    if _MCP_CACHE["fp"] == fp and now - float(_MCP_CACHE["at"] or 0) < 30 and _MCP_CACHE["ok"]:
        return True, "", "", _MCP_CACHE["progress"], _MCP_CACHE["submit"]
    if _MCP_CACHE["fp"] == fp and now - float(_MCP_CACHE["at"] or 0) < 15 and not _MCP_CACHE["ok"]:
        return False, _MCP_CACHE["why"], _MCP_CACHE["fix"], "", ""
    if not _MCP_LOCK.acquire(timeout=5):
        return False, "EXECUTOR_MCP_UNREACHABLE", "已有自检在进行，稍后再派活", "", ""
    try:
        url = f"http://127.0.0.1:{port}/{token}/mcp"
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        try:
            status, hdrs, _body = _mcp_post(url, {
                "jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26", "capabilities": {},
                    "clientInfo": {"name": "zero-heal", "version": "1"},
                },
            }, headers)
        except Exception:
            why, fix = "EXECUTOR_MCP_UNREACHABLE", "确认 ZERO 正在运行，并且 zero 指向这次启动的回环地址"
            _MCP_CACHE.update({"fp": fp, "at": time.time(), "ok": False, "why": why, "fix": fix, "progress": "", "submit": ""})
            _save_mcp_health(gov, "修复失败", "回环握手失败", fp)
            return False, why, fix, "", ""
        if status != 200:
            why, fix = "EXECUTOR_MCP_UNREACHABLE", "确认 ZERO 正在运行，并且 zero 指向这次启动的回环地址"
            _MCP_CACHE.update({"fp": fp, "at": time.time(), "ok": False, "why": why, "fix": fix, "progress": "", "submit": ""})
            _save_mcp_health(gov, "修复失败", "回环握手失败", fp)
            return False, why, fix, "", ""
        sid = str(hdrs.get("mcp-session-id") or "")
        if sid:
            headers["Mcp-Session-Id"] = sid
        try:
            _mcp_post(url, {"jsonrpc": "2.0", "method": "notifications/initialized"}, headers)
        except Exception:
            pass
        try:
            status2, _hdr2, body2 = _mcp_post(
                url, {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}, headers,
            )
        except Exception:
            status2, body2 = 0, b""
        names = _parse_tool_names(body2) if status2 == 200 else []
        progress = _pick_tool(names, "liantiao_progress")
        submit = _pick_tool(names, "liantiao_submit")
        if not progress or not submit:
            why = "EXECUTOR_MCP_TOOLS_MISSING"
            fix = "确认用户级 MCP 名是 zero，并且工具列表里有 liantiao_progress 和 liantiao_submit"
            _MCP_CACHE.update({"fp": fp, "at": time.time(), "ok": False, "why": why, "fix": fix, "progress": "", "submit": ""})
            _save_mcp_health(gov, "修复失败", "工具列表缺少进度或交回", fp)
            return False, why, fix, "", ""
        qual_p = progress if progress != "liantiao_progress" else _QUAL_PROGRESS
        qual_s = submit if submit != "liantiao_submit" else _QUAL_SUBMIT
        _MCP_CACHE.update({
            "fp": fp, "at": time.time(), "ok": True, "why": "", "fix": "",
            "progress": qual_p, "submit": qual_s,
        })
        _save_mcp_health(gov, "健康", "回环工具列表包含进度和交回", fp)
        return True, "", "", qual_p, qual_s
    finally:
        _MCP_LOCK.release()


def repair_zero_config_text(text: str, expected_url: str) -> tuple[str, bool]:
    """只改 [mcp_servers.zero] 的 url。其他段原样保留。地址相同则不改。"""
    quoted = json.dumps(str(expected_url or ""), ensure_ascii=False)
    line = "url = " + quoted
    match = re.search(r"(?m)^\[mcp_servers\.zero\][ \t]*$", text)
    if not match:
        body = text
        if body and not body.endswith("\n"):
            body += "\n"
        return body + "\n[mcp_servers.zero]\n" + line + "\nenabled = true\n", True
    nxt = re.search(r"(?m)^\[", text[match.end():])
    end = match.end() + nxt.start() if nxt else len(text)
    block = text[match.start():end]
    found = re.search(r"""(?m)^url[ \t]*=[ \t]*(['"])(.*?)\1[ \t]*$""", block)
    if found and found.group(2) == expected_url:
        return text, False
    if found:
        block = block[:found.start()] + line + block[found.end():]
    else:
        if not block.endswith("\n"):
            block += "\n"
        block += line + "\n"
    return text[:match.start()] + block + text[end:], True


def _depends_list(raw) -> list:
    if raw is None or raw == "":
        return []
    if isinstance(raw, list):
        return [str(item).strip() for item in raw if str(item).strip()]
    text = str(raw).strip()
    if not text:
        return []
    if text.startswith("["):
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            return []
        if not isinstance(data, list):
            return []
        return [str(item).strip() for item in data if str(item).strip()]
    return [part.strip() for part in text.split(",") if part.strip()]


def _depends_ids_met(gov: str, ids: list) -> bool:
    if not ids:
        return True
    with G.ro(gov) as c:
        for tid in ids:
            row = c.execute("SELECT acceptance_status FROM liantiao_tasks WHERE id=?", (tid,)).fetchone()
            if not row or str(_cell(row, "acceptance_status") or "PENDING") != "PASSED":
                return False
    return True


def _depends_met(gov: str, row) -> bool:
    return _depends_ids_met(gov, _depends_list(_cell(row, "depends_json", "[]")))


def _allow_task_writer(actor: dict, row, task_nonce: str) -> bool:
    if _is_ui(actor) or _executor_actor(actor):
        return True
    key = str(actor.get("key") or "")
    owner = str(row["dispatcher_key"] or "")
    if key and owner and key == owner:
        return True
    nonce = str(_cell(row, "submit_nonce") or "")
    given = str(task_nonce or "")
    if nonce and given:
        try:
            if hmac.compare_digest(nonce, given):
                return True
        except Exception:
            return False
    return not nonce


def _envelope_path(tid: str):
    try:
        job = _job_dir()
    except Exception:
        return None
    return job / "liantiao" / "results" / f"{tid}.json"


def write_result_envelope(directory, payload: dict):
    """先写临时文件再改名。调用方自己保证 payload 里没有 ZERO 令牌。"""
    tid = str((payload or {}).get("task_id") or "").strip()
    dest_dir = Path(directory)
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"{tid}.json"
    tmp = dest.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, dest)
    return dest


def _load_envelope(tid: str, row):
    path = _envelope_path(tid)
    if path is None or not path.is_file():
        return None
    try:
        if path.stat().st_size > 2 * 1024 * 1024:
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    if str(data.get("task_id") or "") != str(tid):
        return None
    if str(data.get("session_id") or "") != str(row["session_id"] or ""):
        return None
    nonce = str(_cell(row, "submit_nonce") or "")
    given = str(data.get("nonce") or "")
    if nonce:
        if not given:
            return None
        try:
            if not hmac.compare_digest(nonce, given):
                return None
        except Exception:
            return None
    status = str(data.get("status") or "").strip().upper()
    if status not in _SUBMIT_STATUS:
        return None
    report = "" if data.get("report") is None else str(data.get("report"))
    checksum = str(data.get("checksum") or "").strip().lower()
    if checksum:
        digest = hashlib.sha256(report.encode("utf-8")).hexdigest()
        try:
            if not hmac.compare_digest(digest, checksum):
                return None
        except Exception:
            return None
    return data


def _apply_envelope(gov: str, tid: str, data: dict) -> None:
    files = _files_json(data.get("changed_files"))
    report = "" if data.get("report") is None else str(data.get("report"))[:100000]
    status = str(data.get("status") or "").strip().upper()[:40]
    with G.tx(gov) as c:
        c.execute(
            "UPDATE liantiao_tasks SET report=CASE WHEN report='' THEN ? ELSE report END,"
            " changed_files_json=CASE WHEN changed_files_json='' OR changed_files_json='[]' THEN ? ELSE changed_files_json END,"
            " status=CASE WHEN status='' THEN ? ELSE status END,"
            " result_deadline=CASE WHEN status='' THEN ? ELSE result_deadline END WHERE id=?",
            (report, files, status, time.time() + 30, tid),
        )


def _ingest_task_reports(gov: str) -> None:
    """Consume task-scoped local output; never ask the model to discover credentials."""
    with G.ro(gov) as c:
        rows = list(c.execute("SELECT * FROM liantiao_tasks WHERE state='running'"))
    for row in rows:
        tid = row["id"]
        path = _envelope_path(tid)
        if path is None:
            continue
        progress = path.parent / f"{tid}.progress.json"
        try:
            if progress.is_file() and progress.stat().st_size <= 16384:
                data = json.loads(progress.read_text(encoding="utf-8"))
                nonce = str(_cell(row, "submit_nonce") or "")
                valid = (data.get("task_id") == tid and data.get("session_id") == row["session_id"]
                         and hmac.compare_digest(str(data.get("nonce") or ""), nonce))
                text = str(data.get("text") or "")[:500]
                old = _progress_list(row["progress_json"])
                if valid and text and (not old or old[-1].get("text") != text):
                    report_progress({"key": "local-task-bridge"}, row["session_id"], tid, text, nonce)
        except (OSError, ValueError, TypeError, AttributeError):
            pass
        if not str(row["status"] or ""):
            data = _load_envelope(tid, row)
            if data:
                submit_result({"key": "local-task-bridge"}, row["session_id"], tid,
                              data.get("report", ""), data.get("changed_files", []),
                              data["status"], str(data.get("nonce") or ""))


def _settle_submitted(gov: str) -> None:
    """A final report means execution is finished; bound a stuck CLI's cleanup to 30 seconds."""
    with G.ro(gov) as c:
        rows = list(c.execute("SELECT * FROM liantiao_tasks WHERE state='running' AND status<>''"))
    now = time.time()
    with _RUN_LOCK:
        for row in rows:
            deadline = float(_cell(row, "result_deadline") or 0)
            if deadline and now >= deadline and row["id"] not in _HALT:
                run = _RUNS.get(row["id"])
                if run:
                    _kill_run(run)  # No cancellation marker: _finalize consumes the submitted result.


_VIEW_TERMINAL = {"done", "failed", "blocked", "interrupted", "stopped", "closed"}


def _visible_report_code(row) -> str:
    """终态视图不再露出 REPORT_PENDING。只改展示，不写库、不加列。"""
    code = str(_cell(row, "report_code") or "")
    state = str(row["state"] or "").strip().lower()
    if state not in _VIEW_TERMINAL or code != "REPORT_PENDING":
        return code
    status = str(row["status"] or "").strip().upper()
    if status == "DONE" or status == "BLOCKED":
        return "REPORT_RECEIVED"
    if status == "FAILED":
        return "EXECUTION_FAILED"
    reason = str(_cell(row, "fail_reason") or "")
    if "NEEDS_RECONCILIATION" in reason or state in ("interrupted", "stopped", "closed"):
        return "NEEDS_RECONCILIATION"
    if "超过最长运行时间" in reason or "进程退出码" in reason:
        return "EXECUTION_FAILED"
    exit_code = _cell(row, "exit_code", None)
    try:
        if exit_code not in (None, "") and int(exit_code) != 0:
            return "EXECUTION_FAILED"
    except (TypeError, ValueError):
        pass
    return "REPORT_CHANNEL_FAILED"


def _set_report_code(gov: str, tid: str, code: str) -> None:
    if not gov or not tid or not code:
        return
    try:
        with G.tx(gov) as c:
            c.execute(
                "UPDATE liantiao_tasks SET report_code=? WHERE id=? AND (report_code='' OR report_code='REPORT_PENDING')",
                (str(code)[:80], tid),
            )
    except Exception:
        return


def _session_runnable(gov: str, row) -> bool:
    sess = _session_state(gov, row["session_id"])
    if sess == "active":
        return True
    return sess == "expired" and int(_cell(row, "continue_after_session") or 0) == 1


def _beat_alive(gov: str) -> None:
    """进程还在只更新心跳，不把沉默当成有进展。"""
    now = time.time()
    try:
        with G.ro(gov) as c:
            rows = list(c.execute("SELECT id, pid FROM liantiao_tasks WHERE state='running'"))
    except Exception:
        return
    for row in rows:
        if not _pid_alive(int(row["pid"] or 0)):
            continue
        try:
            with G.tx(gov) as c:
                c.execute(
                    "UPDATE liantiao_tasks SET last_heartbeat_at=? WHERE id=? AND state='running'",
                    (now, row["id"]),
                )
        except Exception:
            return


def _enforce_runtime(gov: str) -> None:
    """只在创建时写了 max_runtime_sec 时到点停止。安静的编译或渲染不会因此被判失败。"""
    now = time.time()
    try:
        with G.ro(gov) as c:
            rows = list(c.execute("SELECT * FROM liantiao_tasks WHERE state='running'"))
    except Exception:
        return
    with _RUN_LOCK:
        _enforce_runtime_rows(gov, rows, now)


def _enforce_runtime_rows(gov: str, rows, now: float) -> None:
    for row in rows:
        cap = int(_cell(row, "max_runtime_sec") or 0)
        started = float(row["started_at"] or 0)
        if cap <= 0 or not started or now - started <= cap or str(row["status"] or "") in _SUBMIT_STATUS:
            continue
        tid = row["id"]
        _HALT.add(tid)
        try:
            with G.tx(gov) as c:
                c.execute("UPDATE liantiao_tasks SET cancel_requested=1, fail_reason=? WHERE id=?",
                          (f"超过最长运行时间（{cap} 秒）", tid))
        except Exception:
            pass
        run = _RUNS.get(tid)
        if run:
            _kill_run(run)
            continue
        fresh = _fetch(gov, tid) or row
        if fresh["state"] == "running":
            _terminal_locked(gov, fresh, "failed", "超过最长运行时间", fresh["exit_code"], None, now - started, now)
            _set_report_code(gov, tid, "EXECUTION_FAILED")


def _event_delivery(row) -> str:
    gov = _gov()
    if not gov:
        return "未投递"
    try:
        import zero_events as ZE
        return ZE.delivery_label(gov, row["id"])
    except Exception:
        return "未投递"


def _compute_plan_state(rows) -> str:
    if not rows:
        return "PLANNED"
    acc = [str(_cell(row, "acceptance_status") or "PENDING") for row in rows]
    states = [str(row["state"] or "") for row in rows]
    if all(item == "PASSED" for item in acc):
        return "COMPLETED"
    if any(item == "NEEDS_APPROVAL" or state == "blocked" for item, state in zip(acc, states)):
        return "WAITING_USER"
    if any(item == "REJECTED" for item in acc) and not any(state in ("queued", "running") for state in states):
        return "FAILED"
    if any(state == "failed" and item != "PASSED" for state, item in zip(states, acc)) and not any(
        state in ("queued", "running") for state in states
    ):
        return "FAILED"
    if any(state in ("done", "failed", "blocked", "interrupted") and item == "PENDING" for state, item in zip(states, acc)):
        return "WAITING_REVIEW"
    if any(state == "running" for state in states):
        return "RUNNING"
    if any(state == "queued" for state in states):
        return "WAITING_AGENT"
    return "PLANNED"


def _save_plan_state(gov: str, plan_id: str, state: str) -> None:
    if not gov or not plan_id:
        return
    try:
        with G.tx(gov) as c:
            c.execute(
                "UPDATE liantiao_plans SET state=?, updated_at=? WHERE id=?",
                (state, time.time(), plan_id),
            )
    except Exception:
        return


def _plan_tasks(gov: str, plan_id: str) -> list:
    with G.ro(gov) as c:
        return list(c.execute(
            "SELECT * FROM liantiao_tasks WHERE plan_id=? ORDER BY created_at, id",
            (plan_id,),
        ))


def _plan_row_state(gov: str, plan_id: str) -> str:
    try:
        with G.ro(gov) as c:
            row = c.execute("SELECT state FROM liantiao_plans WHERE id=?", (plan_id,)).fetchone()
    except Exception:
        return ""
    return str(row["state"] or "") if row else ""


def _refresh_plan(gov: str, plan_id: str) -> str:
    if not gov or not plan_id:
        return ""
    try:
        rows = _plan_tasks(gov, plan_id)
    except Exception:
        return ""
    state = _compute_plan_state(rows)
    _save_plan_state(gov, plan_id, state)
    return state


def _refresh_plan_for_task(gov: str, tid: str) -> None:
    if not gov or not tid:
        return
    row = _fetch(gov, tid)
    if not row:
        return
    plan_id = str(_cell(row, "plan_id") or "")
    if plan_id:
        _refresh_plan(gov, plan_id)


def _plan_public(gov: str, plan, rows) -> dict:
    steps = []
    for row in rows:
        steps.append({
            "task_id": row["id"],
            "title": row["title"] or "",
            "state": row["state"] or "",
            "acceptance_status": str(_cell(row, "acceptance_status") or "PENDING"),
            "event_delivery": _event_delivery(row),
            "report_code": _visible_report_code(row),
            "context_mode": str(_cell(row, "context_effective") or _cell(row, "context_mode") or "NEW"),
            "resume_from_task": str(_cell(row, "resume_from_task") or ""),
            "grok_session_id": str(_cell(row, "grok_session_id") or ""),
            "tools": GC.selected_tools(_cell(row, "tools_json") or "[]"),
            "verify": _verify_summary(row["id"]),
        })
    state = str(plan["state"] or "")
    nxt = "用 liantiao_plan_status 查看"
    if state == "WAITING_REVIEW":
        nxt = "用 liantiao_review 验收已结束的步骤"
    elif state == "WAITING_USER":
        nxt = "这一步要用户处理，处理完再 liantiao_dispatch_next"
    elif state == "WAITING_AGENT":
        nxt = "用 liantiao_dispatch_next 派下一条依赖已满足的子任务"
    elif state == "RUNNING":
        nxt = "用 liantiao_status 查看正在执行的子任务"
    elif state == "COMPLETED":
        nxt = "计划已完成"
    elif state == "FAILED":
        nxt = "查看失败子任务的原因，需要的话用新的幂等键重派"
    return {
        "plan_id": plan["id"],
        "title": plan["title"] or "",
        "state": state,
        "request": plan["request"] or "",
        "acceptance": plan["acceptance"] or "",
        "steps": steps,
        "next_action": nxt,
    }


def plan_create(actor, sid, title, request, steps, acceptance: str = "", workdir: str = "") -> dict:
    actor = _norm_actor(actor)
    sid = str(sid or "").strip()
    gov = _gov()
    if not gov:
        return _denied("LIANTIAO_DISABLED", "没有治理库", sid)
    _ready(gov)
    title = str(title or "").strip()
    request = "" if request is None else str(request)
    if not title:
        return _fail_call("缺少标题", sid)
    if not request.strip():
        return _fail_call("缺少任务原文", sid)
    if not isinstance(steps, list) or not steps:
        return _fail_call("缺少任务原文", sid)
    blocked = _dispatch_blocked(gov)
    if blocked:
        return _fail_call(blocked, sid)
    gate = assert_dispatcher(actor, sid)
    if not gate.get("ok"):
        return gate
    root = _workroot()
    workdir = str(workdir or root or "").strip()
    path = Path(workdir) if workdir else Path("")
    if not root or not workdir or not path.is_dir() or not _inside(path, Path(root)):
        reason = "未配置工作根目录" if not root else ("工作目录不存在" if not path.is_dir() else "工作目录不在工作根目录内")
        return _fail_call(reason, workdir[:300])
    # Validate every step before storing the plan (no partial plans on bad tool lists).
    prepared_accept = []
    try:
        for step in steps:
            if not isinstance(step, dict):
                return _fail_call("缺少任务原文", sid)
            _context_mode(step.get("context_mode"), "AUTO")
            _validated_tools_json(gov, step.get("tools") or step.get("tools_json") or "")
            decision = _accept_gate(str(path), step.get("accept_cmd"), step.get("accept_timeout") or 0)
            if decision.get("action") == "reject":
                return _accept_rejected(decision)
            prepared_accept.append(decision)
    except GC.ToolNameUnknown as exc:
        return _unknown_tool_result(exc)
    except ValueError as exc:
        return {"ok": False, "code": "BAD_ARGUMENT", "reason": str(exc)[:300],
                "detail": "请修正任务工具配置"}
    ready, why, fix = _executor_ready(gov, "grok_build")
    if not ready:
        code = why if re.fullmatch(r"[A-Z][A-Z0-9_]{2,}", why or "") else "REJECTED"
        return {"ok": False, "code": code, "reason": why, "detail": fix, "id": "", "released": False}
    now = time.time()
    with G.tx(gov) as c:
        best = 0
        for item in c.execute("SELECT id FROM liantiao_plans"):
            matched = re.fullmatch(r"P-(\d+)", str(item["id"] or ""))
            if matched:
                best = max(best, int(matched.group(1)))
        plan_id = f"P-{best + 1:04d}"
        c.execute(
            "INSERT INTO liantiao_plans(id, session_id, title, request, acceptance, work_root, agents_json,"
            " caps_json, state, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (plan_id, sid, title[:200], request[:100000], str(acceptance or "")[:20000], str(path)[:1000],
             json.dumps(["grok_build"]), json.dumps({"task_scoped_authorization": True}), "PLANNED", now, now),
        )
    index_to_id = {}
    created = []
    for i, step in enumerate(steps):
        if not isinstance(step, dict):
            return _fail_call("缺少任务原文", sid)
        got = _create_task(
            sid, str(step.get("title") or f"步骤{i + 1}"), str(step.get("prompt") or request),
            str(path), str(step.get("acceptance") or acceptance or ""), False,
            executor="grok_build", owner=actor, launch=False,
            extra={
                "plan_id": plan_id,
                "depends_json": "[]",
                "max_runtime_sec": step.get("max_runtime_sec") or 0,
                "continue_after_session": bool(step.get("continue_after_session", True)),
                "context_mode": _context_mode(step.get("context_mode"), "AUTO"),
                "context_from_task": "",
                "tools_json": _validated_tools_json(gov, step.get("tools") or step.get("tools_json") or ""),
            },
        )
        got = _with_accept(got, prepared_accept[i] if i < len(prepared_accept) else None)
        if not got.get("ok"):
            return got
        index_to_id[i] = got["id"]
        created.append(got["id"])
    with G.tx(gov) as c:
        for i, step in enumerate(steps):
            ids = []
            for dep in _depends_list(step.get("depends")):
                if dep.isdigit() and int(dep) in index_to_id:
                    ids.append(index_to_id[int(dep)])
                else:
                    ids.append(dep)
            c.execute(
                "UPDATE liantiao_tasks SET depends_json=? WHERE id=?",
                (json.dumps(ids, ensure_ascii=False), index_to_id[i]),
            )
    _refresh_plan(gov, plan_id)
    start_next()
    return {
        "ok": True, "id": plan_id, "plan_id": plan_id, "task_ids": created,
        "state": _plan_row_state(gov, plan_id), "code": "", "detail": "",
    }


def plan_status(actor, sid, plan_id: str = "") -> dict:
    actor = _norm_actor(actor)
    sid = str(sid or "").strip()
    plan_id = str(plan_id or "").strip()
    gov = _gov()
    if not gov:
        return _denied("LIANTIAO_DISABLED", "没有治理库", sid)
    _sess, err = _require_member(actor, sid, "plan_status")
    if err:
        return err
    _ready(gov)
    with G.ro(gov) as c:
        if plan_id:
            plans = list(c.execute(
                "SELECT * FROM liantiao_plans WHERE id=? AND session_id=?",
                (plan_id, sid),
            ))
        else:
            plans = list(c.execute(
                "SELECT * FROM liantiao_plans WHERE session_id=? ORDER BY created_at, id",
                (sid,),
            ))
    if plan_id and not plans:
        return {"ok": False, "code": "PLAN_NOT_FOUND", "reason": "计划不存在", "detail": plan_id, "id": plan_id, "released": False}
    views = []
    for plan in plans:
        _refresh_plan(gov, plan["id"])
        with G.ro(gov) as c:
            fresh = c.execute("SELECT * FROM liantiao_plans WHERE id=?", (plan["id"],)).fetchone()
        rows = _plan_tasks(gov, plan["id"])
        views.append(_plan_public(gov, fresh or plan, rows))
    warning = []
    try:
        import zero_events as ZE
        warning = ZE.renewal_warnings(gov, sid, 300)
    except Exception:
        warning = []
    return {"ok": True, "id": sid, "plans": views, "subscription_warning": warning, "code": "", "detail": ""}


def _authorized_plan_after_expiry(actor, sid: str, plan_id: str) -> bool:
    """Only a plan registered before natural expiry can continue; never authorize new work."""
    gov = _gov()
    if not gov:
        return False
    with G.ro(gov) as c:
        sess = c.execute("SELECT * FROM liantiao_sessions WHERE id=?", (sid,)).fetchone()
        if not sess or sess["state"] != "expired" or sess["close_reason"] != "会话到期":
            return False
        party = c.execute("SELECT released, decision FROM liantiao_parties WHERE session_id=? AND dispatcher_key=?",
                          (sid, actor.get("key") or "")).fetchone()
        if not party or not int(party["released"] or 0) or party["decision"] == "rejected":
            return False
        plan = c.execute("SELECT * FROM liantiao_plans WHERE id=? AND session_id=?", (plan_id, sid)).fetchone()
        if not plan or float(plan["created_at"] or 0) > float(sess["expires_at"] or 0):
            return False
        try:
            allowed = json.loads(plan["caps_json"] or "{}").get("task_scoped_authorization") is True
        except (ValueError, AttributeError):
            return False
        rows = list(c.execute("SELECT * FROM liantiao_tasks WHERE plan_id=? AND session_id=?", (plan_id, sid)))
        return allowed and bool(rows) and all(_task_owned(actor, row) for row in rows)


def dispatch_next(actor, sid, plan_id) -> dict:
    actor = _norm_actor(actor)
    sid = str(sid or "").strip()
    plan_id = str(plan_id or "").strip()
    gov = _gov()
    if not gov:
        return _denied("LIANTIAO_DISABLED", "没有治理库", sid)
    _ready(gov)
    blocked = _dispatch_blocked(gov)
    if blocked:
        return _fail_call(blocked, sid)
    if not _authorized_plan_after_expiry(actor, sid, plan_id):
        gate = assert_dispatcher(actor, sid)
        if not gate.get("ok"):
            return gate
    with G.ro(gov) as c:
        plan = c.execute(
            "SELECT * FROM liantiao_plans WHERE id=? AND session_id=?",
            (plan_id, sid),
        ).fetchone()
    if not plan:
        return {"ok": False, "code": "PLAN_NOT_FOUND", "reason": "计划不存在", "detail": plan_id, "id": plan_id, "released": False}
    rows = _plan_tasks(gov, plan_id)
    state = _compute_plan_state(rows)
    if state == "WAITING_USER":
        _save_plan_state(gov, plan_id, state)
        return {"ok": False, "code": "WAITING_USER", "reason": "等待用户", "detail": plan_id, "id": plan_id, "state": state, "released": False}
    if state in ("COMPLETED", "FAILED", "CANCELLED"):
        _save_plan_state(gov, plan_id, state)
        return {"ok": True, "id": plan_id, "state": state, "task_id": "", "code": "", "detail": ""}
    running = [row for row in rows if row["state"] == "running"]
    if running:
        _save_plan_state(gov, plan_id, "RUNNING")
        return {"ok": True, "id": plan_id, "state": "RUNNING", "task_id": running[0]["id"], "code": "", "detail": "已有任务在执行"}
    for row in rows:
        if row["state"] != "queued":
            continue
        if not _depends_met(gov, row):
            _save_plan_state(gov, plan_id, "WAITING_REVIEW")
            return {
                "ok": False, "code": "WAITING_REVIEW", "reason": "前置任务尚未验收通过",
                "detail": row["id"], "id": plan_id, "state": "WAITING_REVIEW", "released": False,
            }
        if not _session_runnable(gov, row):
            return _fail_call("会话已结束", sid)
        _launch_one(row["id"], False)
        fresh = _fetch(gov, row["id"])
        _refresh_plan(gov, plan_id)
        return {
            "ok": True, "id": plan_id, "state": _plan_row_state(gov, plan_id),
            "task_id": row["id"], "task_state": fresh["state"] if fresh else "", "code": "", "detail": "",
        }
    _save_plan_state(gov, plan_id, state)
    return {"ok": True, "id": plan_id, "state": state, "task_id": "", "code": "", "detail": ""}


def liantiao_plan_create(session_id: str, title: str, request: str, steps_json: str, acceptance: str = "", workdir: str = "") -> str:
    """登记总计划和子任务。"""
    try:
        steps = json.loads(steps_json) if isinstance(steps_json, str) else steps_json
    except json.JSONDecodeError:
        steps = None
    if not isinstance(steps, list):
        _fail(_fail_call("缺少任务原文", str(session_id or "")))
    got = plan_create(_caller(), session_id, title, request, steps, acceptance, workdir)
    _fail(got)
    return _dump({
        "ok": True,
        "plan_id": got.get("plan_id") or got.get("id") or "",
        "session_id": str(session_id or "").strip(),
        "state": got.get("state") or "",
        "task_ids": got.get("task_ids") or [],
        "message": "已登记计划。前置步骤验收通过后才会派下一步。",
    })


def liantiao_plan_status(session_id: str, plan_id: str = "") -> str:
    """查看计划。"""
    got = plan_status(_caller(), session_id, plan_id)
    _fail(got)
    body = dict(got)
    body["message"] = "计划进度。执行、投递和验收是三件事。"
    body["ok"] = True
    return _dump(body)


def liantiao_dispatch_next(session_id: str, plan_id: str) -> str:
    """派下一条依赖已满足的子任务。"""
    got = dispatch_next(_caller(), session_id, plan_id)
    _fail(got)
    return _dump({
        "ok": True,
        "plan_id": str(plan_id or "").strip(),
        "session_id": str(session_id or "").strip(),
        "state": got.get("state") or "",
        "task_id": got.get("task_id") or "",
        "message": "已处理下一步" if got.get("task_id") else "当前没有可派的下一步",
    })


def _launch_one(tid: str, force: bool) -> None:
    with _RUN_LOCK:
        _launch_locked(tid, force)


def dispatch(actor, sid, title, prompt, workdir, acceptance, executor: str = "",
             continue_after_session: bool = False, plan_id: str = "", depends: str = "",
             idempotency_key: str = "", max_runtime_sec: int = 0,
             context_mode: str = "", context_from_task: str = "", tools_json: str = "",
             accept_cmd=None, accept_timeout: int = 0) -> dict:
    """派发正式任务。派单方已放行后才检查执行方；执行方不可用时这个任务失败，不拖垮同会话的其他任务。"""
    actor = _norm_actor(actor)
    sid = str(sid or "").strip()
    title = str(title or "").strip()
    prompt = "" if prompt is None else str(prompt)
    acceptance = "" if acceptance is None else str(acceptance)
    workdir = "" if workdir is None else str(workdir).strip()
    canon = _canon_executor(executor)
    gov = _gov()
    if not gov:
        return _denied("LIANTIAO_DISABLED", "没有治理库", sid)
    _ready(gov)
    if not title:
        reject(actor, "dispatch", "缺少标题", sid)
        return _fail_call("缺少标题", sid)
    if not prompt.strip():
        reject(actor, "dispatch", "缺少任务原文", sid)
        return _fail_call("缺少任务原文", sid)
    blocked = _dispatch_blocked(gov)
    if blocked:
        reject(actor, "dispatch", blocked, sid)
        return _fail_call(blocked, sid)
    gate = assert_dispatcher(actor, sid)
    if not gate.get("ok"):
        return gate
    root = _workroot()
    path = Path(workdir) if workdir else Path("")
    if not root or not workdir or not path.is_dir() or not _inside(path, Path(root)):
        if not root:
            reason = "未配置工作根目录"
        elif not workdir or not path.is_dir():
            reason = "工作目录不存在"
        else:
            reason = "工作目录不在工作根目录内"
        reject(actor, "dispatch", reason, workdir[:300])
        return _fail_call(reason, workdir[:300])
    cap = _as_int(G.get_policy(gov).get("liantiao.max_tasks", G.DEFAULTS.get("liantiao.max_tasks")), "liantiao.max_tasks")
    with G.ro(gov) as c:
        existing = c.execute(
            "SELECT COUNT(*) AS n FROM liantiao_tasks WHERE session_id=? AND is_selfcheck=0",
            (sid,),
        ).fetchone()["n"]
    if int(existing or 0) >= cap:
        reject(actor, "dispatch", "会话任务已达上限", sid)
        return _fail_call("会话任务已达上限", sid)
    idem = str(idempotency_key or "").strip()[:120]
    if idem:
        with G.ro(gov) as c:
            prev = c.execute(
                "SELECT id, state, gov_task_id, executor, fail_reason, fail_fix, tools_json FROM liantiao_tasks"
                " WHERE session_id=? AND idempotency_key=? AND idempotency_key<>'' ORDER BY created_at LIMIT 1",
                (sid, idem),
            ).fetchone()
        if prev:
            return _with_visible({
                "ok": True, "id": prev["id"], "state": prev["state"] or "",
                "gov_task_id": prev["gov_task_id"] or "", "code": "", "detail": "idempotent",
                "executor": prev["executor"] or "", "fail_reason": prev["fail_reason"] or "",
                "fail_fix": prev["fail_fix"] or "", "idempotent": True,
            }, prev["tools_json"])
    dep_ids = _depends_list(depends)
    if dep_ids and not _depends_ids_met(gov, dep_ids):
        reject(actor, "dispatch", "前置任务尚未验收通过", sid)
        return {
            "ok": False, "code": "DEPENDS_NOT_PASSED", "reason": "前置任务尚未验收通过",
            "detail": ",".join(dep_ids), "id": "", "released": False,
        }
    try:
        validated_tools = _validated_tools_json(gov, tools_json)
        validated_context = _context_mode(context_mode, str(G.get_policy(gov).get("liantiao.context_default") or "AUTO"))
    except GC.ToolNameUnknown as exc:
        return _unknown_tool_result(exc)
    except ValueError as exc:
        return {"ok": False, "code": "BAD_ARGUMENT", "reason": str(exc)[:300],
                "detail": "请重新查询 liantiao_capabilities 并选择有效工具"}
    extra = {
        "continue_after_session": bool(continue_after_session),
        "plan_id": str(plan_id or "")[:80],
        "depends_json": json.dumps(dep_ids, ensure_ascii=False),
        "idempotency_key": idem,
        "max_runtime_sec": max_runtime_sec,
        "context_mode": validated_context,
        "context_from_task": str(context_from_task or "")[:80],
        "tools_json": validated_tools,
    }
    if extra["context_from_task"] and extra["context_from_task"] not in dep_ids:
        # Explicit reference also establishes an approval dependency; never inherit arbitrary history.
        return {"ok": False, "code": "DEPENDS_NOT_PASSED", "reason": "必须将要复用的任务列为依赖", "detail": extra["context_from_task"]}
    decision = _accept_gate(str(path), accept_cmd, accept_timeout)
    if decision.get("action") == "reject":
        reject(actor, "dispatch", str(decision.get("reason") or "验收命令被拒绝"), sid)
        return _accept_rejected(decision)
    ready, why, fix = _executor_ready(gov, canon)
    if not ready:
        return _with_accept(_with_visible(_create_task(
            sid, title, prompt, str(Path(workdir)), acceptance, False,
            executor=canon, fail=(why, fix), owner=actor, extra=extra,
        ), validated_tools), decision)
    return _with_accept(_with_visible(_create_task(
        sid, title, prompt, str(Path(workdir)), acceptance, False,
        executor=canon, owner=actor, extra=extra,
    ), validated_tools), decision)


def _require_running(actor: dict, sid: str, task_id: str, action: str):
    gov = _gov()
    if not gov:
        return None, _denied("LIANTIAO_DISABLED", "没有治理库", sid)
    row = _fetch(gov, task_id)
    if not row:
        reject(actor, action, "任务不存在", task_id)
        return None, _fail_call("任务不存在", task_id)
    if str(row["session_id"] or "") != sid:
        reject(actor, action, "会话编号不匹配", sid)
        return None, _fail_call("会话编号不匹配", sid)
    if row["state"] != "running":
        reject(actor, action, "任务已结束", task_id)
        return None, _fail_call("任务已结束", task_id)
    return row, None


def _is_member_c(c, actor: dict, row) -> bool:
    if _is_ui(actor) or _same_dispatcher(actor, row):
        return True
    key = actor.get("key") or ""
    if not key:
        return False
    hit = c.execute(
        "SELECT 1 FROM liantiao_parties WHERE session_id=? AND dispatcher_key=? LIMIT 1",
        (row["id"], key),
    ).fetchone()
    return hit is not None


def _task_owned(actor: dict, row) -> bool:
    if _is_ui(actor):
        return True
    return (row["dispatcher_key"] or "") == (actor.get("key") or "")


def _require_member(actor, sid: str, action: str):
    actor = _norm_actor(actor)
    sid = str(sid or "").strip()
    gov = _gov()
    if not gov:
        return None, _denied("LIANTIAO_DISABLED", "没有治理库", sid)
    _ready(gov)
    with G.ro(gov) as c:
        row = c.execute("SELECT * FROM liantiao_sessions WHERE id=?", (sid,)).fetchone()
        member = bool(row) and _is_member_c(c, actor, row)
    if not row:
        reject(actor, action, "会话编号不匹配", sid)
        return None, _fail_call("会话编号不匹配", sid)
    if not member:
        reject(actor, action, "非本会话派单方", sid)
        return None, _fail_call("非本会话派单方", sid)
    return row, None


def _require_owner(actor, sid: str, action: str):
    return _require_member(actor, sid, action)


def report_progress(actor, sid, task_id, text, task_nonce: str = "") -> dict:
    """执行方汇报进度。会话编号和任务编号必须对上，且任务仍在执行。"""
    actor = _norm_actor(actor)
    sid = str(sid or "").strip()
    task_id = str(task_id or "").strip()
    note = str(text or "").strip()
    if not note:
        reject(actor, "report_progress", "进度为空", task_id)
        return _fail_call("进度为空", task_id)
    with _RUN_LOCK:
        row, err = _require_running(actor, sid, task_id, "report_progress")
        if err:
            return err
        if not _allow_task_writer(actor, row, task_nonce):
            reject(actor, "report_progress", "调用方不是这个任务的执行方", task_id)
            return {
                "ok": False, "code": "EXECUTOR_UNBOUND", "reason": "调用方不是这个任务的执行方",
                "detail": task_id, "id": task_id, "released": False,
            }
        gov = _gov()
        progress = _append_progress(row["progress_json"], note[:500])
        now = time.time()
        with G.tx(gov) as c:
            c.execute(
                "UPDATE liantiao_tasks SET progress_json=?, last_progress_at=?, last_heartbeat_at=?, revision=revision+1"
                " WHERE id=? AND state='running'",
                (progress, now, now, task_id),
            )
        _gov_note(task_id, "执行中", note[:500])
        _emit_progress(gov, task_id, note[:500])
    return {"ok": True, "id": task_id, "state": "running", "code": "", "detail": ""}


def submit_result(actor, sid, task_id, report, changed_files, status, task_nonce: str = "") -> dict:
    """执行方交回结果。进程退出前只记下内容和 STATUS，最终状态在退出时落定。验收保持 PENDING。"""
    actor = _norm_actor(actor)
    sid = str(sid or "").strip()
    task_id = str(task_id or "").strip()
    status_u = str(status or "").strip().upper()
    if not status_u:
        reject(actor, "submit_result", "缺少 STATUS", task_id)
        return _fail_call("缺少 STATUS", task_id)
    if status_u not in _SUBMIT_STATUS:
        reject(actor, "submit_result", "STATUS 无效", task_id)
        return _fail_call("STATUS 无效", task_id)
    report_s = "" if report is None else str(report)
    if len(report_s) > 100000:
        report_s = report_s[:100000]
    files = _files_json(changed_files)
    with _RUN_LOCK:
        row, err = _require_running(actor, sid, task_id, "submit_result")
        if err:
            return err
        if not _allow_task_writer(actor, row, task_nonce):
            reject(actor, "submit_result", "调用方不是这个任务的执行方", task_id)
            return {
                "ok": False, "code": "EXECUTOR_UNBOUND", "reason": "调用方不是这个任务的执行方",
                "detail": task_id, "id": task_id, "released": False,
            }
        prev = str(row["status"] or "").strip().upper()
        if prev and prev != status_u:
            reject(actor, "submit_result", "同一任务不能改成另一个 STATUS", task_id)
            return {
                "ok": False, "code": "SUBMIT_CONFLICT", "reason": "同一任务不能改成另一个 STATUS",
                "detail": task_id, "id": task_id, "released": False,
            }
        if prev == status_u:
            return {"ok": True, "id": task_id, "state": "running", "status": status_u, "code": "", "detail": "idempotent"}
        gov = _gov()
        progress = _append_progress(row["progress_json"], f"交回 STATUS={status_u}")
        with G.tx(gov) as c:
            c.execute(
                "UPDATE liantiao_tasks SET report=?, changed_files_json=?, status=?, progress_json=?, report_code=?,"
                " result_deadline=?, revision=revision+1 WHERE id=? AND state='running'",
                (report_s, files, status_u[:40], progress, "REPORT_PENDING", time.time() + 30, task_id),
            )
        _gov_note(task_id, "执行中", f"交回 STATUS={status_u}")
    return {"ok": True, "id": task_id, "state": "running", "status": status_u, "code": "", "detail": ""}


def review_result(actor, sid, task_id, decision, note: str = "") -> dict:
    """派单方写下验收结论。执行状态保持原样，不自动创建修复任务。"""
    actor = _norm_actor(actor)
    sid = str(sid or "").strip()
    task_id = str(task_id or "").strip()
    try:
        import zero_events as ZE
        got = ZE.record_review(_gov() or "", actor, sid, task_id, decision, note)
    except Exception:
        return _fail_call("验收结论无效", task_id)
    if not got.get("ok"):
        reason = str(got.get("reason") or "验收结论无效")
        reject(actor, "review_result", reason, task_id)
        return _fail_call(reason, task_id)
    _audit("liantiao_review", task_id, str(got.get("acceptance_status") or ""), True, sid)
    _refresh_plan_for_task(_gov() or "", task_id)
    return {"ok": True, "task_id": task_id, "acceptance_status": got.get("acceptance_status") or "", "code": "", "detail": ""}


def _view(row) -> dict:
    run = _RUNS.get(row["id"]) or {}
    tools = GC.selected_tools(_cell(row, "tools_json") or "[]")
    visible = GC.executor_visible_tools(tools)
    return {
        "id": row["id"],
        "session_id": row["session_id"],
        "gov_task_id": row["gov_task_id"] or "",
        "title": row["title"] or "",
        "prompt": row["prompt"] or "",
        "workdir": row["workdir"] or "",
        "acceptance": row["acceptance"] or "",
        "worktree": row["worktree"] or "",
        "branch": row["branch"] or "",
        "state": row["state"] or "",
        "state_label": _phase(row["state"] or ""),
        "is_selfcheck": bool(row["is_selfcheck"]),
        "executor": row["executor"] or "",
        "pid": row["pid"],
        "exit_code": row["exit_code"],
        "duration_sec": row["duration_sec"],
        "cost_usd": row["cost_usd"],
        "report": row["report"] or "",
        "changed_files": _changed(row["changed_files_json"]),
        "status": row["status"] or "",
        "output_path": row["output_path"] or "",
        "output_tail": _output_tail(row["output_path"] or "", run.get("fmt") or ""),
        "progress": _progress_list(row["progress_json"]),
        "created_at": row["created_at"],
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
        "fail_reason": _cell(row, "fail_reason"),
        "fail_fix": _cell(row, "fail_fix"),
        "acceptance_status": str(_cell(row, "acceptance_status") or "PENDING"),
        "execution_state": row["state"] or "",
        "event_delivery": _event_delivery(row),
        "plan_id": str(_cell(row, "plan_id") or ""),
        "report_code": _visible_report_code(row),
        "continue_after_session": int(_cell(row, "continue_after_session") or 0) == 1,
        "context_mode": str(_cell(row, "context_mode") or "NEW"),
        "tools": tools,
        "visible_tools": visible,
        "visible_tool_count": len(visible),
        "warnings": _task_warnings(row),
        "context_effective": str(_cell(row, "context_effective") or ""),
        "resume_from_task": str(_cell(row, "resume_from_task") or ""),
        "grok_session_id": str(_cell(row, "grok_session_id") or ""),
        "token_usage": {key: int(_cell(row, key) or 0) for key in
                        ("input_tokens", "cache_read_tokens", "output_tokens", "total_tokens", "model_calls")},
        "first_call_input_tokens": _first_call_input_tokens(str(row["output_path"] or "")),
        "prefix_sha256": _load_prefix_sha256(row["id"]),
        "verify": _verify_summary(row["id"]),
    }


def _summary(rows) -> dict:
    counts = {"queued": 0, "running": 0, "done": 0, "failed": 0, "blocked": 0, "interrupted": 0}
    for row in rows:
        if int(row["is_selfcheck"] or 0):
            continue
        state = row["state"] or ""
        if state in counts:
            counts[state] += 1
    return counts


def get_status(actor, sid, task_id: str = "") -> dict:
    """派单方查看会话或单个任务。不给任务编号时只列出自己派的任务。汇总不计入自检任务。"""
    actor = _norm_actor(actor)
    _sess, err = _require_member(actor, sid, "get_status")
    if err:
        return err
    gov = _gov()
    sid = str(sid or "").strip()
    task_id = str(task_id or "").strip()
    if task_id:
        row = _fetch(gov, task_id)
        if not row:
            reject(actor, "get_status", "任务不存在", task_id)
            return _fail_call("任务不存在", task_id)
        if str(row["session_id"] or "") != sid:
            reject(actor, "get_status", "会话编号不匹配", sid)
            return _fail_call("会话编号不匹配", sid)
        if not _task_owned(actor, row):
            reject(actor, "get_status", "非本任务派单方", task_id)
            return _fail_call("非本任务派单方", task_id)
        return {"ok": True, "code": "", "detail": "", **_view(row)}
    with G.ro(gov) as c:
        rows = list(c.execute(
            "SELECT * FROM liantiao_tasks WHERE session_id=? ORDER BY created_at, id",
            (sid,),
        ))
    rows = [row for row in rows if _task_owned(actor, row)]
    return {
        "ok": True, "id": sid, "code": "", "detail": "",
        "tasks": [_view(row) for row in rows], "summary": _summary(rows),
    }


def get_result(actor, sid, task_id) -> dict:
    """派单方取自己派的正式结果。同会话的其他派单方取不到。自检任务不能从这里取走。"""
    actor = _norm_actor(actor)
    _sess, err = _require_member(actor, sid, "get_result")
    if err:
        return err
    gov = _gov()
    sid = str(sid or "").strip()
    task_id = str(task_id or "").strip()
    row = _fetch(gov, task_id)
    if not row:
        reject(actor, "get_result", "任务不存在", task_id)
        return _fail_call("任务不存在", task_id)
    if str(row["session_id"] or "") != sid:
        reject(actor, "get_result", "会话编号不匹配", sid)
        return _fail_call("会话编号不匹配", sid)
    if not _task_owned(actor, row):
        reject(actor, "get_result", "非本任务派单方", task_id)
        return _fail_call("非本任务派单方", task_id)
    if int(row["is_selfcheck"] or 0):
        reject(actor, "get_result", "自检任务不能当正式结果取走", task_id)
        return _fail_call("自检任务不能当正式结果取走", task_id)
    ready = row["state"] in ("done", "failed", "blocked", "interrupted")
    return {"ok": True, "ready": ready, "code": "", "detail": "", **_view(row)}


def fetch_selfcheck(actor, sid) -> dict:
    """自检专用取回。取到已结束的自检任务后标记第 5 项通过。"""
    _sess, err = _require_owner(actor, sid, "fetch_selfcheck")
    if err:
        return err
    gov = _gov()
    sid = str(sid or "").strip()
    with G.ro(gov) as c:
        row = c.execute(
            "SELECT * FROM liantiao_tasks WHERE session_id=? AND is_selfcheck=1 ORDER BY created_at DESC LIMIT 1",
            (sid,),
        ).fetchone()
    if not row:
        reject(actor, "fetch_selfcheck", "任务不存在", sid)
        return _fail_call("任务不存在", sid)
    if row["state"] not in ("done", "failed", "blocked", "interrupted"):
        return {
            "ok": False, "ready": False, "code": "NOT_READY", "reason": "自检任务尚未完成",
            "detail": row["state"], "id": row["id"], "released": False,
        }
    marked = mark_fetch_ok(sid)
    view = _view(row)
    view.update({
        "ok": True, "ready": True, "code": "", "detail": "",
        "session_state": marked.get("state") or "",
        "released": bool(marked.get("released")),
    })
    return view


def _engine_mini(session_id: str) -> dict:
    """自检第 4 项。前置项失败时不启动进程，避免把「执行引擎未接入」的契约拖成一次真实执行。"""
    gov = _gov()
    if not gov:
        return {"ok": False, "reason": "执行引擎未接入", "fix": "接入执行引擎后重新自检"}
    pol = settings(G.get_policy(gov))
    if not _check_exe(pol)["ok"] or not _check_proxy(str(pol.get("proxy") or ""))["ok"]:
        return {"ok": False, "reason": "执行引擎未接入", "fix": "接入执行引擎后重新自检"}
    root = _workroot()
    if not root or not Path(root).is_dir():
        return {"ok": False, "reason": "工作根目录不可用", "fix": "在联调设置中填写一个存在的工作根目录后重新自检"}
    try:
        created = _create_task(
            str(session_id or "").strip(),
            "自检：最小任务写回",
            f"这是联调自检。请只交回下面这句固定文本，不要增删：{_SELFCHECK_TEXT}\n交回时 STATUS 必须是 DONE。",
            root,
            "交回文本与固定文本完全一致",
            True,
        )
    except Exception:
        return {"ok": False, "reason": "最小任务未能启动", "fix": "确认工作根目录是 git 仓库后重新自检"}
    if not created.get("ok"):
        return {
            "ok": False,
            "reason": created.get("detail") or created.get("reason") or "最小任务未能启动",
            "fix": "确认工作根目录是 git 仓库后重新自检",
        }
    tid = created["id"]
    deadline = time.monotonic() + _SELFCHECK_SEC
    row = _fetch(gov, tid)
    while time.monotonic() < deadline:
        row = _fetch(gov, tid)
        if row and row["state"] in ("done", "failed", "blocked", "interrupted"):
            break
        time.sleep(0.05)
    else:
        with _RUN_LOCK:
            _HALT.add(tid)
            run = _RUNS.get(tid)
            fresh = _fetch(gov, tid)
            if run:
                _kill_run(run)
            elif fresh and fresh["state"] in ("queued", "running"):
                _terminal_locked(gov, fresh, "failed", "自检超时", None, None, 0.0)
        for _ in range(40):
            row = _fetch(gov, tid)
            if row and row["state"] in ("done", "failed", "blocked", "interrupted"):
                break
            time.sleep(0.05)
    row = _fetch(gov, tid)
    report = str(row["report"] or "").strip() if row else ""
    status = str(row["status"] or "").strip().upper() if row else ""
    if row and row["state"] == "done" and status == "DONE" and report == _SELFCHECK_TEXT:
        return {"ok": True, "reason": "自检任务已写回", "fix": ""}
    return {
        "ok": False,
        "reason": "最小任务未在 120 秒内交回固定文本",
        "fix": "确认 Grok Build 能交回自检文本后重新自检",
    }
