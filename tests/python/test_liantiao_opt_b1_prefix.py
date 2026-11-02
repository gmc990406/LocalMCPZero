"""第 1 批 B1-B：稳定提示词前缀，以及派单前的 MCP 生产路由双防线。不调用真 grok。"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src" / "ZERO" / "Resources"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import zero_gov as G  # noqa: E402
import zero_liantiao as LT  # noqa: E402
import zero_task_runtime as TR  # noqa: E402
from test_liantiao_heal import _actor, _bind_ns, _exec, _fresh, _session, _task  # noqa: E402

FAKE = Path(__file__).resolve().parent / "fake_grok.cmd"
SESSION = "11111111-2222-4333-8444-555555555555"
SID = "LT-B1B"


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.delenv("ZERO_DATA_ROOT", raising=False)
    monkeypatch.delenv("MCP_JOBDIR", raising=False)
    LT.NS.clear()
    LT._RUNS.clear()
    LT._HALT.clear()
    LT._FORMAT.clear()
    yield
    LT.NS.clear()
    LT._RUNS.clear()
    LT._HALT.clear()
    LT._FORMAT.clear()


def _prefix(text: str) -> str:
    mark = LT._PREFIX_END
    at = text.index(mark)
    return text[: at + len(mark)]


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        [TR.ensure_git(), "-C", str(repo), *args],
        check=True, capture_output=True, stdin=subprocess.DEVNULL,
        creationflags=LT._NOWIN if __import__("os").name == "nt" else 0,
    )
    return proc.stdout.decode("utf-8", "replace")


class _FakeJob:
    h = None

    def add(self, _pid):
        return True

    def close(self):
        return None

    def kill(self):
        return None


class _FakeProc:
    pid = 4242

    def poll(self):
        return None

    def wait(self, timeout=None):
        return 0


def test_same_session_prefix_hash_ignores_task_and_checkpoint(tmp_path):
    gov = _fresh(tmp_path)
    actor = _actor()
    work = tmp_path / "source"
    job = tmp_path / "jobs"
    work.mkdir()
    (work / "keep.txt").write_text("base", encoding="utf-8")
    _bind_ns(gov, actor, work, job)
    _session(gov, SID, actor["key"])
    _task(gov, "T-0001", SID, actor["key"], "queued", workdir=str(work), title="甲", prompt="做甲", acceptance="过甲")
    _task(gov, "T-0002", SID, actor["key"], "queued", workdir=str(work), title="乙", prompt="做乙", acceptance="过乙")
    G.set_policy(gov, "liantiao.grok_exe", str(FAKE))

    first = LT._prepare_tree(LT._fetch(gov, "T-0001"), {})
    prompt_a = Path(job, "liantiao", "T-0001.prompt.md").read_text(encoding="utf-8")
    prefix_a = _prefix(prompt_a)
    assert prefix_a == LT._prompt_prefix(SID, bridge=True)
    for banned in ("T-0001", "T-0002", "做甲", "做乙"):
        assert banned not in prefix_a
    assert "task_nonce=" not in prefix_a
    assert ".context.json" not in prefix_a

    _exec(
        gov,
        "UPDATE liantiao_tasks SET state='done', acceptance_status='PASSED', worktree=?, branch=?,"
        " plan_id='P-B1', grok_session_id=?, context_mode='NEW' WHERE id='T-0001'",
        (str(first[0]), first[1], SESSION),
    )
    _exec(
        gov,
        "UPDATE liantiao_tasks SET plan_id='P-B1', depends_json='[\"T-0001\"]', context_mode='AUTO',"
        " context_from_task='T-0001' WHERE id='T-0002'",
    )
    second = LT._prepare_tree(LT._fetch(gov, "T-0002"), {})
    assert second[4] == "RESUME"
    prompt_b = Path(job, "liantiao", "T-0002.prompt.md").read_text(encoding="utf-8")
    prefix_b = _prefix(prompt_b)
    assert prefix_a == prefix_b
    assert prompt_a != prompt_b
    body_b = prompt_b[len(prefix_b):]
    assert "来源：T-0001" in body_b
    assert "交接内容：" in body_b and "交接引用：" in body_b
    assert body_b.index("交接内容：") < body_b.index("来源：T-0001")
    assert "T-0001" not in prefix_b and "T-0002" not in prefix_b

    digest = hashlib.sha256(prefix_a.encode("utf-8")).hexdigest()
    for tid in ("T-0001", "T-0002"):
        saved = json.loads(LT._prompt_hash_file(tid).read_text(encoding="utf-8"))
        assert saved["tid"] == tid
        assert saved["prefix_sha256"] == digest
        assert saved["prefix_chars"] == len(prefix_a)
        assert isinstance(saved["ts"], (int, float))
        assert LT._view(LT._fetch(gov, tid))["prefix_sha256"] == digest


def test_handoff_slots_do_not_change_fixed_prefix(tmp_path):
    sid = SID
    empty = LT._prompt_text("T-0001", sid, "甲", "做甲", "过甲", "nonce-a")
    filled = LT._prompt_text(
        "T-0002", sid, "乙", "做乙", "过乙", "nonce-b",
        handoff_body="交接全文\n第二行", handoff_ref="D:/handoff/note.md abcdef123",
    )
    prefix = LT._prompt_prefix(sid, bridge=False)
    assert empty.startswith(prefix) and filled.startswith(prefix)
    assert hashlib.sha256(prefix.encode()).hexdigest() == hashlib.sha256(_prefix(empty).encode()).hexdigest()
    assert hashlib.sha256(_prefix(empty).encode()).hexdigest() == hashlib.sha256(_prefix(filled).encode()).hexdigest()
    assert "交接全文" not in prefix and "abcdef123" not in prefix
    assert "T-0001" not in prefix and "nonce-a" not in prefix
    assert "交接内容：" in empty and "交接引用：" in empty
    ctx_a = tmp_path / "T-0001.context.json"
    ctx_b = tmp_path / "T-0002.context.json"
    ctx_a.write_text("{}", encoding="utf-8")
    ctx_b.write_text("{}", encoding="utf-8")
    parent = {"id": "T-0001", "report": "上一步已完成", "changed_files_json": "[]", "total_tokens": 0}
    checkpoint = LT._context_checkpoint(parent, "RESUME", {})
    with_ctx_empty = LT._prompt_text("T-0001", sid, "甲", "做甲", "过甲", "n1", ctx_a)
    with_ctx_filled = LT._prompt_text(
        "T-0002", sid, "乙", "做乙", "过乙", "n2", ctx_b,
        handoff_body="全文", handoff_ref="notes/hand.md deadbeef", checkpoint=checkpoint,
    )
    bridge = LT._prompt_prefix(sid, bridge=True)
    assert with_ctx_empty.startswith(bridge) and with_ctx_filled.startswith(bridge)
    assert "T-0001.context.json" not in bridge and "T-0002" not in bridge
    assert "上一步已完成" not in bridge
    assert with_ctx_filled.index("上一步已完成") > len(bridge)
    assert hashlib.sha256(bridge.encode()).hexdigest() == hashlib.sha256(_prefix(with_ctx_empty).encode()).hexdigest()
    assert hashlib.sha256(_prefix(with_ctx_empty).encode()).hexdigest() == hashlib.sha256(_prefix(with_ctx_filled).encode()).hexdigest()


def test_tools_are_sorted_deduped_and_deny_is_two_argv_items(tmp_path, monkeypatch):
    captured = []
    monkeypatch.setattr(LT.TR, "ensure_git", lambda: r"C:\git\cmd\git.exe")
    monkeypatch.setattr(LT, "resolve_proxy", lambda *_a, **_k: "")
    monkeypatch.setattr(LT, "_new_job", lambda: _FakeJob())
    monkeypatch.setattr(LT.subprocess, "Popen", lambda argv, **_k: captured.append(list(argv)) or _FakeProc())
    prompt = tmp_path / "prompt.md"
    prompt.write_text("x", encoding="utf-8")
    out = tmp_path / "T.out"
    _proc, _job, handle = LT._popen(
        {"grok_exe": r"C:\fake\grok.exe"}, prompt, tmp_path, out, "streaming-json",
        tools_json='["use_tool","read_file","use_tool"]',
    )
    handle.close()
    argv = captured[-1]
    assert argv[argv.index("--tools") + 1] == "read_file,use_tool"
    assert argv[-2:] == ["--deny", "MCPTool(*)"]
    _proc, _job, handle = LT._popen(
        {"grok_exe": str(FAKE)}, prompt, tmp_path, tmp_path / "cmd.out", "json",
        tools_json='["use_tool","read_file"]',
    )
    handle.close()
    joined = " ".join(captured[-1])
    assert "--deny" in joined and "MCPTool(*)" in joined
    assert "read_file,use_tool" in joined


def test_override_disables_servers_and_grok_dir_stays_out_of_snapshot(tmp_path):
    gov = _fresh(tmp_path)
    actor = _actor()
    work = tmp_path / "source"
    job = tmp_path / "jobs"
    work.mkdir()
    (work / "keep.txt").write_text("keep", encoding="utf-8")
    (work / ".grok").mkdir()
    (work / ".grok" / "config.toml").write_text("should-not-ship\n", encoding="utf-8")
    _bind_ns(gov, actor, work, job)
    _session(gov, SID, actor["key"])
    G.set_policy(gov, "liantiao.mcp_disable_servers", "extra_srv")
    _task(gov, "T-0001", SID, actor["key"], "queued", workdir=str(work), title="甲", prompt="做甲")
    prepared = LT._prepare_tree(LT._fetch(gov, "T-0001"), {})
    root = LT._git_worktree_root(Path(prepared[0]))
    text = (root / ".grok" / "config.toml").read_text(encoding="utf-8")
    assert '[mcp_servers.zero]\nurl = "http://127.0.0.1:9/mcp"\nenabled = false\n' in text
    assert '[mcp_servers.codegraph]\ncommand = "zero_mcp_disabled"\nenabled = false\n' in text
    assert '[mcp_servers.extra_srv]\ncommand = "zero_mcp_disabled"\nenabled = false\n' in text
    ok, why = LT._check_mcp_override(root / ".grok" / "config.toml", G.get_policy(gov))
    assert ok, why

    _exe, repo, commit, _rel = TR.prepare_snapshot(work, "T-SNAP")
    files = _git(repo, "ls-tree", "-r", "--name-only", commit)
    assert "keep.txt" in files
    assert ".grok" not in files
    (work / "change.txt").write_text("changed", encoding="utf-8")
    add = subprocess.run(
        [TR.ensure_git(), "-C", str(work), "add", "-A"],
        capture_output=True, stdin=subprocess.DEVNULL,
        creationflags=LT._NOWIN if __import__("os").name == "nt" else 0,
    )
    assert add.returncode == 0, add.stderr.decode("utf-8", "replace")
    status = _git(work, "status", "--porcelain")
    assert ".grok" not in status
    assert "change.txt" in status
    _git(work, "commit", "-m", "executor")
    committed = _git(work, "ls-tree", "-r", "--name-only", "HEAD")
    assert "change.txt" in committed and ".grok" not in committed


def test_hash_write_failure_does_not_block_prepare(tmp_path, monkeypatch):
    gov = _fresh(tmp_path)
    actor = _actor()
    work = tmp_path / "source"
    job = tmp_path / "jobs"
    work.mkdir()
    (work / "keep.txt").write_text("k", encoding="utf-8")
    _bind_ns(gov, actor, work, job)
    _session(gov, SID, actor["key"])
    _task(gov, "T-0001", SID, actor["key"], "queued", workdir=str(work), title="甲", prompt="做甲")
    real = TR.atomic_json

    def flaky(path, payload):
        if "prompt_hash" in str(path):
            raise OSError("disk full")
        return real(path, payload)

    monkeypatch.setattr(TR, "atomic_json", flaky)
    monkeypatch.setattr(LT.TR, "atomic_json", flaky)
    prepared = LT._prepare_tree(LT._fetch(gov, "T-0001"), {})
    assert Path(prepared[2]).is_file()
    assert (LT._git_worktree_root(Path(prepared[0])) / ".grok" / "config.toml").is_file()
    assert LT._view(LT._fetch(gov, "T-0001"))["prefix_sha256"] == ""


def _allow_help(monkeypatch):
    seen = []
    real = subprocess.Popen

    def popen(argv, *args, **kwargs):
        blob = " ".join(str(item) for item in (argv if isinstance(argv, (list, tuple)) else [argv]))
        seen.append(blob)
        if "--prompt-file" in blob:
            raise AssertionError("执行进程不该启动")
        return real(argv, *args, **kwargs)

    monkeypatch.setattr(LT.subprocess, "Popen", popen)
    return seen


def _queued(tmp_path, tid: str):
    gov = _fresh(tmp_path)
    actor = _actor()
    work = tmp_path / "source"
    job = tmp_path / "jobs"
    work.mkdir()
    (work / "keep.txt").write_text("k", encoding="utf-8")
    _bind_ns(gov, actor, work, job)
    _session(gov, SID, actor["key"])
    G.set_policy(gov, "liantiao.enabled", "1")
    G.set_policy(gov, "liantiao.grok_exe", str(FAKE))
    G.set_policy(gov, "liantiao.workroot", str(work))
    G.set_policy(gov, "ui.stop", "0")
    _task(gov, tid, SID, actor["key"], "queued", workdir=str(work), title="甲", prompt="做甲")
    return gov, work, job


def test_missing_or_enabled_only_override_refuses_dispatch(tmp_path, monkeypatch):
    cases = {
        "delete": "缺少 .grok/config.toml",
        "enabled-only": "缺少 url 或 command",
    }
    for how, expect in cases.items():
        gov, _work, _job = _queued(tmp_path / how, "T-0001")
        seen = _allow_help(monkeypatch)
        real_prepare = LT._prepare_tree

        def wrapped(row, pol, how=how):
            result = real_prepare(row, pol)
            cfg = LT._git_worktree_root(Path(result[0])) / ".grok" / "config.toml"
            if how == "delete":
                cfg.unlink()
            else:
                cfg.write_text(
                    "[mcp_servers.zero]\nenabled = false\n[mcp_servers.codegraph]\nenabled = false\n",
                    encoding="utf-8",
                )
            return result

        monkeypatch.setattr(LT, "_prepare_tree", wrapped)
        LT._launch_locked("T-0001", True)
        row = LT._fetch(gov, "T-0001")
        assert row["state"] == "failed", row["fail_reason"]
        assert row["report_code"] == "EXECUTOR_MCP_PROD_ROUTE"
        assert "SEC-3(b)" in (row["fail_reason"] or "")
        assert expect in (row["fail_reason"] or "")
        assert not any("--prompt-file" in item for item in seen)
        monkeypatch.setattr(LT, "_prepare_tree", real_prepare)


def _route_stub(path: Path, payload: Path) -> None:
    # cmd 的 echo 会吃掉引号，括号还会截断 if 块。把 JSON 放文件里再 type 出来。
    path.write_text(
        "@echo off\r\n"
        'if /I "%~1"=="inspect" (\r\n'
        f'  type "{payload}"\r\n'
        "  exit /b 0\r\n"
        ")\r\n"
        "echo help\r\n"
        "exit /b 0\r\n",
        encoding="ascii",
    )


def test_fake_grok_skips_inspect_and_open_mcp_refuses(tmp_path, monkeypatch):
    bad_json = tmp_path / "bad.json"
    good_json = tmp_path / "good.json"
    bad_json.write_text('{"mcpServers":[{"name":"zero"}]}\n', encoding="ascii")
    good_json.write_text('{"mcpServers":[]}\n', encoding="ascii")
    bad = tmp_path / "route_stub.cmd"
    good = tmp_path / "route_stub_ok.cmd"
    _route_stub(bad, bad_json)
    _route_stub(good, good_json)
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / ".git").mkdir()
    LT._write_mcp_override(wt, {})
    logical = LT._spawn_args(tmp_path / "p.md", wt, "json")
    policy = {"liantiao.preflight_inspect": "1"}
    ok, why = LT._preflight_mcp_route(str(FAKE), logical, wt, policy)
    assert ok, why
    ok, why = LT._preflight_mcp_route(str(good), logical, wt, policy)
    assert ok, why
    ok, why = LT._preflight_mcp_route(str(bad), logical, wt, policy)
    assert ok is False and "SEC-3(c)" in why and "mcpServers" in why

    gov, _work, _job = _queued(tmp_path / "launch", "T-0009")
    G.set_policy(gov, "liantiao.grok_exe", str(bad))
    G.set_policy(gov, "liantiao.preflight_inspect", "1")
    seen = _allow_help(monkeypatch)
    LT._launch_locked("T-0009", True)
    row = LT._fetch(gov, "T-0009")
    assert row["state"] == "failed"
    assert row["report_code"] == "EXECUTOR_MCP_PROD_ROUTE"
    assert "SEC-3(c)" in (row["fail_reason"] or "")
    assert not any("--prompt-file" in item for item in seen)


def test_valid_override_reaches_fake_grok_with_deny(tmp_path, monkeypatch):
    gov, _work, job = _queued(tmp_path, "T-0001")
    monkeypatch.setenv("LIANTIAO_FAKE_MODE", "ok")
    monkeypatch.setenv("LIANTIAO_FAKE_SLEEP", "0.05")
    monkeypatch.setenv("LIANTIAO_FAKE_COST", "0")
    LT._launch_locked("T-0001", True)
    # 状态和失败原因分两次提交。等到原因落库，避免读到中间态。
    deadline = time.time() + 15
    row = None
    while time.time() < deadline:
        row = LT._fetch(gov, "T-0001")
        if row["state"] in {"done", "failed", "blocked", "interrupted"} and (row["fail_reason"] or ""):
            break
        time.sleep(0.05)
    assert row is not None and row["state"] == "failed", (row["state"] if row else None, row["report_code"] if row else None)
    assert row["report_code"] != "EXECUTOR_MCP_PROD_ROUTE"
    assert "REPORT_CHANNEL_FAILED" in (row["fail_reason"] or ""), (row["fail_reason"], row["report_code"], row["progress_json"])
    cfg = Path(row["worktree"]) / ".grok" / "config.toml"
    if not cfg.is_file():
        cfg = LT._git_worktree_root(Path(row["worktree"])) / ".grok" / "config.toml"
    text = cfg.read_text(encoding="utf-8")
    assert 'url = "http://127.0.0.1:9/mcp"' in text and "enabled = false" in text
    assert LT._view(row)["prefix_sha256"]
    prompt = (job / "liantiao" / "T-0001.prompt.md").read_text(encoding="utf-8")
    assert prompt.startswith(LT._prompt_prefix(SID, bridge=True))
    assert "T-0001" not in _prefix(prompt)
