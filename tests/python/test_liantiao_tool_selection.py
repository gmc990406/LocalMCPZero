"""Offline, model-free verification of web-AI tool selection and context checkpoint."""
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT/"src"/"ZERO"/"Resources"))
import zero_grok_capabilities as GC
import zero_liantiao as LT
from test_liantiao_heal import _fresh,_bind_ns,_actor,_session,_task,_exec


def test_observed_inventory_is_explicitly_historical(tmp_path):
    f=tmp_path/"T-1234.out"
    f.write_text(json.dumps({"type":"available_commands","tools":[
        "run_terminal_command","read_file","read_file","use_tool","malicious;exit"],
        "commands":["compact"]})+"\n",encoding="utf-8")
    got=GC.observed_catalog(tmp_path)
    assert got["names"]==["read_file","run_terminal_command","use_tool"]
    assert got["source"]=="T-1234.out"
    assert not GC.snapshot("",tmp_path)["inventory_is_live"]
    assert "observed_tools" not in GC.snapshot("",tmp_path)
    assert GC.snapshot("",tmp_path,detail=True)["observed_tools"]==got["names"]


def test_validation_rejects_non_observed_tool_and_injection():
    catalog={"names":["read_file","run_terminal_command"]}
    cli={"supports_tool_filter":True}
    assert json.loads(GC.check_tool_request(["read_file","run_terminal_command"],catalog,cli))==["read_file","run_terminal_command"]
    with pytest.raises(ValueError,match="TOOL_NAME_UNKNOWN") as unknown:
        GC.check_tool_request(["unknown_tool"],catalog,cli)
    assert "unknown_tool" in str(unknown.value) and "read_file" in str(unknown.value)
    with pytest.raises(ValueError,match="TOOL_REPORT_ROUTE_MISSING"):
        GC.check_tool_request(["read_file"],catalog,cli)
    with pytest.raises(ValueError,match="无效"):
        GC.selected_tools(["read_file;shutdown"])
    with pytest.raises(ValueError,match="TOOL_CATALOG_MISSING"):
        GC.check_tool_request(["read_file"],{"names":[]},cli)
    with pytest.raises(ValueError,match="TOOL_FILTER_UNAVAILABLE"):
        GC.check_tool_request(["read_file"],catalog,{"supports_tool_filter":False})


def test_task_tool_override_persisted_and_cli_flags(tmp_path,monkeypatch):
    gov=_fresh(tmp_path)
    work=tmp_path/"work"
    actor=_actor()
    _bind_ns(gov,actor,work,tmp_path/"job")
    _session(gov,"LT-TOOLS",actor["key"])
    monkeypatch.setattr(LT.GC,"cli_info",lambda _exe:{"supports_tool_filter":True})
    monkeypatch.setattr(LT.GC,"observed_catalog",lambda _path:{"names":["run_terminal_command","read_file","use_tool"]})
    monkeypatch.setattr(LT,"_executor_ready",lambda *_:(True,"",""))
    monkeypatch.setattr(LT,"_launch_locked",lambda *_:None)
    result=LT.dispatch(actor,"LT-TOOLS","任务","做事",str(work),"检查结果",
                       context_mode="NEW",tools_json='["read_file","run_terminal_command"]')
    assert result["ok"],result
    row=LT._fetch(gov,result["id"])
    assert json.loads(row["tools_json"])==["read_file","run_terminal_command"]
    assert LT._view(row)["tools"]==["read_file","run_terminal_command"]


def test_no_native_compact_success_claimed_by_checkpoint(tmp_path,monkeypatch):
    gov=_fresh(tmp_path)
    actor=_actor()
    work=tmp_path/"work"
    _bind_ns(gov,actor,work,tmp_path/"job")
    _session(gov,"LT-C",actor["key"])
    _task(gov,"T-C","LT-C",actor["key"],"done",report="阶段任务完成")
    _exec(gov,"UPDATE liantiao_tasks SET total_tokens=300000 WHERE id='T-C'")
    parent=LT._fetch(gov,"T-C")
    msg=LT._context_checkpoint(parent,"RESUME",{})
    assert "已验收" in msg and "Token" in msg
    assert "不要" in msg and "压缩成功" in msg
    assert LT.GC.snapshot("",tmp_path)["native_compact_headless_verified"] is False
