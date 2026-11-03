"""Real 120-second MCP long poll against an isolated instance; no agent/model calls."""
import asyncio
import contextlib
import datetime
import json
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))
import zvfix_env as Z
from mcp import ClientSession, types
from mcp.client.streamable_http import streamablehttp_client

async def verify(inst):
    async with contextlib.AsyncExitStack() as stack:
        headers = inst.headers({"x-zero-conversation-id": "wait-proof", "User-Agent": "zero-wait-proof/1"})
        streams = await stack.enter_async_context(streamablehttp_client(inst.url, headers=headers, timeout=180))
        session = await stack.enter_async_context(ClientSession(streams[0], streams[1], read_timeout_seconds=datetime.timedelta(seconds=150), client_info=types.Implementation(name="zero-wait-proof", version="1")))
        await session.initialize()
        now = time.time()
        db = sqlite3.connect(inst.data / "governance.db")
        with db:
            db.execute("INSERT INTO liantiao_sessions(id,state,dispatcher_key,opened_at,expires_at) VALUES(?,?,?,?,?)", ("LT-PROOF","active","full|zero:wait-proof",now,now+3600))
            db.execute("INSERT INTO liantiao_parties(session_id,dispatcher_key,released,decision,created_at,updated_at) VALUES(?,?,1,'confirmed',?,?)", ("LT-PROOF","full|zero:wait-proof",now,now))
            db.execute("INSERT INTO liantiao_tasks(id,session_id,title,prompt,state,dispatcher_key,pid,created_at,started_at,max_runtime_sec) VALUES(?,?,?,?,?,?,?,?,?,0)", ("T-PROOF","LT-PROOF","isolated wait","not a model task","running","full|zero:wait-proof",inst.proc.pid,now,now))
        def data(result):
            if result.isError:
                raise AssertionError("isolated wait tool returned an error")
            text = "".join(x.text for x in result.content if hasattr(x,"text"))
            return json.JSONDecoder().raw_decode(text.lstrip())[0]
        started = time.monotonic()
        first = data(await asyncio.wait_for(session.call_tool("liantiao_wait", {"session_id":"LT-PROOF","task_id":"T-PROOF","timeout_sec":120}),150))
        elapsed = time.monotonic()-started
        assert 119 <= elapsed < 140, elapsed
        assert first["timed_out"] and not first["ready"] and first["state"] == "running"
        assert "prompt" not in first and "output_tail" not in first
        with db:
            assert db.execute("SELECT state FROM liantiao_tasks WHERE id='T-PROOF'").fetchone()[0] == "running"
            db.execute("UPDATE liantiao_tasks SET state='done', status='DONE', report='verified', finished_at=? WHERE id='T-PROOF'", (time.time(),))
        started = time.monotonic()
        second = data(await session.call_tool("liantiao_wait", {"session_id":"LT-PROOF","task_id":"T-PROOF","timeout_sec":120,"progress_cursor":first["progress_cursor"]}))
        assert second["ready"] and second["state"]=="done" and time.monotonic()-started < 3
        db.close()
        print("PASS: real MCP HTTP wait %.2fs; query timeout preserved task; next wait returned completed result immediately; compact response" % elapsed)

inst = Z.Isolated("wait_transport_c2c73aa61e19", copy_live=False, policy={"liantiao.enabled":"1"}).start()
try:
    asyncio.run(verify(inst))
finally:
    inst.stop()
