"""联调：设置、门禁口令，以及给后续任务留的注册 / 巡检入口。

T1 只做存储和口令。会话、派活、拒收逻辑由后续任务加进本文件。
口令只以 sha256(小写 salt 十六进制 + ":" + 口令) 的十六进制写入治理库，明文不进日志、不进文件。
算法与 Services/LiantiaoStore.cs 的 NewPasscode 一致。
"""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import time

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
    """巡检占位。server.py 每约 5 秒调用一次；T2 起在这里执行库里的意图。"""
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


def consume_passcode(gov: str, code, who) -> tuple[bool, str]:
    """校验并消费口令。成功 (True, "")；失败原因是 PASSCODE_WRONG / PASSCODE_EXPIRED / PASSCODE_USED / PASSCODE_NONE。

    同一条未使用口令累计错误 5 次后作废（used_by=locked）。比较用 hmac.compare_digest。
    """
    text = "" if code is None else str(code).strip()
    who_text = "" if who is None else str(who)[:200]
    _ready(gov)
    now = time.time()
    with G.tx(gov) as c:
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
