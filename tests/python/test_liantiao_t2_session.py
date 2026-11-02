"""联调 T2：会话生命周期、五项自检、拒收与越权。

只用 tmp_path 里的新库，不打开 %LOCALAPPDATA%\\ZERO。
失败信息里不包含口令明文。Grok 用假的 .cmd，不启动本机 grok.exe。
"""
import datetime
import hashlib
import json
import socket
import sqlite3
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
RES = ROOT / "src" / "ZERO" / "Resources"
sys.path.insert(0, str(RES))

import zero_gov as G  # noqa: E402
import zero_liantiao as LT  # noqa: E402
import zero_ui as UI  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_lt():
    LT._END_HOOKS.clear()
    LT._CHECK_FN.clear()
    yield
    LT._END_HOOKS.clear()
    LT._CHECK_FN.clear()
    LT.NS.clear()
    UI.NS.clear()


def _fresh(tmp_path: Path) -> str:
    path = tmp_path / "governance.db"
    G.migrate(str(path), "governance")
    return str(path)


def _rows(path: str, sql: str, args=()):
    c = sqlite3.connect(path)
    c.row_factory = sqlite3.Row
    try:
        return list(c.execute(sql, args))
    finally:
        c.close()


def _one(path: str, sql: str, args=()):
    rows = _rows(path, sql, args)
    assert rows, sql
    return rows[0]


def _actor(source="chat", key="full|openai:chat-1", display="Grok Bot"):
    return {"type": "ai", "display": display, "key": key, "source": source}


def _fake_grok(folder: Path, body: str | None = None) -> Path:
    path = folder / "grok.cmd"
    text = body or "@echo off\r\necho usage: grok\r\necho commands: login logout version\r\nexit /b 0\r\n"
    path.write_text(text, encoding="ascii")
    return path


def _bind(gov: str, actor: dict, exe: Path, monkeypatch):
    UI.NS.clear()
    UI.NS.update({"G": G, "GOV_DB": gov, "MODE": "full", "_actor": lambda: dict(actor)})
    LT.register(None, {"G": G, "GOV_DB": gov, "UI": UI, "MODE": "full", "log": lambda _m: None})
    monkeypatch.setattr(
        LT, "_check_login",
        lambda _exe: (LT._item("grok_login", True, "判定方式：凭据文件存在（auth.json，未读取内容）", "", 1), "credential_file"),
    )
    G.set_policy(gov, "liantiao.enabled", "1")
    G.set_policy(gov, "liantiao.grok_exe", str(exe))
    G.set_policy(gov, "liantiao.proxy", "http://127.0.0.1:1")
    G.set_policy(gov, "liantiao.session_minutes", "30")
    G.set_policy(gov, "ui.stop", "0")


def _no_plain(gov: str, *codes: str):
    """只检查会展示给人或写进审计的文本，不扫时间戳和哈希，避免六位数字撞上 unix 时间。"""
    parts = []
    for row in _rows(gov, "SELECT source, action, reason, detail FROM liantiao_rejections"):
        parts.extend("" if v is None else str(v) for v in row)
    for row in _rows(gov, "SELECT tool, action, detail FROM ui_actions"):
        parts.extend("" if v is None else str(v) for v in row)
    for row in _rows(gov, "SELECT close_reason, dispatcher_display, check_json FROM liantiao_sessions"):
        parts.append(row["close_reason"] or "")
        parts.append(row["dispatcher_display"] or "")
        try:
            doc = json.loads(row["check_json"] or "{}")
        except json.JSONDecodeError:
            doc = {}
        for it in doc.get("items") or []:
            parts.append(str(it.get("reason") or ""))
            parts.append(str(it.get("fix") or ""))
    for row in _rows(gov, "SELECT used_by FROM liantiao_passcodes"):
        parts.append(row["used_by"] or "")
    text = "\n".join(parts)
    for code in codes:
        if code and code in text:
            raise AssertionError("拒收、审计或会话记录里出现了口令明文")


def _open(gov: str, actor: dict):
    _sid, code, _exp = LT.begin_coordination(gov)
    opened = LT.bind_session(actor, code, "http://127.0.0.1:1/no")
    return opened, code


def _listen():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(8)
    return sock


def _probe_box():
    box = {}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b""
            try:
                body = json.loads(raw.decode("utf-8"))
            except json.JSONDecodeError:
                body = {}
            box["nonce"] = str(body.get("nonce") or "")
            box["session_id"] = str(body.get("session_id") or "")
            self.send_response(204)
            self.end_headers()

        def log_message(self, fmt, *args):
            return

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, box


def _release(gov: str, actor: dict):
    httpd, box = _probe_box()
    try:
        sid, code, _exp = LT.begin_coordination(gov)
        url = f"http://127.0.0.1:{httpd.server_address[1]}/probe"
        opened = LT.bind_session(actor, code, url)
        if not opened.get("ok"):
            raise AssertionError("绑定没有成功")
        if opened.get("probe") != "push":
            if not box.get("nonce"):
                raise AssertionError("回调没有收到探测编号")
            acked = LT.probe_ack(actor, sid, box["nonce"])
            if acked.get("probe") != "push" or not acked.get("released"):
                raise AssertionError("回传探测编号后没有放行")
        return sid, code
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_disabled_rejects_and_audits(tmp_path, monkeypatch):
    gov = _fresh(tmp_path)
    actor = _actor()
    _bind(gov, actor, _fake_grok(tmp_path), monkeypatch)
    G.set_policy(gov, "liantiao.enabled", "0")
    opened, code = _open(gov, actor)
    assert opened["ok"] is False and opened["code"] == "LIANTIAO_DISABLED"
    rej = _rows(gov, "SELECT source, reason, detail FROM liantiao_rejections")
    assert len(rej) == 1 and rej[0]["reason"] == "LIANTIAO_DISABLED"
    assert rej[0]["source"].startswith("Grok Bot #")
    audit = _rows(gov, "SELECT ok, action, detail FROM ui_actions")
    assert len(audit) == 1 and audit[0]["ok"] == 0 and "LIANTIAO_DISABLED" in (audit[0]["detail"] or "")
    assert _one(gov, "SELECT used_at FROM liantiao_passcodes")["used_at"] is None
    _no_plain(gov, code)


def test_passcode_open_reuse_and_wrong(tmp_path, monkeypatch):
    gov = _fresh(tmp_path)
    actor = _actor()
    _bind(gov, actor, _fake_grok(tmp_path), monkeypatch)
    opened, code = _open(gov, actor)
    day = datetime.datetime.now().strftime("%Y%m%d")
    assert opened["ok"] is True
    assert opened["id"].startswith(f"LT-{day}-") and opened["id"].endswith("-01")
    assert opened["state"] == "awaiting_confirm" and opened["released"] is False
    assert opened["probe"] == "manual"
    row = _one(gov, "SELECT * FROM liantiao_sessions")
    assert row["dispatcher_key"] == actor["key"]
    assert row["dispatcher_display"] == "Grok Bot"
    assert row["conn_tag"] == "#" + hashlib.sha256(actor["key"].encode("utf-8")).hexdigest()[:4]
    assert row["state"] == "awaiting_confirm"
    assert abs(float(row["expires_at"]) - float(row["opened_at"]) - 1800) < 2
    again = LT.open_session(actor, code)
    assert again["ok"] is False and again["code"] == "PASSCODE_INVALID"
    fresh_code, _exp = LT.new_passcode(gov)
    wrong = f"{(int(fresh_code) + 1) % 1_000_000:06d}"
    bad = LT.open_session(actor, wrong)
    assert bad["ok"] is False and bad["code"] == "PASSCODE_INVALID"
    assert _one(gov, "SELECT used_at FROM liantiao_passcodes WHERE used_at IS NULL")["used_at"] is None
    reasons = {r["reason"] for r in _rows(gov, "SELECT reason FROM liantiao_rejections")}
    assert "PASSCODE_USED" in reasons and "PASSCODE_WRONG" in reasons
    _no_plain(gov, code, fresh_code, wrong)


def test_sources_bind_dispatcher(tmp_path, monkeypatch):
    gov = _fresh(tmp_path)
    exe = _fake_grok(tmp_path)
    pairs = (
        ("chat", "full|openai:chat-A", "Grok Bot"),
        ("conversation", "full|zero:conv-B", "Grok Bot"),
        ("mcp_session", "full|zs-session-C", "Grok Bot"),
    )
    _bind(gov, _actor(*pairs[0]), exe, monkeypatch)
    issued = []
    sids = []
    for source, key, display in pairs:
        actor = _actor(source, key, display)
        UI.NS["_actor"] = lambda a=actor: dict(a)
        opened, code = _open(gov, actor)
        issued.append(code)
        assert opened["ok"] is True and opened["state"] == "awaiting_confirm"
        assert opened["conn_tag"] == LT.conn_tag(key)
        sid = opened["id"]
        sids.append(sid)
        party = _one(
            gov,
            "SELECT session_id, conn_tag, dispatcher_display FROM liantiao_parties WHERE dispatcher_key=?",
            (key,),
        )
        assert party["session_id"] == sid and party["conn_tag"] == LT.conn_tag(key)
        assert party["dispatcher_display"] == display
        assert _one(gov, "SELECT dispatcher_key FROM liantiao_sessions WHERE id=?", (sid,))["dispatcher_key"] == key
    assert len(sids) == len(set(sids)) == 3
    assert len(_rows(gov, "SELECT id FROM liantiao_sessions")) == 3
    none = _actor("none", "full|unbound:1", "未知连接")
    extra, code, _exp = LT.begin_coordination(gov)
    issued.append(code)
    assert extra not in sids
    denied = LT.bind_session(none, code, "")
    assert denied["ok"] is False and denied["code"] == "SESSION_UNBOUND"
    assert "MCP" in denied["detail"] and "同一" in denied["detail"]
    assert _one(gov, "SELECT used_at FROM liantiao_passcodes ORDER BY id DESC LIMIT 1")["used_at"] is None
    live = _rows(gov, "SELECT id FROM liantiao_sessions WHERE state NOT IN ('closed','expired','stopped')")
    assert len(live) == 4
    _no_plain(gov, *issued)


def test_other_actor_rejected_and_close_hook(tmp_path, monkeypatch):
    gov = _fresh(tmp_path)
    actor = _actor("mcp_session", "full|zs-owner", "Grok Bot")
    _bind(gov, actor, _fake_grok(tmp_path), monkeypatch)
    seen = []
    LT.register_session_end(seen.append)
    sid, code = _release(gov, actor)
    owner = LT.assert_dispatcher(actor, sid)
    assert owner["ok"] is True and owner["released"] is True
    other = _actor("conversation", "full|zero:other", "ChatGPT")
    denied = LT.assert_dispatcher(other, sid)
    assert denied["ok"] is False and denied["reason"] == "非本会话派单方"
    rej = _one(gov, "SELECT source, reason, detail FROM liantiao_rejections WHERE reason='非本会话派单方'")
    assert rej["detail"] == sid and "ChatGPT" in rej["source"] and rej["source"].endswith(LT.conn_tag(other["key"]))
    stranger = LT.close_session(other, sid)
    assert stranger["code"] == "CLOSE_UNBOUND"
    assert stranger["reason"] == "未绑定的调用方不能关闭会话"
    assert _one(gov, "SELECT state FROM liantiao_sessions WHERE id=?", (sid,))["state"] == "active"
    assert seen == []
    closed = LT.close_session(actor, sid)
    assert closed["ok"] is True and closed["state"] == "closed"
    assert seen == [sid]
    row = _one(gov, "SELECT state, closed_at, close_reason FROM liantiao_sessions WHERE id=?", (sid,))
    assert row["state"] == "closed" and row["closed_at"] and row["close_reason"] == "手动关闭"
    after = LT.assert_dispatcher(actor, sid)
    assert after["ok"] is False and after["reason"] == "会话已结束"
    missing = LT.assert_dispatcher(actor, "LT-20261029-99")
    assert missing["reason"] == "会话编号不匹配"
    _no_plain(gov, code)


def test_ui_close_and_csharp_intent_finalized_once(tmp_path, monkeypatch):
    gov = _fresh(tmp_path)
    actor = _actor()
    _bind(gov, actor, _fake_grok(tmp_path), monkeypatch)
    opened, code = _open(gov, actor)
    sid = opened["id"]
    ui = {"key": "", "display": "界面", "source": "ui", "type": "ui"}
    # 先模拟界面只写 state=closed、不写 closed_at，由 sweep 收尾。
    c = sqlite3.connect(gov)
    with c:
        c.execute(
            "UPDATE liantiao_sessions SET state='closed', close_reason='手动关闭', closed_at=NULL WHERE id=?",
            (sid,),
        )
    c.close()
    seen = []
    LT.register_session_end(seen.append)
    assert LT.sweep(lambda _m: None) is None
    assert seen == [sid]
    row = _one(gov, "SELECT state, closed_at FROM liantiao_sessions WHERE id=?", (sid,))
    assert row["state"] == "closed" and row["closed_at"]
    assert LT.sweep() is None
    assert seen == [sid]
    again = LT.close_session(ui, sid)
    assert again["code"] == "SESSION_CLOSED"
    _no_plain(gov, code)


def test_sweep_stop_disable_expire_extend_recheck(tmp_path, monkeypatch):
    gov = _fresh(tmp_path)
    actor = _actor()
    _bind(gov, actor, _fake_grok(tmp_path), monkeypatch)
    seen = []
    LT.register_session_end(seen.append)

    opened, code = _open(gov, actor)
    sid = opened["id"]
    G.set_policy(gov, "liantiao.enabled", "0")
    G.set_policy(gov, "ui.stop", "1")
    assert LT.sweep() is None
    row = _one(gov, "SELECT state, close_reason FROM liantiao_sessions WHERE id=?", (sid,))
    assert row["state"] == "stopped" and row["close_reason"] == "紧急停止"
    assert seen == [sid]

    G.set_policy(gov, "ui.stop", "0")
    G.set_policy(gov, "liantiao.enabled", "1")
    opened2, code2 = _open(gov, actor)
    sid2 = opened2["id"]
    G.set_policy(gov, "liantiao.enabled", "0")
    assert LT.sweep() is None
    row2 = _one(gov, "SELECT state, close_reason FROM liantiao_sessions WHERE id=?", (sid2,))
    assert row2["state"] == "closed" and row2["close_reason"] == "联调已关闭"
    assert sid2 in seen

    G.set_policy(gov, "liantiao.enabled", "1")
    opened3, code3 = _open(gov, actor)
    sid3 = opened3["id"]
    c = sqlite3.connect(gov)
    with c:
        c.execute(
            "UPDATE liantiao_sessions SET expires_at=1, extend_requested=1 WHERE id=?",
            (sid3,),
        )
    c.close()
    before = len(seen)
    assert LT.sweep() is None
    row3 = _one(gov, "SELECT state, close_reason, extend_requested, expires_at FROM liantiao_sessions WHERE id=?", (sid3,))
    assert row3["state"] == "expired" and row3["close_reason"] == "会话到期"
    assert int(row3["extend_requested"]) == 0 and float(row3["expires_at"]) == 1
    assert len(seen) == before + 1

    opened4, code4 = _open(gov, actor)
    sid4 = opened4["id"]
    now = __import__("time").time()
    c = sqlite3.connect(gov)
    with c:
        c.execute(
            "UPDATE liantiao_sessions SET opened_at=?, expires_at=?, extend_requested=1 WHERE id=?",
            (now, now + 1000, sid4),
        )
    c.close()
    assert LT.sweep() is None
    exp = float(_one(gov, "SELECT expires_at, extend_requested, state FROM liantiao_sessions WHERE id=?", (sid4,))["expires_at"])
    flag = int(_one(gov, "SELECT extend_requested FROM liantiao_sessions WHERE id=?", (sid4,))["extend_requested"])
    assert abs(exp - (now + 1000 + 1800)) < 1.5 and flag == 0
    assert _one(gov, "SELECT state FROM liantiao_sessions WHERE id=?", (sid4,))["state"] == "awaiting_confirm"

    c = sqlite3.connect(gov)
    with c:
        c.execute("UPDATE liantiao_sessions SET recheck_requested=1 WHERE id=?", (sid4,))
    c.close()
    assert LT.sweep() is None
    assert int(_one(gov, "SELECT recheck_requested FROM liantiao_sessions WHERE id=?", (sid4,))["recheck_requested"]) == 0
    assert _one(gov, "SELECT state FROM liantiao_sessions WHERE id=?", (sid4,))["state"] == "awaiting_confirm"
    assert LT.close_session(actor, sid4)["ok"] is True

    opened5, code5 = _open(gov, actor)
    sid5 = opened5["id"]
    now = __import__("time").time()
    opened_at = now - (12 * 3600 - 600)
    c = sqlite3.connect(gov)
    with c:
        c.execute(
            "UPDATE liantiao_sessions SET opened_at=?, expires_at=?, extend_requested=1 WHERE id=?",
            (opened_at, now + 120, sid5),
        )
    c.close()
    assert LT.sweep() is None
    capped = float(_one(gov, "SELECT expires_at FROM liantiao_sessions WHERE id=?", (sid5,))["expires_at"])
    assert abs(capped - (opened_at + 12 * 3600)) < 1.5
    c = sqlite3.connect(gov)
    with c:
        c.execute("UPDATE liantiao_sessions SET extend_requested=1 WHERE id=?", (sid5,))
    c.close()
    assert LT.sweep() is None
    again = float(_one(gov, "SELECT expires_at, extend_requested FROM liantiao_sessions WHERE id=?", (sid5,))["expires_at"])
    assert abs(again - capped) < 1.5
    assert int(_one(gov, "SELECT extend_requested FROM liantiao_sessions WHERE id=?", (sid5,))["extend_requested"]) == 0

    _no_plain(gov, code, code2, code3, code4, code5)


def test_numbering_revision_and_session_minutes(tmp_path, monkeypatch):
    gov = _fresh(tmp_path)
    actor = _actor()
    _bind(gov, actor, _fake_grok(tmp_path), monkeypatch)
    G.set_policy(gov, "liantiao.session_minutes", "10")
    day = datetime.datetime.now().strftime("%Y%m%d")
    c = sqlite3.connect(gov)
    with c:
        c.execute(
            "INSERT INTO liantiao_sessions(id, state, opened_at, expires_at, revision) VALUES(?,?,?,?,1)",
            (f"LT-{day}-07", "closed", 1, 2),
        )
    c.close()
    opened, code = _open(gov, actor)
    assert opened["id"] == f"LT-{day}-08"
    row = _one(gov, "SELECT expires_at, opened_at, revision FROM liantiao_sessions WHERE id=?", (opened["id"],))
    assert abs(float(row["expires_at"]) - float(row["opened_at"]) - 600) < 2
    assert int(row["revision"]) >= 2
    with G.tx(gov) as tx:
        rev = int(tx.execute("SELECT revision FROM liantiao_sessions WHERE id=?", (opened["id"],)).fetchone()["revision"])
        assert LT._cas(tx, opened["id"], rev, {"close_reason": "甲"}) is True
        assert LT._cas(tx, opened["id"], rev, {"close_reason": "乙"}) is False
    saved = _one(gov, "SELECT close_reason, revision FROM liantiao_sessions WHERE id=?", (opened["id"],))
    assert saved["close_reason"] == "甲" and int(saved["revision"]) == rev + 1
    missing = LT.assert_dispatcher(actor, "LT-19990101-01")
    assert missing["reason"] == "会话编号不匹配"
    _no_plain(gov, code)


def test_second_coordination_keeps_the_first(tmp_path, monkeypatch):
    """已有进行中的会话时再新建协调流程，是另一个会话，不换码，也不返回 SESSION_BUSY。"""
    gov = _fresh(tmp_path)
    actor = _actor()
    _bind(gov, actor, _fake_grok(tmp_path), monkeypatch)
    sid, code = _release(gov, actor)
    again, fresh, _exp = LT.begin_coordination(gov)
    assert again != sid
    live = {row["id"] for row in _rows(gov, "SELECT id, state FROM liantiao_sessions WHERE state NOT IN ('closed','expired','stopped')")}
    assert live == {sid, again}
    assert _one(gov, "SELECT state FROM liantiao_sessions WHERE id=?", (sid,))["state"] == "active"
    newest = _one(gov, "SELECT session_id, used_at, used_by FROM liantiao_passcodes ORDER BY id DESC LIMIT 1")
    assert newest["session_id"] == again and newest["used_at"] is None and (newest["used_by"] or "") != "superseded"
    reasons = {row["reason"] for row in _rows(gov, "SELECT reason FROM liantiao_rejections")}
    assert "SESSION_BUSY" not in reasons
    _no_plain(gov, code, fresh)


def test_login_command_or_credential_file(tmp_path, monkeypatch):
    home = tmp_path / "grokhome"
    home.mkdir()
    monkeypatch.setattr(LT, "_grok_home", lambda: home)
    exe = _fake_grok(tmp_path)
    item, via = LT._check_login(str(exe))
    assert via == "credential_file" and item["ok"] is False
    assert "未读取" in item["reason"]
    marker = b"not-a-secret-marker"
    (home / "auth.json").write_bytes(marker)
    item, via = LT._check_login(str(exe))
    assert via == "credential_file" and item["ok"] is True
    assert "auth.json" in item["reason"] and "未读取" in item["reason"]
    assert marker.decode("ascii") not in item["reason"] and marker.decode("ascii") not in item["fix"]

    body = (
        "@echo off\r\n"
        "echo usage: grok\r\n"
        "echo   whoami   offline\r\n"
        "if \"%~1\"==\"whoami\" exit /b 0\r\n"
        "exit /b 0\r\n"
    )
    exe2 = tmp_path / "who.cmd"
    exe2.write_text(body, encoding="ascii")
    calls = {"n": 0}

    def hit():
        calls["n"] += 1
        return ""

    monkeypatch.setattr(LT, "_credential_hit", hit)
    item, via = LT._check_login(str(exe2))
    assert via == "command" and item["ok"] is True
    assert "whoami" in item["reason"] and "未记录输出" in item["reason"]
    assert calls["n"] == 0

    exe3 = tmp_path / "who-fail.cmd"
    exe3.write_text(
        "@echo off\r\necho usage: grok\r\necho   whoami   offline\r\nif \"%~1\"==\"whoami\" exit /b 1\r\nexit /b 0\r\n",
        encoding="ascii",
    )
    item, via = LT._check_login(str(exe3))
    assert via == "command" and item["ok"] is False and "未通过" in item["reason"]
    assert calls["n"] == 0


def test_sweep_none_without_db():
    LT.NS.clear()
    assert LT.sweep(lambda _m: None) is None
    assert LT.register(None, {}) == []
