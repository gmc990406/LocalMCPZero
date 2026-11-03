"""追加 X1：会话识别（A1）。同一聊天连续 20 次调用保持同一会话 ID、任务自动续期、activity_calls 正确累计；
无法识别时 session_identified 如实为 false。"""
import asyncio
import json
import sqlite3
import time
import urllib.request

import pytest
import zvfix_env as Z
from s2util import ok_of


@pytest.fixture(scope="module")
def x1():
    i = Z.Isolated("addendum_x1").start()
    yield i
    i.stop()


def _task_row(inst, tid):
    c = sqlite3.connect(str(inst.data / "governance.db"))
    try:
        r = c.execute("SELECT activity_calls, lease_until, state FROM governance_tasks WHERE id=?", (tid,)).fetchone()
        return {"activity_calls": r[0], "lease_until": r[1], "state": r[2]}
    finally:
        c.close()


def _create_task(call, title):
    r = ok_of(asyncio.run(call("task_create", {"title": title, "kind": "manual_plan"})))
    return r


def test_x1_one_mcp_session_20_calls(x1):
    """保持同一个 MCP 会话的客户端：20 次调用会话 ID 不变，第 2 次起 identified=true，任务自动续期、计数=20"""
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client

    async def run():
        out = {"status": []}
        async with streamablehttp_client(x1.url, headers=x1.headers()) as (r, w, _):
            async with ClientSession(r, w) as s:
                await s.initialize()
                t = ok_of(await s.call_tool("task_create", {"title": "X1 单会话", "kind": "manual_plan"}))
                out["task"] = t
                out["row0"] = _task_row(x1, t["task_id"])
                for n in range(20):
                    if n % 2 == 0:
                        out["status"].append(ok_of(await s.call_tool("zero_runtime_status", {})))
                    else:
                        ok_of_list = await s.call_tool("list_files", {"path": "."})
                        assert not ok_of_list.isError
                    await asyncio.sleep(0.05)
        return out

    out = asyncio.run(run())
    row = _task_row(x1, out["task"]["task_id"])
    ids = {s["session"]["session_id"] for s in out["status"]}
    Z.save_artifact("x1_one_session.json", {"task_create": out["task"], "before": out["row0"], "after": row,
                                            "status_sessions": [s["session"] for s in out["status"]]})
    assert len(ids) == 1 and next(iter(ids)).startswith("zs-"), ids
    assert all(s["session_identified"] and s["session"]["source"] == "mcp_session" for s in out["status"])
    assert [s["session"]["session_calls"] for s in out["status"]] == list(range(2, 22, 2))
    assert row["activity_calls"] == 20, row
    assert row["lease_until"] > out["row0"]["lease_until"], (out["row0"], row)


def test_x1_reinit_per_call_with_conversation_header(x1):
    """每次调用都重新 initialize 的客户端（隧道里 Cursor 的行为），带 x-zero-conversation-id：20 次会话 ID 不变、任务续期"""
    h = {"x-zero-conversation-id": "x1-chat-7f3a"}
    t = _create_task(lambda n, a: x1.acall(n, a, headers=h), "X1 对话头")
    row0 = _task_row(x1, t["task_id"])
    sts = []
    for n in range(20):
        if n % 2 == 0:
            sts.append(ok_of(x1.call("zero_runtime_status", {}, headers=h)))
        else:
            assert not x1.call("list_files", {"path": "."}, headers=h).isError
    row = _task_row(x1, t["task_id"])
    ids = {s["session"]["session_id"] for s in sts}
    Z.save_artifact("x1_conversation_header.json", {"task_create": t, "before": row0, "after": row, "sessions": [s["session"] for s in sts]})
    assert t["session_identified"] is True
    assert len(ids) == 1 and next(iter(ids)).startswith("zero:#"), ids
    assert "x1-chat-7f3a" not in json.dumps(sts, ensure_ascii=False)          # 外部原文不回显
    assert all(s["session_identified"] for s in sts)
    assert row["activity_calls"] == 20 and row["lease_until"] > row0["lease_until"], (row0, row)


def test_x1_reinit_per_call_without_id_is_false(x1):
    """没有任何稳定标识、每次重新 initialize：每次会话 ID 都不同，如实报告 session_identified=false，任务不会被误计数"""
    t = _create_task(x1.acall, "X1 无标识")
    sts = [ok_of(x1.call("zero_runtime_status", {})) for _ in range(5)]
    for _ in range(3):
        x1.call("list_files", {"path": "."})
    row = _task_row(x1, t["task_id"])
    Z.save_artifact("x1_unidentified.json", {"task_create": t, "after": row, "status": sts})
    assert t["session_identified"] is False and "task_update" in t["session_notice"]
    assert len({s["session"]["session_id"] for s in sts}) == 5
    for s in sts:
        assert s["session_identified"] is False and s["session"]["identified"] is False
        assert s["session"]["source"] == "mcp_session" and s["session"]["session_calls"] == 1
        assert "x-zero-conversation-id" in s["session_notice"]
    assert row["activity_calls"] == 0, row
    assert sts[-1]["mcp_sessions"]["ended_single_call"] >= 5


def test_x1_no_session_header_at_all(x1):
    """完全不带 mcp-session-id 的裸 JSON-RPC 调用：source=none，session_identified=false"""
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": "zero_runtime_status", "arguments": {}}}).encode()
    req = urllib.request.Request(x1.url, data=body, method="POST", headers=dict(
        x1.headers(), **{"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}))
    raw = urllib.request.urlopen(req, timeout=30).read().decode("utf-8")
    msg = json.loads(raw[raw.index("{"):].strip()) if not raw.startswith("data:") else json.loads(raw.split("data:", 1)[1])
    txt = msg["result"]["content"][0]["text"]
    st = json.JSONDecoder().raw_decode(txt[txt.index("{"):])[0]
    Z.save_artifact("x1_no_session.json", st)
    assert st["session_identified"] is False and st["session"]["source"] == "none"
