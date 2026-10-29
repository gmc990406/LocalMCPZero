"""已接入的 MCP 客户端。

只记名称、版本、类型、接入方式、时间和工具名。不记参数、Token、URL 查询串。
写库放到后台，同一客户端同一秒内的同一工具合并成一条；失败只记日志，不拖慢工具调用。
register 不向外注册工具。
"""
from __future__ import annotations

import collections
import contextlib
import re
import threading
import time

_NS: dict = {}
_LOCK = threading.Lock()
_WRITE = threading.Lock()
_PENDING: dict = {}
_SID_KEY: collections.OrderedDict = collections.OrderedDict()
_WRITER = False
_LAST_LOG = 0.0

STAT_ON = "在线"
STAT_IDLE = "空闲"
STAT_OFF = "断开"
_CALL_KEEP = 200
_SECRET = re.compile(r"(?i)(token|secret|password|passwd|bearer|api[_-]?key|authorization)")
_LOOPBACK = {"127.0.0.1", "::1", "localhost"}


def register(mcp, ns: dict) -> list:
    """接入服务。本期不注册 MCP 工具，返回空列表。mcp 参数保留，与其他模块的 register 一致。"""
    _NS.clear()
    _NS.update(ns or {})
    with _LOCK:
        _PENDING.clear()
        _SID_KEY.clear()
    return []


def classify_route(info: dict | None) -> tuple[str, str]:
    """返回 (类型, 接入方式)。

    经隧道：请求带 cf-connecting-ip，或来源不是本机回环 → 网页 AI / 隧道。
    本机回环（且没有隧道头）→ 本地 agent / 本地。
    规则集中在这里，方便以后调整。
    """
    info = info or {}
    peer = str(info.get("peer") or "").strip().lower()
    if peer.startswith("::ffff:"):
        peer = peer[7:]
    loopback = (not peer) or peer in _LOOPBACK or peer.startswith("127.")
    tunnel = bool(info.get("cf_connecting_ip")) or not loopback
    if tunnel:
        return "网页 AI", "隧道"
    return "本地 agent", "本地"


def status_label(last_seen: float, stored: str, online_minutes: int, now: float | None = None) -> str:
    """最近活动 ≤ N 分钟为在线，超出为空闲，超过 N×6 分钟为断开。

    库里已经是「断开」且时间还没超过 N×6 时保持断开：那是服务端确认的断开
    （正常的空闲只会写成「空闲」，不会提前写成「断开」）。
    """
    now = time.time() if now is None else float(now)
    try:
        seen = float(last_seen or 0)
    except (TypeError, ValueError):
        seen = 0.0
    minutes = int(online_minutes) if isinstance(online_minutes, int) and 0 < online_minutes <= 10080 else 5
    window = minutes * 60
    age = now - seen
    if stored == STAT_OFF and age <= window * 6:
        return STAT_OFF
    if age <= window:
        return STAT_ON
    if age <= window * 6:
        return STAT_IDLE
    return STAT_OFF


def in_liantiao(db: str, key: str) -> bool:
    """是否在联调会话中：dispatcher_key 对得上活动会话，或执行方任务正在跑。"""
    g = _NS.get("G")
    if not g or not db or not key:
        return False
    try:
        with g.ro(db) as c:
            return _in_session(c, key)
    except Exception:
        return False


def client_key(info: dict | None = None) -> str:
    """客户端键。

    有稳定执行者标识时用 _actor()["key"]（与联调 dispatcher_key 同一口径）。
    _sniff 里 _meta 还没写回 zero_conv 时，用同一规则从 _meta 补一次。
    都没有时用 UA 口径 f"{MODE}|{ua}"，与 _client() 的 client_key 一致。
    initialize 签发的会话会绑回当时的键，避免后续调用被拆成另一行。
    """
    info = info or {}
    sid = _sid(info)
    with _LOCK:
        bound = _SID_KEY.get(sid, "") if sid else ""
    if bound:
        return bound
    actor = _stable_key(info)
    if actor:
        if sid:
            with _LOCK:
                _remember_sid(sid, actor)
        return actor
    return _ua_key(info)


def record_init(info: dict):
    """initialize 已经解析出 clientInfo 后调用。不写参数。"""
    try:
        name, version = _identity(info)
        kind, access = classify_route(info)
        key = _stable_key(info)
        meta = {"name": name, "version": version, "kind": kind, "access": access, "key": key}
        info["_zc"] = meta
        if key:
            _enqueue(key, meta, calls=0, tool="", touch=True)
    except Exception as e:
        _log(f"记录客户端接入失败：{type(e).__name__}")


def bind_session(info: dict):
    """服务端签发会话标识之后调用，把 sid 绑到刚才的客户端键上。"""
    try:
        meta = info.get("_zc") if isinstance(info.get("_zc"), dict) else {}
        sid = _sid(info)
        key = _safe_key(meta.get("key") or "")
        if key:
            if sid:
                with _LOCK:
                    _remember_sid(sid, key)
            return
        key = _stable_key(info)
        if not key and sid:
            key = _safe_key(f"{_mode()}|{sid}")
        if not key:
            key = _ua_key(info)
        meta = {
            "name": meta.get("name") or "",
            "version": meta.get("version") or "",
            "kind": meta.get("kind") or "",
            "access": meta.get("access") or "",
            "key": key,
        }
        info["_zc"] = meta
        if sid:
            with _LOCK:
                _remember_sid(sid, key)
        _enqueue(key, meta, calls=0, tool="", touch=True)
    except Exception as e:
        _log(f"记录客户端接入失败：{type(e).__name__}")


def record_call(key: str, tool: str):
    """tools/call 只传入键和工具名。同一秒内的同一工具在落库时合并。"""
    try:
        key = _safe_key(key)
        if not key:
            return
        _enqueue(key, {}, calls=1, tool=_safe_tool(tool), touch=True, clear_off=True)
    except Exception as e:
        _log(f"记录客户端调用失败：{type(e).__name__}")


def note_disconnect(info: dict | None = None):
    """服务端确认断开（会话结束，或结果送达前连接中断）。不新建未知客户端。"""
    try:
        key = client_key(info or {})
        if not key:
            return
        _enqueue(key, {}, calls=0, tool="", touch=False, force_off=True, disconnect=True)
    except Exception as e:
        _log(f"记录客户端断开失败：{type(e).__name__}")


def flush():
    """把积压的记录写入治理库。请求路径不要调用。"""
    batch, g, db = _take_pending()
    if not batch:
        return
    with _WRITE:
        _apply(batch, g, db)


def sweep(log=None):
    """每轮巡检：先落库，再按最近活动刷新在线 / 空闲 / 断开。"""
    try:
        batch, g, db = _take_pending()
        with _WRITE:
            if batch:
                _apply(batch, g, db)
            _refresh()
    except Exception as e:
        _log(f"已接入列表巡检失败：{type(e).__name__}")
        if callable(log):
            with contextlib.suppress(Exception):
                log(f"已接入列表巡检失败：{type(e).__name__}")


# ====================== 内部 ======================
def _mode() -> str:
    mode = str(_NS.get("MODE") or "full").strip() or "full"
    return mode[:40]


def _sid(info: dict) -> str:
    return str(info.get("sid") or "").strip()[:64]


def _actor_key() -> str:
    fn = _NS.get("_actor")
    if not callable(fn):
        return ""
    try:
        actor = fn()
    except Exception:
        return ""
    if not isinstance(actor, dict) or actor.get("source") in (None, "", "none"):
        return ""
    return _safe_key(actor.get("key") or "")


def _stable_key(info: dict | None) -> str:
    """与 _actor()["key"] 对齐。请求还在 _sniff 里时，_meta 里的聊天标识也算。"""
    actor = _actor_key()
    if actor:
        return actor
    info = info or {}
    meta = info.get("meta") if isinstance(info.get("meta"), dict) else {}
    label = meta.get("zero/conversation_id")
    if isinstance(label, str) and label.strip():
        return _safe_key(f"{_mode()}|zero:{label.strip()[:200]}")
    raw = meta.get("openai/session")
    if isinstance(raw, str) and raw.strip():
        return _safe_key(f"{_mode()}|openai:{raw.strip()[:200]}")
    return ""


def _ua_key(info: dict) -> str:
    ua = str(info.get("ua") or "").strip() or "未知客户端"
    return _safe_key(f"{_mode()}|{ua[:200]}")


def _safe_key(value) -> str:
    text = str(value or "").replace("\r", "").replace("\n", "").strip()
    if "?" in text:
        text = text.split("?", 1)[0].strip()
    if _SECRET.search(text):
        head, sep, _tail = text.partition("|")
        text = (head + "|redacted") if sep else "redacted"
    return text[:200]


def _safe_label(value, limit: int) -> str:
    text = str(value or "").replace("\r", " ").replace("\n", " ").strip()
    if "?" in text:
        text = text.split("?", 1)[0].strip()
    text = _SECRET.sub("", text).strip()
    return text[:limit]


def _safe_tool(value) -> str:
    text = str(value or "").strip()
    text = text.split("?", 1)[0].split("#", 1)[0].strip()
    if not text or _SECRET.search(text) or any(ch in text for ch in ("&", "=", " ", "\r", "\n")):
        return ""
    return text[:80]


def _identity(info: dict) -> tuple[str, str]:
    client = info.get("client") if isinstance(info.get("client"), dict) else {}
    ci = client.get("clientInfo") if isinstance(client.get("clientInfo"), dict) else {}
    return _safe_label(ci.get("name"), 80), _safe_label(ci.get("version"), 40)


def _remember_sid(sid: str, key: str):
    if not sid or not key:
        return
    _SID_KEY.pop(sid, None)
    _SID_KEY[sid] = key
    while len(_SID_KEY) > 4096:
        _SID_KEY.popitem(last=False)


def _blank() -> dict:
    return {
        "name": "", "version": "", "kind": "", "access": "",
        "calls": 0, "last_seen": 0.0, "touch": False, "tools": {},
        "force_off": False, "disconnect": False,
    }


def _enqueue(key: str, meta: dict, calls: int, tool: str, touch: bool, clear_off: bool = False, force_off: bool = False, disconnect: bool = False):
    key = _safe_key(key)
    if not key:
        return
    now = time.time()
    with _LOCK:
        rec = _PENDING.get(key)
        if rec is None:
            rec = _blank()
            _PENDING[key] = rec
        for field in ("name", "version", "kind", "access"):
            if meta.get(field):
                rec[field] = meta[field]
        if calls:
            rec["calls"] += int(calls)
        if touch:
            rec["last_seen"] = now
            rec["touch"] = True
        if tool:
            rec["tools"].setdefault((int(now), tool), now)
        if clear_off:
            rec["force_off"] = False
            rec["disconnect"] = False
        elif force_off:
            rec["force_off"] = True
            rec["disconnect"] = bool(disconnect)
    _ensure_writer()


def _take_pending():
    global _PENDING
    with _LOCK:
        batch = _PENDING
        _PENDING = {}
        return batch, _NS.get("G"), _NS.get("GOV_DB") or ""


def _ensure_writer():
    global _WRITER
    with _LOCK:
        if _WRITER:
            return
        _WRITER = True
    threading.Thread(target=_writer_loop, name="zero-clients", daemon=True).start()


def _writer_loop():
    while True:
        time.sleep(0.25)
        with contextlib.suppress(Exception):
            flush()


def _log(msg: str):
    global _LAST_LOG
    now = time.time()
    if now - _LAST_LOG < 5:
        return
    _LAST_LOG = now
    fn = _NS.get("log")
    if not callable(fn):
        return
    with contextlib.suppress(Exception):
        fn(str(msg)[:300])


def _online_minutes(g, db: str) -> int:
    try:
        pol = g.get_policy(db)
        n = g.pint(pol, "clients.online_minutes")
    except Exception:
        n = 5
    return n if 0 < n <= 10080 else 5


def _apply(batch: dict, g, db: str):
    if not g or not db or not batch:
        return
    try:
        minutes = _online_minutes(g, db)
        now = time.time()
        with g.tx(db) as c:
            for key, rec in batch.items():
                _apply_one(c, key, rec, minutes, now)
    except Exception as e:
        _log(f"已接入列表写入失败：{type(e).__name__}")


def _apply_one(c, key: str, rec: dict, minutes: int, now: float):
    row = c.execute("SELECT first_seen, last_seen, last_state FROM mcp_clients WHERE key=?", (key,)).fetchone()
    if row is None and rec["disconnect"] and rec["calls"] == 0 and not rec["name"]:
        return
    seen = float(rec["last_seen"] or (row["last_seen"] if row else now) or now)
    if rec["force_off"]:
        state = STAT_OFF
    else:
        state = status_label(seen, "", minutes, now)
    if row is None:
        c.execute(
            "INSERT INTO mcp_clients(key, name, version, kind, access, first_seen, last_seen, calls, last_state)"
            " VALUES(?,?,?,?,?,?,?,?,?)",
            (key, rec["name"], rec["version"], rec["kind"], rec["access"], seen, seen, int(rec["calls"]), state))
    else:
        c.execute(
            "UPDATE mcp_clients SET "
            "name=CASE WHEN ?!='' THEN ? ELSE name END, "
            "version=CASE WHEN ?!='' THEN ? ELSE version END, "
            "kind=CASE WHEN ?!='' THEN ? ELSE kind END, "
            "access=CASE WHEN ?!='' THEN ? ELSE access END, "
            "last_seen=CASE WHEN ? THEN ? ELSE last_seen END, "
            "calls=calls+?, last_state=? WHERE key=?",
            (rec["name"], rec["name"], rec["version"], rec["version"], rec["kind"], rec["kind"],
             rec["access"], rec["access"], 1 if rec["touch"] else 0, seen, int(rec["calls"]), state, key))
    for (slot, tool), ts in rec["tools"].items():
        if not tool:
            continue
        start, end = float(slot), float(slot) + 1.0
        hit = c.execute(
            "SELECT 1 FROM mcp_client_calls WHERE client_key=? AND tool=? AND ts>=? AND ts<? LIMIT 1",
            (key, tool, start, end)).fetchone()
        if not hit:
            c.execute("INSERT INTO mcp_client_calls(client_key, ts, tool) VALUES(?,?,?)", (key, float(ts), tool))
    if rec["tools"] or rec["calls"]:
        c.execute(
            "DELETE FROM mcp_client_calls WHERE client_key=? AND id NOT IN ("
            "SELECT id FROM mcp_client_calls WHERE client_key=? ORDER BY ts DESC, id DESC LIMIT ?)",
            (key, key, _CALL_KEEP))


def _refresh():
    g, db = _NS.get("G"), _NS.get("GOV_DB") or ""
    if not g or not db:
        return
    try:
        minutes = _online_minutes(g, db)
        now = time.time()
        with g.tx(db) as c:
            rows = c.execute("SELECT key, last_seen, last_state FROM mcp_clients").fetchall()
            for row in rows:
                label = status_label(row["last_seen"], row["last_state"] or "", minutes, now)
                if label != (row["last_state"] or ""):
                    c.execute("UPDATE mcp_clients SET last_state=? WHERE key=?", (label, row["key"]))
    except Exception as e:
        _log(f"已接入列表状态刷新失败：{type(e).__name__}")


def _in_session(c, key: str) -> bool:
    live = "('awaiting_bind','awaiting_confirm','checking','active')"
    hit = c.execute(
        f"SELECT 1 FROM liantiao_sessions WHERE dispatcher_key=? AND state IN {live} LIMIT 1",
        (key,)).fetchone()
    if hit:
        return True
    try:
        hit = c.execute(
            "SELECT 1 FROM liantiao_parties p JOIN liantiao_sessions s ON s.id=p.session_id"
            f" WHERE p.dispatcher_key=? AND s.state IN {live} LIMIT 1",
            (key,)).fetchone()
        if hit:
            return True
    except Exception:
        pass
    hit = c.execute(
        "SELECT 1 FROM liantiao_tasks WHERE state='running' AND (dispatcher_key=? OR executor=?) LIMIT 1",
        (key, key)).fetchone()
    return bool(hit)
