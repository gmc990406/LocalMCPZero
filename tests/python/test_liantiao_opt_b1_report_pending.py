"""第 1 批 B1-F：终态视图不再残留 REPORT_PENDING，隔离交回走本地结果助手。

不连生产 MCP，不启动 ZERO.exe，不按进程名结束进程。
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
RES = ROOT / "src" / "ZERO" / "Resources"
sys.path.insert(0, str(RES))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import zero_gov as G  # noqa: E402
import zero_liantiao as LT  # noqa: E402
from test_liantiao_heal import _actor, _bind_ns, _fresh, _one, _session, _task  # noqa: E402

FAKE = Path(__file__).resolve().parent / "fake_grok.py"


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


def test_terminal_view_has_no_report_pending(tmp_path):
    gov = _fresh(tmp_path)
    actor = _actor()
    work = tmp_path / "work"
    _bind_ns(gov, actor, work)
    _session(gov, "LT-V", actor["key"])
    _task(gov, "T-OK", "LT-V", actor["key"], "done", status="DONE", report="做好了", report_code="REPORT_PENDING")
    _task(gov, "T-BAD", "LT-V", actor["key"], "failed", status="FAILED", report="没做成", report_code="REPORT_PENDING")
    _task(gov, "T-BLOCK", "LT-V", actor["key"], "blocked", status="BLOCKED", report="卡住了", report_code="REPORT_PENDING")
    _task(
        gov, "T-NO", "LT-V", actor["key"], "failed", report_code="REPORT_PENDING",
        fail_reason="REPORT_CHANNEL_FAILED：未交回结果",
    )
    _task(gov, "T-STOP", "LT-V", actor["key"], "stopped", report_code="REPORT_PENDING")
    _task(gov, "T-CLOSE", "LT-V", actor["key"], "closed", report_code="REPORT_PENDING")
    _task(gov, "T-RUN", "LT-V", actor["key"], "running", report_code="REPORT_PENDING")

    assert LT.get_status(actor, "LT-V", "T-OK")["report_code"] == "REPORT_RECEIVED"
    assert LT._view(LT._fetch(gov, "T-BAD"))["report_code"] == "EXECUTION_FAILED"
    assert LT._view(LT._fetch(gov, "T-BLOCK"))["report_code"] == "REPORT_RECEIVED"
    assert LT.get_status(actor, "LT-V", "T-NO")["report_code"] == "REPORT_CHANNEL_FAILED"
    assert LT._view(LT._fetch(gov, "T-STOP"))["report_code"] == "NEEDS_RECONCILIATION"
    assert LT._view(LT._fetch(gov, "T-CLOSE"))["report_code"] == "NEEDS_RECONCILIATION"
    assert LT.get_status(actor, "LT-V", "T-RUN")["report_code"] == "REPORT_PENDING"
    stored = {}
    for tid in ("T-OK", "T-NO", "T-RUN"):
        stored[tid] = _one(gov, "SELECT report_code FROM liantiao_tasks WHERE id=?", (tid,))["report_code"]
    assert stored == {"T-OK": "REPORT_PENDING", "T-NO": "REPORT_PENDING", "T-RUN": "REPORT_PENDING"}


def test_orphan_recovery_view(tmp_path):
    gov = _fresh(tmp_path)
    actor = _actor()
    work = tmp_path / "work"
    job = tmp_path / "jobs"
    _bind_ns(gov, actor, work, job)
    _session(gov, "LT-O", actor["key"])
    _task(gov, "T-O", "LT-O", actor["key"], "running", pid=2_000_000_001, submit_nonce="n-o")
    LT._recover_orphans(gov)
    missing = LT.get_status(actor, "LT-O", "T-O")
    assert missing["state"] == "interrupted"
    assert missing["report_code"] == "NEEDS_RECONCILIATION"
    assert missing["report_code"] != "REPORT_PENDING"

    _task(gov, "T-R", "LT-O", actor["key"], "running", pid=2_000_000_002, submit_nonce="n-r")
    LT.write_result_envelope(job / "liantiao" / "results", {
        "session_id": "LT-O", "task_id": "T-R", "status": "DONE", "report": "恢复",
        "changed_files": ["b.txt"], "checksum": "", "completed_at": time.time(), "nonce": "n-r",
    })
    LT._recover_orphans(gov)
    restored = LT.get_status(actor, "LT-O", "T-R")
    assert restored["state"] == "done" and restored["report"] == "恢复"
    assert restored["status"] == "DONE"
    assert restored["report_code"] == "REPORT_RECEIVED"
    assert restored["acceptance_status"] == "PENDING"


def test_local_only_hides_discovery_tools_and_fake_grok_hands_back(tmp_path, monkeypatch):
    monkeypatch.setenv("ZERO_LIANTIAO_LOCAL_ONLY", "1")
    gov = _fresh(tmp_path)
    actor = _actor()
    work = tmp_path / "work"
    job = tmp_path / "jobs"
    _bind_ns(gov, actor, work, job)
    _session(gov, "LT-L", actor["key"])
    monkeypatch.setattr(LT.GC, "cli_info", lambda _exe: {"supports_tool_filter": True, "version": "fake", "mcp_server_names": []})
    monkeypatch.setattr(
        LT.GC, "observed_catalog",
        lambda _path: {"names": ["run_terminal_command", "read_file", "use_tool", "search_tool"]},
    )
    monkeypatch.setattr(LT, "_executor_ready", lambda *_a, **_k: (True, "", ""))
    monkeypatch.setattr(LT, "_launch_locked", lambda *_a, **_k: None)
    got = LT.dispatch(
        actor, "LT-L", "本地", "只交回本地结果", str(work), "完成",
        tools_json='["read_file","run_terminal_command","use_tool","search_tool"]',
    )
    assert got["ok"], got
    stored = json.loads(LT._fetch(gov, got["id"])["tools_json"])
    assert stored == ["read_file", "run_terminal_command"]
    assert "search_tool" not in stored and "use_tool" not in stored

    ctx = job / "liantiao" / "T-1.context.json"
    result = job / "liantiao" / "results" / "T-1.json"
    ctx.parent.mkdir(parents=True, exist_ok=True)
    ctx.write_text(json.dumps({
        "task_id": "T-1", "session_id": "LT-L", "nonce": "kept-out",
        "result_path": str(result), "progress_path": str(job / "liantiao" / "results" / "T-1.progress.json"),
    }, ensure_ascii=False), encoding="utf-8")
    text = LT._prompt_text("T-1", "LT-L", "标题", "去做", "要能跑", "nonce-1", ctx)
    assert "本地结果助手" in text and "不要调用 MCP 工具" in text
    assert "search_tool" not in text and "use_tool" not in text
    assert "liantiao_submit" not in text and "liantiao_progress" not in text
    prompt = job / "prompt.md"
    prompt.write_text(text, encoding="utf-8")
    env = os.environ.copy()
    env["ZERO_LIANTIAO_LOCAL_ONLY"] = "1"
    env["LIANTIAO_FAKE_MODE"] = "ok"
    env["LIANTIAO_FAKE_SLEEP"] = "0"
    proc = subprocess.run(
        [sys.executable, str(FAKE), "--prompt-file", str(prompt), "--cwd", str(work), "--output-format", "json"],
        cwd=str(work), env=env, capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    envelope = json.loads(result.read_text(encoding="utf-8"))
    assert envelope["status"] == "DONE" and envelope["task_id"] == "T-1"
    assert envelope["session_id"] == "LT-L" and envelope["report"] == "完成且已验证"
    assert "kept-out" not in proc.stdout


def test_capability_probe_does_not_consume_task_sleep(tmp_path):
    env = os.environ.copy()
    env["LIANTIAO_FAKE_MODE"] = "hang"
    env["LIANTIAO_FAKE_SLEEP"] = "30"
    env.pop("ZERO_LIANTIAO_LOCAL_ONLY", None)
    started = time.monotonic()
    proc = subprocess.run(
        [sys.executable, str(FAKE), "--version"],
        cwd=str(tmp_path), env=env, capture_output=True, text=True, timeout=5,
    )
    assert proc.returncode == 0 and "fake-grok" in proc.stdout
    inspected = subprocess.run(
        [sys.executable, str(FAKE), "inspect", "--json"],
        cwd=str(tmp_path), env=env, capture_output=True, text=True, timeout=5,
    )
    assert inspected.returncode == 0 and "mcpServers" in inspected.stdout
    assert time.monotonic() - started < 5
    assert not (tmp_path / "child.pid").exists()
    assert not (tmp_path / "env.txt").exists()


def test_skip_mcp_unchanged_without_local_only(tmp_path, monkeypatch):
    monkeypatch.delenv("ZERO_LIANTIAO_LOCAL_ONLY", raising=False)
    monkeypatch.delenv("MCP_PORT", raising=False)
    monkeypatch.delenv("MCP_TOKEN", raising=False)
    assert LT._skip_mcp(r"C:\tools\fake_grok.cmd") is True
    assert LT._skip_mcp(r"C:\tools\grok.exe") is True
    monkeypatch.setenv("MCP_PORT", "19500")
    assert LT._skip_mcp(r"C:\tools\grok.exe") is True
    monkeypatch.setenv("MCP_TOKEN", "token")
    assert LT._skip_mcp(r"C:\tools\grok.exe") is False
    assert LT._skip_mcp(r"C:\tools\fake_grok.cmd") is True
    bare = LT._prompt_text("T-9", "LT-A", "标题", "去做", "要能跑", "nonce-1")
    assert "liantiao_progress" in bare and "liantiao_submit" in bare

    monkeypatch.setenv("ZERO_LIANTIAO_LOCAL_ONLY", "1")
    assert LT._skip_mcp(r"C:\tools\grok.exe") is True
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
    monkeypatch.setenv("MCP_TOKEN", "not-sent")
    monkeypatch.setattr(LT, "_check_login", lambda _exe: ({"ok": True, "reason": "", "fix": ""}, "file"))
    called = {"n": 0}

    def boom(*_a, **_k):
        called["n"] += 1
        raise AssertionError("本地交回不应握手 MCP")

    monkeypatch.setattr(LT, "_mcp_probe", boom)
    ok, why, _fix = LT._executor_ready(gov, "grok_build")
    assert ok and why == "" and called["n"] == 0
    health = _one(gov, "SELECT state, detail FROM liantiao_mcp_health WHERE id=1")
    assert health["state"] == "本地回传可用" and "本地结果助手" in health["detail"]


def test_without_local_only_fake_grok_does_not_hand_back(tmp_path, monkeypatch):
    monkeypatch.delenv("ZERO_LIANTIAO_LOCAL_ONLY", raising=False)
    ctx = tmp_path / "T-9.context.json"
    result = tmp_path / "T-9.json"
    ctx.write_text(json.dumps({
        "task_id": "T-9", "session_id": "LT-A", "nonce": "n",
        "result_path": str(result), "progress_path": str(tmp_path / "T-9.progress.json"),
    }), encoding="utf-8")
    text = LT._prompt_text("T-9", "LT-A", "标题", "去做", "要能跑", "", ctx)
    assert "liantiao_submit" in text and "liantiao_progress" in text
    prompt = tmp_path / "prompt.md"
    prompt.write_text(text, encoding="utf-8")
    env = os.environ.copy()
    env.pop("ZERO_LIANTIAO_LOCAL_ONLY", None)
    env["LIANTIAO_FAKE_MODE"] = "ok"
    env["LIANTIAO_FAKE_SLEEP"] = "0"
    proc = subprocess.run(
        [sys.executable, str(FAKE), "--prompt-file", str(prompt), "--cwd", str(tmp_path), "--output-format", "json"],
        cwd=str(tmp_path), env=env, capture_output=True, text=True, timeout=15,
    )
    assert proc.returncode == 0, proc.stderr
    assert not result.exists()
