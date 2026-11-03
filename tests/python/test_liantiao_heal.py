"""联调自愈：MCP 门禁、结果信封、长任务、计划依赖、订阅提醒。

不连生产库，不改用户的 grok 配置，不按进程名结束 grok。
"""
import json
import os
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
RES = ROOT / "src" / "ZERO" / "Resources"
import sys

sys.path.insert(0, str(RES))

import zero_events as ZE  # noqa: E402
import zero_gov as G  # noqa: E402
import zero_liantiao as LT  # noqa: E402


@pytest.fixture(autouse=True)
def _reset():
    LT._END_HOOKS.clear()
    LT._HALT.clear()
    LT._GOV.clear()
    LT._RUNS.clear()
    LT._reset_mcp_cache()
    yield
    LT._END_HOOKS.clear()
    LT._HALT.clear()
    LT._GOV.clear()
    LT._RUNS.clear()
    LT.NS.clear()
    LT._reset_mcp_cache()


def _fresh(tmp_path: Path) -> str:
    path = tmp_path / "governance.db"
    G.migrate(str(path), "governance")
    return str(path)


def _exec(path: str, sql: str, args=()):
    c = sqlite3.connect(path)
    try:
        c.execute(sql, args)
        c.commit()
    finally:
        c.close()


def _one(path: str, sql: str, args=()):
    c = sqlite3.connect(path)
    c.row_factory = sqlite3.Row
    try:
        row = c.execute(sql, args).fetchone()
    finally:
        c.close()
    assert row is not None, sql
    return row


def _actor(key="full|openai:heal", source="chat"):
    return {"type": "ai", "display": "派单方", "key": key, "source": source}


def _bind_ns(gov: str, actor: dict, work: Path, job: Path | None = None):
    work.mkdir(parents=True, exist_ok=True)
    ns = {"G": G, "GOV_DB": gov, "MODE": "full", "log": lambda _m: None, "WORKSPACE": str(work)}
    if job is not None:
        job.mkdir(parents=True, exist_ok=True)
        ns["JOB_DIR"] = str(job)
    LT.register(None, ns)
    LT.NS["_actor"] = lambda: dict(actor)
    G.set_policy(gov, "liantiao.enabled", "1")
    G.set_policy(gov, "liantiao.workroot", str(work))
    G.set_policy(gov, "ui.stop", "0")


def _session(gov: str, sid: str, key: str, state="active", reason="", expires=None):
    now = time.time()
    _exec(
        gov,
        "INSERT INTO liantiao_sessions(id, state, dispatcher_key, dispatcher, opened_at, expires_at, close_reason, closed_at)"
        " VALUES(?,?,?,?,?,?,?,?)",
        (sid, state, key, "grok_bot", now, expires if expires is not None else now + 3600,
         reason, now if state in ("closed", "expired", "stopped") else None),
    )
    _exec(
        gov,
        "INSERT INTO liantiao_parties(session_id, dispatcher_key, released, decision, probe, created_at, updated_at)"
        " VALUES(?,?,1,'confirmed','push',?,?)",
        (sid, key, now, now),
    )


def _task(gov: str, tid: str, sid: str, key: str, state: str, **extra):
    now = time.time()
    _exec(
        gov,
        "INSERT INTO liantiao_tasks(id, session_id, title, prompt, workdir, state, is_selfcheck, dispatcher_key,"
        " executor, status, report, progress_json, created_at, started_at, revision)"
        " VALUES(?,?,?,?,?,?,0,?,?,?,?,?,?,?,1)",
        (tid, sid, extra.get("title") or "标题", extra.get("prompt") or "去做",
         extra.get("workdir") or "", state, key, "grok_build", extra.get("status") or "",
         extra.get("report") or "", "[]", now - 30, now - 20),
    )
    sets = []
    args = []
    for col in ("submit_nonce", "plan_id", "depends_json", "report_code", "fail_reason"):
        if col in extra:
            sets.append(f"{col}=?")
            args.append(extra[col])
    for col in ("continue_after_session", "max_runtime_sec", "pid"):
        if col in extra:
            sets.append(f"{col}=?")
            args.append(extra[col])
    if "started_at" in extra:
        sets.append("started_at=?")
        args.append(extra["started_at"])
    if sets:
        args.append(tid)
        _exec(gov, "UPDATE liantiao_tasks SET " + ", ".join(sets) + " WHERE id=?", tuple(args))


def test_repair_zero_url_keeps_other_servers():
    original = "\n".join([
        "[cli]",
        "auto_update = true",
        "",
        "[mcp_servers.other]",
        'url = "https://example.invalid/keep"',
        "enabled = true",
        "",
        "[mcp_servers.zero]",
        'url = "https://dead.trycloudflare.com/old-token/mcp"',
        "enabled = true",
        "",
        "[models]",
        'default = "grok"',
        "",
    ])
    updated, changed = LT.repair_zero_config_text(original, "http://127.0.0.1:9/current-token/mcp")
    assert changed
    assert '[mcp_servers.other]' in updated
    assert "https://example.invalid/keep" in updated
    assert "dead.trycloudflare.com" not in updated
    assert 'url = "http://127.0.0.1:9/current-token/mcp"' in updated
    assert 'default = "grok"' in updated
    again, changed2 = LT.repair_zero_config_text(updated, "http://127.0.0.1:9/current-token/mcp")
    assert changed2 is False and again == updated


def test_mcp_probe_requires_progress_and_submit(monkeypatch):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b""
            body = json.loads(raw.decode("utf-8") or "{}")
            method = body.get("method")
            if method == "tools/list":
                payload = {"jsonrpc": "2.0", "id": body.get("id"), "result": {"tools": [
                    {"name": "liantiao_progress"}, {"name": "liantiao_submit"},
                ]}}
            else:
                payload = {"jsonrpc": "2.0", "id": body.get("id"), "result": {"protocolVersion": "2025-03-26"}}
            data = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, fmt, *args):
            return

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    port = httpd.server_address[1]
    monkeypatch.setenv("MCP_PORT", str(port))
    monkeypatch.setenv("MCP_TOKEN", "probe-token")
    try:
        ok, why, _fix, progress, submit = LT._mcp_probe("")
        assert ok and why == ""
        assert progress == LT._QUAL_PROGRESS and submit == LT._QUAL_SUBMIT
        LT._reset_mcp_cache()

        def missing(_url, _payload, _headers):
            return 200, {}, json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"tools": [{"name": "other"}]}}).encode()

        monkeypatch.setattr(LT, "_mcp_post", missing)
        ok2, why2, _fix2, _p, _s = LT._mcp_probe("")
        assert ok2 is False and why2 == "EXECUTOR_MCP_TOOLS_MISSING"
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_fake_executor_skips_mcp_gate(tmp_path, monkeypatch):
    gov = _fresh(tmp_path)
    actor = _actor()
    work = tmp_path / "work"
    _bind_ns(gov, actor, work)
    _session(gov, "LT-H", actor["key"])
    exe = tmp_path / "fake_grok.cmd"
    exe.write_text("@echo off\n", encoding="utf-8")
    G.set_policy(gov, "liantiao.grok_exe", str(exe))
    LT.set_executor_proxy(gov, "grok_build", "off", "")
    monkeypatch.setenv("MCP_PORT", "9")
    monkeypatch.setenv("MCP_TOKEN", "not-sent")
    monkeypatch.setattr(LT, "_check_login", lambda _exe: ({"ok": True, "reason": "", "fix": ""}, "file"))
    called = {"n": 0}

    def boom(*_a, **_k):
        called["n"] += 1
        raise AssertionError("假执行方不应握手")

    monkeypatch.setattr(LT, "_mcp_probe", boom)
    ok, why, _fix = LT._executor_ready(gov, "grok_build")
    assert ok and why == "" and called["n"] == 0


def test_real_mcp_gap_uses_local_report_bridge(tmp_path, monkeypatch):
    gov = _fresh(tmp_path)
    actor = _actor()
    work = tmp_path / "work"
    _bind_ns(gov, actor, work)
    _session(gov, "LT-H", actor["key"])
    exe = tmp_path / "grok.exe"
    exe.write_bytes(b"")
    G.set_policy(gov, "liantiao.grok_exe", str(exe))
    LT.set_executor_proxy(gov, "grok_build", "off", "")
    monkeypatch.setenv("MCP_PORT", "9")
    monkeypatch.setenv("MCP_TOKEN", "blocked-token")
    monkeypatch.setattr(LT, "_check_login", lambda _exe: ({"ok": True, "reason": "", "fix": ""}, "file"))
    monkeypatch.setattr(LT, "_mcp_probe", lambda _gov="": (False, "EXECUTOR_MCP_TOOLS_MISSING", "看工具列表", "", ""))
    monkeypatch.setattr(LT, "_launch_locked", lambda *_a, **_kw: None)
    got = LT.dispatch(actor, "LT-H", "被挡住", "不要启动", str(work), "无")
    assert got["ok"] and got["state"] == "queued"
    assert got["fail_reason"] == ""
    row = _one(gov, "SELECT state FROM liantiao_tasks WHERE id=?", (got["id"],))
    assert row["state"] == "queued"


def test_wait_fields_do_not_change_old_task(tmp_path):
    gov = _fresh(tmp_path)
    actor = _actor()
    work = tmp_path / "work"
    _bind_ns(gov, actor, work)
    _session(gov, "LT-W", actor["key"])
    started = time.time() - 200
    _task(gov, "T-W", "LT-W", actor["key"], "running", started_at=started)
    for _ in range(2):
        body = json.loads(LT.liantiao_wait("LT-W", "T-W", 0))
        assert body["ready"] is False and body["timed_out"] is True
        assert body["state"] == "running"
        assert body["message"] == "等待超时，任务尚未结束"
        assert body["next_actions"]
        assert body["progress_cursor"] == 0
        assert body["next_poll_after"] == 2
    row = _one(gov, "SELECT state, started_at FROM liantiao_tasks WHERE id='T-W'")
    assert row["state"] == "running"
    assert abs(row["started_at"] - started) < 1


def test_envelope_fallback_and_mcp_wins(tmp_path):
    gov = _fresh(tmp_path)
    actor = _actor()
    work = tmp_path / "work"
    job = tmp_path / "jobs"
    _bind_ns(gov, actor, work, job)
    _session(gov, "LT-E", actor["key"])
    _task(gov, "T-E", "LT-E", actor["key"], "running", submit_nonce="nonce-e")
    _exec(gov, "UPDATE liantiao_tasks SET finished_at=NULL WHERE id='T-E'")
    report = "信封里的结果"
    LT.write_result_envelope(job / "liantiao" / "results", {
        "session_id": "LT-E", "task_id": "T-E", "status": "DONE", "report": report,
        "changed_files": ["a.txt"], "checksum": __import__("hashlib").sha256(report.encode()).hexdigest(),
        "completed_at": time.time(), "nonce": "nonce-e",
    })
    LT._finalize("T-E", 0)
    row = _one(gov, "SELECT state, report, status, acceptance_status, report_code FROM liantiao_tasks WHERE id='T-E'")
    assert row["state"] == "done" and row["status"] == "DONE" and row["report"] == report
    assert row["acceptance_status"] == "PENDING"

    _task(gov, "T-M", "LT-E", actor["key"], "running", status="DONE", report="MCP 已记下", submit_nonce="nonce-m")
    _exec(gov, "UPDATE liantiao_tasks SET finished_at=NULL WHERE id='T-M'")
    LT.write_result_envelope(job / "liantiao" / "results", {
        "session_id": "LT-E", "task_id": "T-M", "status": "FAILED", "report": "信封不该覆盖",
        "changed_files": [], "checksum": "", "completed_at": time.time(), "nonce": "nonce-m",
    })
    LT._finalize("T-M", 0)
    win = _one(gov, "SELECT state, report, status, acceptance_status FROM liantiao_tasks WHERE id='T-M'")
    assert win["state"] == "done" and win["report"] == "MCP 已记下" and win["status"] == "DONE"
    assert win["acceptance_status"] == "PENDING"

    _task(gov, "T-Z", "LT-E", actor["key"], "running", submit_nonce="nonce-z")
    _exec(gov, "UPDATE liantiao_tasks SET finished_at=NULL WHERE id='T-Z'")
    LT._finalize("T-Z", 0)
    missing = _one(gov, "SELECT state, fail_reason, report_code FROM liantiao_tasks WHERE id='T-Z'")
    assert missing["state"] == "failed"
    assert "未交回结果" in (missing["fail_reason"] or "")
    assert missing["report_code"] == "REPORT_CHANNEL_FAILED"


def test_nonce_and_idempotent_submit(tmp_path):
    gov = _fresh(tmp_path)
    actor = _actor()
    work = tmp_path / "work"
    _bind_ns(gov, actor, work)
    _session(gov, "LT-N", actor["key"])
    _task(gov, "T-N", "LT-N", actor["key"], "running", submit_nonce="secret-nonce")
    stranger = _actor(key="full|other")
    denied = LT.submit_result(stranger, "LT-N", "T-N", "不行", [], "DONE", "")
    assert denied["ok"] is False and denied["code"] == "EXECUTOR_UNBOUND"
    by_nonce = LT.submit_result(stranger, "LT-N", "T-N", "可以", ["f.txt"], "DONE", "secret-nonce")
    assert by_nonce["ok"] and by_nonce["status"] == "DONE"
    again = LT.submit_result(actor, "LT-N", "T-N", "再写一次", [], "DONE", "")
    assert again["ok"] and again["detail"] == "idempotent"
    clash = LT.submit_result(actor, "LT-N", "T-N", "改口", [], "FAILED", "")
    assert clash["ok"] is False and clash["code"] == "SUBMIT_CONFLICT"
    row = _one(gov, "SELECT report, status, acceptance_status FROM liantiao_tasks WHERE id='T-N'")
    assert row["report"] == "可以" and row["status"] == "DONE" and row["acceptance_status"] == "PENDING"


def test_expiry_keeps_continue_and_stop_does_not(tmp_path):
    gov = _fresh(tmp_path)
    actor = _actor()
    work = tmp_path / "work"
    _bind_ns(gov, actor, work)
    _session(gov, "LT-X", actor["key"], state="expired", reason="会话到期", expires=time.time() - 5)
    _task(gov, "T-KEEP", "LT-X", actor["key"], "running", continue_after_session=1)
    _task(gov, "T-STOP", "LT-X", actor["key"], "queued", continue_after_session=0)
    LT.on_session_end("LT-X")
    keep = _one(gov, "SELECT state FROM liantiao_tasks WHERE id='T-KEEP'")
    stop = _one(gov, "SELECT state FROM liantiao_tasks WHERE id='T-STOP'")
    assert keep["state"] == "running"
    assert stop["state"] == "interrupted"
    LT._interrupt_session("LT-X", "紧急停止")
    stopped = _one(gov, "SELECT state, cancel_requested FROM liantiao_tasks WHERE id='T-KEEP'")
    assert stopped["state"] == "interrupted" and int(stopped["cancel_requested"] or 0) == 1
    new = LT.dispatch(actor, "LT-X", "到期后", "不能再派", str(work), "无")
    assert new["ok"] is False and new["code"] in ("SESSION_EXPIRED", "SESSION_CLOSED")


def test_orphan_reconcile_does_not_relaunch(tmp_path):
    gov = _fresh(tmp_path)
    actor = _actor()
    work = tmp_path / "work"
    job = tmp_path / "jobs"
    _bind_ns(gov, actor, work, job)
    _session(gov, "LT-O", actor["key"])
    _task(gov, "T-O", "LT-O", actor["key"], "running", pid=2_000_000_001, submit_nonce="n-o")
    LT._recover_orphans(gov)
    orphan = _one(gov, "SELECT state, fail_reason, report_code FROM liantiao_tasks WHERE id='T-O'")
    assert orphan["state"] == "interrupted"
    assert "进程已不在，任务中断" in (orphan["fail_reason"] or "")
    assert "NEEDS_RECONCILIATION" in (orphan["fail_reason"] or "")
    assert orphan["report_code"] == "NEEDS_RECONCILIATION"

    _task(gov, "T-R", "LT-O", actor["key"], "running", pid=2_000_000_002, submit_nonce="n-r")
    LT.write_result_envelope(job / "liantiao" / "results", {
        "session_id": "LT-O", "task_id": "T-R", "status": "DONE", "report": "恢复",
        "changed_files": ["b.txt"], "checksum": "", "completed_at": time.time(), "nonce": "n-r",
    })
    LT._recover_orphans(gov)
    restored = _one(gov, "SELECT state, report, acceptance_status FROM liantiao_tasks WHERE id='T-R'")
    assert restored["state"] == "done" and restored["report"] == "恢复"
    assert restored["acceptance_status"] == "PENDING"


def test_silence_is_not_stuck_but_max_runtime_stops(tmp_path):
    gov = _fresh(tmp_path)
    actor = _actor()
    work = tmp_path / "work"
    _bind_ns(gov, actor, work)
    _session(gov, "LT-S", actor["key"])
    _task(gov, "T-Q", "LT-S", actor["key"], "running", pid=os.getpid(), max_runtime_sec=0, started_at=time.time() - 3600)
    _exec(gov, "UPDATE liantiao_tasks SET last_progress_at=? WHERE id='T-Q'", (time.time() - 3600,))
    LT._enforce_runtime(gov)
    quiet = _one(gov, "SELECT state FROM liantiao_tasks WHERE id='T-Q'")
    assert quiet["state"] == "running"
    _task(gov, "T-L", "LT-S", actor["key"], "running", pid=0, max_runtime_sec=30, started_at=time.time() - 120)
    LT._enforce_runtime(gov)
    limited = _one(gov, "SELECT state, fail_reason, report_code FROM liantiao_tasks WHERE id='T-L'")
    assert limited["state"] == "failed"
    assert "超过最长运行时间" in (limited["fail_reason"] or "")
    assert limited["report_code"] == "EXECUTION_FAILED"


def test_plan_dependencies_and_restart_read(tmp_path, monkeypatch):
    gov = _fresh(tmp_path)
    actor = _actor()
    work = tmp_path / "work"
    _bind_ns(gov, actor, work)
    _session(gov, "LT-P", actor["key"])
    launched = []

    def fake_launch(tid, force=False):
        row = LT._fetch(gov, tid)
        if not row or row["state"] != "queued":
            return
        if not force and not LT._depends_met(gov, row):
            return
        launched.append(tid)
        _exec(gov, "UPDATE liantiao_tasks SET state='running', started_at=? WHERE id=? AND state='queued'", (time.time(), tid))

    monkeypatch.setattr(LT, "_executor_ready", lambda *_a, **_k: (True, "", ""))
    monkeypatch.setattr(LT, "_launch_locked", fake_launch)
    got = LT.plan_create(actor, "LT-P", "三步", "按顺序做", [
        {"title": "写文件", "prompt": "写 A", "acceptance": "有文件", "depends": []},
        {"title": "检查", "prompt": "查 A", "acceptance": "查过", "depends": [0]},
        {"title": "总结", "prompt": "总结", "acceptance": "有总结", "depends": [1]},
    ], "三步都通过", str(work))
    assert got["ok"], got
    ids = got["task_ids"]
    assert launched == [ids[0]]
    early = LT.dispatch(actor, "LT-P", "提前的检查", "不该跑", str(work), "无", depends=ids[0])
    assert early["ok"] is False and early["code"] == "DEPENDS_NOT_PASSED"
    assert _one(gov, "SELECT COUNT(*) AS n FROM liantiao_tasks WHERE session_id='LT-P'")["n"] == 3
    held = LT.dispatch_next(actor, "LT-P", got["plan_id"])
    assert held["state"] == "RUNNING" and held["task_id"] == ids[0]

    def finish(tid):
        _exec(gov, "UPDATE liantiao_tasks SET state='done', status='DONE', finished_at=? WHERE id=?", (time.time(), tid))
        reviewed = LT.review_result(actor, "LT-P", tid, "PASSED", "通过")
        assert reviewed["ok"] and reviewed["acceptance_status"] == "PASSED"

    finish(ids[0])
    nxt = LT.dispatch_next(actor, "LT-P", got["plan_id"])
    assert nxt["task_id"] == ids[1]
    finish(ids[1])
    nxt = LT.dispatch_next(actor, "LT-P", got["plan_id"])
    assert nxt["task_id"] == ids[2]
    finish(ids[2])
    status = LT.plan_status(actor, "LT-P", got["plan_id"])
    assert status["ok"] and status["plans"][0]["state"] == "COMPLETED"
    assert [step["acceptance_status"] for step in status["plans"][0]["steps"]] == ["PASSED", "PASSED", "PASSED"]
    LT.NS.clear()
    _bind_ns(gov, actor, work)
    again = LT.plan_status(actor, "LT-P", got["plan_id"])
    assert again["plans"][0]["state"] == "COMPLETED"
    assert again["plans"][0]["plan_id"] == got["plan_id"]


def test_renewal_warning_has_no_secret(tmp_path):
    gov = _fresh(tmp_path)
    secret = "whsec_should-not-leak"
    now = time.time()
    _exec(
        gov,
        "INSERT INTO mcp_event_subscriptions(id, principal, session_id, task_id, event_name, filters_json,"
        " callback_url, secret, refresh_before, state, created_at, updated_at)"
        " VALUES('sub-h','full|a','LT-Z','',?,?,?,?,?,'active',?,?)",
        ("task.completed", "{}", "https://example.invalid/hook", secret, now + 30, now, now),
    )
    warning = ZE.renewal_warnings(gov, "LT-Z", 300)
    blob = json.dumps(warning, ensure_ascii=False)
    assert warning and warning[0]["warn"] == "订阅即将到期，请重新订阅"
    assert secret not in blob and "example.invalid" not in blob
    label = ZE.delivery_label(gov, "missing")
    assert label == "未投递"


def test_prompt_keeps_bare_names_and_qualified_names():
    text = LT._prompt_text("T-9", "LT-A", "标题", "去做", "要能跑", "nonce-1")
    assert "liantiao_progress" in text and "liantiao_submit" in text
    assert "zero__liantiao_progress" in text and "zero__liantiao_submit" in text
    assert "session_id=LT-A" in text and "task_id=T-9" in text
    assert "DONE、FAILED 或 BLOCKED" in text
    assert "不要关闭会话" in text and "不要新建或猜测协调码" in text
    assert "task_nonce=nonce-1" in text
    assert "验收通过" in text
