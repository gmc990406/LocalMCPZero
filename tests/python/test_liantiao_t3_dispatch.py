"""联调 T3：派发、独立 worktree、退出记录、排队、防串任务、会话中断。

假 grok 只在本测试进程里拉起。清理时只按当时记下的 PID 结束，不按进程名结束 grok.exe。
"""
import json
import os
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
RES = ROOT / "src" / "ZERO" / "Resources"
sys.path.insert(0, str(RES))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import zero_gov as G  # noqa: E402
import zero_liantiao as LT  # noqa: E402
import zero_ui as UI  # noqa: E402
import zvfix_env  # noqa: E402

FAKE = Path(__file__).resolve().parent / "fake_grok.cmd"
_NOWIN = 0x08000000


@pytest.fixture(autouse=True)
def _reset():
    LT._END_HOOKS.clear()
    LT._CHECK_FN.clear()
    LT._HALT.clear()
    LT._GOV.clear()
    LT._FORMAT.clear()
    yield
    _stop_runs()
    LT._END_HOOKS.clear()
    LT._CHECK_FN.clear()
    LT._HALT.clear()
    LT._GOV.clear()
    LT._FORMAT.clear()
    LT.NS.clear()
    UI.NS.clear()


def _stop_runs():
    with LT._RUN_LOCK:
        runs = list(LT._RUNS.values())
        pids = []
        for run in runs:
            proc = run.get("proc")
            if proc is not None and proc.pid:
                pids.append(proc.pid)
            LT._kill_run(run)
    tree = []
    for pid in pids:
        created = zvfix_env.proc_created(pid)
        if created:
            tree.append({"pid": pid, "exe": "", "created": created})
    if tree:
        zvfix_env.reap(tree, grace=2)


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


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True, capture_output=True, stdin=subprocess.DEVNULL, creationflags=_NOWIN,
    )
    return proc.stdout.decode("utf-8", "replace")


def _repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main", str(path)], check=True, capture_output=True, creationflags=_NOWIN)
    _git(path, "config", "user.email", "t3@example.com")
    _git(path, "config", "user.name", "t3")
    (path / "README.md").write_text("t3\n", encoding="utf-8")
    _git(path, "add", "README.md")
    _git(path, "commit", "-m", "init")
    return path


def _listen():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(8)
    return sock


def _bind(gov: str, actor: dict, repo: Path, job: Path, monkeypatch):
    job.mkdir(parents=True, exist_ok=True)
    UI.NS.clear()
    UI.NS.update({"G": G, "GOV_DB": gov, "MODE": "full", "_actor": lambda: dict(actor)})
    LT.register(None, {
        "G": G, "GOV_DB": gov, "UI": UI, "MODE": "full", "log": lambda _m: None,
        "JOB_DIR": str(job), "WORKSPACE": str(repo),
    })
    monkeypatch.setattr(
        LT, "_check_login",
        lambda _exe: (LT._item("grok_login", True, "判定方式：凭据文件存在（auth.json，未读取内容）", "", 1), "credential_file"),
    )
    G.set_policy(gov, "liantiao.enabled", "1")
    G.set_policy(gov, "liantiao.grok_exe", str(FAKE))
    G.set_policy(gov, "liantiao.proxy", "http://127.0.0.1:1")
    G.set_policy(gov, "liantiao.workroot", str(repo))
    G.set_policy(gov, "liantiao.max_parallel", "2")
    G.set_policy(gov, "liantiao.session_minutes", "30")
    G.set_policy(gov, "ui.stop", "0")


def _activate(gov: str, actor: dict):
    LT.register_check("mini_task", lambda _sid: {"ok": True, "reason": "自检任务已写回", "fix": ""})
    sock = _listen()
    G.set_policy(gov, "liantiao.proxy", f"http://127.0.0.1:{sock.getsockname()[1]}")
    code, _exp = LT.new_passcode(gov)
    opened = LT.open_session(actor, code)
    assert opened["state"] == "checking", opened
    marked = LT.mark_fetch_ok(opened["id"])
    assert marked["state"] == "active", marked
    return opened["id"], code, sock


def _wait_row(gov: str, tid: str, states: set[str], timeout: float = 15):
    end = time.time() + timeout
    last = None
    while time.time() < end:
        last = _one(gov, "SELECT * FROM liantiao_tasks WHERE id=?", (tid,))
        if last["state"] in states:
            return last
        time.sleep(0.05)
    raise AssertionError(f"{tid} 停在 {None if last is None else last['state']}，没有进入 {states}")


def _progress_text(row) -> str:
    return "\n".join(it.get("text") or "" for it in json.loads(row["progress_json"] or "[]"))


def test_two_tasks_independent_and_result(tmp_path, monkeypatch):
    gov = _fresh(tmp_path)
    actor = _actor()
    repo = _repo(tmp_path / "repo")
    job = tmp_path / "jobs"
    _bind(gov, actor, repo, job, monkeypatch)
    monkeypatch.setenv("LIANTIAO_FAKE_MODE", "ok")
    monkeypatch.setenv("LIANTIAO_FAKE_SLEEP", "1.5")
    monkeypatch.setenv("LIANTIAO_FAKE_COST", "0.02")
    monkeypatch.setenv("LIANTIAO_FAKE_DUMP_ENV", "1")
    sid, code, sock = _activate(gov, actor)
    try:
        first = LT.dispatch(actor, sid, "甲", "改甲", str(repo), "甲通过")
        second = LT.dispatch(actor, sid, "乙", "改乙", str(repo), "乙通过")
        assert first["ok"] and second["ok"]
        assert first["id"] == "T-0001" and second["id"] == "T-0002"
        for tid in (first["id"], second["id"]):
            _wait_row(gov, tid, {"running"})
        assert LT.report_progress(actor, sid, first["id"], "正在改甲")["ok"]
        assert LT.submit_result(actor, sid, first["id"], "甲完成", ["src/A.cs"], "DONE")["ok"]
        assert LT.submit_result(actor, sid, second["id"], "乙完成", ["src/B.cs"], "FAILED")["ok"]
        done = _wait_row(gov, first["id"], {"done"})
        failed = _wait_row(gov, second["id"], {"failed"})
    finally:
        sock.close()
        _stop_runs()

    assert done["worktree"] != failed["worktree"]
    assert Path(done["worktree"]).is_dir() and Path(failed["worktree"]).is_dir()
    assert done["branch"] == f"liantiao-run/{sid}/{first['id']}"
    assert failed["branch"] == f"liantiao-run/{sid}/{second['id']}"
    assert _git(Path(done["worktree"]), "rev-parse", "--abbrev-ref", "HEAD").strip() == done["branch"]
    assert _git(Path(failed["worktree"]), "rev-parse", "--abbrev-ref", "HEAD").strip() == failed["branch"]
    prompt = Path(job, "liantiao", f"{first['id']}.prompt.md").read_text(encoding="utf-8")
    assert first["id"] in prompt and sid in prompt and f"{first['id']}.md" in prompt
    assert code not in prompt
    assert "正在改甲" in _progress_text(done)
    env = Path(done["worktree"], "env.txt").read_text(encoding="utf-8")
    proxy = _one(gov, "SELECT value FROM settings WHERE key='liantiao.proxy'")["value"]
    assert f"HTTP_PROXY={proxy}" in env and f"HTTPS_PROXY={proxy}" in env
    assert "NO_PROXY=localhost,127.0.0.1" in env

    got = LT.get_result(actor, sid, first["id"])
    assert got["ok"] and got["ready"]
    assert got["report"] == "甲完成" and got["changed_files"] == ["src/A.cs"]
    assert got["status"] == "DONE" and got["state"] == "done"
    assert got["duration_sec"] is not None and got["duration_sec"] >= 0
    assert abs(got["cost_usd"] - 0.02) < 1e-9
    other = LT.get_result(actor, sid, second["id"])
    assert other["state"] == "failed" and other["status"] == "FAILED" and other["report"] == "乙完成"
    kinds = {r["kind"] for r in _rows(gov, "SELECT kind FROM governance_tasks")}
    assert "liantiao" in kinds
    titles = {r["title"] for r in _rows(gov, "SELECT title, state FROM governance_tasks WHERE kind='liantiao'")}
    assert any(first["id"] in t for t in titles)


def test_crash_records_exit_and_duration(tmp_path, monkeypatch):
    gov = _fresh(tmp_path)
    actor = _actor()
    repo = _repo(tmp_path / "repo")
    _bind(gov, actor, repo, tmp_path / "jobs", monkeypatch)
    monkeypatch.setenv("LIANTIAO_FAKE_MODE", "crash")
    monkeypatch.setenv("LIANTIAO_FAKE_EXIT", "3")
    sid, _code, sock = _activate(gov, actor)
    try:
        task = LT.dispatch(actor, sid, "崩", "会崩", str(repo), "不该完成")
        assert task["ok"], task
        row = _wait_row(gov, task["id"], {"failed"})
    finally:
        sock.close()
        _stop_runs()
    assert row["exit_code"] == 3
    assert row["duration_sec"] is not None
    assert row["cost_usd"] is None
    assert row["state"] == "failed"
    assert "进程退出码 3" in _progress_text(row)


def test_parallel_limit_queues_then_starts(tmp_path, monkeypatch):
    gov = _fresh(tmp_path)
    actor = _actor()
    repo = _repo(tmp_path / "repo")
    _bind(gov, actor, repo, tmp_path / "jobs", monkeypatch)
    G.set_policy(gov, "liantiao.max_parallel", "2")
    monkeypatch.setenv("LIANTIAO_FAKE_MODE", "ok")
    monkeypatch.setenv("LIANTIAO_FAKE_SLEEP", "3")
    sid, _code, sock = _activate(gov, actor)
    try:
        ids = []
        for name in ("一", "二", "三"):
            task = LT.dispatch(actor, sid, name, name, str(repo), "过")
            assert task["ok"], task
            ids.append(task["id"])
        states = {tid: _one(gov, "SELECT state FROM liantiao_tasks WHERE id=?", (tid,))["state"] for tid in ids}
        assert states[ids[2]] == "queued", states
        assert states[ids[0]] == "running" and states[ids[1]] == "running"
        third = _wait_row(gov, ids[2], {"running", "failed", "done"}, timeout=20)
        assert third["state"] != "queued"
        assert third["started_at"]
    finally:
        sock.close()
        _stop_runs()


def test_wrong_session_and_stranger_rejected(tmp_path, monkeypatch):
    gov = _fresh(tmp_path)
    actor = _actor()
    repo = _repo(tmp_path / "repo")
    _bind(gov, actor, repo, tmp_path / "jobs", monkeypatch)
    monkeypatch.setenv("LIANTIAO_FAKE_MODE", "ok")
    monkeypatch.setenv("LIANTIAO_FAKE_SLEEP", "2")
    sid, _code, sock = _activate(gov, actor)
    try:
        task = LT.dispatch(actor, sid, "防串", "正文", str(repo), "过")
        assert task["ok"]
        _wait_row(gov, task["id"], {"running"})
        bad = LT.submit_result(actor, "LT-19990101-99", task["id"], "不该收", [], "DONE")
        assert bad["ok"] is False and bad["reason"] == "会话编号不匹配"
        missing = LT.submit_result(actor, sid, "T-9999", "无", [], "DONE")
        assert missing["reason"] == "任务不存在"
        assert LT.submit_result(actor, sid, task["id"], "可以", ["a.txt"], "DONE")["ok"]
        stranger = _actor("conversation", "full|zero:other", "ChatGPT")
        denied = LT.get_result(stranger, sid, task["id"])
        assert denied["ok"] is False and denied["reason"] == "非本会话派单方"
        _wait_row(gov, task["id"], {"done"})
        late = LT.submit_result(actor, sid, task["id"], "晚了", [], "DONE")
        assert late["reason"] == "任务已结束"
    finally:
        sock.close()
        _stop_runs()
    reasons = {r["reason"] for r in _rows(gov, "SELECT reason FROM liantiao_rejections")}
    assert "会话编号不匹配" in reasons
    assert "非本会话派单方" in reasons
    own = LT.get_result(actor, sid, task["id"])
    assert own["ready"] and own["report"] == "可以" and own["changed_files"] == ["a.txt"]


def test_close_interrupts_and_kills_tree(tmp_path, monkeypatch):
    gov = _fresh(tmp_path)
    actor = _actor()
    repo = _repo(tmp_path / "repo")
    _bind(gov, actor, repo, tmp_path / "jobs", monkeypatch)
    G.set_policy(gov, "liantiao.max_parallel", "1")
    monkeypatch.setenv("LIANTIAO_FAKE_MODE", "hang")
    monkeypatch.setenv("LIANTIAO_FAKE_SLEEP", "30")
    sid, _code, sock = _activate(gov, actor)
    child = 0
    parent = 0
    try:
        running = LT.dispatch(actor, sid, "跑", "慢", str(repo), "过")
        queued = LT.dispatch(actor, sid, "等", "还没", str(repo), "过")
        assert running["ok"] and queued["state"] == "queued"
        row = _wait_row(gov, running["id"], {"running"})
        parent = int(row["pid"] or 0)
        child_file = Path(row["worktree"]) / "child.pid"
        end = time.time() + 8
        while time.time() < end and not child_file.is_file():
            time.sleep(0.05)
        assert child_file.is_file(), "假 grok 没有留下子进程 pid"
        child = int(child_file.read_text(encoding="ascii").strip())
        created = {parent: zvfix_env.proc_created(parent), child: zvfix_env.proc_created(child)}
        closed = LT.close_session(actor, sid, "手动关闭")
        assert closed["ok"] and closed["state"] == "closed"
        _wait_row(gov, running["id"], {"interrupted"})
        _wait_row(gov, queued["id"], {"interrupted"})
        end = time.time() + 8
        while time.time() < end and (zvfix_env.pid_alive(parent, created[parent] or 0) or zvfix_env.pid_alive(child, created[child] or 0)):
            time.sleep(0.1)
        assert not zvfix_env.pid_alive(parent, created[parent] or 0)
        assert not zvfix_env.pid_alive(child, created[child] or 0)
        again = LT.dispatch(actor, sid, "再派", "不行", str(repo), "过")
        assert again["ok"] is False
    finally:
        sock.close()
        tree = []
        for pid in (parent, child):
            born = zvfix_env.proc_created(pid) if pid else 0
            if born:
                tree.append({"pid": pid, "exe": "", "created": born})
        if tree:
            zvfix_env.reap(tree, grace=1)
        _stop_runs()


def test_stop_interrupts_like_close(tmp_path, monkeypatch):
    gov = _fresh(tmp_path)
    actor = _actor()
    repo = _repo(tmp_path / "repo")
    _bind(gov, actor, repo, tmp_path / "jobs", monkeypatch)
    G.set_policy(gov, "liantiao.max_parallel", "1")
    monkeypatch.setenv("LIANTIAO_FAKE_MODE", "hang")
    monkeypatch.setenv("LIANTIAO_FAKE_SLEEP", "30")
    sid, _code, sock = _activate(gov, actor)
    try:
        running = LT.dispatch(actor, sid, "停", "慢", str(repo), "过")
        queued = LT.dispatch(actor, sid, "队", "等", str(repo), "过")
        row = _wait_row(gov, running["id"], {"running"})
        assert queued["state"] == "queued"
        parent = int(row["pid"] or 0)
        created = zvfix_env.proc_created(parent)
        G.set_policy(gov, "ui.stop", "1")
        assert LT.sweep(lambda _m: None) is None
        assert _one(gov, "SELECT state FROM liantiao_sessions WHERE id=?", (sid,))["state"] == "stopped"
        _wait_row(gov, running["id"], {"interrupted"})
        _wait_row(gov, queued["id"], {"interrupted"})
        end = time.time() + 8
        while time.time() < end and created and zvfix_env.pid_alive(parent, created):
            time.sleep(0.1)
        assert not created or not zvfix_env.pid_alive(parent, created)
        denied = LT.dispatch(actor, sid, "再", "再", str(repo), "过")
        assert denied["ok"] is False
    finally:
        sock.close()
        _stop_runs()


def test_selfcheck_fetch_releases_and_hides_result(tmp_path, monkeypatch):
    gov = _fresh(tmp_path)
    actor = _actor()
    repo = _repo(tmp_path / "repo")
    job = tmp_path / "jobs"
    _bind(gov, actor, repo, job, monkeypatch)
    monkeypatch.setenv("LIANTIAO_FAKE_MODE", "ok")
    monkeypatch.setenv("LIANTIAO_FAKE_SLEEP", "2")
    monkeypatch.setenv("LIANTIAO_FAKE_COST", "0.01")
    sock = _listen()
    G.set_policy(gov, "liantiao.proxy", f"http://127.0.0.1:{sock.getsockname()[1]}")

    def pump():
        end = time.time() + 20
        while time.time() < end:
            rows = _rows(gov, "SELECT id, session_id, state FROM liantiao_tasks WHERE is_selfcheck=1")
            for row in rows:
                if row["state"] == "running":
                    LT.submit_result(
                        {"key": "exec", "display": "Grok Build", "source": "chat", "type": "ai"},
                        row["session_id"], row["id"], LT._SELFCHECK_TEXT, [], "DONE",
                    )
                    return
            time.sleep(0.05)

    threading.Thread(target=pump, daemon=True).start()
    code, _exp = LT.new_passcode(gov)
    try:
        opened = LT.open_session(actor, code)
        assert opened["ok"], opened
        mini = next(it for it in opened["checks"] if it["key"] == "mini_task")
        assert mini["ok"] is True, mini
        assert opened["state"] == "checking"
        fetched = LT.fetch_selfcheck(actor, opened["id"])
        assert fetched["ok"] and fetched["released"] is True
        assert fetched["report"] == LT._SELFCHECK_TEXT
        assert _one(gov, "SELECT state FROM liantiao_sessions WHERE id=?", (opened["id"],))["state"] == "active"
        task = _one(gov, "SELECT id FROM liantiao_tasks WHERE is_selfcheck=1")
        hidden = LT.get_result(actor, opened["id"], task["id"])
        assert hidden["ok"] is False and hidden["reason"] == "自检任务不能当正式结果取走"
        status = LT.get_status(actor, opened["id"])
        assert status["summary"] == {"queued": 0, "running": 0, "done": 0, "failed": 0, "interrupted": 0}
        assert status["tasks"] and status["tasks"][0]["is_selfcheck"] is True
        prompt = Path(job, "liantiao", f"{task['id']}.prompt.md").read_text(encoding="utf-8")
        assert code not in prompt and LT._SELFCHECK_TEXT in prompt
    finally:
        sock.close()
        _stop_runs()


def test_workdir_outside_and_orphan_and_lease(tmp_path, monkeypatch):
    gov = _fresh(tmp_path)
    actor = _actor()
    repo = _repo(tmp_path / "repo")
    _bind(gov, actor, repo, tmp_path / "jobs", monkeypatch)
    sid, code, sock = _activate(gov, actor)
    try:
        outside = tmp_path / "outside"
        outside.mkdir()
        denied = LT.dispatch(actor, sid, "越界", "不该跑", str(outside), "过")
        assert denied["ok"] is False and denied["reason"] == "工作目录不在工作根目录内"
        assert _rows(gov, "SELECT id FROM liantiao_tasks WHERE title='越界'") == []
        now = time.time()
        c = sqlite3.connect(gov)
        with c:
            c.execute(
                "INSERT INTO liantiao_tasks(id, session_id, gov_task_id, title, prompt, workdir, acceptance,"
                " state, is_selfcheck, dispatcher_key, executor, pid, progress_json, created_at, revision)"
                " VALUES('T-0099',?,'','孤儿','','', '','running',0,?, '', 0, '[]', ?, 1)",
                (sid, actor["key"], now),
            )
        c.close()
        LT._RUNS.clear()
        assert LT.sweep(lambda _m: None) is None
        assert _one(gov, "SELECT state FROM liantiao_tasks WHERE id='T-0099'")["state"] == "interrupted"
    finally:
        sock.close()
    reasons = {r["reason"] for r in _rows(gov, "SELECT reason FROM liantiao_rejections")}
    assert "工作目录不在工作根目录内" in reasons
    assert code not in "\n".join(reasons)

    owner = {"key": "k", "display": "联调", "source": "chat", "type": "ai"}
    kept, _ = G.task_create(
        gov, "liantiao", "联调-T-0098-租约", owner, "all",
        {"session_id": sid, "task_id": "T-0098"}, self_claim=True, lease_minutes=10,
    )
    other, _ = G.task_create(
        gov, "manual_plan", "普通计划", owner, "all", None, self_claim=True, lease_minutes=10,
    )
    with G.tx(gov) as c:
        c.execute("UPDATE governance_tasks SET lease_until=1 WHERE id IN (?, ?)", (kept["id"], other["id"]))
    G.sweep_expired(gov)
    still = _one(gov, "SELECT state, lease_token FROM governance_tasks WHERE id=?", (kept["id"],))
    assert still["state"] == "running" and still["lease_token"] == kept["lease_token"]
    assert _one(gov, "SELECT state FROM governance_tasks WHERE id=?", (other["id"],))["state"] == "abandoned"
