"""白名单名称映射、执行者可见工具、越权告警和 usage 事件。不启动 grok。"""
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src" / "ZERO" / "Resources"))
import zero_grok_capabilities as GC  # noqa: E402
import zero_liantiao as LT  # noqa: E402
from test_liantiao_heal import _actor, _bind_ns, _exec, _fresh, _one, _session, _task  # noqa: E402


CATALOG = {
    "names": [
        "grep", "list_dir", "read_file", "run_terminal_command",
        "search_tool", "use_tool", "web_search",
    ],
}
CLI = {"supports_tool_filter": True}


@pytest.fixture(autouse=True)
def _reset():
    LT._HALT.clear()
    LT._GOV.clear()
    LT._RUNS.clear()
    LT._reset_mcp_cache()
    yield
    LT._HALT.clear()
    LT._GOV.clear()
    LT._RUNS.clear()
    LT.NS.clear()
    LT._reset_mcp_cache()


def _allow_dispatch(monkeypatch, names=None):
    catalog = {"names": list(names if names is not None else CATALOG["names"])}
    monkeypatch.setattr(LT.GC, "cli_info", lambda _exe: dict(CLI))
    monkeypatch.setattr(LT.GC, "observed_catalog", lambda _path: catalog)
    monkeypatch.setattr(LT, "_executor_ready", lambda *_: (True, "", ""))
    monkeypatch.setattr(LT, "_launch_locked", lambda *_: None)


def _dispatch(tmp_path, monkeypatch, tools):
    gov = _fresh(tmp_path)
    work = tmp_path / "work"
    actor = _actor()
    _bind_ns(gov, actor, work, tmp_path / "job")
    _session(gov, "LT-TOOLS", actor["key"])
    _allow_dispatch(monkeypatch)
    raw = tools if isinstance(tools, str) else json.dumps(tools)
    result = LT.dispatch(
        actor, "LT-TOOLS", "任务", "做事", str(work), "检查结果",
        context_mode="NEW", tools_json=raw,
    )
    return gov, result


def test_alias_and_case_map_to_canonical_names():
    got = json.loads(GC.check_tool_request(
        ["Bash", "READ_FILE", "ls", "web-search"], CATALOG, CLI,
    ))
    assert got == ["run_terminal_command", "read_file", "list_dir", "web_search"]
    assert GC.canonical_tool_name("READ-FILE", CATALOG["names"]) == "read_file"
    assert GC.canonical_tool_name("rg", CATALOG["names"]) == "grep"


def test_unknown_name_rejects_dispatch(tmp_path, monkeypatch):
    gov, result = _dispatch(tmp_path, monkeypatch, ["no_such_tool", "Bash", "ALSO_MISSING"])
    assert result["ok"] is False
    assert result["code"] == "TOOL_NAME_UNKNOWN"
    assert result["unknown_tools"] == ["no_such_tool", "ALSO_MISSING"]
    assert result["available_tools"] == sorted(CATALOG["names"])
    assert "no_such_tool" in result["reason"] and "read_file" in result["reason"]
    assert result["id"] == ""
    with pytest.raises(AssertionError):
        _one(gov, "SELECT id FROM liantiao_tasks")


def test_whitelist_hides_search_tool_and_use_tool(tmp_path, monkeypatch):
    gov, result = _dispatch(
        tmp_path, monkeypatch,
        ["read_file", "Use_Tool", "search_tool", "run_terminal_command"],
    )
    assert result["ok"], result
    row = LT._fetch(gov, result["id"])
    stored = json.loads(row["tools_json"])
    assert stored == ["read_file", "run_terminal_command"]
    assert "search_tool" not in stored and "use_tool" not in stored
    # _popen reads this list; discovery tools never reach --tools.
    assert GC.selected_tools(row["tools_json"]) == stored
    view = LT._view(row)
    assert view["visible_tools"] == ["read_file", "run_terminal_command"]
    assert view["visible_tool_count"] == 2
    assert result["visible_tools"] == view["visible_tools"]
    assert result["visible_tool_count"] == 2


def test_visible_tools_are_sorted(tmp_path, monkeypatch):
    _gov, result = _dispatch(
        tmp_path, monkeypatch,
        ["web_search", "Bash", "grep", "READ_FILE"],
    )
    assert result["ok"], result
    assert result["visible_tools"] == ["grep", "read_file", "run_terminal_command", "web_search"]
    assert result["visible_tools"] == sorted(result["visible_tools"])
    assert result["visible_tool_count"] == 4


def _filter_log(path: Path) -> None:
    lines = [
        "this line is not json",
        json.dumps({"type": "available_commands", "tools": ["grep", "web_search", "search_tool"]}),
        json.dumps({"type": "tool_call", "toolCallId": "c1", "toolName": "read_file", "status": "in_progress"}),
        json.dumps({"type": "tool_call", "toolCallId": "c1b", "toolName": "READ_FILE", "status": "in_progress"}),
        json.dumps({"type": "tool_call", "toolCallId": "c1c", "toolName": "bash", "status": "in_progress"}),
        json.dumps({"type": "tool_call_update", "toolCallId": "c2", "toolName": "web_search", "status": "completed"}),
        json.dumps({"type": "tool_call", "toolCallId": "c2", "toolName": "web_search", "status": "in_progress"}),
        json.dumps({"type": "tool_call", "toolCallId": "c2", "toolName": "web_search", "status": "in_progress"}),
        json.dumps({"type": "tool_call", "toolCallId": "c3", "toolName": "search_tool", "status": "in_progress"}),
        json.dumps({
            "type": "assistant",
            "message": {"content": [{"type": "tool_use", "id": "c4", "name": "web_search"}]},
        }),
        json.dumps({"type": "usage", "usage": {
            "input_tokens": 111, "output_tokens": 20, "reasoning_tokens": 7,
            "cache_read_input_tokens": 4, "cache_creation_input_tokens": 2,
        }}),
        json.dumps({"type": "usage", "input_tokens": 222, "output_tokens": 9}),
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _finish(tmp_path, monkeypatch, root: Path | None):
    gov = _fresh(tmp_path)
    work = tmp_path / "work"
    actor = _actor()
    _bind_ns(gov, actor, work, tmp_path / "job")
    _session(gov, "LT-F", actor["key"])
    _task(gov, "T-F", "LT-F", actor["key"], "running", status="DONE", report="完成了")
    log = tmp_path / "T-F.out"
    _filter_log(log)
    _exec(
        gov,
        "UPDATE liantiao_tasks SET state='running', status='DONE', report='完成了',"
        " output_path=?, tools_json=?, report_code='REPORT_PENDING' WHERE id='T-F'",
        (str(log), json.dumps(["read_file", "run_terminal_command"])),
    )
    if root is not None:
        monkeypatch.setenv("ZERO_DATA_ROOT", str(root))
    monkeypatch.setattr(LT, "start_next", lambda: [])
    LT._finalize("T-F", 0, gov)
    row = LT._fetch(gov, "T-F")
    return row, LT._view(row)


def _write_enforcement(root: Path, text: str) -> None:
    dest = root / "liantiao" / "opt" / "enforcement.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(text, encoding="utf-8")


def test_tool_filter_ignored_warn_does_not_fail(tmp_path, monkeypatch):
    root = tmp_path / "data"
    _write_enforcement(root, "{")  # unreadable JSON falls back to warn
    row, view = _finish(tmp_path, monkeypatch, root)
    assert row["state"] == "done"
    assert row["report_code"] == "REPORT_RECEIVED"
    warning = view["warnings"][0]
    assert warning["code"] == "TOOL_FILTER_IGNORED"
    assert warning["tools"] == [
        {"name": "search_tool", "count": 1},
        {"name": "web_search", "count": 2},
    ]
    assert warning["message"] == "TOOL_FILTER_IGNORED: search_tool=1, web_search=2"
    assert "read_file" not in warning["message"] and "bash" not in warning["message"]


def test_tool_filter_ignored_reject_fails(tmp_path, monkeypatch):
    root = tmp_path / "data"
    _write_enforcement(root, json.dumps({"tool_filter": "reject"}))
    row, view = _finish(tmp_path, monkeypatch, root)
    assert row["state"] == "failed"
    assert "TOOL_FILTER_IGNORED" in (row["fail_reason"] or "")
    assert row["report_code"] == "TOOL_FILTER_IGNORED"
    assert view["warnings"][0]["tools"][0]["name"] == "search_tool"
    assert view["state"] == "failed"


def test_tool_filter_off_records_nothing(tmp_path, monkeypatch):
    root = tmp_path / "data"
    _write_enforcement(root, json.dumps({"tool_filter": "off"}))
    row, view = _finish(tmp_path, monkeypatch, root)
    assert row["state"] == "done"
    assert view["warnings"] == []


def test_usage_events_and_first_call_input_tokens(tmp_path):
    log = tmp_path / "sample.out"
    log.write_text("\n".join([
        "not json at all",
        "{this is not json either",
        json.dumps({"type": "text", "data": "hello"}),
        json.dumps({"type": "usage", "usage": {
            "input_tokens": 111, "output_tokens": 20, "reasoning_tokens": 7,
            "cache_read_input_tokens": 4, "cache_creation_input_tokens": 2,
        }}),
        json.dumps({"type": "usage", "input_tokens": 222, "output_tokens": 9}),
    ]) + "\n", encoding="utf-8")
    events = LT._usage_events(str(log))
    assert events == [
        {
            "input_tokens": 111, "output_tokens": 20, "cache_read_input_tokens": 4,
            "cache_creation_input_tokens": 2, "reasoning_tokens": 7,
        },
        {
            "input_tokens": 222, "output_tokens": 9, "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0, "reasoning_tokens": 0,
        },
    ]
    # reasoning_tokens stay separate; they are already included in output_tokens.
    assert events[0]["output_tokens"] == 20
    assert LT._first_call_input_tokens(str(log)) == 111
    cost_only = tmp_path / "cost.out"
    cost_only.write_text(
        '{"total_cost_usd": 0.02}\n'
        '{"type":"end","usage":{"input_tokens":9,"output_tokens":3}}\n',
        encoding="utf-8",
    )
    assert LT._usage_events(str(cost_only)) == []
    assert LT._first_call_input_tokens(str(cost_only)) is None
    assert LT._first_call_input_tokens(str(tmp_path / "missing.out")) is None


def test_view_first_call_input_tokens(tmp_path, monkeypatch):
    row, view = _finish(tmp_path, monkeypatch, None)
    assert row["state"] == "done"
    assert view["first_call_input_tokens"] == 111
    assert view["warnings"][0]["code"] == "TOOL_FILTER_IGNORED"
