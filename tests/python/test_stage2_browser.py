"""阶段 2：T009（localhost E2E）、T010（自定义会话名）、T012（崩溃后受控恢复）、T013（会话隔离）"""
import asyncio
import json
import time

import pytest
import zvfix_env as Z
from conftest import stub_helper_cmd
from s2util import HEX32, Site, crash_browser, devtools_ports, err_of, ok_of, profiles

A = {"X-ZERO-Conversation-Id": "zvfix-conv-A"}
B = {"X-ZERO-Conversation-Id": "zvfix-conv-B"}


@pytest.fixture(scope="module")
def binst():
    i = Z.Isolated("stage2_browser", zero_exe=stub_helper_cmd(Z.env_root() / "stub")).start()
    yield i
    i.stop()


@pytest.fixture(scope="module")
def site():
    s = Site()
    yield s
    s.close()


def close_all(inst, *tokens):
    for t in tokens:
        if t:
            inst.call("browser_close", {"browser_session": t})


# ---------------- T009 ----------------
def test_t009_localhost_e2e(binst, site):
    t0 = time.time()
    o = ok_of(binst.call("browser_open", {"url": site.url("?e2e=1")}))
    tok = o["browser_session"]
    assert HEX32.fullmatch(tok) and o["session_mode"] == "created" and o["generation"] == 1
    assert o["title"] == "ZVFIX 测试页"
    s = ok_of(binst.call("browser_inspect", {"mode": "summary", "browser_session": tok}))
    assert "问候" in json.dumps(s, ensure_ascii=False)
    ok_of(binst.call("browser_action", {"action": "fill", "selector": "#name", "text": "零号", "browser_session": tok}))
    ok_of(binst.call("browser_action", {"action": "click", "selector": "text=问候", "browser_session": tok}))
    txt = ok_of(binst.call("browser_inspect", {"mode": "text", "browser_session": tok}))
    assert "你好，零号" in txt["text"]
    shot = binst.call("browser_inspect", {"mode": "screenshot", "browser_session": tok})
    assert not shot.isError and Z.images_of(shot)[0][:8] == b"\x89PNG\r\n\x1a\n"
    assert len(profiles(binst)) == 1
    c = ok_of(binst.call("browser_close", {"browser_session": tok}))
    assert c["message"] == "已关闭浏览器"
    assert profiles(binst) == [], "关闭后临时配置目录应已删除"
    hs = binst.history("browser_action", t0) + binst.history("browser_open", t0)
    assert hs and all(r["ok"] == 1 for r in hs)
    Z.save_artifact("t009_e2e.json", {"open": o, "text": txt["text"][:200], "history": [(r["tool"], r["ok"]) for r in hs]})


# ---------------- T010 ----------------
def test_t010_custom_session_name(binst, site):
    alias = "geo-phase2-human"
    e = err_of(binst.call("browser_inspect", {"mode": "summary", "browser_session": alias}))
    assert e["code"] == "BROWSER_SESSION_NOT_FOUND" and "32 位" in e["message"] and "留空" in e["message"]
    assert any("browser_open" in a for a in e["next_actions"]) and e.get("trace_id")
    o = ok_of(binst.call("browser_open", {"url": site.url(), "browser_session": alias}))
    tok = o["browser_session"]
    assert HEX32.fullmatch(tok) and tok != alias and o["session_mode"] == "created"
    assert "不能自定义" in o["notice"] and "新建" in o["notice"]
    ok_of(binst.call("browser_inspect", {"mode": "text", "browser_session": tok}))
    # 未传 browser_session（不可靠客户端）且已有浏览器在运行：给出说明而不是笼统的 CLOSED
    e2 = err_of(binst.call("browser_inspect", {"mode": "text"}))
    assert e2["code"] == "BROWSER_SESSION_NOT_FOUND" and "browser_session" in e2["message"]
    close_all(binst, tok)
    # 关闭后的句柄：格式合法但已失效
    e3 = err_of(binst.call("browser_action", {"action": "reload", "browser_session": tok}))
    assert e3["code"] == "BROWSER_SESSION_NOT_FOUND" and "不存在或已关闭" in e3["message"]
    # 没有任何浏览器时不传句柄
    e4 = err_of(binst.call("browser_inspect", {"mode": "text"}))
    assert e4["code"] == "BROWSER_CLOSED"
    Z.save_artifact("t010_alias.json", {"alias_err": e, "open": {k: o[k] for k in ("session_mode", "notice")}, "no_token": e2, "expired": e3})


# ---------------- T012 ----------------
def _crash_only_browser(inst, methods=("Browser.crash", "Browser.close")):
    ports = devtools_ports(inst)
    assert len(ports) == 1, ports
    return crash_browser(next(iter(ports.values())), methods=methods)


def _wait_crashed(inst, tok, timeout=30):
    """等 ZERO 检测到崩溃（DevTools 断开）；期间每次调用都必须是 BROWSER_CRASHED 或 CDP_TIMEOUT（进程挂起时）"""
    end = time.time() + timeout
    while time.time() < end:
        e = err_of(inst.call("browser_inspect", {"mode": "text", "browser_session": tok}))
        if e["code"] == "BROWSER_CRASHED":
            return e
        assert e["code"] == "CDP_TIMEOUT", e
    raise AssertionError("ZERO 未检测到浏览器崩溃")


def test_t012_crash_controlled_recovery(binst, site):
    toks = []
    try:
        _t012(binst, site, toks)
    finally:
        close_all(binst, *toks)


def _t012(binst, site, toks):
    o = ok_of(binst.call("browser_open", {"url": site.url("?crash=1")}))
    tok = o["browser_session"]
    toks.append(tok)
    # 1) 执行中崩溃：wait 正在进行时浏览器崩溃 → BROWSER_CRASHED，可能部分生效、不自动重放
    async def mid():
        t = asyncio.create_task(binst.acall("browser_action", {"action": "wait", "selector": "#never", "timeout": 30, "browser_session": tok}))
        await asyncio.sleep(2)
        # 执行中途让浏览器进程意外退出：用 Browser.close（进程立即退出；Browser.crash 在高负载下可能因写崩溃转储而挂起 20 秒以上，
        # 那种“进程仍在但无响应”的情况按设计返回 CDP_TIMEOUT）
        how = await asyncio.to_thread(_crash_only_browser, binst, ("Browser.close",))
        return await t, how
    res, how = asyncio.run(mid())
    e = err_of(res)
    assert e["code"] == "BROWSER_CRASHED" and "不会自动重放" in e["message"] and e["retryable"] is True
    assert e["data"].get("crash_trace") and "browser_open" in " ".join(e["next_actions"])
    # 2) 崩溃后其他调用：明确 BROWSER_CRASHED（不是 CLOSED，也不自动重启）
    e2 = _wait_crashed(binst, tok)
    # 3) 受控恢复：同一句柄、代数 +1、ref 失效
    rec = []
    for n in (1, 2, 3):
        r = ok_of(binst.call("browser_open", {"url": site.url(f"?recover={n}"), "browser_session": tok}))
        assert r["browser_session"] == tok and r["session_mode"] == "recovered" and r["generation"] == n + 1
        assert r["refs_invalidated"] is True and r["recovery"]["used"] == n and r["recovered_from"].get("trace_id")
        assert f"recover={n}" in r["url"]
        rec.append({k: r[k] for k in ("session_mode", "generation", "recovery", "recovered_from")})
        _crash_only_browser(binst)
        _wait_crashed(binst, tok)
    # 4) 超过上限：不再恢复，retryable=False
    e3 = err_of(binst.call("browser_open", {"url": site.url(), "browser_session": tok}))
    assert e3["code"] == "BROWSER_CRASHED" and e3["retryable"] is False and e3["data"]["limit"] == 3
    close_all(binst, tok)
    assert profiles(binst) == []
    # 5) 回滚开关：browser.auto_recovery=0 时恢复为旧行为（静默重启，不计次数）
    import sqlite3
    sys_path = str(binst.runtime)
    import sys
    sys.path.insert(0, sys_path)
    try:
        import zero_gov as G
        G.set_policy(str(binst.data / "governance.db"), "browser.auto_recovery", "0")
        o2 = ok_of(binst.call("browser_open", {"url": site.url("?legacy=1")}))
        toks.append(o2["browser_session"])
        _crash_only_browser(binst)
        _wait_crashed(binst, o2["browser_session"])
        r2 = ok_of(binst.call("browser_open", {"url": site.url("?legacy=2"), "browser_session": o2["browser_session"]}))
        assert r2["session_mode"] == "restarted" and "recovery" not in r2
        close_all(binst, o2["browser_session"])
    finally:
        G.set_policy(str(binst.data / "governance.db"), "browser.auto_recovery", "1")
        sys.path.remove(sys_path)
    log = binst.log_text()
    assert "DevTools 连接意外断开" in log
    Z.save_artifact("t012_crash.json", {"crash_method": how, "mid_call": e, "after": e2, "recoveries": rec, "limit": e3,
                                        "legacy_mode": r2["session_mode"]})


# ---------------- T013 ----------------
def test_t013_session_isolation(binst, site):
    close_all(binst)
    assert profiles(binst) == [], "前一个用例遗留了浏览器"
    oa = ok_of(binst.call("browser_open", {"url": site.url("?who=A")}, headers=A))
    ob = ok_of(binst.call("browser_open", {"url": site.url("?who=B")}, headers=B))
    ta, tb = oa["browser_session"], ob["browser_session"]
    assert ta != tb and len(profiles(binst)) == 2
    ok_of(binst.call("browser_action", {"action": "eval", "text": "document.cookie='secret=A-only'", "browser_session": ta}, headers=A))
    ca = ok_of(binst.call("browser_action", {"action": "eval", "text": "document.cookie", "browser_session": ta}, headers=A))
    cb = ok_of(binst.call("browser_action", {"action": "eval", "text": "document.cookie", "browser_session": tb}, headers=B))
    assert "A-only" in json.dumps(ca) and "A-only" not in json.dumps(cb)
    # 同一聊天不传句柄也能找回自己的会话（可靠聊天标识）
    wa = ok_of(binst.call("browser_inspect", {"mode": "text"}, headers=A))
    assert "?who=A" in wa["url"]
    # 跨聊天使用别人的句柄：BROWSER_BUSY
    e = err_of(binst.call("browser_inspect", {"mode": "text", "browser_session": ta}, headers=B))
    assert e["code"] == "BROWSER_BUSY"
    # 并行：A 在等待时 B 不受阻塞（没有全局锁）
    async def par():
        t = asyncio.create_task(binst.acall("browser_action", {"action": "wait", "selector": "#never", "timeout": 6, "browser_session": ta}, headers=A))
        await asyncio.sleep(1.0)
        t1 = time.time()
        rb = await binst.acall("browser_inspect", {"mode": "text", "browser_session": tb}, headers=B)
        dt = time.time() - t1
        ra = await t
        return rb, dt, ra
    rb, dt, ra = asyncio.run(par())
    assert not rb.isError and dt < 4, f"B 被 A 阻塞了 {dt:.1f}s"
    assert err_of(ra)["code"] == "TIMEOUT"
    close_all(binst, ta, tb)
    assert profiles(binst) == []
    Z.save_artifact("t013_isolation.json", {"cookie_A": ca, "cookie_B": cb, "busy": e, "b_latency_s": round(dt, 2)})
