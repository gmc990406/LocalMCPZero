"""联调：设置、门禁口令、会话生命周期、放行自检、拒收。

口令只以 sha256(小写 salt 十六进制 + ":" + 口令) 的十六进制写入治理库，明文不进日志、不进文件。
算法与 Services/LiantiaoStore.cs 的 NewPasscode 一致。
会话状态只在本模块收尾；界面只写意图（recheck_requested / extend_requested / state=closed 且 closed_at 为空）。
登录自检不读取凭据内容。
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
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

import zero_gov as G

NS: dict = {}

# 越界回落 schema 默认值。上下限与 LiantiaoStore 保持一致。
_PARALLEL = (1, 8)
_SESSION_MINUTES = (10, 720)
_PASSCODE_MINUTES = (1, 10080)     # 最长 7 天；再大视为配置错误
_ONLINE_MINUTES = (1, 10080)
_REFRESH_SECONDS = (0, 604800)     # 0 = 定时刷新关闭
_LOCK_AFTER = 5


# 派单方与执行方工具。名称被界面和文档引用，不要改。
TOOLS = (
    "liantiao_open", "liantiao_dispatch", "liantiao_status", "liantiao_result",
    "liantiao_wait", "liantiao_close", "liantiao_progress", "liantiao_submit",
)
_WAIT_CAP = 100
_WAIT_POLL = 2.0
_SUBMIT_STATUS = {"DONE", "FAILED", "BLOCKED"}
# 需求 §3.5。每条工具说明都带上，避免模型只读到其中一个工具就漏掉门禁。
_RULES = (
    "使用规则：联调默认禁止；只有用户在对话中亲口给出门禁口令才能调用 liantiao_open；"
    "AI 不得自行猜测、复用、或用其他途径索要/获取口令；口令一次有效；"
    "不在有效会话内不得派活或取结果；执行方交回必须带任务编号和会话编号；"
    "开启后先用 liantiao_status 看自检，再用 liantiao_result 取回自检任务结果完成放行。"
)
_DOCS = {
    "liantiao_open": "开启联调会话。passcode 只能是用户在本次对话里亲口给出的门禁口令。返回会话编号和自检进度。错误信息不会回显口令。",
    "liantiao_dispatch": "向已放行的会话派活。返回任务编号。workdir 必须在联调工作根目录内。",
    "liantiao_status": "查看会话或单个任务的进度。不给 task_id 时列出本会话全部任务，并带上自检五项的状态。",
    "liantiao_result": "取回任务结果（汇报、改动文件、STATUS）。任务若是自检任务，走自检取回路径，通过后放行第 5 项。",
    "liantiao_wait": "等到任务结束或超时后返回。timeout_sec 默认 60，上限 100（MCP 请求超时约 120 秒）。每 2 秒查一次，不占调度名额。",
    "liantiao_close": "关闭会话。未完成的任务会标为中断，之后不能再向该会话派活。",
    "liantiao_progress": "执行方汇报进度。必须同时带会话编号和任务编号，对不上会被拒收。",
    "liantiao_submit": "执行方交回结果。必须同时带会话编号和任务编号。status 只能是 DONE、FAILED 或 BLOCKED。",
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
    "自检任务不能当正式结果取走": "SELFCHECK_NOT_RESULT",
    "紧急停止": "EMERGENCY_STOP",
    "联调总开关已关闭": "LIANTIAO_DISABLED",
    "未配置工作根目录": "WORKROOT_MISSING",
    "工作目录不存在": "WORKDIR_MISSING",
    "工作目录不在工作根目录内": "WORKDIR_DENIED",
    "自检任务尚未完成": "NOT_READY",
}
_HINTS = {
    "LIANTIAO_DISABLED": ["请用户在 ZERO 中打开联调总开关后再试"],
    "PASSCODE_WRONG": ["请用户在对话中重新给出 ZERO 界面上的门禁口令，不要猜测或复用旧口令"],
    "PASSCODE_USED": ["口令已使用：请用户在 ZERO 重新生成门禁口令并在对话中告知"],
    "PASSCODE_EXPIRED": ["口令已过期：请用户在 ZERO 重新生成门禁口令并在对话中告知"],
    "PASSCODE_NONE": ["请用户在 ZERO 生成门禁口令并在对话中告知后再调用 liantiao_open"],
    "SESSION_UNBOUND": ["请在请求头提供 x-zero-conversation-id，或保持同一个 MCP 会话后再开启"],
    "SESSION_BUSY": ["已有进行中的联调会话：先 liantiao_close，或继续使用现有会话"],
    "SESSION_MISMATCH": ["用 liantiao_status 确认会话编号后再试"],
    "SESSION_NOT_RELEASED": ["先用 liantiao_status 看自检，再用 liantiao_result 取回自检任务结果完成放行"],
    "SESSION_CLOSED": ["会话已结束：需要用户给出新的门禁口令后重新 liantiao_open"],
    "SESSION_EXPIRED": ["会话已到期：请用户生成新口令后重新 liantiao_open"],
    "NOT_DISPATCHER": ["只有本会话绑定的派单方可以查询或取回结果"],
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
    "TIMEOUT": ["用 liantiao_status 查看当前进度，需要的话再调用 liantiao_wait"],
    "CANCELLED": ["先用 liantiao_status 确认状态，不要假定任务已完成"],
    "CHECK_MISSING": ["先 liantiao_open，再用 liantiao_status 确认自检已经跑过"],
    "REVISION_CONFLICT": ["稍后重试这一次调用"],
    "REJECTED": ["按 message 处理；不在有效会话内不要派活或取结果"],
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
    for fn in (liantiao_status, liantiao_wait):
        mcp.tool(annotations=ro)(_with_rules(fn))
    for fn in (liantiao_open, liantiao_result, liantiao_close, liantiao_progress):
        mcp.tool(annotations=note)(_with_rules(fn))
    for fn in (liantiao_dispatch, liantiao_submit):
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
            "PASSCODE_WRONG": "门禁口令错误",
            "PASSCODE_USED": "门禁口令已使用",
            "PASSCODE_EXPIRED": "门禁口令已过期",
            "PASSCODE_NONE": "没有有效的门禁口令",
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
    raise G.GovError(code, _scrubbed(_human(raw, reason, detail, code), secret), _hints(code))


def _dump(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=1, default=str)


def _task_fields(view: dict) -> dict:
    out = dict(view)
    if out.get("id") and out.get("session_id"):
        out["task_id"] = out["id"]
    return out


def liantiao_open(passcode: str) -> str:
    """开启联调会话。"""
    secret = "" if passcode is None else str(passcode)
    got = open_session(_caller(), secret)
    _fail(got, secret)
    released = bool(got.get("released"))
    body = {
        "ok": True,
        "session_id": got.get("id") or "",
        "id": got.get("id") or "",
        "state": got.get("state") or "",
        "released": released,
        "checks": got.get("checks") or [],
        "message": "会话已开启，自检已通过" if released else "会话已开启，请先看自检再取回自检结果",
        "next_actions": ["用 liantiao_dispatch 派活"] if released else [
            "用 liantiao_status 查看自检进度",
            "自检任务结束后用 liantiao_result 取回自检结果，五项通过后才放行",
        ],
    }
    return _dump(body)


def liantiao_dispatch(session_id: str, title: str, prompt: str, workdir: str, acceptance: str = "") -> str:
    """派活。"""
    got = dispatch(_caller(), session_id, title, prompt, workdir, acceptance)
    _fail(got)
    return _dump({
        "ok": True,
        "task_id": got.get("id") or "",
        "id": got.get("id") or "",
        "session_id": str(session_id or "").strip(),
        "state": got.get("state") or "",
        "gov_task_id": got.get("gov_task_id") or "",
        "message": "已派活",
        "next_actions": ["用 liantiao_status 查看进度", "用 liantiao_wait 等到结束，再用 liantiao_result 取回"],
    })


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
    """自检任务走取回放行；正式任务走 get_result。"""
    sid_s = str(sid or "").strip()
    tid = str(task_id or "").strip()
    gov = _gov()
    row = _fetch(gov, tid) if gov and tid else None
    if row and int(row["is_selfcheck"] or 0) and str(row["session_id"] or "") == sid_s:
        _sess, err = _require_owner(actor, sid_s, "fetch_selfcheck")
        if err:
            return err
        if row["state"] not in ("done", "failed", "interrupted"):
            return {
                "ok": False, "ready": False, "code": "NOT_READY", "reason": "自检任务尚未完成",
                "detail": row["state"] or "", "id": tid, "released": False,
            }
        marked = mark_fetch_ok(sid_s)
        if not marked.get("ok"):
            return marked
        view = _view(row)
        view.update({
            "ok": True, "ready": True, "code": "", "detail": "",
            "session_state": marked.get("state") or "",
            "released": bool(marked.get("released")),
            "checks": marked.get("checks") or [],
        })
        return view
    return get_result(actor, sid_s, tid)


def liantiao_result(session_id: str, task_id: str) -> str:
    """取结果。自检任务取回后放行。"""
    got = _take_result(_caller(), session_id, task_id)
    _fail(got)
    body = _task_fields(got)
    body["ok"] = True
    body["message"] = "已取回自检结果" if body.get("is_selfcheck") else "已取回结果"
    if body.get("is_selfcheck") and not body.get("released"):
        body["next_actions"] = ["自检尚未全部通过：看 checks 里失败的一项，修复后重新自检"]
    elif body.get("is_selfcheck"):
        body["next_actions"] = ["会话已放行：用 liantiao_dispatch 派活"]
    elif not body.get("ready", True):
        body["next_actions"] = ["任务尚未结束：用 liantiao_wait 或稍后再 liantiao_result"]
    return _dump(body)


def _bounded_timeout(timeout_sec) -> int:
    try:
        n = int(timeout_sec)
    except (TypeError, ValueError):
        n = 60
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


def liantiao_wait(session_id: str, task_id: str, timeout_sec: int = 60) -> str:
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
        if state in ("done", "failed", "interrupted"):
            body = _task_fields(last)
            body.update({"ok": True, "ready": True, "timed_out": False, "message": "任务已结束"})
            return _dump(body)
        if time.monotonic() >= deadline:
            body = _task_fields(last)
            body.update({
                "ok": True, "ready": False, "timed_out": True, "message": "等待超时，任务尚未结束",
                "next_actions": ["用 liantiao_status 查看进度，需要的话再调用 liantiao_wait"],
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


def liantiao_progress(session_id: str, task_id: str, text: str) -> str:
    """执行方汇报进度。"""
    got = report_progress(_caller(), session_id, task_id, text)
    _fail(got)
    return _dump({
        "ok": True,
        "session_id": str(session_id or "").strip(),
        "task_id": got.get("id") or str(task_id or "").strip(),
        "state": got.get("state") or "",
        "message": "已记下进度",
    })


def liantiao_submit(session_id: str, task_id: str, report: str, changed_files: str = "", status: str = "") -> str:
    """执行方交回结果。"""
    status_u = str(status or "").strip().upper()
    actor = _caller()
    if status_u not in _SUBMIT_STATUS:
        reject(actor, "submit_result", "STATUS 无效", str(task_id or "").strip())
        _fail({"ok": False, "code": "STATUS_INVALID", "reason": "STATUS 无效", "detail": str(task_id or "").strip()})
    got = submit_result(actor, session_id, task_id, report, changed_files, status_u)
    _fail(got)
    return _dump({
        "ok": True,
        "session_id": str(session_id or "").strip(),
        "task_id": got.get("id") or str(task_id or "").strip(),
        "state": got.get("state") or "",
        "status": got.get("status") or status_u,
        "message": "已交回，最终状态在执行进程退出后落定",
    })


def sweep(log=None):
    """执行库里的意图：到期、总开关关闭、紧急停止、界面关闭收尾、延长、重新自检。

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
        "proxy": _text(pol, "liantiao.proxy", False),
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
    """生成 6 位口令。库里只写 salt 与哈希；之前未使用的口令记为 superseded。返回 (明文, 到期 unix 秒)。"""
    _ready(gov)
    minutes = int(settings(G.get_policy(gov))["passcode_minutes"])
    code = f"{secrets.randbelow(1_000_000):06d}"
    salt_hex = secrets.token_bytes(16).hex()
    digest = _hash(salt_hex, code)
    now = time.time()
    expires = now + minutes * 60
    with G.tx(gov) as c:
        c.execute("UPDATE liantiao_passcodes SET used_at=?, used_by='superseded' WHERE used_at IS NULL", (now,))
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
_LIVE = ("checking", "active", "check_failed")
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
    "PASSCODE_WRONG": "门禁口令错误",
    "PASSCODE_EXPIRED": "门禁口令已过期",
    "PASSCODE_USED": "门禁口令已使用",
    "PASSCODE_NONE": "没有有效的门禁口令",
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
    return {"key": key, "display": display, "source": source, "type": kind}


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


def _argv(exe: str, args: list) -> list:
    path = str(exe)
    if Path(path).suffix.lower() in {".cmd", ".bat"}:
        return ["cmd.exe", "/d", "/c", subprocess.list2cmdline([path, *args])]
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
                 "在终端运行 grok 并完成登录，然后重新自检", ms)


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
                "在终端运行 grok 并完成登录，然后重新自检", ms,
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
                     "在联调设置中把代理改成 http://127.0.0.1:7890", ms)
    host, port = ep
    fix = f"打开 Clash Verge 并确认端口 {port}"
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


def _busy_row(c):
    return c.execute(
        "SELECT id FROM liantiao_sessions WHERE state IN ('checking','active') ORDER BY opened_at DESC LIMIT 1"
    ).fetchone()


def open_session(actor, passcode) -> dict:
    """开启联调会话。拒绝顺序：总开关、已有 checking/active、无法识别的连接、口令。

    口令在无法识别的连接上不会被消费。前三项自检在本函数里同步跑完；五项里有硬失败则 check_failed，
    只差网页端取回时保持 checking，五项都过才是 active。
    """
    actor = _norm_actor(actor)
    gov = _gov()
    if not gov:
        return _denied("LIANTIAO_DISABLED", "没有治理库")
    _ready(gov)
    if not enabled():
        detail = _REASON_TEXT["LIANTIAO_DISABLED"]
        reject(actor, "open_session", "LIANTIAO_DISABLED", detail)
        return _denied("LIANTIAO_DISABLED", detail)

    created = None
    denied = None
    with G.tx(gov) as c:
        busy = _busy_row(c)
        if busy:
            detail = f"已有会话 {busy['id']}"
            _reject_c(c, actor, "open_session", "SESSION_BUSY", detail)
            denied = _denied("SESSION_BUSY", detail)
        elif actor["source"] == "none":
            detail = "无法识别连接，需要保持同一 MCP 会话（请在请求头提供 x-zero-conversation-id，或保持同一个 MCP 会话后再开启）"
            _reject_c(c, actor, "open_session", "SESSION_UNBOUND", detail)
            denied = _denied("SESSION_UNBOUND", detail)
        else:
            now = time.time()
            text = "" if passcode is None else str(passcode).strip()
            ok, why = _consume_passcode_c(c, text, _source_label(actor)[:200], now)
            if not ok:
                detail = _REASON_TEXT.get(why, why)
                _reject_c(c, actor, "open_session", why, detail)
                denied = _denied(why, detail)
            else:
                pol = settings(G.get_policy(gov))
                sid = _next_id(c, datetime.datetime.now())
                exp = now + int(pol["session_minutes"]) * 60
                tag = conn_tag(actor["key"])
                c.execute(
                    "INSERT INTO liantiao_sessions(id, state, dispatcher, executor, dispatcher_key, dispatcher_display,"
                    " conn_tag, opened_at, expires_at, closed_at, close_reason, check_json, recheck_requested,"
                    " extend_requested, revision) VALUES(?,?,?,?,?,?,?,?,?,NULL,'','{}',0,0,1)",
                    (sid, "checking", pol["dispatcher"], pol["executor"], actor["key"], actor["display"], tag, now, exp),
                )
                created = {"id": sid, "conn_tag": tag}
    if denied is not None:
        _audit("open_session", denied.get("id") or "", "reject", False, f"{denied['code']} {denied['detail']}")
        return denied
    sid = created["id"]
    _audit("liantiao_session", sid, "checking", True, "开启会话")
    try:
        items, via = run_checks(sid)
    except Exception:
        items, via = ([
            _item("grok_exe", False, "自检执行失败", "查看 Grok Build 路径后重新自检", 0),
            _item("grok_login", False, "自检执行失败", "在终端运行 grok 并完成登录，然后重新自检", 0),
            _item("proxy", False, "自检执行失败", "打开 Clash Verge 并确认代理端口", 0),
            _item("mini_task", False, "执行引擎未接入", "接入执行引擎后重新自检", 0),
            _check_fetch(False),
        ], "")
    state = _store_checks(gov, sid, items, via, "open") or _read_state(gov, sid) or "checking"
    return {
        "ok": True, "id": sid, "state": state, "released": state == "active",
        "checks": items, "conn_tag": created["conn_tag"], "code": "", "detail": "",
    }


def register_session_end(fn):
    """注册会话结束钩子。默认没有钩子，on_session_end 什么也不做。T3 用它把未完成任务标为中断。"""
    if callable(fn) and fn not in _END_HOOKS:
        _END_HOOKS.append(fn)
    return fn


def on_session_end(sid: str) -> None:
    """会话进入 closed / expired / stopped 后调用。未完成任务标为中断，再跑钩子。"""
    try:
        _interrupt_session(sid)
    except Exception:
        _log(None, f"联调会话结束中断任务失败：{sid}")
    for fn in list(_END_HOOKS):
        try:
            fn(sid)
        except Exception:
            _log(None, f"联调会话结束钩子失败：{sid}")


def _can_close(actor: dict, row) -> bool:
    return _is_ui(actor) or _same_dispatcher(actor, row)


def close_session(actor, sid, reason: str = "手动关闭") -> dict:
    """绑定的派单方或界面可以关闭。Python 路径直接写终态并调用结束钩子。"""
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
            if not _can_close(actor, row):
                _reject_c(c, actor, "close_session", "非本会话派单方", sid)
                outcome = ("deny", "NOT_DISPATCHER", "非本会话派单方")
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


def assert_dispatcher(actor, sid) -> dict:
    """会话不存在、不是 active、不是绑定的派单方，分别拒收。"""
    actor = _norm_actor(actor)
    sid = str(sid or "").strip()
    gov = _gov()
    if not gov:
        return _denied("LIANTIAO_DISABLED", sid=sid)
    _ready(gov)
    denied = None
    tag = ""
    with G.tx(gov) as c:
        row = c.execute("SELECT * FROM liantiao_sessions WHERE id=?", (sid,)).fetchone()
        if not row:
            _reject_c(c, actor, "assert_dispatcher", "会话编号不匹配", sid)
            denied = ("SESSION_MISMATCH", "会话编号不匹配")
        elif row["state"] != "active":
            _reject_c(c, actor, "assert_dispatcher", "会话未放行", sid)
            denied = ("SESSION_NOT_RELEASED", "会话未放行")
        elif not _same_dispatcher(actor, row):
            _reject_c(c, actor, "assert_dispatcher", "非本会话派单方", sid)
            denied = ("NOT_DISPATCHER", "非本会话派单方")
        else:
            tag = row["conn_tag"] or ""
    if denied:
        _audit("assert_dispatcher", sid, "reject", False, f"{denied[1]} {sid}")
        return {"ok": False, "code": denied[0], "reason": denied[1], "detail": sid, "id": sid, "released": False}
    return {"ok": True, "id": sid, "state": "active", "released": True, "conn_tag": tag, "code": "", "detail": ""}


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


def _sweep_body(gov: str, log):
    pol = G.get_policy(gov)
    st = settings(pol)
    stop = G.pbool(pol, "ui.stop")
    now = time.time()
    ended = []
    extended = []
    rechecks = []
    with G.tx(gov) as c:
        rows = c.execute(
            "SELECT * FROM liantiao_sessions WHERE state IN ('checking','active','check_failed','closed')"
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
            rerun = False
            if int(row["extend_requested"] or 0) > 0:
                new_exp, note = _extend_expiry(row, now)
                fields["expires_at"] = new_exp
                fields["extend_requested"] = 0
            if int(row["recheck_requested"] or 0) > 0:
                fields["recheck_requested"] = 0
                rerun = state in _RECHECK
            if not fields:
                continue
            if not _cas(c, sid, rev, fields):
                continue
            if "expires_at" in fields:
                extended.append((sid, note))
            if rerun:
                rechecks.append(sid)
    for sid, state, reason in ended:
        on_session_end(sid)
        _audit("liantiao_session", sid, state, True, reason)
    for sid, note in extended:
        _audit("liantiao_session", sid, "extend", True, note)
    if ended or extended or rechecks:
        _log(log, f"联调巡检：结束 {len(ended)}，延长 {len(extended)}，重检 {len(rechecks)}")
    for sid in rechecks:
        try:
            items, via = run_checks(sid)
            _store_checks(gov, sid, items, via, "recheck")
        except Exception as exc:
            _log(log, f"联调重新自检失败 {sid}：{type(exc).__name__}")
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
    _recover_orphans(gov)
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
        "failed": "失败", "interrupted": "中断",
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


def _prompt_text(tid: str, sid: str, title: str, prompt: str, acceptance: str) -> str:
    return (
        f"任务编号：{tid}\n"
        f"会话编号：{sid}\n"
        "交回规则：汇报进度和交回结果时必须同时带上任务编号和会话编号，对不上会被拒收。\n"
        f"汇报文件名：{tid}.md\n"
        "\n"
        f"# {title}\n\n"
        f"{str(prompt or '').rstrip()}\n\n"
        "# 验收要求\n\n"
        f"{str(acceptance or '').rstrip()}\n"
    )


def _git(repo: str, args: list, timeout: float = 30):
    flags = _NOWIN if os.name == "nt" else 0
    return subprocess.run(
        ["git", "-C", repo, *args],
        capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL, creationflags=flags,
    )


def _prepare_tree(row, pol: dict) -> tuple[Path, str, Path, Path]:
    job = _job_dir()
    workdir = str(row["workdir"])
    top = _git(workdir, ["rev-parse", "--show-toplevel"])
    if top.returncode != 0:
        raise RuntimeError("工作目录不在 git 仓库内")
    repo = top.stdout.decode("utf-8", "replace").strip()
    tid = row["id"]
    sid = row["session_id"]
    wt = job / "liantiao" / "wt" / tid
    branch = f"liantiao-run/{sid}/{tid}"
    if wt.exists():
        raise RuntimeError("worktree 目录已存在")
    added = _git(repo, ["worktree", "add", str(wt), "-b", branch])
    if added.returncode != 0:
        err = (added.stderr or b"").decode("utf-8", "replace").strip().splitlines()
        raise RuntimeError((err[-1] if err else "git worktree add 失败")[:180])
    prompt = job / "liantiao" / f"{tid}.prompt.md"
    prompt.write_text(
        _prompt_text(tid, sid, row["title"], row["prompt"], row["acceptance"]),
        encoding="utf-8",
    )
    return wt, branch, prompt, job / "liantiao" / f"{tid}.out"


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


def _popen(pol: dict, prompt: Path, wt: Path, out_path: Path, fmt: str):
    exe = str(pol.get("grok_exe") or "")
    argv = _argv(exe, [
        "--prompt-file", str(prompt), "--cwd", str(wt), "--output-format", fmt,
        "--no-subagents", "--always-approve",
    ])
    env = os.environ.copy()
    proxy = str(pol.get("proxy") or "")
    env["HTTP_PROXY"] = proxy
    env["HTTPS_PROXY"] = proxy
    env["NO_PROXY"] = "localhost,127.0.0.1"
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
    _gov_note(tid, _phase(state), note)
    _gov_finish(tid, note, state != "done")
    return True


def _mark_running(gov: str, row, wt: Path, branch: str, out_path: Path, pid: int, started: float) -> None:
    progress = _append_progress(row["progress_json"], "已启动")
    with G.tx(gov) as c:
        c.execute(
            "UPDATE liantiao_tasks SET state='running', worktree=?, branch=?, output_path=?, pid=?, started_at=?,"
            " progress_json=?, revision=revision+1 WHERE id=? AND state='queued'",
            (str(wt), branch, str(out_path), int(pid), started, progress, row["id"]),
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
        if _dispatch_blocked(gov) or _session_state(gov, row["session_id"]) != "active":
            return
        if _count_running(gov) >= _parallel(gov):
            return
    pol = settings(G.get_policy(gov))
    try:
        wt, branch, prompt, out_path = _prepare_tree(row, pol)
    except Exception as exc:
        _terminal_locked(gov, row, "failed", f"无法准备执行环境：{exc}", None, None, 0.0)
        return
    fmt = _output_format(str(pol.get("grok_exe") or ""))
    try:
        proc, job, fh = _popen(pol, prompt, wt, out_path, fmt)
    except Exception as exc:
        _terminal_locked(gov, row, "failed", f"无法启动执行进程：{type(exc).__name__}", None, None, 0.0)
        return
    started = time.time()
    try:
        _mark_running(gov, row, wt, branch, out_path, proc.pid, started)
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
    threading.Thread(target=_run_task, args=(tid,), name=f"liantiao-{tid}", daemon=True).start()


def _run_task(tid: str) -> None:
    """后台线程：等到进程退出，再记退出码、用时和花费。"""
    run = _RUNS.get(tid) or {}
    proc = run.get("proc")
    code = None
    try:
        if proc is not None:
            code = proc.wait()
    except Exception:
        code = proc.returncode if proc is not None else None
    finally:
        _finalize(tid, code)


def _finalize(tid: str, code) -> None:
    with _RUN_LOCK:
        gov = _gov()
        if not gov:
            _cleanup_run(tid)
            return
        row = _fetch(gov, tid)
        if not row or row["state"] not in ("queued", "running"):
            _cleanup_run(tid)
            return
        out = row["output_path"] or (_RUNS.get(tid) or {}).get("out") or ""
        cost = _cost_of(str(out))
        started = float(row["started_at"] or 0) or float((_RUNS.get(tid) or {}).get("started") or 0)
        now = time.time()
        duration = round(max(0.0, now - started), 3) if started else 0.0
        if tid in _HALT:
            state, note = "interrupted", "会话结束，任务中断"
        else:
            status = str(row["status"] or "").strip().upper()
            if status:
                state = "done" if status == "DONE" else "failed"
                note = f"已交回 STATUS={status}"
            elif code == 0:
                state, note = "failed", "未交回结果"
            else:
                shown = "未知" if code is None else str(code)
                state, note = "failed", f"进程退出码 {shown}"
        _terminal_locked(gov, row, state, note, code, cost, duration, now)
        _cleanup_run(tid)
        _HALT.discard(tid)
    start_next()


def _interrupt_session(sid: str) -> None:
    """queued / running 一律中断，并结束仍在本进程里跟踪的进程树。不自动续跑。"""
    gov = _gov()
    sid = str(sid or "").strip()
    if not gov or not sid:
        return
    _ready(gov)
    with _RUN_LOCK:
        with G.ro(gov) as c:
            rows = list(c.execute(
                "SELECT * FROM liantiao_tasks WHERE session_id=? AND state IN ('queued','running')",
                (sid,),
            ))
        for row in rows:
            tid = row["id"]
            _HALT.add(tid)
            run = _RUNS.get(tid)
            if run:
                _kill_run(run)
                continue
            fresh = _fetch(gov, tid) or row
            if fresh["state"] in ("queued", "running"):
                _terminal_locked(gov, fresh, "interrupted", "会话结束，任务中断", fresh["exit_code"], None, 0.0)


def _recover_orphans(gov: str) -> None:
    """重启后：running 但进程已不在，或会话已经结束却还挂着的任务，标为中断。不按进程名结束任何进程。"""
    with _RUN_LOCK:
        with G.ro(gov) as c:
            rows = list(c.execute("SELECT * FROM liantiao_tasks WHERE state IN ('queued','running')"))
        for row in rows:
            tid = row["id"]
            if tid in _RUNS:
                continue
            sess = _session_state(gov, row["session_id"])
            dead = row["state"] == "running" and not _pid_alive(int(row["pid"] or 0))
            ended = sess in _TERMINAL or not sess
            if not dead and not ended:
                continue
            if row["state"] == "queued" and not ended:
                continue
            _HALT.add(tid)
            note = "进程已不在，任务中断" if dead else "会话结束，任务中断"
            _terminal_locked(gov, row, "interrupted", note, row["exit_code"], None, float(row["duration_sec"] or 0))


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
                "WHERE t.state='queued' AND t.is_selfcheck=0 AND s.state='active' "
                "ORDER BY t.created_at, t.id LIMIT ?",
                (int(slots),),
            ).fetchall()
        for row in rows:
            tid = row["id"]
            _launch_locked(tid, False)
            started.append(tid)
    return started


def _create_task(sid: str, title: str, prompt: str, workdir: str, acceptance: str, selfcheck: bool) -> dict:
    gov = _gov()
    with G.tx(gov) as c:
        sess = c.execute("SELECT * FROM liantiao_sessions WHERE id=?", (sid,)).fetchone()
        if not sess:
            return _fail_call("会话编号不匹配", sid)
        if selfcheck and sess["state"] not in ("checking", "check_failed", "active"):
            return _fail_call("会话未放行", sid)
        if not selfcheck and sess["state"] != "active":
            return _fail_call("会话未放行", sid)
        tid = _next_task_id(c)
        now = time.time()
        actor = {
            "key": sess["dispatcher_key"] or "",
            "display": (sess["dispatcher_display"] or "联调")[:80],
            "source": "system" if selfcheck else "chat",
            "type": "ai",
        }
        c.execute(
            "INSERT INTO liantiao_tasks(id, session_id, gov_task_id, title, prompt, workdir, acceptance, worktree, branch,"
            " state, is_selfcheck, dispatcher_key, executor, pid, exit_code, duration_sec, cost_usd, report,"
            " changed_files_json, status, output_path, progress_json, created_at, started_at, finished_at, revision)"
            " VALUES(?,?,?,?,?,?,?,'','','queued',?,?,?,NULL,NULL,NULL,NULL,'','[]','','',?,?,NULL,NULL,1)",
            (tid, sid, "", title[:200], prompt[:100000], workdir[:1000], acceptance[:20000],
             1 if selfcheck else 0, sess["dispatcher_key"] or "", sess["executor"] or "",
             _append_progress("[]", "已入队"), now),
        )
    gid, _token = _gov_open(actor, sid, tid, title)
    if gid:
        with G.tx(gov) as c:
            c.execute("UPDATE liantiao_tasks SET gov_task_id=? WHERE id=?", (gid, tid))
    _gov_note(tid, "排队", "已入队")
    if selfcheck:
        _launch_one(tid, True)
    else:
        start_next()
    row = _fetch(gov, tid)
    return {
        "ok": True, "id": tid, "state": row["state"] if row else "queued",
        "gov_task_id": gid, "code": "", "detail": "",
    }


def _launch_one(tid: str, force: bool) -> None:
    with _RUN_LOCK:
        _launch_locked(tid, force)


def dispatch(actor, sid, title, prompt, workdir, acceptance) -> dict:
    """派发正式任务。先确认派单方和 active 会话，工作目录必须落在工作根目录里。返回任务编号。"""
    actor = _norm_actor(actor)
    sid = str(sid or "").strip()
    title = str(title or "").strip()
    prompt = "" if prompt is None else str(prompt)
    acceptance = "" if acceptance is None else str(acceptance)
    workdir = "" if workdir is None else str(workdir).strip()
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
    return _create_task(sid, title, prompt, str(Path(workdir)), acceptance, False)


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


def _require_owner(actor, sid: str, action: str):
    actor = _norm_actor(actor)
    sid = str(sid or "").strip()
    gov = _gov()
    if not gov:
        return None, _denied("LIANTIAO_DISABLED", "没有治理库", sid)
    _ready(gov)
    with G.ro(gov) as c:
        row = c.execute("SELECT * FROM liantiao_sessions WHERE id=?", (sid,)).fetchone()
    if not row:
        reject(actor, action, "会话编号不匹配", sid)
        return None, _fail_call("会话编号不匹配", sid)
    if not _same_dispatcher(actor, row):
        reject(actor, action, "非本会话派单方", sid)
        return None, _fail_call("非本会话派单方", sid)
    return row, None


def report_progress(actor, sid, task_id, text) -> dict:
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
        gov = _gov()
        progress = _append_progress(row["progress_json"], note[:500])
        with G.tx(gov) as c:
            c.execute(
                "UPDATE liantiao_tasks SET progress_json=?, revision=revision+1 WHERE id=? AND state='running'",
                (progress, task_id),
            )
        _gov_note(task_id, "执行中", note[:500])
    return {"ok": True, "id": task_id, "state": "running", "code": "", "detail": ""}


def submit_result(actor, sid, task_id, report, changed_files, status) -> dict:
    """执行方交回结果。进程退出前只记下内容和 STATUS，最终状态在退出时落定。"""
    actor = _norm_actor(actor)
    sid = str(sid or "").strip()
    task_id = str(task_id or "").strip()
    status_u = str(status or "").strip().upper()
    if not status_u:
        reject(actor, "submit_result", "缺少 STATUS", task_id)
        return _fail_call("缺少 STATUS", task_id)
    report_s = "" if report is None else str(report)
    if len(report_s) > 100000:
        report_s = report_s[:100000]
    files = _files_json(changed_files)
    with _RUN_LOCK:
        row, err = _require_running(actor, sid, task_id, "submit_result")
        if err:
            return err
        gov = _gov()
        progress = _append_progress(row["progress_json"], f"交回 STATUS={status_u}")
        with G.tx(gov) as c:
            c.execute(
                "UPDATE liantiao_tasks SET report=?, changed_files_json=?, status=?, progress_json=?, revision=revision+1"
                " WHERE id=? AND state='running'",
                (report_s, files, status_u[:40], progress, task_id),
            )
        _gov_note(task_id, "执行中", f"交回 STATUS={status_u}")
    return {"ok": True, "id": task_id, "state": "running", "status": status_u, "code": "", "detail": ""}


def _view(row) -> dict:
    run = _RUNS.get(row["id"]) or {}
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
    }


def _summary(rows) -> dict:
    counts = {"queued": 0, "running": 0, "done": 0, "failed": 0, "interrupted": 0}
    for row in rows:
        if int(row["is_selfcheck"] or 0):
            continue
        state = row["state"] or ""
        if state in counts:
            counts[state] += 1
    return counts


def get_status(actor, sid, task_id: str = "") -> dict:
    """派单方查看会话或单个任务。汇总不计入自检任务。"""
    _sess, err = _require_owner(actor, sid, "get_status")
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
        return {"ok": True, "code": "", "detail": "", **_view(row)}
    with G.ro(gov) as c:
        rows = list(c.execute(
            "SELECT * FROM liantiao_tasks WHERE session_id=? ORDER BY created_at, id",
            (sid,),
        ))
    return {
        "ok": True, "id": sid, "code": "", "detail": "",
        "tasks": [_view(row) for row in rows], "summary": _summary(rows),
    }


def get_result(actor, sid, task_id) -> dict:
    """派单方取正式结果。自检任务不能从这里取走。"""
    _sess, err = _require_owner(actor, sid, "get_result")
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
    if int(row["is_selfcheck"] or 0):
        reject(actor, "get_result", "自检任务不能当正式结果取走", task_id)
        return _fail_call("自检任务不能当正式结果取走", task_id)
    ready = row["state"] in ("done", "failed", "interrupted")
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
    if row["state"] not in ("done", "failed", "interrupted"):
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
        if row and row["state"] in ("done", "failed", "interrupted"):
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
            if row and row["state"] in ("done", "failed", "interrupted"):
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
