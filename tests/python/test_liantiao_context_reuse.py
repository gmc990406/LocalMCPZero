"""Isolated tests for ZERO Grok native dialogue reuse (no model calls or user data)."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT/"src"/"ZERO"/"Resources"))
import zero_gov as G
import zero_liantiao as LT
from test_liantiao_heal import _fresh, _bind_ns, _actor, _session, _task, _exec, _one


SESSION="01a18b7d-143d-7c13-b0d4-7ff91dc639f4"


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.delenv("ZERO_DATA_ROOT",raising=False)
    LT.NS.clear()
    LT._RUNS.clear()
    LT._HALT.clear()
    yield
    LT.NS.clear()
    LT._RUNS.clear()
    LT._HALT.clear()


def setup_line(tmp_path):
    gov=_fresh(tmp_path)
    actor=_actor()
    work=tmp_path/"source"
    job=tmp_path/"jobs"
    _bind_ns(gov,actor,work,job)
    _session(gov,"LT-C",actor["key"])
    wt=job/"liantiao"/"wt"/"T-OLD"
    wt.mkdir(parents=True)
    (wt/"tracked.txt").write_text("tested",encoding="utf-8")
    _task(gov,"T-OLD","LT-C",actor["key"],"done",workdir=str(work))
    _task(gov,"T-NEW","LT-C",actor["key"],"queued",workdir=str(work))
    _exec(gov,"UPDATE liantiao_tasks SET plan_id='P-CTX', worktree=?, branch='branch/old', grok_session_id=?, acceptance_status='PASSED' WHERE id='T-OLD'",(str(wt),SESSION))
    _exec(gov,"UPDATE liantiao_tasks SET plan_id='P-CTX', depends_json='[\"T-OLD\"]', context_mode='AUTO' WHERE id='T-NEW'")
    return gov,work,job,wt


def test_auto_resumes_only_one_accepted_same_owner_predecessor(tmp_path):
    gov,_,_,wt=setup_line(tmp_path)
    new=LT._fetch(gov,"T-NEW")
    mode,parent,sid=LT._context_choice(gov,new)
    assert mode=="RESUME" and parent["id"]=="T-OLD" and sid==SESSION
    _exec(gov,"UPDATE liantiao_tasks SET acceptance_status='PENDING' WHERE id='T-OLD'")
    mode,parent,sid=LT._context_choice(gov,LT._fetch(gov,"T-NEW"))
    assert mode=="NEW" and parent is None and sid==""
    _exec(gov,"UPDATE liantiao_tasks SET context_mode='RESUME' WHERE id='T-NEW'")
    with pytest.raises(RuntimeError,match="CONTEXT_UNAVAILABLE"):
        LT._context_choice(gov,LT._fetch(gov,"T-NEW"))


@pytest.mark.parametrize("field,value",[
    ("session_id","LT-DIFFERENT"),
    ("dispatcher_key","other-actor"),
    ("workdir","other-folder"),
    ("plan_id","P-DIFFERENT"),
])
def test_cannot_resume_across_authorization_or_project_boundary(tmp_path,field,value):
    gov,*_=setup_line(tmp_path)
    _exec(gov,f"UPDATE liantiao_tasks SET {field}=? WHERE id='T-NEW'",(value,))
    mode,parent,sid=LT._context_choice(gov,LT._fetch(gov,"T-NEW"))
    assert mode=="NEW" and parent is None and sid==""


def test_resume_reuses_same_worktree_without_snapshot(tmp_path,monkeypatch):
    gov,work,job,wt=setup_line(tmp_path)
    monkeypatch.setattr(LT.TR,"prepare_snapshot",lambda *_: (_ for _ in ()).throw(AssertionError("Must not snapshot")))
    path,branch,prompt,out,mode,session,parent=LT._prepare_tree(LT._fetch(gov,"T-NEW"),{})
    assert path.resolve()==wt.resolve()
    assert branch=="branch/old"
    assert mode=="RESUME" and session==SESSION and parent=="T-OLD"
    assert prompt.exists() and out.parent.exists()


def test_new_context_inherits_predecessor_files_by_snapshot(tmp_path,monkeypatch):
    gov,work,job,wt=setup_line(tmp_path)
    _exec(gov,"UPDATE liantiao_tasks SET context_mode='NEW' WHERE id='T-NEW'")
    sources=[]
    def fake_snapshot(source,tid):
        sources.append((source.resolve(),tid))
        return "git",work,"snapshot-oid",Path(".")
    def fake_git(repo,args,timeout=30):
        Path(args[2]).mkdir(parents=True)
        return SimpleNamespace(returncode=0,stderr=b"")
    monkeypatch.setattr(LT.TR,"prepare_snapshot",fake_snapshot)
    monkeypatch.setattr(LT,"_git",fake_git)
    path,branch,prompt,out,mode,session,parent=LT._prepare_tree(LT._fetch(gov,"T-NEW"),{})
    assert sources==[(wt.resolve(),"T-NEW")]
    assert mode=="NEW" and session=="" and parent=="T-OLD"
    assert path.name=="T-NEW"


def test_execution_metadata_extracts_correct_session_and_tokens(tmp_path):
    log=tmp_path/"grok.out"
    info={"type":"end","sessionId":SESSION,"num_turns":9,"usage":{
        "input_tokens":17,"cache_read_input_tokens":41,
        "output_tokens":5,"total_tokens":63}}
    log.write_text('{"type":"text","text":"ignore"}\n'+json.dumps(info)+'\n',encoding="utf-8")
    got=LT._grok_end_metadata(str(log))
    assert got["grok_session_id"]==SESSION
    assert (got["input_tokens"],got["cache_read_tokens"],got["total_tokens"],got["model_calls"])==(17,41,63,9)
    assert LT._grok_end_metadata(str(tmp_path/"no.out"))=={}


def test_grok_resume_and_fork_cli_flags_without_starting_agent(tmp_path,monkeypatch):
    captured=[]
    class FakeProcess:
        pid=123
    class FakeJob:
        h=None
        def add(self,_):return True
    monkeypatch.setattr(LT,"_new_job",lambda:FakeJob())
    monkeypatch.setattr(LT.TR,"ensure_git",lambda:"C:/git/bin/git.exe")
    monkeypatch.setattr(LT.subprocess,"Popen",lambda argv,**kwargs: captured.append(list(argv)) or FakeProcess())
    prompt=tmp_path/"prompt.md"
    prompt.write_text("test",encoding="utf-8")
    for mode in ("NEW","RESUME","FORK"):
        proc,job,handle=LT._popen({"grok_exe":"grok.exe"},prompt,tmp_path,tmp_path/(mode+".out"),"streaming-json",
                                  context_mode=mode,grok_session=SESSION if mode!="NEW" else "")
        handle.close()
        argv=captured[-1]
        assert ("--resume" in argv)==(mode!="NEW")
        assert ("--fork-session" in argv)==(mode=="FORK")
        if mode!="NEW":
            assert argv[argv.index("--resume")+1]==SESSION
        assert "--no-subagents" in argv


def test_plan_steps_auto_default_and_explicit_new(tmp_path,monkeypatch):
    gov,work,job,wt=setup_line(tmp_path)
    # Ensure new plan step metadata persists without attempting a real model execution.
    monkeypatch.setattr(LT,"_executor_ready",lambda *_: (True,"",""))
    monkeypatch.setattr(LT,"start_next",lambda : [])
    plan=LT.plan_create(_actor(),"LT-C","计划","两阶段",[
        {"title":"第一步","prompt":"处理","context_mode":"NEW"},
        {"title":"第二步","prompt":"继续","depends":[0]}],workdir=str(work))
    assert plan["ok"],plan
    task_ids=plan["task_ids"]
    modes=[_one(gov,"SELECT context_mode FROM liantiao_tasks WHERE id=?",(tid,))["context_mode"] for tid in task_ids]
    assert modes==["NEW","AUTO"]


def test_new_step_carries_real_uncommitted_git_changes(tmp_path):
    gov,work,job,_=setup_line(tmp_path)
    # Test actual Git snapshot inheritance, not a mocked file copy.
    old=job/"liantiao"/"wt"/"T-OLD"
    for p in old.iterdir():
        if p.is_file():
            p.unlink()
    (work/"original.txt").write_text("original",encoding="utf-8")
    _exe,repo,commit,relative=LT.TR.prepare_snapshot(work,"T-OLD")
    if old.exists():
        old.rmdir()
    output=LT._git(str(repo),["worktree","add",str(old),"-b","branch/old",commit],timeout=60)
    assert output.returncode==0,(output.stderr or b"")
    (old/"original.txt").write_text("modified in step 1",encoding="utf-8")
    (old/"new_file.txt").write_text("created in step 1",encoding="utf-8")
    _exec(gov,"UPDATE liantiao_tasks SET context_mode='NEW' WHERE id='T-NEW'")
    new,branch,prompt,out,mode,session,source=LT._prepare_tree(LT._fetch(gov,"T-NEW"),{})
    assert mode=="NEW" and source=="T-OLD"
    assert (new/"original.txt").read_text(encoding="utf-8")=="modified in step 1"
    assert (new/"new_file.txt").read_text(encoding="utf-8")=="created in step 1"


def test_finish_persists_grok_session_usage_and_received_report(tmp_path,monkeypatch):
    gov,work,job,wt=setup_line(tmp_path)
    log=tmp_path/"T-NEW.out"
    info={"type":"end","sessionId":SESSION,"num_turns":7,"usage":{
        "input_tokens":22,"cache_read_input_tokens":120,"output_tokens":10,"total_tokens":152}}
    log.write_text(json.dumps(info)+"\n",encoding="utf-8")
    _exec(gov,"UPDATE liantiao_tasks SET state='running', status='DONE', report='completed', output_path=?, report_code='REPORT_PENDING' WHERE id='T-NEW'",(str(log),))
    monkeypatch.setattr(LT,"start_next",lambda : [])
    LT._finalize("T-NEW",0,gov)
    row=_one(gov,"SELECT grok_session_id, total_tokens, model_calls, report_code, state FROM liantiao_tasks WHERE id='T-NEW'")
    assert row["state"]=="done" and row["grok_session_id"]==SESSION
    assert row["total_tokens"]==152 and row["model_calls"]==7
    assert row["report_code"]=="REPORT_RECEIVED"


def test_one_command_short_report_and_changed_paths(tmp_path,capsys):
    context=tmp_path/"context.json"
    result_path=tmp_path/"result.json"
    context.write_text(json.dumps({
        "session_id":"LT-C","task_id":"T-SUMMARY","nonce":"kept-out-of-report",
        "result_path":str(result_path),"progress_path":str(tmp_path/"progress.json")
    }),encoding="utf-8")
    assert LT.TR.main([
        "--context",str(context),"--status","DONE","--summary","已构建并核验",
        "--changed-path",str(tmp_path/"a.cs"),"--changed-path",str(tmp_path/"b.cs")
    ])==0
    envelope=json.loads(result_path.read_text(encoding="utf-8"))
    assert envelope["report"]=="已构建并核验"
    assert len(envelope["changed_files"])==2
    assert envelope["status"]=="DONE"
    assert "kept-out-of-report" not in capsys.readouterr().out


