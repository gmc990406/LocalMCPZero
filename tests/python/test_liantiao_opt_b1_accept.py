"""B1-D：验收命令只走 argv，派单校验，DONE 后在 git archive 副本里重跑。"""
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
RES = ROOT / "src" / "ZERO" / "Resources"
sys.path.insert(0, str(RES))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import zero_accept as ZA  # noqa: E402
import zero_gov as G  # noqa: E402
import zero_liantiao as LT  # noqa: E402
import zero_ui as UI  # noqa: E402
import test_liantiao_t3_dispatch as T3  # noqa: E402

_NOWIN = 0x08000000


@pytest.fixture(autouse=True)
def _reset():
    LT._END_HOOKS.clear()
    LT._CHECK_FN.clear()
    LT._HALT.clear()
    LT._GOV.clear()
    LT._FORMAT.clear()
    yield
    T3._stop_runs()
    LT._END_HOOKS.clear()
    LT._CHECK_FN.clear()
    LT._HALT.clear()
    LT._GOV.clear()
    LT._FORMAT.clear()
    LT.NS.clear()
    UI.NS.clear()


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True, capture_output=True, stdin=subprocess.DEVNULL, creationflags=_NOWIN,
    )
    return proc.stdout.decode("utf-8", "replace")


def _repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "-b", "main", str(path)],
        check=True, capture_output=True, creationflags=_NOWIN,
    )
    _git(path, "config", "user.email", "b1d@example.com")
    _git(path, "config", "user.name", "b1d")
    _git(path, "config", "core.autocrlf", "false")
    (path / "check_ok.py").write_text(
        "import os\n"
        "open('ran.txt','w',encoding='utf-8').write('ok\\n')\n"
        "print('KEY=' + os.environ.get('OPENAI_API_KEY',''))\n"
        "print('MODEL=' + os.environ.get('ZERO_ACCEPT_NO_MODEL',''))\n",
        encoding="utf-8",
    )
    (path / "check_fail.py").write_text("raise SystemExit(4)\n", encoding="utf-8")
    (path / "check_sleep.py").write_text("import time\ntime.sleep(20)\n", encoding="utf-8")
    (path / "check_big.py").write_text("print('x' * 5000)\n", encoding="utf-8")
    _git(path, "add", "check_ok.py", "check_fail.py", "check_sleep.py", "check_big.py")
    _git(path, "commit", "-m", "accept fixtures")
    return path


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _side(data: Path, tid: str) -> dict:
    path = data / "liantiao" / "opt" / "tasks" / f"{tid}.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _wait_verify(data: Path, tid: str, timeout: float = 40) -> dict:
    path = data / "liantiao" / "opt" / "tasks" / f"{tid}.json"
    end = time.time() + timeout
    last = ""
    while time.time() < end:
        if path.is_file():
            try:
                doc = json.loads(path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                time.sleep(0.05)
                continue
            verify = doc.get("verify")
            if isinstance(verify, dict) and "rc" in verify:
                return doc
            last = json.dumps(doc, ensure_ascii=False)[:400]
        time.sleep(0.1)
    raise AssertionError(f"{tid} 没有写入 verify：{last}")


def _session(tmp_path: Path, repo: Path, monkeypatch):
    gov = T3._fresh(tmp_path)
    actor = T3._actor()
    job = tmp_path / "jobs"
    T3._bind(gov, actor, repo, job, monkeypatch)
    monkeypatch.setattr(
        LT.GC, "cli_info",
        lambda _exe: {"version": "fake", "supports_tool_filter": False, "mcp_server_names": []},
    )
    gate = T3._listen()
    sid, _code, sock = T3._activate(
        gov, actor, "custom", f"http://127.0.0.1:{gate.getsockname()[1]}",
    )
    return gov, actor, sid, gate, sock


def test_gate_allow_shell_path_and_timeout(tmp_path):
    wd = tmp_path / "wt"
    wd.mkdir()
    inside = wd / "check_ok.py"
    inside.write_text("print(1)\n", encoding="utf-8")
    outside = tmp_path / "outside.py"
    outside.write_text("print(1)\n", encoding="utf-8")

    passed = [
        ["pytest", "-q"],
        ["dotnet", "test"],
        ["node", "app.js"],
        ["python", "-c", "print(1)"],
        ["git", "status"],
        ["git", "diff", "--", "README.md"],
        ["git", "log"],
        ["git", "show"],
        ["npm", "test"],
        ["npm", "test", "--", "unit"],
        ["python", "check_ok.py"],
    ]
    for argv in passed:
        got = ZA.gate(argv, wd)
        assert got["action"] == "ok" and got["runnable"] is True, (argv, got)
        assert got["timeout"] == ZA.DEFAULT_TIMEOUT

    as_text = ZA.gate(json.dumps(["pytest", "-q"]), wd)
    assert as_text["action"] == "ok" and as_text["argv"] == ["pytest", "-q"]

    missing = ZA.gate("", wd)
    assert missing["action"] == "warn" and "未提供验收命令" in missing["warning"]
    assert ZA.gate([], wd)["action"] == "warn"
    assert ZA.gate(None, wd)["action"] == "warn"

    rejected = [
        (["git", "push"], "git"),
        (["git", "--no-pager", "status"], "git"),
        (["npm", "install"], "npm"),
        ("pytest -q", "argv"),
        (["python", "check_ok.py", "|", "more"], "管道"),
        (["python", "check_ok.py", ">", "out.txt"], "重定向"),
        (["python", "check_ok.py", "&&", "python", "check_fail.py"], "连接符"),
        (["python", "-c", "import os; print(1)"], "连接符"),
        (["python", "../outside.py"], ".."),
        (["python", str(outside)], "越出"),
        (["pytest", "--rootdir=" + str(outside)], "越出"),
        (["python", "sub/../../outside.py"], ".."),
    ]
    for argv, hint in rejected:
        got = ZA.gate(argv, wd, 30)
        assert got["action"] == "reject" and got["runnable"] is False, (argv, got)
        assert hint in got["reason"], (argv, got)

    rewritten = ZA.gate(["python", str(inside)], wd)
    assert rewritten["action"] == "ok"
    assert rewritten["argv"] == ["python", "check_ok.py"]
    flagged = ZA.gate(["pytest", "--rootdir=" + str(wd)], wd)
    assert flagged["action"] == "ok" and flagged["argv"][1] == "--rootdir=."

    too_long = ZA.gate(["pytest", "-q"], wd, 901)
    assert too_long["action"] == "reject" and "900" in too_long["reason"]
    assert ZA.gate(["pytest", "-q"], wd, 0)["timeout"] == 300
    assert ZA.gate(["pytest", "-q"], wd, 12)["timeout"] == 12
    assert ZA.gate(["pytest", "-q"], wd, -1)["action"] == "reject"


def test_enforcement_and_allow_file(tmp_path, monkeypatch):
    data = tmp_path / "data"
    monkeypatch.setenv("ZERO_DATA_ROOT", str(data))
    opt = data / "liantiao" / "opt"
    wd = tmp_path / "wt"
    wd.mkdir()

    _write_json(opt / "accept_allow.json", {"allow": [{"program": "pytest"}]})
    assert ZA.gate(["pytest", "-q"], wd)["action"] == "ok"
    blocked = ZA.gate(["python", "-c", "print(1)"], wd)
    assert blocked["action"] == "reject" and "白名单" in blocked["reason"]
    _write_json(opt / "accept_allow.json", {"allow": []})
    assert ZA.gate(["pytest", "-q"], wd)["action"] == "reject"

    (opt / "accept_allow.json").unlink()
    _write_json(opt / "enforcement.json", {"accept_cmd": "warn", "accept_cmd_required": "reject"})
    missing = ZA.gate(None, wd)
    assert missing["action"] == "reject" and missing["reason"] == "缺少验收命令"
    warned = ZA.gate(["git", "push"], wd)
    assert warned["action"] == "warn" and warned["runnable"] is True
    assert "git" in warned["warning"]
    shell = ZA.gate(["python", "a.py", "|", "more"], wd)
    assert shell["action"] == "warn" and shell["runnable"] is False

    _write_json(opt / "enforcement.json", {"accept_cmd": "off", "accept_cmd_required": "off"})
    assert ZA.gate(None, wd)["action"] == "skip"
    assert ZA.gate(["git", "push"], wd)["action"] == "ok"
    still = ZA.gate(["python", "a.py", ">", "out.txt"], wd)
    assert still["runnable"] is False
    assert ZA.gate(["pytest", "-q"], wd, 901)["action"] == "reject"

    _write_json(opt / "enforcement.json", {"accept_cmd": "nope", "accept_cmd_required": "nope"})
    assert ZA.enforcement_mode() == "reject"
    assert ZA.required_mode() == "warn"
    assert ZA.gate(["git", "push"], wd)["action"] == "reject"


def test_archive_success_failure_timeout_and_sidecar(tmp_path, monkeypatch):
    data = tmp_path / "data"
    monkeypatch.setenv("ZERO_DATA_ROOT", str(data))
    monkeypatch.setenv("OPENAI_API_KEY", "sk-accept-should-not-leak")
    monkeypatch.setenv("MCP_TOKEN", "mcp-secret")
    repo = _repo(tmp_path / "repo")
    head = _git(repo, "rev-parse", "HEAD").strip()

    ok = ZA.run_archived("T-ok", repo, ["python", "check_ok.py"], 30)
    assert ok["passed"] is True and ok["rc"] == 0, ok
    assert ok["commit"] == head
    assert ok["duration_s"] >= 0
    export = Path(ok["export_dir"])
    assert export.is_dir()
    expect_root = (Path(tempfile.gettempdir()) / "zero_accept" / "T-ok").resolve()
    assert export.parent.resolve() == expect_root
    assert (export / "ran.txt").read_text(encoding="utf-8") == "ok\n"
    assert not (repo / "ran.txt").exists()
    assert "KEY=" in ok["tails"]["stdout"] and "sk-accept-should-not-leak" not in ok["tails"]["stdout"]
    assert "MODEL=1" in ok["tails"]["stdout"]
    assert "mcp-secret" not in json.dumps(ok, ensure_ascii=False)

    bad = ZA.run_archived("T-bad", repo, ["python", "check_fail.py"], 30)
    assert bad["passed"] is False and bad["rc"] == 4, bad
    assert bad["commit"] == head

    huge = ZA.run_archived("T-big", repo, ["python", "check_big.py"], 30)
    assert huge["passed"] is True, huge
    assert len(huge["tails"]["stdout"]) <= 4000
    assert huge["tails"]["stdout"].count("x") >= 3990

    slow = ZA.run_archived("T-slow", repo, ["python", "check_sleep.py"], 1)
    assert slow["timed_out"] is True and slow["passed"] is False, slow
    assert slow["rc"] == 124
    assert slow["duration_s"] < 12, slow
    assert "验收命令超时" in slow["tails"]["stderr"]

    refused = ZA.run_archived("T-shell", repo, ["python", "check_ok.py", ">", "out.txt"], 30)
    assert refused["passed"] is False and "重定向" in refused["reason"]
    assert not (repo / "out.txt").exists()
    over = ZA.run_archived("T-over", repo, ["python", "check_ok.py"], 901)
    assert over["passed"] is False and "900" in over["reason"]

    decision = ZA.gate(["python", "check_ok.py"], repo, 30)
    ZA.persist("T-side", decision)
    row = {"id": "T-side", "worktree": str(repo)}
    first = ZA.rerun(row)
    assert first["ok"] is True and first["verify"]["passed"] is True, first
    assert first["verify"]["commit"] == head
    assert set(first["verify"]) >= {"rc", "passed", "duration_s", "commit", "ts", "tails"}
    first_dir = Path(first["export_dir"])
    second = ZA.rerun(row)
    second_dir = Path(second["export_dir"])
    assert first_dir.is_dir() and second_dir.is_dir() and first_dir != second_dir
    doc = _side(data, "T-side")
    assert doc["verify"]["rc"] == 0 and doc["verify"]["passed"] is True
    assert doc["verify"]["commit"] == head
    assert len(doc["verify"]["tails"]["stdout"]) <= 4000
    assert first_dir.as_posix() in [Path(p).as_posix() for p in doc["exports"]]
    assert second_dir.as_posix() in [Path(p).as_posix() for p in doc["exports"]]
    summary = ZA.summary("T-side")
    assert summary["passed"] is True and "tails" not in summary

    ZA.persist("T-auto", decision)
    auto_row = {"id": "T-auto", "worktree": str(repo)}
    auto = ZA.auto_once(auto_row)
    again = ZA.auto_once(auto_row)
    assert auto["passed"] is True and again["commit"] == auto["commit"]
    auto_doc = _side(data, "T-auto")
    assert auto_doc["auto_verified"] is True and len(auto_doc["exports"]) == 1


def test_dispatch_reject_warn_and_auto_verify(tmp_path, monkeypatch):
    data = tmp_path / "data"
    repo = _repo(data / "work" / "repo")
    monkeypatch.setenv("ZERO_DATA_ROOT", str(data))
    monkeypatch.setenv("OPENAI_API_KEY", "sk-dispatch-leak")
    monkeypatch.setenv("LIANTIAO_FAKE_MODE", "ok")
    monkeypatch.setenv("LIANTIAO_FAKE_SLEEP", "8")
    gov, actor, sid, gate, sock = _session(tmp_path, repo, monkeypatch)
    opt = data / "liantiao" / "opt"
    try:
        _write_json(opt / "enforcement.json", {"accept_cmd_required": "reject"})
        required = LT.dispatch(actor, sid, "缺命令", "做一点事", str(repo), "要有验收")
        assert required["ok"] is False and required["code"] == "ACCEPT_CMD_REJECTED"
        assert "缺少验收命令" in required["reason"]
        assert T3._rows(gov, "SELECT id FROM liantiao_tasks") == []

        (opt / "enforcement.json").unlink()
        pushed = LT.dispatch(
            actor, sid, "推远程", "不要推", str(repo), "不过",
            accept_cmd=["git", "push"],
        )
        assert pushed["ok"] is False and pushed["code"] == "ACCEPT_CMD_REJECTED"
        assert "git" in pushed["reason"]
        piped = LT.dispatch(
            actor, sid, "管道", "不要跑", str(repo), "不过",
            accept_cmd='["python","check_ok.py","|","more"]',
        )
        assert piped["code"] == "ACCEPT_CMD_REJECTED" and "管道" in piped["reason"]
        escaped = LT.dispatch(
            actor, sid, "越界", "不要跑", str(repo), "不过",
            accept_cmd=["python", str(tmp_path / "outside.py")],
        )
        assert escaped["code"] == "ACCEPT_CMD_REJECTED" and "越出" in escaped["reason"]
        limited = LT.dispatch(
            actor, sid, "超时", "不要跑", str(repo), "不过",
            accept_cmd=["python", "check_ok.py"], accept_timeout=901,
        )
        assert limited["code"] == "ACCEPT_CMD_REJECTED" and "900" in limited["reason"]
        assert T3._rows(gov, "SELECT id FROM liantiao_tasks") == []

        _write_json(opt / "enforcement.json", {"accept_cmd": "warn"})
        monkeypatch.setenv("LIANTIAO_FAKE_SLEEP", "0.4")
        warned = LT.dispatch(
            actor, sid, "只告警", "先别当真", str(repo), "不过",
            accept_cmd=["git", "push"],
        )
        assert warned["ok"] is True and "git" in warned.get("accept_warning", ""), warned
        warned_doc = _side(data, warned["id"])
        assert warned_doc["runnable"] is True and warned_doc["accept_cmd"] == ["git", "push"]
        T3._wait_row(gov, warned["id"], {"failed"}, timeout=20)
        assert "verify" not in _side(data, warned["id"])

        (opt / "enforcement.json").unlink()
        monkeypatch.setenv("LIANTIAO_FAKE_SLEEP", "8")
        LT.NS["_actor"] = lambda: dict(actor)
        missing_text = LT.liantiao_dispatch(sid, "没写验收", "做一点事", str(repo), "过")
        missing_body = json.loads(missing_text)
        assert missing_body["ok"] is True
        assert "未提供验收命令" in missing_body["message"]
        assert "未提供验收命令" in missing_body["accept_warning"]

        good = LT.dispatch(
            actor, sid, "验收", "跑检查", str(repo), "脚本通过",
            accept_cmd=["python", "check_ok.py"], accept_timeout=30,
        )
        assert good["ok"] and good["id"], good
        T3._wait_row(gov, good["id"], {"running"}, timeout=20)
        early = LT.verify_accept(actor, good["id"])
        assert early["ok"] is False and early["code"] == "NOT_READY"
        with pytest.raises(G.GovError) as pending:
            LT.liantiao_verify(good["id"])
        assert pending.value.code == "NOT_READY"

        assert LT.submit_result(actor, sid, good["id"], "做完了", ["check_ok.py"], "DONE")["ok"]
        done = T3._wait_row(gov, good["id"], {"done"}, timeout=25)
        doc = _wait_verify(data, good["id"])
        verify = doc["verify"]
        assert verify["passed"] is True and verify["rc"] == 0, verify
        assert verify["commit"] and verify["duration_s"] >= 0 and verify["ts"]
        assert "sk-dispatch-leak" not in json.dumps(verify, ensure_ascii=False)
        assert "MODEL=1" in verify["tails"]["stdout"]
        exported = Path(doc["export_dir"])
        assert (exported / "ran.txt").read_text(encoding="utf-8") == "ok\n"
        assert not (repo / "ran.txt").exists()
        assert not (Path(done["worktree"]) / "ran.txt").exists()
        kept = exported

        status = LT.get_status(actor, sid, good["id"])
        assert status["verify"]["passed"] is True
        assert "tails" not in status["verify"]
        review = json.loads(LT.liantiao_review(sid, good["id"], "PASSED", "看过导出结果"))
        assert review["verify"]["passed"] is True and "tails" not in review["verify"]

        other = T3._actor(key="full|openai:chat-2", display="Other")
        denied = LT.verify_accept(other, good["id"])
        assert denied["ok"] is False and "非本任务派单方" in denied["reason"]
        LT.NS["_actor"] = lambda: dict(other)
        with pytest.raises(G.GovError) as foreign:
            LT.liantiao_verify(good["id"])
        assert foreign.value.code == "NOT_TASK_OWNER"

        LT.NS["_actor"] = lambda: dict(actor)
        manual = json.loads(LT.liantiao_verify(good["id"]))
        assert manual["ok"] is True and manual["verify"]["passed"] is True
        assert "tails" in manual["verify"]
        refreshed = _side(data, good["id"])
        assert kept.is_dir()
        assert len(refreshed["exports"]) >= 2
        assert any(Path(item) != kept and Path(item).is_dir() for item in refreshed["exports"])
    finally:
        gate.close()
        sock.close()
        T3._stop_runs()


def test_plan_create_gates_before_insert(tmp_path, monkeypatch):
    data = tmp_path / "data"
    repo = _repo(data / "work" / "repo")
    monkeypatch.setenv("ZERO_DATA_ROOT", str(data))
    monkeypatch.setenv("LIANTIAO_FAKE_MODE", "ok")
    monkeypatch.setenv("LIANTIAO_FAKE_SLEEP", "0.3")
    gov, actor, sid, gate, sock = _session(tmp_path, repo, monkeypatch)
    try:
        bad = LT.plan_create(actor, sid, "总计划", "按步骤做", [
            {"title": "甲", "prompt": "做甲", "accept_cmd": ["python", "check_ok.py"]},
            {"title": "乙", "prompt": "做乙", "accept_cmd": ["npm", "install"]},
        ])
        assert bad["ok"] is False and bad["code"] == "ACCEPT_CMD_REJECTED", bad
        assert "npm" in bad["reason"]
        assert T3._rows(gov, "SELECT id FROM liantiao_plans") == []
        assert T3._rows(gov, "SELECT id FROM liantiao_tasks") == []

        good = LT.plan_create(actor, sid, "总计划", "按步骤做", [
            {"title": "甲", "prompt": "做甲", "accept_cmd": ["python", "check_ok.py"], "accept_timeout": 20},
        ])
        assert good["ok"] is True, good
        doc = _side(data, good["task_ids"][0])
        assert doc["accept_cmd"] == ["python", "check_ok.py"]
        assert doc["accept_timeout"] == 20 and doc["runnable"] is True
        view = LT.plan_status(actor, sid, good["plan_id"])
        assert view["ok"] is True
        assert "verify" in view["plans"][0]["steps"][0]
    finally:
        gate.close()
        sock.close()
        T3._stop_runs()


def test_registration_and_error_code_docs():
    server = (RES / "server.py").read_text(encoding="utf-8")
    perms = (ROOT / "src" / "ZERO" / "Services" / "Permissions.cs").read_text(encoding="utf-8")
    project = (ROOT / "src" / "ZERO" / "ZERO.csproj").read_text(encoding="utf-8")
    setup = (ROOT / "src" / "ZERO" / "Services" / "EnvironmentSetup.cs").read_text(encoding="utf-8")
    scripts = (ROOT / "tests" / "python" / "zvfix_env.py").read_text(encoding="utf-8")
    codes = (ROOT / "docs" / "liantiao_error_codes.md").read_text(encoding="utf-8")
    assert "liantiao_verify" in LT.TOOLS
    assert '"liantiao_verify"' in server
    assert "liantiao_verify" in perms
    assert "zero_accept.py" in project and "zero_accept.py" in setup and "zero_accept.py" in scripts
    assert "ACCEPT_CMD_REJECTED" in LT._HINTS
    assert "ACCEPT_CMD_REJECTED" in LT._RULES
    assert "ACCEPT_CMD_REJECTED" in codes
    assert "liantiao_verify" in LT._DOCS
