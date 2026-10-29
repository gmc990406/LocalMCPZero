"""联调 T4：MCP 工具、权限、口令脱敏、拒收。

隔离实例 + T3 的假 grok。不打印口令，断言失败时也不把口令写进错误信息。
"""
import ast
import asyncio
import contextlib
import json
import re
import socket
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RES = ROOT / "src" / "ZERO" / "Resources"
sys.path.insert(0, str(RES))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import zero_gov as G  # noqa: E402
import zero_liantiao as LT  # noqa: E402
import zvfix_env as Z  # noqa: E402

FAKE = Path(__file__).resolve().parent / "fake_grok.cmd"
_NOWIN = 0x08000000
_SELFCHECK = "LIANTIAO_SELFCHECK_OK"
_RULE_BITS = (
    "联调默认禁止",
    "亲口给出",
    "不得自行猜测",
    "口令一次有效",
    "不在有效会话内不得派活或取结果",
    "任务编号",
    "会话编号",
    "liantiao_status",
    "liantiao_result",
)


def _body(result) -> dict:
    text = "\n".join(getattr(c, "text", "") or "" for c in (result.content or []) if getattr(c, "type", "") == "text")
    i = text.find("{")
    if i < 0:
        return {"ok": False, "code": "NO_JSON", "message": text[:240]}
    try:
        return json.JSONDecoder().raw_decode(text[i:])[0]
    except json.JSONDecodeError:
        return {"ok": False, "code": "BAD_JSON", "message": text[:240]}


def _show(body, secret: str = "") -> str:
    text = json.dumps(body, ensure_ascii=False, default=str)
    if secret and len(secret) >= 4:
        text = text.replace(secret, "***")
    return text[:700]


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True, capture_output=True, stdin=subprocess.DEVNULL, creationflags=_NOWIN,
    )


def _repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main", str(path)], check=True, capture_output=True, creationflags=_NOWIN)
    _git(path, "config", "user.email", "t4@example.com")
    _git(path, "config", "user.name", "t4")
    (path / "README.md").write_text("t4\n", encoding="utf-8")
    _git(path, "add", "README.md")
    _git(path, "commit", "-m", "init")
    return path


def _listen():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(8)
    return sock


def _rows(inst, sql: str, args=()):
    return inst.gov(sql, args)


def _quiet(inst):
    """隔离副本里若带着生产库的未结束会话，先收成 closed，避免误报会话占用。"""
    inst.gov_write(
        "UPDATE liantiao_sessions SET state='closed', closed_at=?, close_reason='测试隔离' "
        "WHERE state IN ('checking','active')",
        (time.time(),),
    )


def _hist(inst, tool: str, since: float) -> list:
    deadline = time.time() + 5
    rows = []
    while time.time() < deadline:
        c = sqlite3.connect(str(inst.data / "history.db"))
        c.row_factory = sqlite3.Row
        try:
            rows = [dict(r) for r in c.execute(
                "SELECT args, result, ok FROM calls WHERE tool=? AND ts>=? ORDER BY id",
                (tool, since),
            )]
        finally:
            c.close()
        if rows:
            return rows
        time.sleep(0.15)
    return rows


def _assert_secret_absent(blob: str, secret: str) -> None:
    if secret and len(secret) >= 4 and secret in blob:
        raise AssertionError("历史或拒收记录里出现了口令明文")


async def _open_session(stack, inst, name: str, conv: str):
    from mcp import ClientSession, types
    from mcp.client.streamable_http import streamablehttp_client
    headers = inst.headers({"x-zero-conversation-id": conv})
    streams = await stack.enter_async_context(
        streamablehttp_client(inst.url, headers=headers, timeout=120, sse_read_timeout=180)
    )
    session = await stack.enter_async_context(ClientSession(
        streams[0], streams[1], client_info=types.Implementation(name=name, version="t4"),
    ))
    await session.initialize()
    return session


async def _tool(session, name: str, args: dict, timeout: float = 90):
    return await asyncio.wait_for(session.call_tool(name, args), timeout)


async def _descriptions(inst) -> dict:
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client
    async with streamablehttp_client(inst.url, headers=inst.headers(), timeout=30, sse_read_timeout=60) as (r, w, _):
        async with ClientSession(r, w) as s:
            await s.initialize()
            tools = (await s.list_tools()).tools
            return {t.name: (t.description or "") for t in tools}


def _assign_dict(path: Path, name: str) -> dict:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        if not any(getattr(t, "id", "") == name for t in node.targets):
            continue
        out = {}
        for key, val in zip(node.value.keys, node.value.values):
            if isinstance(val, ast.Constant):
                out[key.value] = val.value
            elif isinstance(val, (ast.Tuple, ast.List)):
                out[key.value] = tuple(elt.value for elt in val.elts)
            else:
                raise AssertionError(f"{name} 的 {key.value} 不是字面量")
        return out
    raise AssertionError(f"没有找到 {name}")


def _cs_tools(text: str) -> dict:
    rx = re.compile(
        r'new\(\s*"([^"]+)"\s*,\s*"([^"]+)"\s*,\s*"([^"]+)"\s*,\s*"([^"]*)"\s*,\s*"([^"]+)"',
    )
    found = {}
    for m in rx.finditer(text):
        found[m.group(1)] = {p.strip() for p in m.group(5).split("·") if p.strip()}
    return found


async def _feed_selfcheck(inst, session):
    deadline = time.time() + 50
    while time.time() < deadline:
        rows = _rows(
            inst,
            "SELECT id, session_id, state, status, report FROM liantiao_tasks "
            "WHERE is_selfcheck=1 ORDER BY created_at DESC LIMIT 1",
        )
        if not rows:
            await asyncio.sleep(0.1)
            continue
        row = rows[0]
        report = (row.get("report") or "").strip()
        if row["state"] == "done" and report == _SELFCHECK:
            return row
        if row["state"] in ("failed", "interrupted"):
            raise AssertionError(f"自检任务停在 {row['state']}")
        if row["state"] == "running" and (row.get("status") or "").upper() != "DONE":
            result = await _tool(session, "liantiao_submit", {
                "session_id": row["session_id"],
                "task_id": row["id"],
                "report": _SELFCHECK,
                "changed_files": "[]",
                "status": "DONE",
            })
            body = _body(result)
            if result.isError or not body.get("ok"):
                await asyncio.sleep(0.1)
                continue
        await asyncio.sleep(0.15)
    raise AssertionError("自检任务没有在时限内写回")


async def _release(inst, conv: str, secret: str):
    async with contextlib.AsyncExitStack() as stack:
        bot = await _open_session(stack, inst, "Grok Bot", conv)
        helper = await _open_session(stack, inst, "Grok Bot", conv)
        opening = asyncio.create_task(_tool(bot, "liantiao_open", {"passcode": secret}, timeout=80))
        feeding = asyncio.create_task(_feed_selfcheck(inst, helper))
        opened, row = await asyncio.gather(opening, feeding)
        body = _body(opened)
        if opened.isError or not body.get("ok") or body.get("state") != "checking":
            raise AssertionError("开启后没有停在自检待取回：" + _show(body, secret))
        sid = body["session_id"]
        listed = _body(await _tool(bot, "liantiao_status", {"session_id": sid}))
        if not listed.get("ok"):
            raise AssertionError("自检期间 status 失败：" + _show(listed, secret))
        tasks = listed.get("tasks") or []
        if not any(t.get("is_selfcheck") for t in tasks):
            raise AssertionError("status 没有列出自检任务")
        if not listed.get("checks"):
            raise AssertionError("status 没有自检五项")
        fetched = await _tool(bot, "liantiao_result", {"session_id": sid, "task_id": row["id"]})
        got = _body(fetched)
        if fetched.isError or not got.get("ok") or not got.get("released"):
            raise AssertionError("自检取回没有放行：" + _show(got, secret))
        return sid


def _arm(inst, repo: Path, home: Path, proxy: str, sleep: str):
    (home / ".grok").mkdir(parents=True, exist_ok=True)
    marker = home / ".grok" / "auth.json"
    if not marker.exists():
        marker.write_bytes(b"")
    code, _exp = LT.new_passcode(str(inst.data / "governance.db"))
    return code


def _started(name: str, repo: Path, home: Path, proxy_port: int, sleep: str):
    (home / ".grok").mkdir(parents=True, exist_ok=True)
    marker = home / ".grok" / "auth.json"
    if not marker.exists():
        marker.write_bytes(b"")
    inst = Z.Isolated(
        name,
        policy={
            "liantiao.enabled": "1",
            "liantiao.grok_exe": str(FAKE),
            "liantiao.proxy": f"http://127.0.0.1:{proxy_port}",
            "liantiao.workroot": str(repo),
            "liantiao.max_parallel": "2",
            "liantiao.session_minutes": "30",
            "ui.stop": "0",
        },
        extra_env={
            "USERPROFILE": str(home),
            "LIANTIAO_FAKE_MODE": "ok",
            "LIANTIAO_FAKE_SLEEP": sleep,
            "LIANTIAO_FAKE_COST": "0.01",
        },
    ).start()
    _quiet(inst)
    return inst


# ---------------- §7-1 ----------------
def test_s71_switch_off_rejects_and_records():
    inst = Z.Isolated("t4_s71", policy={"liantiao.enabled": "0"}).start()
    try:
        names = asyncio.run(_descriptions(inst))
        assert "liantiao_open" in names
        for bit in _RULE_BITS:
            assert bit in names["liantiao_open"], bit
        for tool in LT.TOOLS:
            assert tool in names, tool
            assert "联调默认禁止" in names[tool]
        since = time.time() - 1
        result = inst.call(
            "liantiao_open",
            {"passcode": "not-a-real-gate"},
            headers={"x-zero-conversation-id": "t4-s71"},
        )
        body = _body(result)
        assert result.isError, _show(body)
        assert body.get("ok") is False and body.get("code") == "LIANTIAO_DISABLED", _show(body)
        assert body.get("message") and body.get("next_actions")
        assert "not-a-real-gate" not in _show(body)
        rej = _rows(inst, "SELECT action, reason, detail FROM liantiao_rejections WHERE ts>=?", (since,))
        assert any(r["reason"] == "LIANTIAO_DISABLED" for r in rej), rej
        audit = _rows(
            inst,
            "SELECT tool, action, ok, detail FROM ui_actions WHERE ts>=? AND action='reject'",
            (since,),
        )
        assert audit and all(r["ok"] == 0 for r in audit), audit
        assert all("not-a-real-gate" not in ((r.get("detail") or "") + (r.get("reason") or "")) for r in rej)
    finally:
        inst.stop()


# ---------------- §7-2 ----------------
def test_s72_passcode_once_and_history_redacts():
    inst = Z.Isolated(
        "t4_s72",
        policy={
            "liantiao.enabled": "1",
            "liantiao.grok_exe": str(FAKE),
            "liantiao.proxy": "http://127.0.0.1:1",
            "ui.stop": "0",
        },
    ).start()
    secret = ""
    try:
        _quiet(inst)
        secret, _exp = LT.new_passcode(str(inst.data / "governance.db"))
        hdr = {"x-zero-conversation-id": "t4-s72"}
        since = time.time() - 1
        first = inst.call("liantiao_open", {"passcode": secret}, headers=hdr)
        body = _body(first)
        assert not first.isError and body.get("ok") and body.get("session_id"), _show(body, secret)
        assert secret not in _show(body)
        second = inst.call("liantiao_open", {"passcode": secret}, headers=hdr)
        again = _body(second)
        assert second.isError and again.get("ok") is False and again.get("code") == "PASSCODE_USED", _show(again, secret)
        assert again.get("message") and again.get("next_actions")
        wrong = inst.call("liantiao_open", {"passcode": "wrong-gate"}, headers=hdr)
        bad = _body(wrong)
        assert wrong.isError and bad.get("code") == "PASSCODE_WRONG", _show(bad, secret)
        assert "wrong-gate" not in (bad.get("message") or "")
        rej = _rows(inst, "SELECT reason, detail FROM liantiao_rejections WHERE ts>=?", (since,))
        reasons = {r["reason"] for r in rej}
        assert "PASSCODE_USED" in reasons and "PASSCODE_WRONG" in reasons, reasons
        blob = json.dumps(rej, ensure_ascii=False)
        _assert_secret_absent(blob, secret)
        rows = _hist(inst, "liantiao_open", since)
        assert len(rows) >= 3, rows
        hist_blob = json.dumps(rows, ensure_ascii=False)
        _assert_secret_absent(hist_blob, secret)
        assert all('"passcode": "***"' in (r["args"] or "") for r in rows), "口令参数没有脱敏"
    finally:
        inst.stop()


# ---------------- §7-4 ----------------
def test_s74_dispatch_status_wait_result(tmp_path):
    repo = _repo(tmp_path / "repo")
    home = tmp_path / "home"
    sock = _listen()
    inst = _started("t4_s74", repo, home, sock.getsockname()[1], "8")
    secret = ""
    try:
        secret = _arm(inst, repo, home, "", "8")
        sid = asyncio.run(_release(inst, "t4-s74", secret))

        async def go():
            async with contextlib.AsyncExitStack() as stack:
                bot = await _open_session(stack, inst, "Grok Bot", "t4-s74")
                dispatched = await _tool(bot, "liantiao_dispatch", {
                    "session_id": sid,
                    "title": "写标记",
                    "prompt": "交回一份汇报",
                    "workdir": str(repo),
                    "acceptance": "汇报非空",
                })
                task = _body(dispatched)
                if dispatched.isError or not task.get("ok"):
                    raise AssertionError("派活失败：" + _show(task, secret))
                tid = task["task_id"]
                seen = None
                for _ in range(60):
                    snap = _body(await _tool(bot, "liantiao_status", {"session_id": sid, "task_id": tid}))
                    seen = snap
                    if snap.get("state") == "running":
                        break
                    if snap.get("state") in ("done", "failed", "interrupted"):
                        raise AssertionError("任务在汇报前结束：" + _show(snap, secret))
                    await asyncio.sleep(0.2)
                else:
                    raise AssertionError("status 没有看到执行中：" + _show(seen or {}, secret))
                prog = _body(await _tool(bot, "liantiao_progress", {
                    "session_id": sid, "task_id": tid, "text": "正在写标记",
                }))
                if prog.get("ok") is not True:
                    raise AssertionError("汇报进度失败：" + _show(prog, secret))
                mid = _body(await _tool(bot, "liantiao_status", {"session_id": sid, "task_id": tid}))
                blob = json.dumps(mid, ensure_ascii=False)
                if "正在写标记" not in blob:
                    raise AssertionError("status 没有进度：" + _show(mid, secret))
                sent = _body(await _tool(bot, "liantiao_submit", {
                    "session_id": sid,
                    "task_id": tid,
                    "report": "标记已写好",
                    "changed_files": "src/A.cs",
                    "status": "DONE",
                }))
                if sent.get("ok") is not True:
                    raise AssertionError("交回失败：" + _show(sent, secret))
                waited = await _tool(bot, "liantiao_wait", {
                    "session_id": sid, "task_id": tid, "timeout_sec": 30,
                }, timeout=45)
                done = _body(waited)
                if waited.isError or done.get("timed_out") or done.get("state") != "done":
                    raise AssertionError("wait 没有等到完成：" + _show(done, secret))
                fetched = await _tool(bot, "liantiao_result", {"session_id": sid, "task_id": tid})
                got = _body(fetched)
                if fetched.isError or not got.get("ok"):
                    raise AssertionError("取结果失败：" + _show(got, secret))
                files = got.get("changed_files") or []
                if got.get("report") != "标记已写好" or "src/A.cs" not in files or got.get("status") != "DONE":
                    raise AssertionError("结果缺少汇报、改动文件或 STATUS：" + _show(got, secret))
                if got.get("state") != "done":
                    raise AssertionError("结果状态不是完成：" + _show(got, secret))

        asyncio.run(go())
    finally:
        sock.close()
        inst.stop()


# ---------------- §7-5 ----------------
def test_s75_other_client_cannot_take_result(tmp_path):
    repo = _repo(tmp_path / "repo")
    home = tmp_path / "home"
    sock = _listen()
    inst = _started("t4_s75", repo, home, sock.getsockname()[1], "8")
    secret = ""
    try:
        secret = _arm(inst, repo, home, "", "8")
        sid = asyncio.run(_release(inst, "t4-s75-owner", secret))

        async def go():
            async with contextlib.AsyncExitStack() as stack:
                owner = await _open_session(stack, inst, "Grok Bot", "t4-s75-owner")
                other = await _open_session(stack, inst, "Other Bot", "t4-s75-other")
                dispatched = _body(await _tool(owner, "liantiao_dispatch", {
                    "session_id": sid,
                    "title": "别人不能取",
                    "prompt": "只是占一个任务",
                    "workdir": str(repo),
                    "acceptance": "无",
                }))
                if not dispatched.get("ok"):
                    raise AssertionError("派活失败：" + _show(dispatched, secret))
                tid = dispatched["task_id"]
                since = time.time() - 1
                denied = await _tool(other, "liantiao_result", {"session_id": sid, "task_id": tid})
                body = _body(denied)
                if not denied.isError or body.get("code") != "NOT_DISPATCHER":
                    raise AssertionError("其他身份取结果没有被拒：" + _show(body, secret))
                if not body.get("message") or not body.get("next_actions"):
                    raise AssertionError("拒绝缺少 message 或 next_actions：" + _show(body, secret))
                rej = _rows(
                    inst,
                    "SELECT reason, detail FROM liantiao_rejections WHERE ts>=? AND reason=?",
                    (since, "非本会话派单方"),
                )
                if not rej:
                    raise AssertionError("拒收表没有非本会话派单方")

        asyncio.run(go())
    finally:
        sock.close()
        inst.stop()


# ---------------- §7-6 ----------------
def test_s76_close_interrupts_and_blocks_dispatch(tmp_path):
    repo = _repo(tmp_path / "repo")
    home = tmp_path / "home"
    sock = _listen()
    inst = _started("t4_s76", repo, home, sock.getsockname()[1], "20")
    secret = ""
    try:
        secret = _arm(inst, repo, home, "", "20")
        sid = asyncio.run(_release(inst, "t4-s76", secret))

        async def go():
            async with contextlib.AsyncExitStack() as stack:
                bot = await _open_session(stack, inst, "Grok Bot", "t4-s76")
                dispatched = _body(await _tool(bot, "liantiao_dispatch", {
                    "session_id": sid,
                    "title": "会被中断",
                    "prompt": "不要等它跑完",
                    "workdir": str(repo),
                    "acceptance": "无",
                }))
                if not dispatched.get("ok"):
                    raise AssertionError("派活失败：" + _show(dispatched, secret))
                tid = dispatched["task_id"]
                closed = _body(await _tool(bot, "liantiao_close", {"session_id": sid}))
                if closed.get("ok") is not True or closed.get("state") != "closed":
                    raise AssertionError("关闭失败：" + _show(closed, secret))
                state = ""
                deadline = time.time() + 20
                while time.time() < deadline:
                    rows = _rows(inst, "SELECT state FROM liantiao_tasks WHERE id=?", (tid,))
                    state = rows[0]["state"] if rows else ""
                    if state == "interrupted":
                        break
                    await asyncio.sleep(0.2)
                if state != "interrupted":
                    raise AssertionError(f"未完成任务状态是 {state}，不是中断")
                again = await _tool(bot, "liantiao_dispatch", {
                    "session_id": sid,
                    "title": "不应再派",
                    "prompt": "会话已关",
                    "workdir": str(repo),
                    "acceptance": "无",
                })
                body = _body(again)
                if not again.isError or body.get("ok") is not False:
                    raise AssertionError("关闭后仍能派活：" + _show(body, secret))
                if body.get("code") not in ("SESSION_NOT_RELEASED", "SESSION_CLOSED", "SESSION_MISMATCH"):
                    raise AssertionError("关闭后派活的错误码不对：" + _show(body, secret))

        asyncio.run(go())
    finally:
        sock.close()
        inst.stop()


# ---------------- §7-7 ----------------
def test_s77_permissions_match_perm_tools():
    perm = _assign_dict(RES / "server.py", "PERM_TOOLS")
    text = _assign_dict(RES / "server.py", "PERM_TEXT")
    cs = _cs_tools((ROOT / "src" / "ZERO" / "Services" / "Permissions.cs").read_text(encoding="utf-8"))
    assert set(perm) == set(cs), (sorted(set(perm) ^ set(cs)))
    for key, tools in perm.items():
        assert set(tools) == cs[key], key
    assert set(perm["liantiao"]) == set(LT.TOOLS)
    assert text["liantiao"] == "联调"
    assert "liantiao" in (ROOT / "src" / "ZERO" / "Services" / "Permissions.cs").read_text(encoding="utf-8")
    server = (RES / "server.py").read_text(encoding="utf-8")
    assert 'SCHED_BYPASS.add("liantiao_wait")' in server
    assert '"liantiao_wait": "command"' not in server
    assert "passcode" in server[server.find("_SECRET_RX"):server.find("_SECRET_RX") + 800]
    assert '== "passcode"' in server or '"passcode"' in server
