"""联调 v3 冒烟：协调码绑定、接收探测、多参与方、派活失败隔离、代理解析。

只用临时库和假 grok。断言失败时不把协调码或探测编号写进错误信息。
"""
import json
import sqlite3
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RES = ROOT / "src" / "ZERO" / "Resources"
sys.path.insert(0, str(RES))

import zero_gov as G  # noqa: E402
import zero_liantiao as LT  # noqa: E402
import zero_ui as UI  # noqa: E402

FAKE = Path(__file__).resolve().parent / "fake_grok.cmd"
_MANUAL = "需要你自己去取结果，或者让 AI 来查"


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
    return {
        "type": "ai", "display": display, "key": key, "source": source,
        "client_name": display, "client_version": "t3",
    }


def _arm(gov: str, actor: dict, work: Path, monkeypatch):
    work.mkdir(parents=True, exist_ok=True)
    UI.NS.clear()
    UI.NS.update({"G": G, "GOV_DB": gov, "MODE": "full", "_actor": lambda: dict(actor)})
    LT.register(None, {
        "G": G, "GOV_DB": gov, "UI": UI, "MODE": "full", "log": lambda _m: None,
        "JOB_DIR": str(work / "jobs"), "WORKSPACE": str(work),
    })
    monkeypatch.setattr(
        LT, "_check_login",
        lambda _exe: (LT._item("grok_login", True, "判定方式：凭据文件存在（auth.json，未读取内容）", "", 1), "credential_file"),
    )
    G.set_policy(gov, "liantiao.enabled", "1")
    G.set_policy(gov, "liantiao.grok_exe", str(FAKE))
    G.set_policy(gov, "liantiao.workroot", str(work))
    G.set_policy(gov, "liantiao.session_minutes", "30")
    G.set_policy(gov, "ui.stop", "0")
    LT.set_executor_proxy(gov, "grok_build", "off", "")


def _no_plain(gov: str, *secrets: str):
    parts = []
    for sql in (
        "SELECT source, action, reason, detail FROM liantiao_rejections",
        "SELECT tool, action, detail FROM ui_actions",
        "SELECT report, fail_reason, fail_fix FROM liantiao_tasks",
        "SELECT callback_url, probe, decision FROM liantiao_parties",
    ):
        try:
            rows = _rows(gov, sql)
        except sqlite3.OperationalError:
            continue
        for row in rows:
            parts.extend("" if v is None else str(v) for v in row)
    text = "\n".join(parts)
    for secret in secrets:
        if secret and secret in text:
            raise AssertionError("库里出现了明文")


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
            box["type"] = str(body.get("type") or "")
            self.send_response(204)
            self.end_headers()

        def log_message(self, fmt, *args):
            return

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, box


def _shutdown(httpd):
    try:
        httpd.shutdown()
    except Exception:
        pass
    try:
        httpd.server_close()
    except Exception:
        pass


def _stop_runs():
    for run in list(LT._RUNS.values()):
        try:
            LT._kill_run(run)
        except Exception:
            pass
    LT._RUNS.clear()


def _bind_push(gov: str, actor: dict):
    httpd, box = _probe_box()
    try:
        sid, code, _exp = LT.begin_coordination(gov)
        url = f"http://127.0.0.1:{httpd.server_address[1]}/probe"
        opened = LT.bind_session(actor, code, url)
        assert opened.get("ok"), opened.get("code")
        assert opened["id"] == sid
        if opened.get("probe") != "push":
            assert box.get("nonce"), "回调没有收到探测编号"
            acked = LT.probe_ack(actor, sid, box["nonce"])
            assert acked.get("probe") == "push" and acked.get("released"), acked.get("code")
        party = _one(gov, "SELECT probe, released, nonce_hash FROM liantiao_parties WHERE dispatcher_key=?", (actor["key"],))
        assert party["probe"] == "push" and int(party["released"]) == 1
        assert not (party["nonce_hash"] or "")
        return sid, code
    finally:
        _shutdown(httpd)


def test_code_binds_once_and_plaintext_stays_out(tmp_path):
    gov = _fresh(tmp_path)
    actor = _actor()
    _arm(gov, actor, tmp_path / "work", _Dummy())
    httpd, box = _probe_box()
    try:
        sid, code, _exp = LT.begin_coordination(gov)
        url = f"http://127.0.0.1:{httpd.server_address[1]}/probe"
        opened = LT.bind_session(actor, code, url)
        assert opened.get("ok") and opened["id"] == sid
        if opened.get("probe") != "push":
            assert box.get("nonce"), "回调没有收到探测编号"
            assert LT.probe_ack(actor, sid, box["nonce"]).get("released")
        again = LT.bind_session(actor, code, url)
        assert again.get("ok") is False and again.get("code") == "PASSCODE_INVALID"
        row = _one(gov, "SELECT hash, session_id, used_at FROM liantiao_passcodes ORDER BY id DESC")
        assert row["session_id"] == sid and row["used_at"]
        assert row["hash"] != code
        _no_plain(gov, code, box.get("nonce") or "")
    finally:
        _shutdown(httpd)
        _stop_runs()


class _Dummy:
    """占位，让 _arm 的 monkeypatch 在不需要替换时也能调用。"""

    def setattr(self, *args, **kwargs):
        return None


def test_probe_push_can_dispatch(tmp_path, monkeypatch):
    gov = _fresh(tmp_path)
    actor = _actor()
    work = tmp_path / "work"
    _arm(gov, actor, work, monkeypatch)
    sid, code = _bind_push(gov, actor)
    try:
        got = LT.dispatch(actor, sid, "推送后派活", "做一件小事", str(work), "完成", "grok_build")
        assert got.get("ok") and got.get("id"), got.get("code")
        assert got.get("state") != "failed" or "不支持" not in (got.get("fail_reason") or "")
        _no_plain(gov, code)
    finally:
        _stop_runs()


def test_probe_manual_needs_confirm_and_audits(tmp_path, monkeypatch):
    gov = _fresh(tmp_path)
    actor = _actor()
    work = tmp_path / "work"
    _arm(gov, actor, work, monkeypatch)
    sid, code, _exp = LT.begin_coordination(gov)
    opened = LT.bind_session(actor, code, "http://127.0.0.1:1/no")
    assert opened.get("ok") and opened.get("probe") == "manual" and opened.get("released") is False
    assert _MANUAL in (opened.get("message") or "")
    blocked = LT.dispatch(actor, sid, "不该派出", "原文", str(work), "完成")
    assert blocked.get("ok") is False and blocked.get("code") == "NOT_RELEASED"
    assert blocked.get("reason") == _MANUAL
    assert _rows(gov, "SELECT id FROM liantiao_tasks WHERE title='不该派出'") == []

    assert LT.request_release(gov, sid, actor["key"], False) is True
    assert LT.sweep() is None
    refused = LT.dispatch(actor, sid, "拒绝后", "原文", str(work), "完成")
    assert refused.get("ok") is False and refused.get("code") == "RELEASE_REJECTED"
    reject_audit = _rows(gov, "SELECT ok, action FROM ui_actions WHERE action='reject'")
    assert any(int(r["ok"]) == 0 for r in reject_audit)

    assert LT.request_release(gov, sid, actor["key"], True) is True
    assert LT.sweep() is None
    party = _one(gov, "SELECT released, decision, probe FROM liantiao_parties WHERE dispatcher_key=?", (actor["key"],))
    assert int(party["released"]) == 1 and party["decision"] == "confirmed"
    confirm_audit = _rows(gov, "SELECT ok, action FROM ui_actions WHERE action='confirm'")
    assert any(int(r["ok"]) == 1 for r in confirm_audit)
    try:
        got = LT.dispatch(actor, sid, "确认后派活", "原文", str(work), "完成")
        assert got.get("ok") and got.get("id"), got.get("code")
        _no_plain(gov, code)
    finally:
        _stop_runs()


def test_two_parties_cannot_cross_read(tmp_path, monkeypatch):
    gov = _fresh(tmp_path)
    work = tmp_path / "work"
    owner = _actor("chat", "full|openai:a", "甲")
    other = _actor("conversation", "full|zero:b", "乙")
    _arm(gov, owner, work, monkeypatch)
    sid, code_a = _bind_push(gov, owner)
    issued = LT.issue_code(gov, sid)
    assert issued is not None
    code_b, _exp = issued
    UI.NS["_actor"] = lambda: dict(other)
    httpd, box = _probe_box()
    try:
        url = f"http://127.0.0.1:{httpd.server_address[1]}/probe"
        opened = LT.bind_session(other, code_b, url)
        assert opened.get("ok") and opened["id"] == sid
        if opened.get("probe") != "push":
            assert box.get("nonce"), "回调没有收到探测编号"
            acked = LT.probe_ack(other, sid, box["nonce"])
            assert acked.get("probe") == "push" and acked.get("released"), acked.get("code")
        assert len(_rows(gov, "SELECT id FROM liantiao_sessions")) == 1
        superseded = _rows(gov, "SELECT id FROM liantiao_passcodes WHERE used_by='superseded'")
        assert superseded == []
        first = LT.dispatch(owner, sid, "甲的任务", "甲来做", str(work), "完成")
        second = LT.dispatch(other, sid, "乙的任务", "乙来做", str(work), "完成")
        assert first.get("ok") and second.get("ok")
        assert first["id"] != second["id"]
        own = LT.get_result(owner, sid, first["id"])
        assert own.get("ok") and own.get("id") == first["id"]
        crossed = LT.get_result(other, sid, first["id"])
        assert crossed.get("ok") is False and crossed.get("reason") == "非本任务派单方"
        stranger = _actor("chat", "full|openai:c", "丙")
        outside = LT.get_result(stranger, sid, first["id"])
        assert outside.get("ok") is False and outside.get("reason") == "非本会话派单方"
        _no_plain(gov, code_a, code_b)
    finally:
        _shutdown(httpd)
        _stop_runs()


def _git_repo(path: Path) -> None:
    flags = 0x08000000
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main", str(path)], check=True, capture_output=True, creationflags=flags)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "v3@example.com"], check=True, capture_output=True, creationflags=flags)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "v3"], check=True, capture_output=True, creationflags=flags)
    (path / "README.md").write_text("v3\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(path), "add", "README.md"], check=True, capture_output=True, creationflags=flags)
    subprocess.run(["git", "-C", str(path), "commit", "-m", "init"], check=True, capture_output=True, creationflags=flags)


def test_bad_executor_fails_one_task_only(tmp_path, monkeypatch):
    gov = _fresh(tmp_path)
    actor = _actor()
    work = tmp_path / "work"
    _arm(gov, actor, work, monkeypatch)
    _git_repo(work)
    monkeypatch.setenv("LIANTIAO_FAKE_MODE", "ok")
    monkeypatch.setenv("LIANTIAO_FAKE_SLEEP", "8")
    sid, code = _bind_push(gov, actor)
    try:
        good = LT.dispatch(actor, sid, "正常任务", "用 Grok Build", str(work), "完成", "Grok Build")
        bad = LT.dispatch(actor, sid, "不支持的执行方", "用别的", str(work), "完成", "codex")
        assert good.get("ok") and good.get("id")
        assert bad.get("ok") and bad.get("state") == "failed"
        assert "Grok Build" in (bad.get("fail_reason") or "")
        assert "不支持" in (bad.get("fail_reason") or "")
        assert bad.get("fail_fix")
        good_row = _one(gov, "SELECT state, fail_reason FROM liantiao_tasks WHERE id=?", (good["id"],))
        assert good_row["state"] in ("queued", "running")
        assert "不支持" not in (good_row["fail_reason"] or "")
        _no_plain(gov, code)
    finally:
        _stop_runs()


def test_proxy_system_env_and_direct(monkeypatch, tmp_path):
    gov = _fresh(tmp_path)
    assert LT.parse_proxy_server("http=127.0.0.1:1;https=10.0.0.2:2") == "http://10.0.0.2:2"
    assert LT.parse_proxy_server("127.0.0.1:9") == "http://127.0.0.1:9"

    class _Key:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class _Reg:
        HKEY_CURRENT_USER = 1
        enable = 0
        server = ""

        @staticmethod
        def OpenKey(root, path):
            return _Key()

        @staticmethod
        def QueryValueEx(key, name):
            if name == "ProxyEnable":
                return _Reg.enable, 4
            return _Reg.server, 1

    monkeypatch.setattr(LT, "winreg", _Reg)
    _Reg.enable = 0
    _Reg.server = "127.0.0.1:9"
    assert LT.read_system_proxy() == ""
    _Reg.enable = 1
    _Reg.server = "http=127.0.0.1:1;https=10.0.0.2:2"
    assert LT.read_system_proxy() == "http://10.0.0.2:2"

    for key in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy"):
        monkeypatch.delenv(key, raising=False)
    LT.set_executor_proxy(gov, "grok_build", "system", "")
    monkeypatch.setattr(LT, "read_system_proxy", lambda: "http://127.0.0.1:9")
    assert LT.resolve_proxy(gov, "grok_build") == "http://127.0.0.1:9"

    monkeypatch.setattr(LT, "read_system_proxy", lambda: "")
    monkeypatch.setenv("HTTPS_PROXY", "http://10.0.0.8:8")
    assert LT.resolve_proxy(gov, "grok_build") == "http://10.0.0.8:8"

    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    monkeypatch.delenv("HTTP_PROXY", raising=False)
    monkeypatch.delenv("https_proxy", raising=False)
    monkeypatch.delenv("http_proxy", raising=False)
    assert LT.resolve_proxy(gov, "grok_build") == ""

    LT.set_executor_proxy(gov, "grok_build", "off", "")
    monkeypatch.setenv("HTTPS_PROXY", "http://10.0.0.8:8")
    assert LT.resolve_proxy(gov, "grok_build") == ""

    LT.set_executor_proxy(gov, "other", "custom", "10.1.1.1:9")
    assert LT.resolve_proxy(gov, "other") == "http://10.1.1.1:9"
    assert LT.executor_proxy(gov, "missing-tool")["proxy_mode"] == "system"


def _queue(gov: str, sid: str, tid: str, key: str) -> None:
    with G.tx(gov) as c:
        c.execute(
            "INSERT INTO liantiao_tasks(id, session_id, title, prompt, workdir, state, is_selfcheck,"
            " dispatcher_key, executor, created_at) VALUES(?,?,?,?,?,'queued',0,?,?,?)",
            (tid, sid, "待中断", "原文", "C:\\work", key, "grok_build", 1.0),
        )


def test_v3c_two_sessions_coexist(tmp_path, monkeypatch):
    gov = _fresh(tmp_path)
    work = tmp_path / "work"
    first = _actor("chat", "full|openai:a", "甲")
    second = _actor("conversation", "full|zero:b", "乙")
    _arm(gov, first, work, monkeypatch)
    sid_a, code_a = _bind_push(gov, first)
    sid_b, code_b = _bind_push(gov, second)
    try:
        assert sid_a != sid_b
        states = {row["id"]: row["state"] for row in _rows(gov, "SELECT id, state FROM liantiao_sessions")}
        assert states[sid_a] == "active" and states[sid_b] == "active"
        codes = _rows(gov, "SELECT session_id, used_by, used_at FROM liantiao_passcodes")
        by_session = {row["session_id"]: row for row in codes}
        assert sid_a in by_session and sid_b in by_session
        assert (by_session[sid_a]["used_by"] or "") != "superseded"
        assert (by_session[sid_b]["used_by"] or "") != "superseded"
        assert by_session[sid_a]["used_at"] and by_session[sid_b]["used_at"]
        reasons = {row["reason"] for row in _rows(gov, "SELECT reason FROM liantiao_rejections")}
        assert "SESSION_BUSY" not in reasons
        _no_plain(gov, code_a, code_b)
    finally:
        _stop_runs()


def test_v3c_tasks_do_not_cross_sessions(tmp_path, monkeypatch):
    gov = _fresh(tmp_path)
    work = tmp_path / "work"
    first = _actor("chat", "full|openai:a", "甲")
    second = _actor("conversation", "full|zero:b", "乙")
    _arm(gov, first, work, monkeypatch)
    sid_a, code_a = _bind_push(gov, first)
    sid_b, code_b = _bind_push(gov, second)
    try:
        task_a = LT.dispatch(first, sid_a, "甲的任务", "甲来做", str(work), "完成")
        task_b = LT.dispatch(second, sid_b, "乙的任务", "乙来做", str(work), "完成")
        assert task_a.get("ok") and task_a.get("id"), task_a.get("code")
        assert task_b.get("ok") and task_b.get("id"), task_b.get("code")
        listed = LT.get_status(second, sid_b)
        assert listed.get("ok")
        ids = [item["id"] for item in listed.get("tasks") or []]
        assert task_b["id"] in ids and task_a["id"] not in ids
        hidden = LT.get_status(second, sid_a)
        assert hidden.get("ok") is False and hidden.get("reason") == "非本会话派单方"
        stolen = LT.get_result(second, sid_a, task_a["id"])
        assert stolen.get("ok") is False
        moved = LT.get_result(second, sid_b, task_a["id"])
        assert moved.get("ok") is False and moved.get("reason") == "会话编号不匹配"
        denied = LT.dispatch(second, sid_a, "串到甲", "不行", str(work), "完成")
        assert denied.get("ok") is False and denied.get("reason") == "非本会话派单方"
        _no_plain(gov, code_a, code_b)
    finally:
        _stop_runs()


def test_v3c_close_permission(tmp_path, monkeypatch):
    gov = _fresh(tmp_path)
    work = tmp_path / "work"
    first = _actor("chat", "full|openai:a", "甲")
    second = _actor("conversation", "full|zero:b", "乙")
    executor = {
        "type": "executor", "display": "执行方", "key": "full|exec:1",
        "source": "executor", "client_name": "执行方", "client_version": "t3",
    }
    unbound = _actor("chat", "full|openai:c", "丙")
    _arm(gov, first, work, monkeypatch)
    sid_a, code_a = _bind_push(gov, first)
    sid_b, code_b = _bind_push(gov, second)
    _queue(gov, sid_b, "T-9002", second["key"])
    try:
        for actor, code, reason in (
            (second, "CLOSE_OTHER_SESSION", "其他会话的参与方不能关闭本会话"),
            (executor, "CLOSE_EXECUTOR", "执行方不能关闭会话"),
            (unbound, "CLOSE_UNBOUND", "未绑定的调用方不能关闭会话"),
        ):
            denied = LT.close_session(actor, sid_a)
            assert denied.get("ok") is False and denied.get("code") == code, denied.get("code")
            assert denied.get("reason") == reason
        rows = _rows(
            gov,
            "SELECT reason, detail FROM liantiao_rejections WHERE action='close_session'",
        )
        found = {row["reason"] for row in rows}
        assert "其他会话的参与方不能关闭本会话" in found
        assert "执行方不能关闭会话" in found
        assert "未绑定的调用方不能关闭会话" in found
        assert all(row["detail"] == sid_a for row in rows)
        assert _one(gov, "SELECT state FROM liantiao_sessions WHERE id=?", (sid_a,))["state"] == "active"
        assert _one(gov, "SELECT state FROM liantiao_tasks WHERE id='T-9002'")["state"] == "queued"
        closed = LT.close_session(first, sid_a)
        assert closed.get("ok") is True and closed.get("state") == "closed"
        assert _one(gov, "SELECT state FROM liantiao_sessions WHERE id=?", (sid_a,))["state"] == "closed"
        assert _one(gov, "SELECT state FROM liantiao_sessions WHERE id=?", (sid_b,))["state"] == "active"
        assert _one(gov, "SELECT state FROM liantiao_tasks WHERE id='T-9002'")["state"] == "queued"
        _no_plain(gov, code_a, code_b)
    finally:
        _stop_runs()


def test_v3c_stop_and_switch_end_all(tmp_path, monkeypatch):
    gov = _fresh(tmp_path)
    work = tmp_path / "work"
    first = _actor("chat", "full|openai:a", "甲")
    second = _actor("conversation", "full|zero:b", "乙")
    _arm(gov, first, work, monkeypatch)
    sid_a, code_a = _bind_push(gov, first)
    sid_b, code_b = _bind_push(gov, second)
    _queue(gov, sid_a, "T-9101", first["key"])
    _queue(gov, sid_b, "T-9102", second["key"])
    try:
        G.set_policy(gov, "ui.stop", "1")
        assert LT.sweep() is None
        stopped = {
            row["id"]: row["close_reason"]
            for row in _rows(gov, "SELECT id, state, close_reason FROM liantiao_sessions WHERE state='stopped'")
        }
        assert stopped.get(sid_a) == "紧急停止" and stopped.get(sid_b) == "紧急停止"
        tasks = {row["id"]: row["state"] for row in _rows(gov, "SELECT id, state FROM liantiao_tasks")}
        assert tasks["T-9101"] == "interrupted" and tasks["T-9102"] == "interrupted"

        G.set_policy(gov, "ui.stop", "0")
        G.set_policy(gov, "liantiao.enabled", "1")
        third = _actor("chat", "full|openai:c", "丙")
        fourth = _actor("conversation", "full|zero:d", "丁")
        sid_c, code_c = _bind_push(gov, third)
        sid_d, code_d = _bind_push(gov, fourth)
        _queue(gov, sid_c, "T-9103", third["key"])
        _queue(gov, sid_d, "T-9104", fourth["key"])
        G.set_policy(gov, "liantiao.enabled", "0")
        assert LT.sweep() is None
        closed = {
            row["id"]: row["close_reason"]
            for row in _rows(gov, "SELECT id, state, close_reason FROM liantiao_sessions WHERE id IN (?,?)", (sid_c, sid_d))
        }
        assert closed[sid_c] == "联调已关闭" and closed[sid_d] == "联调已关闭"
        assert _one(gov, "SELECT state FROM liantiao_sessions WHERE id=?", (sid_a,))["state"] == "stopped"
        assert _one(gov, "SELECT state FROM liantiao_sessions WHERE id=?", (sid_b,))["state"] == "stopped"
        later = {row["id"]: row["state"] for row in _rows(gov, "SELECT id, state FROM liantiao_tasks WHERE id IN ('T-9103','T-9104')")}
        assert later["T-9103"] == "interrupted" and later["T-9104"] == "interrupted"
        _no_plain(gov, code_a, code_b, code_c, code_d)
    finally:
        _stop_runs()
