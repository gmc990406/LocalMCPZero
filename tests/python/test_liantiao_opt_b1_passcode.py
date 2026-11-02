"""联调码绑定：未识别不消耗、会话结束不消耗、对外统一 PASSCODE_INVALID、锁定、限频、并发、审计不含码值。

只用临时库。失败信息里不写出协调码。
"""
import json
import re
import sqlite3
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src" / "ZERO" / "Resources"))

import zero_gov as G  # noqa: E402
import zero_liantiao as LT  # noqa: E402


@pytest.fixture
def env(tmp_path, monkeypatch):
    LT._PASS_ACTOR_HITS.clear()
    LT._PASS_GLOBAL_HITS.clear()
    LT.NS.clear()
    root = tmp_path / "ZERO-Data"
    root.mkdir()
    monkeypatch.setenv("ZERO_DATA_ROOT", str(root))
    monkeypatch.delenv("MCP_JOBDIR", raising=False)
    monkeypatch.delenv("MCP_ZERO_EXE", raising=False)
    gov = str(tmp_path / "governance.db")
    G.migrate(gov, "governance")
    G.set_policy(gov, "liantiao.enabled", "1")
    G.set_policy(gov, "liantiao.session_minutes", "30")
    G.set_policy(gov, "ui.stop", "0")
    LT.register(None, {"G": G, "GOV_DB": gov, "MODE": "full", "log": lambda _m: None})
    yield gov, root
    LT._PASS_ACTOR_HITS.clear()
    LT._PASS_GLOBAL_HITS.clear()
    LT.NS.clear()


def _actor(key="full|openai:chat-b1", identified=True):
    return {
        "type": "ai", "display": "Grok Bot", "key": key, "source": "mcp_session",
        "client_name": "Grok Bot", "client_version": "b1", "identified": identified,
    }


def _rows(path, sql, args=()):
    c = sqlite3.connect(path)
    c.row_factory = sqlite3.Row
    try:
        return list(c.execute(sql, args))
    finally:
        c.close()


def _one(path, sql, args=()):
    rows = _rows(path, sql, args)
    assert rows, sql
    return rows[0]


def _code_row(gov):
    return _one(gov, "SELECT id, salt, hash, used_at, used_by, attempts, session_id FROM liantiao_passcodes ORDER BY id DESC LIMIT 1")


def _audit_text(root: Path) -> str:
    folder = root / "liantiao" / "opt" / "audit"
    parts = []
    if folder.is_dir():
        for path in sorted(folder.glob("passcode-*.jsonl")):
            parts.append(path.read_text(encoding="utf-8"))
    return "\n".join(parts)


def _audit_rows(root: Path) -> list:
    text = _audit_text(root)
    rows = []
    for line in text.splitlines():
        if line.strip():
            rows.append(json.loads(line))
    return rows


def _no_secret(root: Path, *secrets: str, hashes=()):
    blob = _audit_text(root)
    for secret in secrets:
        if secret and re.search(rf"(?<!\d){re.escape(secret)}(?!\d)", blob):
            raise AssertionError("审计文件含有协调码")
    for digest in hashes:
        if digest and digest in blob:
            raise AssertionError("审计文件含有协调码哈希")
    for row in _audit_rows(root):
        assert set(row) == {"ts", "actor", "session", "result", "reason"}


def _public_passcode(got: dict):
    assert got.get("ok") is False
    assert got.get("code") == "PASSCODE_INVALID"
    assert got.get("reason") == "PASSCODE_INVALID"
    blob = json.dumps(got, ensure_ascii=False)
    for leaked in ("PASSCODE_WRONG", "PASSCODE_USED", "PASSCODE_EXPIRED", "PASSCODE_LOCKED", "PASSCODE_NONE"):
        assert leaked not in blob


def test_unidentified_keeps_code(env):
    gov, root = env
    actor = _actor(identified=False)
    _sid, code, _exp = LT.begin_coordination(gov)
    wrong = f"{(int(code) + 1) % 1_000_000:06d}"
    for _ in range(6):
        denied = LT.bind_session(actor, wrong, "")
        assert denied["ok"] is False and denied["code"] == "SESSION_UNBOUND"
        assert "MCP" in denied["detail"]
    denied = LT.bind_session(actor, code, "")
    assert denied["ok"] is False and denied["code"] == "SESSION_UNBOUND"
    row = _code_row(gov)
    assert row["used_at"] is None and int(row["attempts"] or 0) == 0
    opened = LT.bind_session(_actor(identified=True), code, "")
    assert opened["ok"] is True and opened["id"]
    assert _code_row(gov)["used_at"]
    reasons = [r["reason"] for r in _audit_rows(root)]
    assert reasons.count("unidentified") >= 7
    assert "bound" in reasons
    _no_secret(root, code, wrong, hashes=(row["hash"], row["salt"]))


def test_closed_or_expired_session_does_not_consume(env):
    gov, root = env
    actor = _actor()
    sid, code, _exp = LT.begin_coordination(gov)
    c = sqlite3.connect(gov)
    with c:
        c.execute(
            "UPDATE liantiao_sessions SET state='closed', closed_at=? WHERE id=?",
            (time.time(), sid),
        )
    c.close()
    for _ in range(6):
        denied = LT.bind_session(actor, code, "")
        assert denied["code"] == "SESSION_CLOSED" and denied["id"] == sid
    row = _code_row(gov)
    assert row["used_at"] is None and int(row["attempts"] or 0) == 0
    c = sqlite3.connect(gov)
    with c:
        c.execute(
            "UPDATE liantiao_sessions SET state='awaiting_bind', closed_at=NULL, expires_at=? WHERE id=?",
            (time.time() + 3600, sid),
        )
    c.close()
    opened = LT.bind_session(actor, code, "")
    assert opened["ok"] is True and opened["id"] == sid

    sid2, code2, _exp2 = LT.begin_coordination(gov)
    c = sqlite3.connect(gov)
    with c:
        c.execute("UPDATE liantiao_sessions SET expires_at=1 WHERE id=?", (sid2,))
    c.close()
    for _ in range(6):
        denied = LT.bind_session(actor, code2, "")
        assert denied["code"] == "SESSION_EXPIRED"
    row2 = _one(gov, "SELECT used_at, attempts, hash, salt FROM liantiao_passcodes WHERE session_id=?", (sid2,))
    assert row2["used_at"] is None and int(row2["attempts"] or 0) == 0
    c = sqlite3.connect(gov)
    with c:
        c.execute("UPDATE liantiao_sessions SET expires_at=? WHERE id=?", (time.time() + 3600, sid2))
    c.close()
    again = LT.bind_session(_actor(key="full|openai:chat-b1b"), code2, "")
    assert again["ok"] is True and again["id"] == sid2
    _no_secret(root, code, code2, hashes=(row["hash"], row2["hash"], row["salt"], row2["salt"]))


def test_wrong_expired_and_used_share_public_code(env):
    gov, root = env
    actor = _actor()
    _sid, code, _exp = LT.begin_coordination(gov)
    wrong = f"{(int(code) + 3) % 1_000_000:06d}"
    bad = LT.bind_session(actor, wrong, "")
    _public_passcode(bad)
    row = _code_row(gov)
    assert row["used_at"] is None and int(row["attempts"]) == 1
    assert _one(gov, "SELECT reason FROM liantiao_rejections ORDER BY id DESC LIMIT 1")["reason"] == "PASSCODE_WRONG"

    sid_e, code_e, _exp_e = LT.begin_coordination(gov)
    c = sqlite3.connect(gov)
    with c:
        c.execute("UPDATE liantiao_passcodes SET expires_at=1 WHERE session_id=?", (sid_e,))
    c.close()
    expired = LT.bind_session(actor, code_e, "")
    _public_passcode(expired)
    held = _one(gov, "SELECT used_at, hash FROM liantiao_passcodes WHERE session_id=?", (sid_e,))
    assert held["used_at"] is None
    assert _one(gov, "SELECT reason FROM liantiao_rejections ORDER BY id DESC LIMIT 1")["reason"] == "PASSCODE_EXPIRED"

    sid_u, code_u, _exp_u = LT.begin_coordination(gov)
    opened = LT.bind_session(_actor(key="full|openai:chat-used"), code_u, "")
    assert opened["ok"] is True
    again = LT.bind_session(_actor(key="full|openai:chat-used"), code_u, "")
    _public_passcode(again)
    assert _one(gov, "SELECT reason FROM liantiao_rejections ORDER BY id DESC LIMIT 1")["reason"] == "PASSCODE_USED"
    reasons = {r["reason"] for r in _audit_rows(root)}
    assert {"passcode_wrong", "passcode_expired", "passcode_used", "bound"} <= reasons
    _no_secret(root, code, wrong, code_e, code_u, hashes=(row["hash"], held["hash"]))


def test_five_wrong_guesses_lock_the_code(env, monkeypatch):
    gov, root = env
    monkeypatch.setattr(LT, "_PASSCODE_ACTOR_MAX", 10)
    actor = _actor()
    _sid, code, _exp = LT.begin_coordination(gov)
    wrong = f"{(int(code) + 7) % 1_000_000:06d}"
    for n in range(1, 5):
        _public_passcode(LT.bind_session(actor, wrong, ""))
        row = _code_row(gov)
        assert row["used_at"] is None and int(row["attempts"]) == n
    _public_passcode(LT.bind_session(actor, wrong, ""))
    locked = _code_row(gov)
    assert locked["used_at"] and locked["used_by"] == "locked" and int(locked["attempts"]) >= LT._LOCK_AFTER
    _public_passcode(LT.bind_session(actor, code, ""))
    still = _code_row(gov)
    assert still["used_by"] == "locked" and int(still["attempts"]) == int(locked["attempts"])
    reasons = [r["reason"] for r in _audit_rows(root)]
    assert reasons.count("passcode_wrong") == 4
    assert reasons.count("locked") == 2
    _no_secret(root, code, wrong, hashes=(locked["hash"], locked["salt"]))


def test_actor_and_global_rate_limit(env, monkeypatch):
    gov, root = env
    monkeypatch.setattr(LT, "_PASSCODE_ACTOR_MAX", 2)
    monkeypatch.setattr(LT, "_PASSCODE_GLOBAL_MAX", 20)
    actor = _actor()
    other = _actor(key="full|openai:chat-other")
    _sid, code, _exp = LT.begin_coordination(gov)
    wrong = f"{(int(code) + 9) % 1_000_000:06d}"
    _public_passcode(LT.bind_session(actor, wrong, ""))
    _public_passcode(LT.bind_session(actor, wrong, ""))
    limited = LT.bind_session(actor, wrong, "")
    _public_passcode(limited)
    row = _code_row(gov)
    assert row["used_at"] is None and int(row["attempts"]) == 2
    assert _audit_rows(root)[-1]["reason"] == "rate_limited"
    _public_passcode(LT.bind_session(other, wrong, ""))
    assert int(_code_row(gov)["attempts"]) == 3
    assert _code_row(gov)["used_at"] is None

    monkeypatch.setattr(LT, "_PASSCODE_ACTOR_MAX", 10)
    monkeypatch.setattr(LT, "_PASSCODE_GLOBAL_MAX", 2)
    LT._PASS_ACTOR_HITS.clear()
    LT._PASS_GLOBAL_HITS.clear()
    gov_b = str(Path(gov).with_name("gov-b.db"))
    G.migrate(gov_b, "governance")
    G.set_policy(gov_b, "liantiao.enabled", "1")
    LT.NS["GOV_DB"] = gov_b
    _sid_b, code_b, _exp_b = LT.begin_coordination(gov_b)
    wrong_b = f"{(int(code_b) + 4) % 1_000_000:06d}"
    _public_passcode(LT.bind_session(_actor(key="full|g:a"), wrong_b, ""))
    _public_passcode(LT.bind_session(_actor(key="full|g:b"), wrong_b, ""))
    blocked = LT.bind_session(_actor(key="full|g:c"), wrong_b, "")
    _public_passcode(blocked)
    attempts = int(_one(gov_b, "SELECT attempts, used_at FROM liantiao_passcodes")["attempts"])
    used = _one(gov_b, "SELECT used_at FROM liantiao_passcodes")["used_at"]
    assert attempts == 2 and used is None
    assert _audit_rows(root)[-1]["reason"] == "rate_limited"
    _no_secret(root, code, wrong, code_b, wrong_b)


def test_sliding_window_expires(env, monkeypatch):
    gov, root = env
    monkeypatch.setattr(LT, "_PASSCODE_ACTOR_MAX", 1)
    clock = {"t": 1_700_000_000.0}
    monkeypatch.setattr(LT.time, "time", lambda: clock["t"])
    actor = _actor()
    _sid, code, _exp = LT.begin_coordination(gov)
    wrong = f"{(int(code) + 11) % 1_000_000:06d}"
    _public_passcode(LT.bind_session(actor, wrong, ""))
    _public_passcode(LT.bind_session(actor, wrong, ""))
    assert int(_code_row(gov)["attempts"]) == 1
    assert _audit_rows(root)[-1]["reason"] == "rate_limited"
    clock["t"] += LT._PASSCODE_WINDOW_SEC + 1
    _public_passcode(LT.bind_session(actor, wrong, ""))
    assert int(_code_row(gov)["attempts"]) == 2
    assert _audit_rows(root)[-1]["reason"] == "passcode_wrong"
    _no_secret(root, code, wrong)


def test_concurrent_bind_uses_code_once(env):
    gov, root = env
    actor = _actor()
    sid, code, _exp = LT.begin_coordination(gov)
    barrier = threading.Barrier(2)
    out = []

    def run():
        try:
            barrier.wait(5)
            out.append(LT.bind_session(dict(actor), code, ""))
        except Exception as exc:
            out.append({"ok": False, "code": type(exc).__name__})

    threads = [threading.Thread(target=run) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(15)
    assert len(out) == 2
    assert all(isinstance(item, dict) for item in out)
    oks = [item for item in out if item.get("ok")]
    bads = [item for item in out if not item.get("ok")]
    assert len(oks) == 1 and oks[0]["id"] == sid
    assert len(bads) == 1
    _public_passcode(bads[0])
    assert _one(gov, "SELECT COUNT(*) AS n FROM liantiao_parties")["n"] == 1
    assert _code_row(gov)["used_at"]
    _no_secret(root, code, hashes=(_code_row(gov)["hash"],))


def test_audit_failure_does_not_change_bind(env, monkeypatch):
    gov, _root = env
    logs = []
    LT.NS["log"] = logs.append

    def boom():
        raise OSError("disk")

    monkeypatch.setattr(LT, "_data_root", boom)
    actor = _actor()
    _sid, code, _exp = LT.begin_coordination(gov)
    opened = LT.bind_session(actor, code, "")
    assert opened["ok"] is True
    assert _code_row(gov)["used_at"]
    assert any("审计" in str(line) for line in logs)
    for line in logs:
        if code and re.search(rf"(?<!\d){re.escape(code)}(?!\d)", str(line)):
            raise AssertionError("审计失败日志含有协调码")
