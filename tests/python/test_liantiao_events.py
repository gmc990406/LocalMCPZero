"""联调事件：MCP Events 签名投递、Grok Webhook、验收与派单上限。

只用 tmp_path 里的新库。回调只打 127.0.0.1，靠 ZERO_LIANTIAO_ALLOW_LOCAL_WEBHOOK=1 放行。
不启动 ZERO，不占用 8766，不读生产库。失败信息里不包含签名密钥。
"""
import base64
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
def _local_hooks(monkeypatch):
    monkeypatch.setenv("ZERO_LIANTIAO_ALLOW_LOCAL_WEBHOOK", "1")
    ZE._VERIFY.clear()
    ZE._PROGRESS_AT.clear()
    saved = dict(LT.NS)
    yield
    ZE._VERIFY.clear()
    ZE._PROGRESS_AT.clear()
    LT.NS.clear()
    LT.NS.update(saved)
    LT._HALT.clear()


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


def _exec(path: str, sql: str, args=()):
    c = sqlite3.connect(path)
    try:
        c.execute(sql, args)
        c.commit()
    finally:
        c.close()


def _whsec(n: int = 32) -> str:
    return "whsec_" + base64.b64encode(os.urandom(n)).decode("ascii")


def _actor(key="full|openai:a", source="chat"):
    return {"type": "ai", "display": "派单方", "key": key, "source": source}


def _session(gov: str, sid: str, key: str):
    now = time.time()
    _exec(
        gov,
        "INSERT INTO liantiao_sessions(id, state, dispatcher_key, dispatcher, opened_at, expires_at)"
        " VALUES(?,?,?,?,?,?)",
        (sid, "active", key, "grok_bot", now, now + 3600),
    )
    _exec(
        gov,
        "INSERT INTO liantiao_parties(session_id, dispatcher_key, released, decision, probe, created_at, updated_at)"
        " VALUES(?,?,1,'','push',?,?)",
        (sid, key, now, now),
    )


def _task(gov: str, tid: str, sid: str, key: str, state: str, status: str, selfcheck: int = 0):
    now = time.time()
    _exec(
        gov,
        "INSERT INTO liantiao_tasks(id, session_id, title, state, is_selfcheck, dispatcher_key, executor,"
        " status, report, created_at, started_at, finished_at, revision)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,1)",
        (tid, sid, "联调标题", state, selfcheck, key, "grok_build", status, "报告正文",
         now, now, now if state != "running" else None),
    )


class _Box:
    def __init__(self, mode="echo", pause=0.0):
        self.mode = mode
        self.pause = pause
        self.hits = []


def _serve(box: _Box):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            if box.pause:
                time.sleep(box.pause)
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b""
            box.hits.append({
                "body": raw,
                "id": self.headers.get("webhook-id") or "",
                "ts": self.headers.get("webhook-timestamp") or "",
                "sig": self.headers.get("webhook-signature") or "",
                "sub": self.headers.get("X-MCP-Subscription-Id") or "",
            })
            if box.mode == "410":
                self.send_response(410)
                self.end_headers()
                return
            if box.mode == "413":
                self.send_response(413)
                self.end_headers()
                return
            if box.mode == "500":
                self.send_response(500)
                self.end_headers()
                return
            if box.mode == "302":
                self.send_response(302)
                self.send_header("Location", "http://127.0.0.1/other")
                self.end_headers()
                return
            try:
                data = json.loads(raw.decode("utf-8"))
            except json.JSONDecodeError:
                data = {}
            token = data.get("challenge") if isinstance(data, dict) else ""
            if box.mode == "mismatch":
                token = "not-the-challenge"
            payload = json.dumps({"challenge": token}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, fmt, *args):
            return

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd


def _url(httpd) -> str:
    return f"http://127.0.0.1:{httpd.server_address[1]}/hook"


def _stop(httpd):
    try:
        httpd.shutdown()
    except Exception:
        pass
    httpd.server_close()


def _sig_ok(secret: str, hit: dict, loose: bool = False) -> bool:
    key = ZE.loose_key(secret) if loose else ZE.signing_key(secret)
    assert key
    expect = ZE.sign_value(key, hit["id"], hit["ts"], hit["body"])
    return expect in (hit["sig"] or "").split()


def test_sign_and_destination(monkeypatch):
    secret = _whsec()
    body = b'{"event":"x"}'
    signed = ZE.signature_header(secret, "", 0, "msg_1", body)
    assert signed is not None
    stamp, header = signed
    assert header == ZE.sign_value(ZE.signing_key(secret), "msg_1", stamp, body)
    prev = _whsec()
    dual = ZE.signature_header(secret, prev, time.time() + 60, "msg_2", body)
    assert dual is not None
    assert len(dual[1].split()) == 2
    assert ZE.signing_key("whsec_" + base64.b64encode(b"short").decode()) is None
    raw = "k" * 16
    assert ZE.loose_key(raw) == raw.encode("utf-8")
    assert ZE.signing_key(raw) is None

    monkeypatch.delenv("ZERO_LIANTIAO_ALLOW_LOCAL_WEBHOOK", raising=False)
    assert ZE.check_destination("https://127.0.0.1/h")[1] == "private_address"
    assert ZE.check_destination("https://10.1.2.3/h")[1] == "private_address"
    assert ZE.check_destination("https://192.168.1.9/h")[1] == "private_address"
    assert ZE.check_destination("http://1.1.1.1/h")[1] == "https_required"
    assert ZE.check_destination("https://user:pw@1.1.1.1/h")[1] == "bad_url"
    assert ZE.check_destination("https://1.1.1.1/h")[0] is True
    assert ZE.check_destination("http://127.0.0.1/h")[0] is False
    monkeypatch.setenv("ZERO_LIANTIAO_ALLOW_LOCAL_WEBHOOK", "1")
    assert ZE.check_destination("http://127.0.0.1/h")[0] is True
    assert ZE.check_destination("http://10.1.2.3/h")[1] == "https_required"


def test_discover_list_and_reject_shapes(tmp_path):
    gov = _fresh(tmp_path)
    found = ZE.discover()
    assert found["resultType"] == "complete"
    assert "2026-07-28" in found["supportedVersions"]
    assert found["capabilities"]["events"] == {}
    names = [item["name"] for item in ZE.list_events()["events"]]
    assert names == ["task.started", "task.progress", "task.completed", "task.failed", "task.blocked"]
    assert ZE.list_events("cursor-1")["events"] == []

    body = json.dumps({"jsonrpc": "2.0", "id": 7, "method": "server/discover"}).encode()
    replies = ZE.handle_body(body, {"key": "", "source": "none"}, gov)
    assert replies and replies[0]["result"]["resultType"] == "complete"

    secret = _whsec()
    bad = ZE.handle_body(json.dumps({
        "jsonrpc": "2.0", "id": 8, "method": "events/subscribe",
        "params": {"name": "task.completed", "delivery": {"mode": "webhook", "url": "https://1.1.1.1/h", "secret": "nope"}},
    }).encode(), _actor(), gov)
    assert bad[0]["error"]["code"] == -32602

    stranger = ZE.handle_body(json.dumps({
        "jsonrpc": "2.0", "id": 9, "method": "events/subscribe",
        "params": {
            "name": "task.completed",
            "arguments": {"session_id": "LT-NO"},
            "delivery": {"mode": "webhook", "url": "https://1.1.1.1/h", "secret": secret},
        },
    }).encode(), _actor(), gov)
    assert stranger[0]["error"]["code"] == -32001
    assert stranger[0]["error"]["data"]["reason"] == "unauthorized"
    assert "whsec_" not in json.dumps(stranger)

    mixed = json.dumps([
        {"jsonrpc": "2.0", "id": 1, "method": "events/list"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    ]).encode()
    assert ZE.handle_body(mixed, _actor(), gov) is None
    anon = ZE.subscribe(gov, {"key": "x", "source": "none"}, "task.completed", {}, {
        "mode": "webhook", "url": "https://1.1.1.1/h", "secret": secret,
    }, None)
    assert anon["code"] == -32001


def test_subscribe_challenge_delivery_and_isolation(tmp_path):
    gov = _fresh(tmp_path)
    key_a, key_b = "full|openai:a", "full|openai:b"
    _session(gov, "LT-A", key_a)
    _session(gov, "LT-B", key_b)
    box = _Box()
    httpd = _serve(box)
    try:
        url = _url(httpd)
        secret = _whsec()
        other = _whsec()
        first = ZE.subscribe(gov, _actor(key_a), "task.completed", {"session_id": "LT-A"}, {
            "mode": "webhook", "url": url, "secret": secret,
        }, 120000)
        assert first["ok"] is True and first["id"].startswith("sub_")
        again = ZE.subscribe(gov, _actor(key_a), "task.completed", {"session_id": "LT-A"}, {
            "mode": "webhook", "url": url, "secret": other,
        }, 120000)
        assert again["id"] == first["id"]
        subs = _rows(gov, "SELECT id, state, secret, secret_prev FROM mcp_event_subscriptions")
        assert len(subs) == 1 and subs[0]["state"] == "active"
        assert subs[0]["secret"] == other and subs[0]["secret_prev"] == secret
        challenge_hits = [h for h in box.hits if b"verification" in h["body"]]
        assert challenge_hits and _sig_ok(secret, challenge_hits[0])
        assert challenge_hits[0]["sub"] == first["id"]

        box.mode = "mismatch"
        ZE._VERIFY.clear()
        missed = ZE.subscribe(gov, _actor(key_b), "task.completed", {"session_id": "LT-B"}, {
            "mode": "webhook", "url": url, "secret": _whsec(),
        }, None)
        assert missed["ok"] is False and missed["reason"] == "challenge_failed"
        assert len(_rows(gov, "SELECT id FROM mcp_event_subscriptions WHERE principal=?", (key_b,))) == 0

        _task(gov, "T-A", "LT-A", key_a, "done", "DONE")
        _task(gov, "T-B", "LT-B", key_b, "done", "DONE")
        ZE.on_terminal(gov, "T-A")
        ZE.on_terminal(gov, "T-B")
        queued = _rows(gov, "SELECT event_name, session_id, body FROM mcp_event_outbox WHERE channel='mcp'")
        assert len(queued) == 1 and queued[0]["session_id"] == "LT-A"
        payload = json.loads(queued[0]["body"])
        assert payload["name"] == "task.completed"
        assert payload["data"]["result_ref"] == "T-A"
        assert payload["data"]["status"] == "DONE"
        assert "instructions" not in payload["data"]
        assert other not in queued[0]["body"] and secret not in queued[0]["body"]

        before = len(box.hits)
        assert ZE.pump(gov, 5) == 1
        delivered = box.hits[before:]
        assert len(delivered) == 1
        hit = delivered[0]
        assert hit["sub"] == first["id"]
        assert _sig_ok(other, hit)
        assert _sig_ok(secret, hit)
        body = json.loads(hit["body"])
        assert isinstance(body, dict) and body["eventId"]
        row = _one(gov, "SELECT delivery_state, attempt_count FROM mcp_event_outbox WHERE channel='mcp'")
        assert row["delivery_state"] == "delivered" and row["attempt_count"] == 0
        task = _one(gov, "SELECT state, acceptance_status FROM liantiao_tasks WHERE id='T-A'")
        assert task["state"] == "done" and task["acceptance_status"] == "PENDING"

        ZE.unsubscribe(gov, _actor(key_a), "task.completed", {"session_id": "LT-A"}, {"url": url})
        ZE.unsubscribe(gov, _actor(key_a), "task.completed", {"session_id": "LT-A"}, {"url": url})
        assert _one(gov, "SELECT state FROM mcp_event_subscriptions")["state"] == "stopped"
        ZE.on_terminal(gov, "T-A")
        assert len(_rows(gov, "SELECT id FROM mcp_event_outbox WHERE channel='mcp'")) == 1
    finally:
        _stop(httpd)


def test_retry_drop_redirect_and_queued_after_stop(tmp_path):
    gov = _fresh(tmp_path)
    G.set_policy(gov, "liantiao.event_attempts", "2")
    key = "full|openai:a"
    _session(gov, "LT-A", key)
    box = _Box("echo")
    httpd = _serve(box)
    try:
        url = _url(httpd)
        secret = _whsec()
        got = ZE.subscribe(gov, _actor(key), "task.failed", {"session_id": "LT-A", "task_id": "T-1"}, {
            "mode": "webhook", "url": url, "secret": secret,
        }, 60000)
        assert got["ok"]
        box.mode = "500"
        box.hits.clear()
        _task(gov, "T-1", "LT-A", key, "failed", "FAILED")
        ZE.on_terminal(gov, "T-1")
        assert ZE.pump(gov, 1) == 1
        row = _one(gov, "SELECT delivery_state, attempt_count, next_retry_at, last_status FROM mcp_event_outbox WHERE task_id='T-1'")
        assert row["delivery_state"] == "pending" and row["attempt_count"] == 1 and row["last_status"] == 500
        assert 1 <= row["next_retry_at"] - time.time() <= 4
        _exec(gov, "UPDATE mcp_event_outbox SET next_retry_at=0 WHERE task_id='T-1'")
        assert ZE.pump(gov, 1) == 1
        row = _one(gov, "SELECT delivery_state, attempt_count FROM mcp_event_outbox WHERE task_id='T-1'")
        assert row["delivery_state"] == "failed" and row["attempt_count"] == 2
        assert len(box.hits) == 2

        box.mode = "echo"
        ZE._VERIFY.clear()
        blocked_sub = ZE.subscribe(gov, _actor(key), "task.blocked", {"session_id": "LT-A"}, {
            "mode": "webhook", "url": url, "secret": secret,
        }, None)
        assert blocked_sub["ok"]
        box.mode = "410"
        box.hits.clear()
        _task(gov, "T-2", "LT-A", key, "blocked", "BLOCKED")
        ZE.on_terminal(gov, "T-2")
        assert ZE.pump(gov, 3) == 1
        blocked = _one(gov, "SELECT delivery_state, last_error FROM mcp_event_outbox WHERE task_id='T-2'")
        assert blocked["delivery_state"] == "dropped" and blocked["last_error"] == "410"
        assert len(box.hits) == 1
        assert ZE.pump(gov, 3) == 0
        assert len(box.hits) == 1

        box.mode = "echo"
        ZE._VERIFY.clear()
        done = ZE.subscribe(gov, _actor(key), "task.completed", {"session_id": "LT-A"}, {
            "mode": "webhook", "url": url, "secret": secret,
        }, None)
        assert done["ok"]
        box.mode = "302"
        box.hits.clear()
        _task(gov, "T-4", "LT-A", key, "done", "DONE")
        ZE.on_terminal(gov, "T-4")
        assert ZE.pump(gov, 5) == 1
        assert len(box.hits) == 1
        row = _one(gov, "SELECT delivery_state, last_error FROM mcp_event_outbox WHERE task_id='T-4' AND channel='mcp'")
        assert row["delivery_state"] == "dropped" and row["last_error"] == "redirect"

        box.mode = "echo"
        ZE._VERIFY.clear()
        sub = ZE.subscribe(gov, _actor(key), "task.started", {"session_id": "LT-A"}, {
            "mode": "webhook", "url": url, "secret": secret,
        }, None)
        assert sub["ok"]
        _exec(
            gov,
            "UPDATE liantiao_tasks SET state='running', status='', finished_at=NULL WHERE id='T-1'",
        )
        ZE.on_started(gov, "T-1")
        assert _one(gov, "SELECT event_name FROM mcp_event_outbox WHERE event_name='task.started'")["event_name"] == "task.started"
        ZE.stop_session(gov, "LT-A")
        assert _one(gov, "SELECT state FROM mcp_event_subscriptions WHERE id=?", (sub["id"],))["state"] == "stopped"
        assert ZE.pump(gov, 5) == 1
        started = _one(gov, "SELECT delivery_state FROM mcp_event_outbox WHERE event_name='task.started'")
        assert started["delivery_state"] == "delivered"
        ZE.on_started(gov, "T-1")
        assert len(_rows(gov, "SELECT id FROM mcp_event_outbox WHERE event_name='task.started'")) == 1
    finally:
        _stop(httpd)


def test_grok_webhook_shape_and_no_secret_in_body(tmp_path):
    gov = _fresh(tmp_path)
    key = "full|openai:a"
    _session(gov, "LT-A", key)
    box = _Box()
    httpd = _serve(box)
    secret = "grok-hook-secret-1"
    try:
        url = _url(httpd)
        ok, why = ZE.save_webhook(gov, url, secret, False)
        assert ok and why == ""
        kept, why = ZE.save_webhook(gov, url, "", True)
        assert kept
        stored = _one(gov, "SELECT secret FROM liantiao_webhook WHERE id=1")["secret"]
        assert stored == secret
        view = ZE.webhook_configured(gov)
        assert view["url"] == url and view["secret_set"] is True and "secret" not in view
        assert ZE.save_webhook(gov, "http://10.1.1.1/h", secret, False) == (False, "https_required")
        assert ZE.save_webhook(gov, "https://192.168.0.2/h", secret, False)[0] is False
        assert ZE.save_webhook(gov, url, "short", False) == (False, "bad_secret")

        _task(gov, "T-1", "LT-A", key, "done", "DONE")
        ZE.on_terminal(gov, "T-1")
        row = _one(gov, "SELECT body, channel FROM mcp_event_outbox WHERE channel='grok'")
        payload = json.loads(row["body"])
        assert set(payload) == {"event", "session_id", "task_id", "status", "title"}
        assert payload == {
            "event": "liantiao_task_done",
            "session_id": "LT-A",
            "task_id": "T-1",
            "status": "DONE",
            "title": "联调标题",
        }
        assert secret not in row["body"]
        assert ZE.pump(gov, 3) == 1
        hit = box.hits[-1]
        assert json.loads(hit["body"])["status"] == "DONE"
        assert _sig_ok(secret, hit, loose=True)
        assert secret not in hit["body"].decode("utf-8")
        assert hit["sub"] == ""

        _task(gov, "T-2", "LT-A", key, "interrupted", "")
        ZE.on_terminal(gov, "T-2")
        body = json.loads(_one(gov, "SELECT body FROM mcp_event_outbox WHERE task_id='T-2' AND channel='grok'")["body"])
        assert body["status"] == "FAILED"
        ZE.clear_webhook(gov)
        assert ZE.webhook_configured(gov)["secret_set"] is False
    finally:
        _stop(httpd)


def test_review_does_not_change_execution_or_spawn(tmp_path):
    gov = _fresh(tmp_path)
    key = "full|openai:a"
    _session(gov, "LT-A", key)
    _task(gov, "T-1", "LT-A", key, "done", "DONE")
    LT.NS["GOV_DB"] = gov
    owner = _actor(key)
    got = LT.review_result(owner, "LT-A", "T-1", "passed", "可以")
    assert got["ok"] and got["acceptance_status"] == "PASSED"
    row = _one(gov, "SELECT state, acceptance_status FROM liantiao_tasks WHERE id='T-1'")
    assert row["state"] == "done" and row["acceptance_status"] == "PASSED"
    assert len(_rows(gov, "SELECT id FROM liantiao_tasks")) == 1
    assert len(_rows(gov, "SELECT decision FROM task_reviews")) == 1
    bad = LT.review_result(owner, "LT-A", "T-1", "MAYBE", "")
    assert bad["ok"] is False
    stranger = LT.review_result(_actor("full|openai:other"), "LT-A", "T-1", "REJECTED", "")
    assert stranger["ok"] is False
    _task(gov, "T-2", "LT-A", key, "running", "")
    early = ZE.record_review(gov, owner, "LT-A", "T-2", "PASSED", "")
    assert early["ok"] is False and early["code"] == "NOT_READY"
    ui = ZE.record_review(gov, {"key": "", "source": "ui", "type": "ui"}, "LT-A", "T-1", "NEEDS_APPROVAL", "")
    assert ui["ok"] and ui["acceptance_status"] == "NEEDS_APPROVAL"
    assert _one(gov, "SELECT state FROM liantiao_tasks WHERE id='T-1'")["state"] == "done"


def test_blocked_finalize_prompt_and_task_cap(tmp_path, monkeypatch):
    gov = _fresh(tmp_path)
    key = "full|openai:a"
    _session(gov, "LT-A", key)
    _task(gov, "T-run", "LT-A", key, "running", "BLOCKED")
    _exec(gov, "UPDATE liantiao_tasks SET finished_at=NULL, started_at=? WHERE id='T-run'", (time.time(),))
    LT.NS.clear()
    LT.NS.update({"G": G, "GOV_DB": gov, "MODE": "full", "log": lambda _m: None})
    LT._finalize("T-run", 0)
    row = _one(gov, "SELECT state, fail_reason FROM liantiao_tasks WHERE id='T-run'")
    assert row["state"] == "blocked"
    assert "BLOCKED" in (row["fail_reason"] or "")

    _task(gov, "T-zero", "LT-A", key, "running", "")
    _exec(gov, "UPDATE liantiao_tasks SET finished_at=NULL, started_at=? WHERE id='T-zero'", (time.time(),))
    LT._finalize("T-zero", 0)
    zero = _one(gov, "SELECT state, fail_reason FROM liantiao_tasks WHERE id='T-zero'")
    assert zero["state"] == "failed" and "未交回结果" in (zero["fail_reason"] or "")

    text = LT._prompt_text("T-9", "LT-A", "标题", "去做", "要能跑")
    assert "liantiao_progress" in text and "liantiao_submit" in text
    assert "session_id=LT-A" in text and "task_id=T-9" in text
    assert "DONE、FAILED 或 BLOCKED" in text
    assert "不要关闭会话" in text
    assert "不要新建或猜测协调码" in text

    repo = tmp_path / "work"
    repo.mkdir()
    _session(gov, "LT-CAP", key)
    G.set_policy(gov, "liantiao.enabled", "1")
    G.set_policy(gov, "liantiao.workroot", str(repo))
    G.set_policy(gov, "liantiao.grok_exe", str(tmp_path / "missing-grok.exe"))
    G.set_policy(gov, "liantiao.max_tasks", "1")
    G.set_policy(gov, "ui.stop", "0")
    actor = _actor(key)
    first = LT.dispatch(actor, "LT-CAP", "正式任务", "请完成", str(repo), "能跑")
    assert first["ok"] is True, first.get("reason")
    second = LT.dispatch(actor, "LT-CAP", "第二个", "请再完成", str(repo), "能跑")
    assert second["ok"] is False and second["reason"] == "会话任务已达上限"
    formal = _rows(gov, "SELECT id FROM liantiao_tasks WHERE session_id='LT-CAP' AND is_selfcheck=0")
    assert len(formal) == 1

    huge = "x" * (256 * 1024 + 10)
    ZE._enqueue(gov, "mcp", "sub_x", "evt_big", "task.progress", huge, "LT-A", "T-run")
    assert _rows(gov, "SELECT id FROM mcp_event_outbox WHERE event_id='evt_big'") == []


def test_progress_throttle_and_timeout(tmp_path, monkeypatch):
    gov = _fresh(tmp_path)
    key = "full|openai:a"
    _session(gov, "LT-A", key)
    _task(gov, "T-1", "LT-A", key, "running", "")
    box = _Box()
    httpd = _serve(box)
    try:
        url = _url(httpd)
        got = ZE.subscribe(gov, _actor(key), "task.progress", {"session_id": "LT-A"}, {
            "mode": "webhook", "url": url, "secret": _whsec(),
        }, None)
        assert got["ok"]
        ZE.on_progress(gov, "T-1", "第一步")
        ZE.on_progress(gov, "T-1", "马上又一条")
        assert len(_rows(gov, "SELECT id FROM mcp_event_outbox WHERE event_name='task.progress'")) == 1
        ZE._PROGRESS_AT["T-1"] = time.time() - 30
        ZE.on_progress(gov, "T-1", "稍后一条")
        assert len(_rows(gov, "SELECT id FROM mcp_event_outbox WHERE event_name='task.progress'")) == 2

        _task(gov, "T-self", "LT-A", key, "done", "DONE", selfcheck=1)
        ZE.on_terminal(gov, "T-self")
        assert _rows(gov, "SELECT id FROM mcp_event_outbox WHERE task_id='T-self'") == []

        monkeypatch.setattr(ZE, "_HTTP_SEC", 0.2)
        ZE._VERIFY.clear()
        slow = _Box("echo", pause=1.2)
        slow_http = _serve(slow)
        try:
            late = ZE.subscribe(gov, _actor(key), "task.failed", {"session_id": "LT-A"}, {
                "mode": "webhook", "url": _url(slow_http), "secret": _whsec(),
            }, None)
            assert late["ok"] is False and late["reason"] == "timeout"
            assert late["code"] == -32015
        finally:
            _stop(slow_http)
    finally:
        _stop(httpd)


def test_sources_mention_events_without_embedding_secret():
    server = (RES / "server.py").read_text(encoding="utf-8")
    assert "whsec_" in server
    assert 'LogicalName="zero_events.py"' in (ROOT / "src" / "ZERO" / "ZERO.csproj").read_text(encoding="utf-8")
    window = (ROOT / "src" / "ZERO" / "LiantiaoWindow.xaml.cs").read_text(encoding="utf-8")
    assert "SaveWebhook" in window and "Password" in window
    store = (ROOT / "src" / "ZERO" / "Services" / "LiantiaoStore.cs").read_text(encoding="utf-8")
    assert "不返回密钥" in store
    assert "liantiao_review" in (ROOT / "src" / "ZERO" / "Services" / "Permissions.cs").read_text(encoding="utf-8")
