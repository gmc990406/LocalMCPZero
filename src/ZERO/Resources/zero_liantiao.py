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


def register(mcp, ns: dict) -> list:
    """照 zero_visual.register 的签名。T1 不注册工具。"""
    NS.clear()
    NS.update(ns or {})
    NS["mcp"] = mcp
    return []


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
    """会话进入 closed / expired / stopped 后调用。单个钩子失败不影响其他钩子。"""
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
