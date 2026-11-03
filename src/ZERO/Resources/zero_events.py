"""联调事件投递：MCP Events（ChatGPT Work）与 Grok Automation Webhook。

签名遵循 Standard Webhooks：webhook-id、webhook-timestamp、webhook-signature。
签名密钥只留在治理库，不写日志、不写仓库、不放进事件正文。
回调必须是公网 HTTPS；不跟随重定向。测试可设 ZERO_LIANTIAO_ALLOW_LOCAL_WEBHOOK=1，
仅放行 127.0.0.1 / localhost / ::1。
"""
from __future__ import annotations

import base64
import datetime
import hashlib
import hmac
import ipaddress
import json
import os
import socket
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import urlparse

import zero_gov as G

_METHODS = {"server/discover", "events/list", "events/subscribe", "events/unsubscribe"}
_EVENTS = ("task.started", "task.progress", "task.completed", "task.failed", "task.blocked")
_REVIEW = {"PASSED", "REJECTED", "NEEDS_APPROVAL"}
_HTTP_SEC = 8.0
_VERIFY_TTL = 600.0
_ROTATE_SEC = 300.0
_SENDING_STALE = 30.0
_MAX_BODY = 256 * 1024
_PROGRESS_GAP = 15.0
_TTL_MIN = 60
_TTL_MAX = 86400
_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}

_PUMP = threading.Lock()
_VERIFY: dict = {}
_PROGRESS_AT: dict = {}


def _iso(ts: float | None = None) -> str:
    when = time.time() if ts is None else float(ts)
    return datetime.datetime.fromtimestamp(when, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _ready(gov: str) -> None:
    G.migrate(gov, "governance")


def _canonical(obj) -> str:
    return json.dumps(obj if isinstance(obj, dict) else {}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def signing_key(secret: str):
    """whsec_ 后的 base64 解出 24–64 字节才是 MCP 订阅密钥。其它长度返回 None。"""
    text = str(secret or "").strip()
    if not text.startswith("whsec_"):
        return None
    raw_b64 = text[6:]
    try:
        blob = base64.b64decode(raw_b64, validate=True)
    except Exception:
        pad = "=" * ((4 - len(raw_b64) % 4) % 4)
        try:
            blob = base64.urlsafe_b64decode(raw_b64 + pad)
        except Exception:
            return None
    if 24 <= len(blob) <= 64:
        return blob
    return None


def loose_key(secret: str):
    """Grok 配置的密钥：优先 whsec_，否则用不少于 16 字节的原文。"""
    key = signing_key(secret)
    if key is not None:
        return key
    raw = str(secret or "").strip().encode("utf-8")
    if len(raw) >= 16:
        return raw
    return None


def sign_value(key: bytes, msg_id: str, timestamp: str, body: bytes) -> str:
    mac = hmac.new(key, f"{msg_id}.{timestamp}.".encode("utf-8") + body, hashlib.sha256).digest()
    return "v1," + base64.b64encode(mac).decode("ascii")


def signature_header(secret: str, prev: str, prev_until: float, msg_id: str, body: bytes, loose: bool = False):
    picker = loose_key if loose else signing_key
    key = picker(secret)
    if key is None:
        return None
    stamp = str(int(time.time()))
    parts = [sign_value(key, msg_id, stamp, body)]
    if prev and float(prev_until or 0) >= time.time():
        old = picker(prev)
        if old is not None:
            parts.append(sign_value(old, msg_id, stamp, body))
    return stamp, " ".join(parts)


def _is_public(ip: ipaddress._BaseAddress) -> bool:
    return not (
        ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast
        or ip.is_reserved or ip.is_unspecified
    )


def _local_allowed(host: str) -> bool:
    if os.environ.get("ZERO_LIANTIAO_ALLOW_LOCAL_WEBHOOK") != "1":
        return False
    return (host or "").lower().strip("[]") in _LOCAL_HOSTS


def check_destination(url: str) -> tuple[bool, str]:
    """返回 (允许, 原因码)。原因码不含地址。"""
    try:
        parsed = urlparse(str(url or "").strip())
    except ValueError:
        return False, "bad_url"
    host = (parsed.hostname or "").lower().strip("[]")
    if parsed.username or parsed.password or not host:
        return False, "bad_url"
    local = _local_allowed(host)
    if local:
        if parsed.scheme not in {"http", "https"}:
            return False, "https_required"
        return True, ""
    if parsed.scheme != "https":
        return False, "https_required"
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        return (True, "") if _is_public(literal) else (False, "private_address")
    port = parsed.port or 443
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror:
        return False, "dns"
    if not infos:
        return False, "dns"
    for info in infos:
        try:
            addr = ipaddress.ip_address(info[4][0])
        except ValueError:
            return False, "dns"
        if not _is_public(addr):
            return False, "private_address"
    return True, ""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _proxy_url() -> str:
    try:
        import zero_liantiao as LT
        gov = LT._gov()
        if not gov:
            return ""
        return str(LT.resolve_proxy(gov, "grok_build") or "")
    except Exception:
        return ""


def post_signed(url: str, body: bytes, headers: dict, timeout: float = _HTTP_SEC) -> tuple[int, bytes, str]:
    """POST 一次。不跟随重定向。返回 (状态码, 正文前 8KB, 原因码)。失败时状态码为 0。"""
    ok, why = check_destination(url)
    if not ok:
        return 0, b"", why
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    local = _local_allowed(host)
    handlers = [_NoRedirect()]
    if local:
        handlers.append(urllib.request.ProxyHandler({}))
    else:
        proxy = _proxy_url()
        if proxy:
            handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
        else:
            handlers.append(urllib.request.ProxyHandler({}))
    opener = urllib.request.build_opener(*handlers)
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with opener.open(req, timeout=timeout) as resp:
            code = int(getattr(resp, "status", 0) or resp.getcode() or 0)
            data = resp.read(8192)
            if 300 <= code < 400:
                return code, data, "redirect"
            return code, data, ""
    except urllib.error.HTTPError as exc:
        code = int(exc.code or 0)
        try:
            data = exc.read(8192)
        except Exception:
            data = b""
        if 300 <= code < 400:
            return code, data, "redirect"
        return code, data, ""
    except Exception as exc:
        text = f"{type(exc).__name__} {exc}".lower()
        if "timeout" in text or "timed out" in text:
            return 0, b"", "timeout"
        return 0, b"", "network"


def _eq_text(got: str, expect: str) -> bool:
    a = (got or "").encode("utf-8")
    b = (expect or "").encode("utf-8")
    if len(a) != len(b):
        hmac.compare_digest(a, a)
        return False
    return hmac.compare_digest(a, b)


def _policy_int(gov: str, key: str, lo: int, hi: int, default: int) -> int:
    try:
        raw = int(str(G.get_policy(gov).get(key, default)).strip())
    except (TypeError, ValueError):
        raw = default
    if raw < lo or raw > hi:
        return default
    return raw


def _sub_id(principal: str, url: str, name: str, arguments: dict) -> str:
    material = "\n".join((principal, url, name, _canonical(arguments)))
    return "sub_" + hashlib.sha256(material.encode("utf-8")).hexdigest()[:24]


def _event_defs() -> list:
    session = {"type": "string", "description": "只接收这个联调会话。空则只接收自己派的任务。"}
    task = {"type": "string", "description": "只接收这一个任务。"}
    common_in = {
        "type": "object",
        "properties": {"session_id": session, "task_id": task},
        "additionalProperties": False,
    }
    specs = {
        "task.started": ("执行方已经开始这个任务。", ["session_id", "task_id", "executor", "started_at"],
                         {"executor": {"type": "string"}, "started_at": {"type": "string"}}),
        "task.progress": ("任务有一条新的进度。连续进度会节流。", ["session_id", "task_id", "progress", "status"],
                          {"progress": {"type": "string"}, "status": {"type": "string"}}),
        "task.completed": ("执行方交回 DONE。这只表示执行结束，不是验收通过。完整报告用 liantiao_result 读取。",
                           ["session_id", "task_id", "result_ref", "finished_at", "status"],
                           {"result_ref": {"type": "string"}, "finished_at": {"type": "string"}, "status": {"type": "string"}}),
        "task.failed": ("任务执行失败或被中断。", ["session_id", "task_id", "error_code", "result_ref"],
                        {"error_code": {"type": "string"}, "result_ref": {"type": "string"}}),
        "task.blocked": ("任务因缺条件而阻塞。", ["session_id", "task_id", "block_reason", "result_ref"],
                         {"block_reason": {"type": "string"}, "result_ref": {"type": "string"}}),
    }
    out = []
    for name in _EVENTS:
        desc, required, extra = specs[name]
        props = {
            "session_id": {"type": "string"},
            "task_id": {"type": "string"},
        }
        props.update(extra)
        out.append({
            "name": name,
            "description": desc,
            "delivery": ["webhook"],
            "inputSchema": common_in,
            "payloadSchema": {
                "type": "object",
                "properties": props,
                "required": required,
                "additionalProperties": False,
            },
        })
    return out


def _filters(arguments) -> tuple[dict, str]:
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        return {}, "bad_arguments"
    allowed = {"session_id", "task_id"}
    if set(arguments) - allowed:
        return {}, "bad_arguments"
    clean = {}
    for key in ("session_id", "task_id"):
        if key not in arguments or arguments[key] is None:
            continue
        if not isinstance(arguments[key], str):
            return {}, "bad_arguments"
        text = arguments[key].strip()
        if text:
            clean[key] = text[:80]
    return clean, ""


def _party_ok(gov: str, principal: str, session_id: str) -> bool:
    if not principal or not session_id:
        return False
    with G.ro(gov) as c:
        row = c.execute(
            "SELECT released, decision FROM liantiao_parties WHERE session_id=? AND dispatcher_key=?",
            (session_id, principal),
        ).fetchone()
    if not row:
        return False
    return int(row["released"] or 0) == 1 and (row["decision"] or "") != "rejected"


def _owns(gov: str, principal: str, session_id: str, dispatcher_key: str) -> bool:
    if principal and principal == (dispatcher_key or ""):
        return True
    return _party_ok(gov, principal, session_id)


def discover() -> dict:
    return {
        "resultType": "complete",
        "supportedVersions": ["2026-07-28", "2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"],
        "capabilities": {"tools": {}, "events": {}},
    }


def list_events(cursor: str = "") -> dict:
    if cursor:
        return {"events": [], "nextCursor": None}
    return {"events": _event_defs()}


def _challenge(url: str, secret: str, sub_id: str) -> tuple[bool, str]:
    cached = _VERIFY.get((url, sub_id))
    if cached and cached >= time.time():
        return True, ""
    token = "chk_" + base64.urlsafe_b64encode(os.urandom(18)).decode("ascii").rstrip("=")
    body = json.dumps({"type": "verification", "challenge": token}, separators=(",", ":")).encode("utf-8")
    msg_id = "msg_verification_" + token[-12:]
    signed = signature_header(secret, "", 0, msg_id, body, loose=False)
    if signed is None:
        return False, "bad_secret"
    stamp, sig = signed
    headers = {
        "Content-Type": "application/json",
        "webhook-id": msg_id,
        "webhook-timestamp": stamp,
        "webhook-signature": sig,
        "X-MCP-Subscription-Id": sub_id,
    }
    code, data, why = post_signed(url, body, headers, _HTTP_SEC)
    if why == "timeout" or code == 0 and why == "timeout":
        return False, "timeout"
    if why:
        return False, why
    if not (200 <= code < 300):
        return False, "challenge_failed"
    try:
        payload = json.loads(data.decode("utf-8", "replace") or "{}")
    except json.JSONDecodeError:
        return False, "challenge_failed"
    got = payload.get("challenge") if isinstance(payload, dict) else None
    if not isinstance(got, str) or not _eq_text(got, token):
        return False, "challenge_failed"
    _VERIFY[(url, sub_id)] = time.time() + _VERIFY_TTL
    return True, ""


def subscribe(gov: str, actor: dict, name: str, arguments, delivery, ttl_ms) -> dict:
    _ready(gov)
    principal = str((actor or {}).get("key") or "")
    source = str((actor or {}).get("source") or "")
    if source == "none" or not principal:
        return {"ok": False, "code": -32001, "reason": "unauthorized", "message": "需要可识别的会话身份才能订阅"}
    if name not in _EVENTS:
        return {"ok": False, "code": -32602, "reason": "unknown_event", "message": "未知事件"}
    filters, why = _filters(arguments)
    if why:
        return {"ok": False, "code": -32602, "reason": why, "message": "订阅参数无效"}
    if not isinstance(delivery, dict) or delivery.get("mode") != "webhook":
        return {"ok": False, "code": -32602, "reason": "bad_delivery", "message": "只支持 webhook 投递"}
    url = str(delivery.get("url") or "").strip()
    secret = str(delivery.get("secret") or "").strip()
    if signing_key(secret) is None:
        return {"ok": False, "code": -32602, "reason": "bad_secret", "message": "签名密钥必须是 whsec_ 开头且解码后为 24–64 字节"}
    ok, dest = check_destination(url)
    if not ok:
        return {"ok": False, "code": -32015, "reason": dest, "message": "回调地址未通过检查"}
    sid = filters.get("session_id") or ""
    if sid and not _party_ok(gov, principal, sid):
        return {"ok": False, "code": -32001, "reason": "unauthorized", "message": "不能订阅未放行的会话"}
    sub = _sub_id(principal, url, name, filters)
    passed, reason = _challenge(url, secret, sub)
    if not passed:
        return {"ok": False, "code": -32015, "reason": reason, "message": "回调验证未通过"}
    default_ttl = _policy_int(gov, "liantiao.event_ttl_seconds", _TTL_MIN, _TTL_MAX, 3600)
    if ttl_ms is None:
        ttl = default_ttl
    else:
        try:
            asked = int(ttl_ms) / 1000.0
        except (TypeError, ValueError):
            return {"ok": False, "code": -32602, "reason": "bad_ttl", "message": "ttlMs 无效"}
        ttl = min(max(asked, _TTL_MIN), float(_TTL_MAX))
    now = time.time()
    refresh = now + ttl
    with G.tx(gov) as c:
        prev = c.execute("SELECT secret FROM mcp_event_subscriptions WHERE id=?", (sub,)).fetchone()
        old_secret = ""
        old_until = 0.0
        if prev and str(prev["secret"] or "") and str(prev["secret"] or "") != secret:
            old_secret = str(prev["secret"])
            old_until = now + _ROTATE_SEC
        c.execute(
            "INSERT INTO mcp_event_subscriptions(id, principal, session_id, task_id, event_name, filters_json,"
            " callback_url, secret, secret_prev, secret_prev_until, refresh_before, state, created_at, updated_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,'active',?,?)"
            " ON CONFLICT(id) DO UPDATE SET principal=excluded.principal, session_id=excluded.session_id,"
            " task_id=excluded.task_id, filters_json=excluded.filters_json, callback_url=excluded.callback_url,"
            " secret=excluded.secret, secret_prev=excluded.secret_prev, secret_prev_until=excluded.secret_prev_until,"
            " refresh_before=excluded.refresh_before, state='active', updated_at=excluded.updated_at",
            (sub, principal, sid, filters.get("task_id") or "", name, _canonical(filters), url, secret,
             old_secret, old_until, refresh, now, now),
        )
    return {
        "ok": True,
        "id": sub,
        "refreshBefore": _iso(refresh),
        "cursor": None,
        "truncated": False,
    }


def unsubscribe(gov: str, actor: dict, name: str, arguments, delivery) -> dict:
    _ready(gov)
    principal = str((actor or {}).get("key") or "")
    if not principal or str((actor or {}).get("source") or "") == "none":
        return {"ok": False, "code": -32001, "reason": "unauthorized", "message": "需要可识别的会话身份"}
    filters, why = _filters(arguments)
    if why or name not in _EVENTS:
        return {"ok": True}
    url = ""
    if isinstance(delivery, dict):
        url = str(delivery.get("url") or "").strip()
    if not url:
        return {"ok": True}
    sub = _sub_id(principal, url, name, filters)
    now = time.time()
    with G.tx(gov) as c:
        row = c.execute("SELECT principal FROM mcp_event_subscriptions WHERE id=?", (sub,)).fetchone()
        if row and str(row["principal"] or "") == principal:
            c.execute(
                "UPDATE mcp_event_subscriptions SET state='stopped', updated_at=? WHERE id=?",
                (now, sub),
            )
    return {"ok": True}


def _dump_body(obj: dict) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def _enqueue(gov: str, channel: str, sub_id: str, event_id: str, name: str, body: str, session_id: str, task_id: str) -> None:
    if len(body.encode("utf-8")) > _MAX_BODY:
        return
    now = time.time()
    with G.tx(gov) as c:
        c.execute(
            "INSERT OR IGNORE INTO mcp_event_outbox(event_id, subscription_id, channel, session_id, task_id,"
            " event_name, body, attempt_count, delivery_state, next_retry_at, last_status, last_error, created_at, updated_at)"
            " VALUES(?,?,?,?,?,?,?,0,'pending',0,0,'',?,?)",
            (event_id, sub_id, channel, session_id, task_id, name, body, now, now),
        )


def _match_subs(gov: str, name: str, session_id: str, task_id: str, dispatcher_key: str) -> list:
    now = time.time()
    with G.ro(gov) as c:
        rows = list(c.execute(
            "SELECT id, principal, session_id, task_id, refresh_before, state FROM mcp_event_subscriptions"
            " WHERE event_name=? AND state='active'",
            (name,),
        ))
    matched = []
    for row in rows:
        if float(row["refresh_before"] or 0) <= now:
            continue
        if (row["session_id"] or "") and row["session_id"] != session_id:
            continue
        if (row["task_id"] or "") and row["task_id"] != task_id:
            continue
        if not _owns(gov, row["principal"] or "", session_id, dispatcher_key):
            continue
        matched.append(str(row["id"]))
    return matched


def _task_row(gov: str, tid: str):
    with G.ro(gov) as c:
        return c.execute("SELECT * FROM liantiao_tasks WHERE id=?", (tid,)).fetchone()


def on_started(gov: str, tid: str) -> None:
    if not gov:
        return
    try:
        _ready(gov)
        row = _task_row(gov, tid)
        if not row or int(row["is_selfcheck"] or 0) or (row["state"] or "") != "running":
            return
        data = {
            "session_id": row["session_id"] or "",
            "task_id": tid,
            "executor": row["executor"] or "",
            "started_at": _iso(float(row["started_at"] or time.time())),
        }
        _fanout(gov, "task.started", row, data)
    except Exception:
        return


def on_progress(gov: str, tid: str, text: str) -> None:
    if not gov:
        return
    try:
        now = time.time()
        last = _PROGRESS_AT.get(tid) or 0
        if now - last < _PROGRESS_GAP:
            return
        _PROGRESS_AT[tid] = now
        _ready(gov)
        row = _task_row(gov, tid)
        if not row or int(row["is_selfcheck"] or 0):
            return
        data = {
            "session_id": row["session_id"] or "",
            "task_id": tid,
            "progress": str(text or "")[:500],
            "status": "running",
        }
        _fanout(gov, "task.progress", row, data)
    except Exception:
        return


def on_terminal(gov: str, tid: str) -> None:
    if not gov:
        return
    try:
        _ready(gov)
        row = _task_row(gov, tid)
        if not row or int(row["is_selfcheck"] or 0):
            return
        state = row["state"] or ""
        status = str(row["status"] or "").strip().upper()
        sid = row["session_id"] or ""
        if state == "done":
            name = "task.completed"
            data = {
                "session_id": sid, "task_id": tid, "result_ref": tid,
                "finished_at": _iso(float(row["finished_at"] or time.time())),
                "status": status or "DONE",
            }
        elif state == "blocked" or status == "BLOCKED":
            name = "task.blocked"
            data = {
                "session_id": sid, "task_id": tid, "result_ref": tid,
                "block_reason": str(row["fail_reason"] or row["report"] or "BLOCKED")[:300],
            }
        else:
            name = "task.failed"
            code = "INTERRUPTED" if state == "interrupted" else (status or "FAILED")
            data = {"session_id": sid, "task_id": tid, "error_code": code[:80], "result_ref": tid}
        _fanout(gov, name, row, data)
        _enqueue_grok(gov, row, status or state.upper())
    except Exception:
        return


def _fanout(gov: str, name: str, row, data: dict) -> None:
    sid = row["session_id"] or ""
    tid = row["id"]
    event_id = "evt_" + hashlib.sha256(f"{name}:{tid}:{_canonical(data)}".encode("utf-8")).hexdigest()[:20]
    body_obj = {"eventId": event_id, "name": name, "timestamp": _iso(), "data": data, "cursor": None}
    body = _dump_body(body_obj)
    for sub in _match_subs(gov, name, sid, tid, row["dispatcher_key"] or ""):
        _enqueue(gov, "mcp", sub, event_id, name, body, sid, tid)


def _enqueue_grok(gov: str, row, status: str) -> None:
    url, secret = grok_webhook(gov)
    if not url or loose_key(secret) is None:
        return
    mapped = str(status or "").strip().upper()
    if mapped in {"DONE", "FAILED", "BLOCKED"}:
        shown = mapped
    elif (row["state"] or "") == "done":
        shown = "DONE"
    elif (row["state"] or "") == "blocked":
        shown = "BLOCKED"
    else:
        shown = "FAILED"
    payload = {
        "event": "liantiao_task_done",
        "session_id": row["session_id"] or "",
        "task_id": row["id"],
        "status": shown,
        "title": str(row["title"] or "")[:200],
    }
    event_id = "msg_" + hashlib.sha256(_canonical(payload).encode("utf-8")).hexdigest()[:20]
    _enqueue(gov, "grok", "grok", event_id, "liantiao_task_done", _dump_body(payload), row["session_id"] or "", row["id"])


def grok_webhook(gov: str) -> tuple[str, str]:
    _ready(gov)
    try:
        with G.ro(gov) as c:
            row = c.execute("SELECT url, secret FROM liantiao_webhook WHERE id=1").fetchone()
    except Exception:
        return "", ""
    if not row:
        return "", ""
    return str(row["url"] or "").strip(), str(row["secret"] or "")


def save_webhook(gov: str, url: str, secret: str, keep_secret: bool) -> tuple[bool, str]:
    """保存 Grok Webhook。keep_secret 为真且 secret 为空时保留原密钥。不返回密钥。"""
    _ready(gov)
    url_s = str(url or "").strip()
    secret_s = str(secret or "").strip()
    if url_s:
        ok, why = check_destination(url_s)
        if not ok and not (why == "https_required" and url_s.lower().startswith("https://")):
            # 保存时允许暂时解析失败（dns），发送时再拒。私网地址现在就拒。
            if why in {"private_address", "bad_url"}:
                return False, why
        if urlparse(url_s).scheme != "https" and not _local_allowed(urlparse(url_s).hostname or ""):
            return False, "https_required"
    if secret_s and loose_key(secret_s) is None:
        return False, "bad_secret"
    now = time.time()
    with G.tx(gov) as c:
        current = c.execute("SELECT secret FROM liantiao_webhook WHERE id=1").fetchone()
        stored = secret_s
        if not stored and keep_secret and current:
            stored = str(current["secret"] or "")
        c.execute(
            "INSERT INTO liantiao_webhook(id, url, secret, updated_at) VALUES(1,?,?,?)"
            " ON CONFLICT(id) DO UPDATE SET url=excluded.url, secret=excluded.secret, updated_at=excluded.updated_at",
            (url_s[:500], stored, now),
        )
    return True, ""


def webhook_configured(gov: str) -> dict:
    url, secret = grok_webhook(gov)
    return {"url": url, "secret_set": bool(loose_key(secret))}


def clear_webhook(gov: str) -> None:
    _ready(gov)
    with G.tx(gov) as c:
        c.execute("INSERT INTO liantiao_webhook(id, url, secret, updated_at) VALUES(1,'','',?)"
                  " ON CONFLICT(id) DO UPDATE SET url='', secret='', updated_at=excluded.updated_at", (time.time(),))


def record_review(gov: str, actor: dict, session_id: str, task_id: str, decision: str, note: str = "") -> dict:
    _ready(gov)
    decision_u = str(decision or "").strip().upper()
    if decision_u not in _REVIEW:
        return {"ok": False, "code": "REVIEW_INVALID", "reason": "验收结论无效"}
    with G.tx(gov) as c:
        row = c.execute("SELECT * FROM liantiao_tasks WHERE id=?", (task_id,)).fetchone()
        if not row:
            return {"ok": False, "code": "NOT_FOUND", "reason": "任务不存在"}
        if str(row["session_id"] or "") != session_id:
            return {"ok": False, "code": "SESSION_MISMATCH", "reason": "会话编号不匹配"}
        if (row["state"] or "") not in {"done", "failed", "blocked", "interrupted"}:
            return {"ok": False, "code": "NOT_READY", "reason": "任务尚未结束"}
        principal = str((actor or {}).get("key") or "")
        ui = str((actor or {}).get("source") or "") in {"ui", "user"} or str((actor or {}).get("type") or "") in {"ui", "user"}
        if not ui and principal != (row["dispatcher_key"] or ""):
            return {"ok": False, "code": "NOT_TASK_OWNER", "reason": "非本任务派单方"}
        now = time.time()
        c.execute(
            "UPDATE liantiao_tasks SET acceptance_status=?, revision=revision+1 WHERE id=?",
            (decision_u, task_id),
        )
        c.execute(
            "INSERT INTO task_reviews(task_id, session_id, reviewer, decision, note, reviewed_at) VALUES(?,?,?,?,?,?)",
            (task_id, session_id, principal[:120], decision_u, str(note or "")[:2000], now),
        )
    return {"ok": True, "task_id": task_id, "acceptance_status": decision_u}


def stop_session(gov: str, sid: str) -> None:
    """会话结束后不再为它产生新订阅匹配。已经入队的事件仍会送出。"""
    if not gov or not sid:
        return
    try:
        _ready(gov)
        with G.tx(gov) as c:
            c.execute(
                "UPDATE mcp_event_subscriptions SET state='stopped', updated_at=? WHERE session_id=? AND state='active'",
                (time.time(), sid),
            )
    except Exception:
        return


def _attempts(gov: str) -> int:
    return _policy_int(gov, "liantiao.event_attempts", 1, 8, 5)


def _send_row(gov: str, row) -> None:
    body = str(row["body"] or "").encode("utf-8")
    channel = row["channel"] or "mcp"
    msg_id = row["event_id"] or ""
    if channel == "grok":
        url, secret = grok_webhook(gov)
        loose = True
        prev, until, sub_header = "", 0.0, ""
    else:
        with G.ro(gov) as c:
            sub = c.execute("SELECT * FROM mcp_event_subscriptions WHERE id=?", (row["subscription_id"],)).fetchone()
        # stopped 只挡住新事件。已经入队的这一条仍送出。
        if not sub or (sub["state"] or "") not in {"active", "stopped"}:
            _finish(gov, row["id"], "dropped", 0, "subscription_inactive")
            return
        if float(sub["refresh_before"] or 0) <= time.time():
            _finish(gov, row["id"], "dropped", 0, "expired")
            return
        url = str(sub["callback_url"] or "")
        secret = str(sub["secret"] or "")
        loose = False
        prev = str(sub["secret_prev"] or "")
        until = float(sub["secret_prev_until"] or 0)
        sub_header = str(sub["id"] or "")
    signed = signature_header(secret, prev, until, msg_id, body, loose=loose)
    if signed is None or not url:
        _finish(gov, row["id"], "dropped", 0, "not_configured")
        return
    stamp, sig = signed
    headers = {
        "Content-Type": "application/json",
        "webhook-id": msg_id,
        "webhook-timestamp": stamp,
        "webhook-signature": sig,
    }
    if sub_header:
        headers["X-MCP-Subscription-Id"] = sub_header
    code, _data, why = post_signed(url, body, headers, _HTTP_SEC)
    if 200 <= code < 300:
        _finish(gov, row["id"], "delivered", code, "")
        return
    if code in (410, 413) or why == "redirect" or (300 <= code < 400):
        _finish(gov, row["id"], "dropped", code, why or str(code))
        return
    _retry(gov, row, code, why or (str(code) if code else "network"))


def _retry(gov: str, row, code: int, reason: str) -> None:
    attempts = int(row["attempt_count"] or 0) + 1
    reason_s = str(reason or "network")[:80]
    if attempts >= _attempts(gov):
        now = time.time()
        with G.tx(gov) as c:
            c.execute(
                "UPDATE mcp_event_outbox SET delivery_state='failed', attempt_count=?, last_status=?, last_error=?, updated_at=?"
                " WHERE id=? AND delivery_state='sending'",
                (attempts, int(code or 0), reason_s, now, row["id"]),
            )
        return
    delay = min(60, 2 ** attempts)
    now = time.time()
    with G.tx(gov) as c:
        c.execute(
            "UPDATE mcp_event_outbox SET delivery_state='pending', attempt_count=?, next_retry_at=?, last_status=?,"
            " last_error=?, updated_at=? WHERE id=? AND delivery_state='sending'",
            (attempts, now + delay, int(code or 0), reason_s, now, row["id"]),
        )


def _finish(gov: str, row_id: int, state: str, status: int, error: str) -> None:
    with G.tx(gov) as c:
        c.execute(
            "UPDATE mcp_event_outbox SET delivery_state=?, last_status=?, last_error=?, updated_at=? WHERE id=?",
            (state, int(status or 0), str(error or "")[:80], time.time(), row_id),
        )


def pump(gov: str, max_n: int = 3) -> int:
    """发送到期的投递。同一时刻只有一个 pump 在跑。返回本次尝试条数。"""
    if not gov or max_n <= 0:
        return 0
    if not _PUMP.acquire(blocking=False):
        return 0
    try:
        _ready(gov)
        now = time.time()
        with G.tx(gov) as c:
            c.execute(
                "UPDATE mcp_event_outbox SET delivery_state='pending', updated_at=? "
                "WHERE delivery_state='sending' AND updated_at<?",
                (now, now - _SENDING_STALE),
            )
            rows = list(c.execute(
                "SELECT * FROM mcp_event_outbox WHERE delivery_state='pending' AND next_retry_at<=? "
                "ORDER BY id LIMIT ?",
                (now, int(max_n)),
            ))
            claimed = []
            for row in rows:
                c.execute(
                    "UPDATE mcp_event_outbox SET delivery_state='sending', updated_at=? WHERE id=? AND delivery_state='pending'",
                    (now, row["id"]),
                )
                if c.execute("SELECT changes()").fetchone()[0] == 1:
                    claimed.append(row)
        for row in claimed:
            try:
                _send_row(gov, row)
            except Exception:
                _retry(gov, row, 0, "send_error")
        return len(claimed)
    finally:
        _PUMP.release()


def handle_body(body: bytes, actor: dict, gov: str) -> list | None:
    """只处理全部为事件方法的请求。混合批次返回 None，交给原 MCP。"""
    try:
        data = json.loads(body.decode("utf-8"))
    except Exception:
        return None
    batch = data if isinstance(data, list) else [data]
    if not batch or not all(isinstance(item, dict) and item.get("method") in _METHODS for item in batch):
        return None
    out = []
    for item in batch:
        out.append(_one(item, actor, gov))
    return out


def _one(item: dict, actor: dict, gov: str) -> dict:
    method = item.get("method")
    params = item.get("params") if isinstance(item.get("params"), dict) else {}
    rid = item.get("id")
    if method == "server/discover":
        return {"jsonrpc": "2.0", "id": rid, "result": discover()}
    if method == "events/list":
        return {"jsonrpc": "2.0", "id": rid, "result": list_events(str(params.get("cursor") or ""))}
    if not gov:
        return _err(rid, -32001, "unauthorized", "没有治理库")
    if method == "events/subscribe":
        got = subscribe(
            gov, actor, str(params.get("name") or ""), params.get("arguments"),
            params.get("delivery"), params.get("ttlMs", None) if "ttlMs" in params else None,
        )
        if not got.get("ok"):
            return _err(rid, int(got.get("code") or -32000), str(got.get("reason") or "error"), str(got.get("message") or ""))
        return {"jsonrpc": "2.0", "id": rid, "result": {
            "id": got["id"], "refreshBefore": got["refreshBefore"], "cursor": None, "truncated": False,
        }}
    if method == "events/unsubscribe":
        got = unsubscribe(gov, actor, str(params.get("name") or ""), params.get("arguments"), params.get("delivery"))
        if not got.get("ok"):
            return _err(rid, int(got.get("code") or -32001), str(got.get("reason") or "unauthorized"), str(got.get("message") or ""))
        return {"jsonrpc": "2.0", "id": rid, "result": {}}
    return _err(rid, -32601, "method_not_found", "不支持的方法")


def _err(rid, code: int, reason: str, message: str) -> dict:
    err = {"code": code, "message": message or reason}
    if code == -32015:
        err["message"] = "CallbackEndpointError"
        err["data"] = {"reason": reason}
    elif reason and reason != message:
        err["data"] = {"reason": reason}
    return {"jsonrpc": "2.0", "id": rid, "error": err}


def install() -> None:
    try:
        import zero_liantiao as LT
        LT.register_session_end(lambda sid: stop_session(LT._gov() or "", sid))
    except Exception:
        return


def delivery_label(gov: str, task_id: str) -> str:
    """事件投递状态。不含密钥、正文和回调地址。投递成功不等于任务完成，也不等于验收通过。"""
    if not gov or not task_id:
        return "未投递"
    try:
        with G.ro(gov) as c:
            rows = c.execute(
                "SELECT delivery_state, COUNT(*) AS n FROM mcp_event_outbox WHERE task_id=? GROUP BY delivery_state",
                (task_id,),
            ).fetchall()
    except Exception:
        return "未投递"
    if not rows:
        return "未投递"
    counts = {str(row["delivery_state"] or ""): int(row["n"] or 0) for row in rows}
    if counts.get("pending") or counts.get("sending"):
        return "投递中"
    if counts.get("failed"):
        return "投递失败"
    if counts.get("dropped") and not counts.get("delivered"):
        return "投递失败"
    if counts.get("delivered"):
        return "已投递"
    return "未投递"


def renewal_warnings(gov: str, session_id: str = "", within_sec: float = 300) -> list:
    """订阅快到期或已过期时给出提醒。不返回密钥和回调地址。重新订阅由调用方自己做，这里不改订阅行。"""
    if not gov:
        return []
    try:
        within = float(within_sec)
    except (TypeError, ValueError):
        within = 300.0
    if within < 0:
        within = 0.0
    now = time.time()
    try:
        with G.ro(gov) as c:
            if session_id:
                rows = c.execute(
                    "SELECT id, session_id, event_name, refresh_before, state FROM mcp_event_subscriptions"
                    " WHERE session_id=? AND state='active'",
                    (session_id,),
                ).fetchall()
            else:
                rows = c.execute(
                    "SELECT id, session_id, event_name, refresh_before, state FROM mcp_event_subscriptions"
                    " WHERE state='active'"
                ).fetchall()
    except Exception:
        return []
    out = []
    for row in rows:
        refresh = float(row["refresh_before"] or 0)
        if refresh <= 0:
            continue
        left = refresh - now
        if left > within:
            continue
        out.append({
            "id": row["id"],
            "session_id": row["session_id"] or "",
            "event_name": row["event_name"] or "",
            "refresh_before": refresh,
            "warn": "订阅已过期，请重新订阅" if left <= 0 else "订阅即将到期，请重新订阅",
        })
    return out
