"""联调 T6：已接入客户端。隔离实例，不碰生产库，失败信息里不带 Token。"""
import asyncio
import contextlib
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

_np = [x for x in os.environ.get("NO_PROXY", "").split(",") if x]
os.environ["NO_PROXY"] = os.environ["no_proxy"] = ",".join(dict.fromkeys(_np + ["127.0.0.1", "localhost", "::1"]))

ROOT = Path(__file__).resolve().parents[2]
RES = ROOT / "src" / "ZERO" / "Resources"
sys.path.insert(0, str(RES))

import zero_clients as ZC  # noqa: E402
import zero_gov as G  # noqa: E402
import zvfix_env as Z  # noqa: E402

MARKER = "ZLT6_ARG_MARKER"
TUNNEL_IP = "203.0.113.10"


def _rows(path, sql, args=()):
    c = sqlite3.connect(path, timeout=10)
    c.row_factory = sqlite3.Row
    try:
        c.execute("PRAGMA busy_timeout=10000")
        return [dict(r) for r in c.execute(sql, args)]
    finally:
        c.close()


def _write(path, sql, args=()):
    c = sqlite3.connect(path, timeout=10)
    try:
        c.execute("PRAGMA busy_timeout=10000")
        c.execute(sql, args)
        c.commit()
    finally:
        c.close()


def _fresh(tmp_path: Path) -> str:
    path = tmp_path / "governance.db"
    G.migrate(str(path), "governance")
    return str(path)


def _actor(box):
    def fn():
        return {"type": "ai", "display": "x", "key": box["key"], "source": box["source"], "identified": True}
    return fn


def _use(path, box):
    ZC.register(None, {"G": G, "GOV_DB": path, "MODE": "full", "_actor": _actor(box), "log": lambda _m: None})


def test_wiring_and_defaults():
    doc = json.loads((RES / "zero_schema.json").read_text(encoding="utf-8"))
    assert doc["policy_defaults"]["clients.online_minutes"] == "5"
    assert doc["policy_defaults"]["clients.auto_refresh_seconds"] == "0"
    assert G.DEFAULTS["clients.auto_refresh_seconds"] == "0"
    server = (RES / "server.py").read_text(encoding="utf-8")
    assert "import zero_clients as ZC" in server
    assert "ZC.register(mcp, globals())" in server
    assert "ZC.sweep(log)" in server
    assert "_clients_init(info)" in server
    assert "_clients_call(info)" in server
    assert 'LogicalName="zero_clients.py"' in (ROOT / "src" / "ZERO" / "ZERO.csproj").read_text(encoding="utf-8")
    setup = (ROOT / "src" / "ZERO" / "Services" / "EnvironmentSetup.cs").read_text(encoding="utf-8")
    assert '"zero_clients.py"' in setup
    assert "zero_clients.py" in Z.SCRIPTS
    assert ZC.register(None, {}) == []


def test_route_status_and_throttle(tmp_path):
    assert ZC.classify_route({"peer": "127.0.0.1"}) == ("本地 agent", "本地")
    assert ZC.classify_route({"peer": "::1"}) == ("本地 agent", "本地")
    assert ZC.classify_route({"peer": ""}) == ("本地 agent", "本地")
    assert ZC.classify_route({"peer": "10.1.2.3"}) == ("网页 AI", "隧道")
    assert ZC.classify_route({"peer": "127.0.0.1", "cf_connecting_ip": True}) == ("网页 AI", "隧道")

    now = 1_700_000_000.0
    assert ZC.status_label(now - 60, "在线", 5, now) == "在线"
    assert ZC.status_label(now - 6 * 60, "在线", 5, now) == "空闲"
    assert ZC.status_label(now - 6 * 60, "断开", 5, now) == "断开"
    assert ZC.status_label(now - 31 * 60, "在线", 5, now) == "断开"

    path = _fresh(tmp_path)
    box = {"key": "full|zero:t6-unit", "source": "conversation"}
    _use(path, box)
    info = {
        "ua": "UnitBot/1", "sid": "", "peer": "127.0.0.1", "cf_connecting_ip": False,
        "client": {"clientInfo": {"name": "Bot?token=abc", "version": "1.0"}},
    }
    ZC.record_init(info)
    ZC.bind_session(dict(info, sid="zs-unit"))
    ZC.record_call(ZC.client_key({"sid": "zs-unit", "ua": info["ua"]}), "system_info")
    ZC.record_call(ZC.client_key({"sid": "zs-unit", "ua": info["ua"]}), "system_info?token=abc")
    ZC.record_call(ZC.client_key({"sid": "zs-unit", "ua": info["ua"]}), "read_file")
    for i in range(205):
        ZC.record_call("full|zero:t6-prune", f"tool_{i:03d}")
    ZC.flush()
    time.sleep(0.3)
    ZC.flush()

    clients = _rows(path, "SELECT * FROM mcp_clients ORDER BY key")
    by = {r["key"]: r for r in clients}
    assert set(by) == {"full|zero:t6-unit", "full|zero:t6-prune"}
    row = by["full|zero:t6-unit"]
    assert row["name"] == "Bot"
    assert row["version"] == "1.0"
    assert row["kind"] == "本地 agent" and row["access"] == "本地"
    assert row["calls"] == 3
    assert "token" not in row["name"] and "abc" not in (row["name"] + row["version"] + row["key"])
    assert by["full|zero:t6-prune"]["calls"] == 205

    cols = [r["name"] for r in _rows(path, "PRAGMA table_info(mcp_client_calls)")]
    assert cols == ["id", "client_key", "ts", "tool"]
    calls = _rows(path, "SELECT tool FROM mcp_client_calls WHERE client_key=?", (row["key"],))
    names = [c["tool"] for c in calls]
    assert names.count("system_info") == 1
    assert "read_file" in names
    assert all("token" not in n and "?" not in n for n in names)
    pruned = _rows(path, "SELECT tool FROM mcp_client_calls WHERE client_key=?", ("full|zero:t6-prune",))
    assert len(pruned) == 200

    _write(path, "INSERT INTO liantiao_sessions(id, state, dispatcher_key) VALUES('LT-t6u', 'active', ?)", (row["key"],))
    assert ZC.in_liantiao(path, row["key"]) is True
    _write(path, "UPDATE liantiao_sessions SET state='closed' WHERE id='LT-t6u'")
    assert ZC.in_liantiao(path, row["key"]) is False
    _write(path,
           "INSERT INTO liantiao_tasks(id, state, executor, created_at) VALUES('T-t6u', 'running', ?, ?)",
           (row["key"], time.time()))
    assert ZC.in_liantiao(path, row["key"]) is True


def _redact(exc, token: str) -> str:
    text = f"{type(exc).__name__}"
    if token and token in str(exc):
        return text
    return text


async def _open(stack, inst, name, version, conv, extra):
    from mcp import ClientSession, types
    from mcp.client.streamable_http import streamablehttp_client
    headers = inst.headers({
        "User-Agent": f"{name}/{version}",
        "x-zero-conversation-id": conv,
        **extra,
    })
    try:
        streams = await stack.enter_async_context(streamablehttp_client(inst.url, headers=headers, timeout=30))
    except Exception as exc:
        raise AssertionError("连接隔离实例失败：" + _redact(exc, inst.token)) from None
    session = await stack.enter_async_context(ClientSession(
        streams[0], streams[1], client_info=types.Implementation(name=name, version=version)))
    try:
        await session.initialize()
    except Exception as exc:
        raise AssertionError("initialize 失败：" + _redact(exc, inst.token)) from None
    return session


async def _call(session, inst, tool, args):
    try:
        await asyncio.wait_for(session.call_tool(tool, args), 60)
    except Exception as exc:
        raise AssertionError(f"调用 {tool} 失败：" + _redact(exc, inst.token)) from None


def _wait_rows(path):
    deadline = time.time() + 8
    rows = []
    while time.time() < deadline:
        rows = _rows(path, "SELECT key, name, version, kind, access, calls, last_state FROM mcp_clients ORDER BY name")
        by = {r["name"]: r for r in rows}
        if by.get("Grok Bot", {}).get("calls") == 3 and by.get("Grok Build", {}).get("calls") == 2 and len(rows) == 2:
            return rows
        time.sleep(0.25)
    raise AssertionError(f"mcp_clients 没有在时限内形成两行正确次数：{rows}")


def test_two_clients_idle_and_refresh_default():
    inst = Z.Isolated(
        "t6_clients",
        copy_live=False,
        policy={"clients.online_minutes": "5", "clients.auto_refresh_seconds": "0"},
    ).start()
    try:
        asyncio.run(_drive(inst))
    finally:
        inst.stop()


async def _drive(inst):
    db = str(inst.data / "governance.db")
    async with contextlib.AsyncExitStack() as stack:
        bot = await _open(stack, inst, "Grok Bot", "1.2.0", "t6-bot", {})
        build = await _open(stack, inst, "Grok Build", "0.4.0", "t6-build", {"cf-connecting-ip": TUNNEL_IP})
        await _call(bot, inst, "system_info", {})
        await _call(bot, inst, "system_info", {})
        await _call(bot, inst, "read_file", {"path": str(Path(os.environ["TEMP"]) / f"{MARKER}.txt")})
        await _call(build, inst, "list_processes", {})
        await _call(build, inst, "list_processes", {})

        rows = _wait_rows(db)
        by = {r["name"]: r for r in rows}
        assert by["Grok Bot"]["version"] == "1.2.0"
        assert by["Grok Build"]["version"] == "0.4.0"
        assert by["Grok Bot"]["kind"] == "本地 agent" and by["Grok Bot"]["access"] == "本地"
        assert by["Grok Build"]["kind"] == "网页 AI" and by["Grok Build"]["access"] == "隧道"
        assert by["Grok Bot"]["key"] != by["Grok Build"]["key"]

        cols = [r["name"] for r in _rows(db, "PRAGMA table_info(mcp_client_calls)")]
        assert cols == ["id", "client_key", "ts", "tool"]
        calls = _rows(db, "SELECT client_key, tool, ts FROM mcp_client_calls")
        assert calls
        assert all(c["tool"] in {"system_info", "read_file", "list_processes"} for c in calls)
        blob = json.dumps(rows + calls, ensure_ascii=False)
        assert MARKER not in blob and TUNNEL_IP not in blob and "path" not in blob

        pol = G.get_policy(db)
        assert str(pol.get("clients.auto_refresh_seconds")) == "0"

        _write(db, "UPDATE mcp_clients SET last_seen=? WHERE name='Grok Bot'", (time.time() - 6 * 60,))
        deadline = time.time() + 15
        state = ""
        while time.time() < deadline:
            got = _rows(db, "SELECT name, last_state FROM mcp_clients")
            state = next(r["last_state"] for r in got if r["name"] == "Grok Bot")
            other = next(r["last_state"] for r in got if r["name"] == "Grok Build")
            if state == "空闲":
                assert other == "在线"
                break
            time.sleep(0.5)
        else:
            raise AssertionError(f"last_seen 改到 6 分钟前之后状态不是空闲：{state}")

        key = by["Grok Bot"]["key"]
        ZC.register(None, {"G": G, "GOV_DB": db, "MODE": "full", "log": lambda _m: None})
        assert ZC.in_liantiao(db, key) is False
        _write(db, "INSERT INTO liantiao_sessions(id, state, dispatcher_key) VALUES('LT-t6', 'active', ?)", (key,))
        assert ZC.in_liantiao(db, key) is True
