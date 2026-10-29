"""返工（第二批 T035）：历史库单写线程 + 落盘回补（zero_histq.py）及原子写占用重试。

覆盖：锁冲突超过重试窗口 → 落盘回补 → 空闲自动回放；重启回放（含坏行隔离、部分失败保留）；
多线程并发 + 外部连接抢写锁时逐条计数精确；server.py 中历史写入只走写线程；
_atomic_text 在目标文件被其他读者占用时重试 / 最终给 FILE_BUSY 结构化错误。
全部在 tmp_path 中进行，不连接任何运行中的 ZERO 实例。"""
from __future__ import annotations

import ast
import contextlib
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

RES = Path(__file__).resolve().parents[2] / "src" / "ZERO" / "Resources"
sys.path.insert(0, str(RES))
import zero_histq as H  # noqa: E402


def _mkdb(p: Path):
    c = sqlite3.connect(p)
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("CREATE TABLE t(id INTEGER PRIMARY KEY, k TEXT, v INTEGER)")
    c.commit()
    c.close()


def _rows(p: Path):
    c = sqlite3.connect(p)
    try:
        return c.execute("SELECT k, v FROM t ORDER BY id").fetchall()
    finally:
        c.close()


def _ins(k, v):
    return lambda c: c.execute("INSERT INTO t(k, v) VALUES(?,?)", (k, v)).lastrowid


def _replayer(c, rec):
    if rec.get("boom"):
        raise RuntimeError("boom")
    c.execute("INSERT INTO t(k, v) VALUES(?,?)", (rec["k"], rec["v"]))


def _wait(pred, timeout=10.0):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.05)
    return pred()


def test_lock_conflict_spools_then_idle_replay(tmp_path):
    db = tmp_path / "history.db"
    _mkdb(db)
    logs = []
    w = H.HistWriter(str(db), log=logs.append, busy_ms=150, attempts=2, backoff=0.05, idle_replay=0.3)
    w.replayer = _replayer
    try:
        w.flush()
        blocker = sqlite3.connect(db, isolation_level=None)
        blocker.execute("BEGIN EXCLUSIVE")          # 外部连接长时间占住写锁，超过 busy_timeout × 重试
        try:
            fut = w.submit(_ins("a", 1), spool_rec={"k": "a", "v": 1})
            with pytest.raises(sqlite3.OperationalError):
                fut.result(10)
            assert w.pending() == 1 and w.spooled == 1
            rec = json.loads(Path(w.spool).read_text(encoding="utf-8").strip())
            assert rec == {"k": "a", "v": 1}
            assert any("已落盘到回补文件" in x for x in logs)
            assert _rows(db) == []                   # 读者不受写锁影响（WAL）
        finally:
            blocker.execute("ROLLBACK")
            blocker.close()
        assert _wait(lambda: w.pending() == 0), logs   # 空闲时自动回放
        assert _rows(db) == [("a", 1)]
        assert not Path(w.spool).exists() and w.replayed == 1
    finally:
        w.close()


def test_short_lock_waits_instead_of_failing(tmp_path):
    db = tmp_path / "history.db"
    _mkdb(db)
    w = H.HistWriter(str(db), log=lambda m: None, busy_ms=5000)
    try:
        blocker = sqlite3.connect(db, isolation_level=None, check_same_thread=False)
        blocker.execute("BEGIN IMMEDIATE")
        threading.Timer(0.8, lambda: (blocker.execute("COMMIT"), blocker.close())).start()
        t0 = time.time()
        assert w.submit(_ins("b", 2), spool_rec={"k": "b", "v": 2}).result(15)
        assert time.time() - t0 >= 0.5
        assert _rows(db) == [("b", 2)] and w.pending() == 0
    finally:
        w.close()


def test_restart_replay_keeps_bad_and_failed_lines(tmp_path):
    db = tmp_path / "history.db"
    _mkdb(db)
    spool = Path(str(db) + ".pending.jsonl")
    lines = [json.dumps({"k": "r1", "v": 1}), "{not json", json.dumps({"k": "r2", "v": 2}),
             json.dumps({"k": "r3", "v": 3, "boom": True}), json.dumps({"k": "r4", "v": 4})]
    spool.write_text("\n".join(lines) + "\n", encoding="utf-8")
    w = H.HistWriter(str(db), log=lambda m: None, idle_replay=3600)
    w.replayer = _replayer
    try:
        w.request_replay()
        assert w.flush()
        assert _rows(db) == [("r1", 1), ("r2", 2)]
        kept = [json.loads(x) for x in spool.read_text(encoding="utf-8").splitlines() if x.strip()]
        assert [k["k"] for k in kept] == ["r3", "r4"]           # 失败的那行及之后的行原样保留
        assert Path(str(spool) + ".bad").read_text(encoding="utf-8").strip() == "{not json"
    finally:
        w.close()
    spool.write_text(json.dumps({"k": "r5", "v": 5}) + "\n", encoding="utf-8")
    w2 = H.HistWriter(str(db), log=lambda m: None, idle_replay=3600)   # “重启”后回放
    w2.replayer = _replayer
    try:
        w2.request_replay()
        assert w2.flush()
        assert _rows(db)[-1] == ("r5", 5) and not spool.exists()
    finally:
        w2.close()


def test_concurrent_submitters_exact_count_with_external_lock_holder(tmp_path):
    db = tmp_path / "history.db"
    _mkdb(db)
    w = H.HistWriter(str(db), log=lambda m: None, busy_ms=30000, idle_replay=0.2)
    w.replayer = _replayer
    stop = threading.Event()

    def hog():      # 另一个连接（如界面清理）反复短时间占住写锁
        c = sqlite3.connect(db, isolation_level=None, timeout=30)
        while not stop.is_set():
            c.execute("BEGIN IMMEDIATE")
            time.sleep(0.05)
            c.execute("COMMIT")
            time.sleep(0.01)
        c.close()

    def worker(n):
        for i in range(80):
            w.submit(_ins(f"s{n}", i), spool_rec={"k": f"s{n}", "v": i}).result(60)

    h = threading.Thread(target=hog)
    h.start()
    ts = [threading.Thread(target=worker, args=(n,)) for n in range(12)]
    try:
        for t in ts:
            t.start()
        for t in ts:
            t.join(120)
    finally:
        stop.set()
        h.join(10)
    try:
        assert _wait(lambda: w.pending() == 0)
        rows = _rows(db)
        assert len(rows) == 12 * 80
        for n in range(12):
            assert sorted(v for k, v in rows if k == f"s{n}") == list(range(80))
    finally:
        w.close()


def test_submitter_context_travels_to_writer(tmp_path):
    import contextvars
    cv = contextvars.ContextVar("cv", default="none")
    db = tmp_path / "history.db"
    _mkdb(db)
    w = H.HistWriter(str(db), log=lambda m: None)
    try:
        cv.set("req-42")
        assert w.submit(lambda c: cv.get()).result(10) == "req-42"
    finally:
        w.close()


SERVER = RES / "server.py"


def test_server_history_writes_go_through_single_writer():
    src = SERVER.read_text(encoding="utf-8")
    tree = ast.parse(src)
    funcs = {n.name: n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
    users = sorted({f for f, n in funcs.items() for x in ast.walk(n)
                    if isinstance(x, ast.Call) and getattr(x.func, "id", "") == "_db"})
    # 只剩：启动迁移（写线程启动前）、只读查询、无写线程时的降级路径
    assert set(users) <= {"history_init", "history_conversations", "history_calls", "_hist_write"}, users
    assert "zero_histq.HistWriter" in src and "spool_rec=rec" in src
    rec = ast.get_source_segment(src, funcs["history_record"])
    assert "token" not in rec.lower() and "redact(result" in rec


def _load_atomic(tmp_path):
    src = SERVER.read_text(encoding="utf-8")
    tree = ast.parse(src)
    fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_atomic_text")

    class Gov(Exception):
        def __init__(self, code, msg):
            super().__init__(msg)
            self.code = code
    ns = {"os": os, "time": time, "tempfile": tempfile, "contextlib": contextlib, "Path": Path,
          "_gerr": lambda code, msg, nxt=None: Gov(code, msg), "disp": str}
    exec(compile(ast.Module([fn], []), "server_atomic", "exec"), ns)
    return ns["_atomic_text"], Gov


@pytest.mark.skipif(os.name != "nt", reason="Windows 共享模式语义")
def test_atomic_write_retries_while_reader_holds_file(tmp_path):
    atomic, _ = _load_atomic(tmp_path)
    p = tmp_path / "notes.md"
    p.write_text("old\n", encoding="utf-8")
    h = open(p, "rb")                        # 并发 read_file：未带 FILE_SHARE_DELETE，os.replace 会拒绝访问
    threading.Timer(0.3, h.close).start()
    atomic(p, "new\n")
    assert p.read_text(encoding="utf-8") == "new\n"
    assert not list(tmp_path.glob(".zero-write-*.tmp"))


@pytest.mark.skipif(os.name != "nt", reason="Windows 共享模式语义")
def test_atomic_write_busy_gives_structured_error(tmp_path):
    atomic, Gov = _load_atomic(tmp_path)
    p = tmp_path / "notes.md"
    p.write_text("old\n", encoding="utf-8")
    with open(p, "rb"):
        with pytest.raises(Gov) as ei:
            atomic(p, "new\n")
    assert ei.value.code == "FILE_BUSY"
    assert p.read_text(encoding="utf-8") == "old\n"
    assert not list(tmp_path.glob(".zero-write-*.tmp"))


def test_writer_module_is_shipped_everywhere():
    """zero_histq.py 必须随 server.py 一起释放：内嵌资源、EnvironmentSetup.Scripts、测试环境复制清单"""
    root = RES.parents[2]
    assert 'LogicalName="zero_histq.py"' in (root / "src" / "ZERO" / "ZERO.csproj").read_text(encoding="utf-8")
    assert '"zero_histq.py"' in (root / "src" / "ZERO" / "Services" / "EnvironmentSetup.cs").read_text(encoding="utf-8")
    import zvfix_env
    assert "zero_histq.py" in zvfix_env.SCRIPTS
    assert 'LogicalName="zero_events.py"' in (root / "src" / "ZERO" / "ZERO.csproj").read_text(encoding="utf-8")
    assert '"zero_events.py"' in (root / "src" / "ZERO" / "Services" / "EnvironmentSetup.cs").read_text(encoding="utf-8")
    assert "zero_events.py" in zvfix_env.SCRIPTS