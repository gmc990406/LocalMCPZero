"""Git preparation, deterministic report transport, compact waits, scoped long plans."""
import hashlib
import io
import json
import os
import subprocess
import sys
import time
import zipfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src" / "ZERO" / "Resources"))
import zero_task_runtime as TR
import zero_liantiao as LT
from test_liantiao_heal import _fresh, _actor, _bind_ns, _session, _task, _exec, _one, _reset


def _git(path, *args):
    r = subprocess.run([TR.ensure_git(), "-C", str(path), *args], capture_output=True)
    assert r.returncode == 0, r.stderr.decode("utf-8", "replace")
    return r.stdout


def test_new_repo_without_remote_login_and_secret_exclusions(tmp_path):
    work = tmp_path / "中文 project"
    work.mkdir()
    (work / "a.txt").write_text("最新内容", encoding="utf-8")
    (work / ".env").write_text("private")
    (work / "bin").mkdir()
    (work / "bin" / "cache.dll").write_bytes(b"cache")
    exe, repo, commit, relative = TR.prepare_snapshot(work, "T-1")
    assert exe and repo == work.resolve() and relative == Path(".")
    files = _git(repo, "ls-tree", "-r", "--name-only", commit).decode()
    assert "a.txt" in files and ".env" not in files and "cache.dll" not in files
    assert _git(repo, "status", "--porcelain") == b""
    assert _git(repo, "remote") == b""
    assert _git(repo, "config", "--local", "user.email").strip() == b"zero@localhost"


def test_snapshot_preserves_user_index_head_and_subdirectory(tmp_path):
    work = tmp_path / "repo"
    work.mkdir()
    (work / "a.txt").write_text("base")
    TR.prepare_snapshot(work, "BASE")
    (work / "a.txt").write_text("staged")
    _git(work, "add", "a.txt")
    (work / "a.txt").write_text("unstaged")
    (work / "sub").mkdir()
    (work / "sub" / "new.txt").write_text("untracked")
    index = (work / ".git" / "index").read_bytes()
    head = _git(work, "rev-parse", "HEAD")
    exe, repo, snapshot, relative = TR.prepare_snapshot(work / "sub", "T-2")
    assert relative == Path("sub")
    assert (work / ".git" / "index").read_bytes() == index
    assert _git(work, "rev-parse", "HEAD") == head
    assert _git(work, "show", snapshot + ":a.txt") == b"unstaged"
    assert _git(work, "show", snapshot + ":sub/new.txt") == b"untracked"


@pytest.mark.parametrize("bad_hash", [False, True])
def test_no_git_provisions_verified_portable_git_only(tmp_path, monkeypatch, bad_hash):
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("cmd/git.exe", b"verified-test-git")
    raw = archive.getvalue()
    digest = "0" * 64 if bad_hash else hashlib.sha256(raw).hexdigest()
    release = {"assets": [{"name": "MinGit-2.56.0.4-64-bit.zip", "digest": "sha256:" + digest,
                           "browser_download_url": "https://github.com/git-for-windows/git/releases/download/v-test/git.zip"}]}
    monkeypatch.setattr(TR, "_WINDOWS", True)
    monkeypatch.setattr(TR.platform, "machine", lambda: "AMD64")
    monkeypatch.setattr(TR.shutil, "which", lambda _name: None)
    monkeypatch.delenv("ZERO_GIT_EXE", raising=False)
    monkeypatch.setattr(TR, "_usable", lambda p: Path(str(p)).is_file() and Path(str(p)).read_bytes() == b"verified-test-git")
    monkeypatch.setattr(TR.urllib.request, "urlopen", lambda req, **kw: io.BytesIO(
        json.dumps(release).encode() if "api.github.com" in req.full_url else raw))
    if bad_hash:
        with pytest.raises(RuntimeError, match="SHA256"):
            TR.ensure_git(tmp_path)
        assert not (tmp_path / "tools/git/cmd/git.exe").exists()
    else:
        result = TR.ensure_git(tmp_path)
        assert Path(result).read_bytes() == b"verified-test-git"
        assert TR.ensure_git(tmp_path) == result


def test_portable_zip_cannot_escape_install_directory(tmp_path):
    archive = tmp_path / "git.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("../escaped.exe", b"no")
    with pytest.raises(RuntimeError, match="路径"):
        TR._extract_git(archive, tmp_path / "unpacked")
    assert not (tmp_path / "escaped.exe").exists()


def test_anonymous_api_limit_uses_pinned_official_download(tmp_path, monkeypatch):
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("cmd/git.exe", b"portable-without-login")
    raw = archive.getvalue()
    monkeypatch.setattr(TR, "_WINDOWS", True)
    monkeypatch.setattr(TR.platform, "machine", lambda: "AMD64")
    monkeypatch.setattr(TR.shutil, "which", lambda _: None)
    monkeypatch.delenv("ZERO_GIT_EXE", raising=False)
    monkeypatch.setitem(TR._PINNED_GIT, "64-bit", hashlib.sha256(raw).hexdigest())
    monkeypatch.setattr(TR, "_usable", lambda p: Path(str(p)).is_file() and Path(str(p)).read_bytes() == b"portable-without-login")

    def fetch(req, **kwargs):
        if "api.github.com" in req.full_url:
            raise OSError("anonymous API rate limit")
        assert req.full_url.startswith("https://github.com/git-for-windows/git/releases/download/")
        return io.BytesIO(raw)

    monkeypatch.setattr(TR.urllib.request, "urlopen", fetch)
    assert Path(TR.ensure_git(tmp_path)).read_bytes() == b"portable-without-login"


def _context(tmp_path, sid="LT-B", tid="T-B"):
    path = tmp_path / "task.context.json"
    TR.atomic_json(path, {"session_id": sid, "task_id": tid, "nonce": "task-only-nonce",
                          "result_path": str(tmp_path / "results" / (tid + ".json")),
                          "progress_path": str(tmp_path / "results" / (tid + ".progress.json"))})
    return path


def test_report_cli_checksum_unicode_idempotency_and_no_secret_output(tmp_path, capsys):
    ctx = _context(tmp_path)
    report = tmp_path / "报告.md"
    report.write_text("ZERO_LIANTIAO_OK\n实际命令与结果", encoding="utf-8-sig")
    args = ["--context", str(ctx), "--status", "DONE", "--report-file", str(report)]
    assert TR.main(args) == 0 and TR.main(args) == 0
    saved = json.loads((tmp_path / "results/T-B.json").read_text())
    assert saved["checksum"] == hashlib.sha256(saved["report"].encode()).hexdigest()
    assert "task-only-nonce" not in capsys.readouterr().out
    report.write_text("different")
    assert TR.main(args) == 1
    assert json.loads((tmp_path / "results/T-B.json").read_text())["report"] == saved["report"]


def test_bridge_ingestion_validates_identity_and_deduplicates_progress(tmp_path):
    gov, actor = _fresh(tmp_path), _actor()
    _bind_ns(gov, actor, tmp_path / "work", tmp_path)
    _session(gov, "LT-B", actor["key"])
    _task(gov, "T-B", "LT-B", actor["key"], "running", submit_nonce="task-only-nonce")
    ctx = _context(tmp_path / "liantiao", "LT-B", "T-B")
    TR.bridge(ctx, progress="正在测试")
    LT._ingest_task_reports(gov)
    LT._ingest_task_reports(gov)
    row = LT._fetch(gov, "T-B")
    assert len(json.loads(row["progress_json"])) == 1
    TR.bridge(ctx, "DONE", "真实结果")
    LT._ingest_task_reports(gov)
    row = LT._fetch(gov, "T-B")
    assert row["status"] == "DONE" and row["report"] == "真实结果" and row["state"] == "running"
    assert float(row["result_deadline"]) > time.time()
    assert row["acceptance_status"] == "PENDING"
    payload = json.loads(LT._envelope_path("T-B").read_text())
    payload["session_id"] = "OTHER"
    TR.atomic_json(LT._envelope_path("T-B"), payload)
    assert LT._load_envelope("T-B", row) is None


def test_compact_wait_does_not_repeat_prompt_logs_or_report(tmp_path):
    gov, actor = _fresh(tmp_path), _actor()
    _bind_ns(gov, actor, tmp_path / "work")
    _session(gov, "LT-W", actor["key"])
    _task(gov, "T-W", "LT-W", actor["key"], "running", prompt="huge" * 10000)
    progress = [{"t": i, "text": "step " + str(i)} for i in range(20)]
    _exec(gov, "UPDATE liantiao_tasks SET progress_json=? WHERE id='T-W'", (json.dumps(progress),))
    body = json.loads(LT.liantiao_wait("LT-W", "T-W", 0, progress_cursor=18))
    assert len(body["progress"]) == 2 and body["progress_cursor"] == 20
    assert not {"prompt", "output_tail", "report", "acceptance", "workdir"} & set(body)
    assert len(json.dumps(body)) < 2000
    assert body["ready"] is False and LT._fetch(gov, "T-W")["state"] == "running"
    assert "prompt" in json.loads(LT.liantiao_wait("LT-W", "T-W", 0, details=True))
    _exec(gov, "UPDATE liantiao_tasks SET state='done', report='final' WHERE id='T-W'")
    started = time.monotonic()
    done = json.loads(LT.liantiao_wait("LT-W", "T-W", 120))
    assert done["ready"] and time.monotonic() - started < 1
    assert LT._bounded_timeout(999) == 120


def test_running_process_timeout_reports_actual_reason(tmp_path):
    gov, actor = _fresh(tmp_path), _actor()
    _bind_ns(gov, actor, tmp_path / "work", tmp_path / "jobs")
    _session(gov, "LT-T", actor["key"])
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        _task(gov, "T-T", "LT-T", actor["key"], "running", max_runtime_sec=1, pid=proc.pid,
              started_at=time.time() - 5)
        LT._RUNS["T-T"] = {"proc": proc, "started": time.time() - 5}
        LT._enforce_runtime(gov)
        LT._finalize("T-T", proc.wait(timeout=5), gov, proc)
        row = LT._fetch(gov, "T-T")
        assert row["state"] == "failed" and "超过最长运行时间" in row["fail_reason"]
        assert "会话结束" not in row["report"]
        assert _one(gov, "SELECT state FROM liantiao_sessions WHERE id='LT-T'")["state"] == "active"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_registered_plan_survives_expiry_but_new_work_and_stopped_session_do_not(tmp_path, monkeypatch):
    gov, actor = _fresh(tmp_path), _actor()
    work = tmp_path / "work"
    _bind_ns(gov, actor, work)
    _session(gov, "LT-P", actor["key"])
    monkeypatch.setattr(LT, "_executor_ready", lambda *_a: (True, "", ""))
    monkeypatch.setattr(LT, "_launch_locked", lambda *_a: None)
    plan = LT.plan_create(actor, "LT-P", "原计划", "两步", [{"prompt": "A"}, {"prompt": "B", "depends": [0]}], workdir=str(work))
    a, b = plan["task_ids"]
    _exec(gov, "UPDATE liantiao_plans SET created_at=? WHERE id=?", (time.time() - 10, plan["plan_id"]))
    _exec(gov, "UPDATE liantiao_sessions SET state='expired', close_reason='会话到期', expires_at=?, closed_at=? WHERE id='LT-P'",
          (time.time() - 5, time.time()))
    LT.on_session_end("LT-P")
    assert LT._fetch(gov, b)["state"] == "queued"
    _exec(gov, "UPDATE liantiao_tasks SET state='done', status='DONE', acceptance_status='PASSED' WHERE id=?", (a,))
    nxt = LT.dispatch_next(actor, "LT-P", plan["plan_id"])
    assert nxt["ok"] and nxt["task_id"] == b
    assert not LT.dispatch(actor, "LT-P", "新任务", "不允许", str(work), "")["ok"]
    assert not LT.dispatch_next(_actor("stranger"), "LT-P", plan["plan_id"])["ok"]
    _exec(gov, "UPDATE liantiao_sessions SET state='stopped', close_reason='紧急停止' WHERE id='LT-P'")
    assert not LT.dispatch_next(actor, "LT-P", plan["plan_id"])["ok"]


def test_true_process_and_local_bridge_roundtrip_without_agent_network(tmp_path, monkeypatch):
    gov, actor = _fresh(tmp_path), _actor()
    work, jobs = tmp_path / "work", tmp_path / "jobs"
    _bind_ns(gov, actor, work, jobs)
    _session(gov, "LT-E2E", actor["key"])
    (work / "input.txt").write_text("current local input")
    monkeypatch.setattr(LT, "_executor_ready", lambda *_a: (True, "", ""))
    monkeypatch.setattr(LT, "_output_format", lambda *_a: "text")

    def popen(_pol, prompt, wt, out_path, _fmt, _executor):
        context = prompt.with_name(prompt.name.replace(".prompt.md", ".context.json"))
        code = ("import sys; from pathlib import Path; sys.path.insert(0," + repr(str(Path(TR.__file__).parent))
                + "); import zero_task_runtime as R; "
                + "assert Path('input.txt').read_text() == 'current local input'; "
                + "R.bridge(Path(" + repr(str(context)) + "), 'DONE', 'ZERO_LIANTIAO_OK')")
        fh = out_path.open("wb")
        proc = subprocess.Popen([sys.executable, "-c", code], cwd=wt, stdout=fh, stderr=fh)
        return proc, None, fh

    monkeypatch.setattr(LT, "_popen", popen)
    created = LT.dispatch(actor, "LT-E2E", "只读测试", "读 input", str(work), "结果正确")
    assert created["ok"]
    result = json.loads(LT.liantiao_wait("LT-E2E", created["id"], 10))
    assert result["ready"] and result["state"] == "done"
    full = LT.get_result(actor, "LT-E2E", created["id"])
    assert full["report"] == "ZERO_LIANTIAO_OK" and full["acceptance_status"] == "PENDING"
    assert LT.review_result(actor, "LT-E2E", created["id"], "PASSED", "真实进程与结果信封验证通过")["ok"]
