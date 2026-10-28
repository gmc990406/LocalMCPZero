"""阶段 2：T015（隧道中断不记为完成）、T016（取消后不遗留锁）"""
import asyncio
import json
import time

import pytest
import zvfix_env as Z
from conftest import stub_helper_cmd
from s2util import FakeTunnel, Site, acall_url, err_of, ok_of, profiles, wait_history

A = {"X-ZERO-Conversation-Id": "zvfix-cancel-A"}


@pytest.fixture(scope="module")
def cinst():
    i = Z.Isolated("stage2_cancel", zero_exe=stub_helper_cmd(Z.env_root() / "stub")).start()
    yield i
    i.stop()


@pytest.fixture(scope="module")
def site():
    s = Site()
    yield s
    s.close()


def _drop_during(inst, tun, tool, args, after=1.0, headers=None):
    async def go():
        tun.call_seen.clear()
        t = asyncio.create_task(acall_url(tun.url, inst, tool, args, headers, timeout=60))
        # 从工具调用真正到达服务端开始计时；否则连接初始化较慢时会在调用前就断开，调用改走新连接
        for _ in range(300):
            if tun.call_seen.is_set() or t.done():
                break
            await asyncio.sleep(0.1)
        await asyncio.sleep(after)
        tun.drop()
        try:
            return await asyncio.wait_for(t, 20)
        except BaseException as ex:      # 连接被切断：客户端收到异常
            return ex
    return asyncio.run(go())


# ---------------- T015 ----------------
def test_t015_tunnel_drop_not_completed(cinst):
    tun = FakeTunnel(cinst.port)
    try:
        # (a) 工具在断开后才执行完：结果送不到，不能记为完成
        t0 = time.time()
        r = _drop_during(cinst, tun, "run_command", {"command": "Start-Sleep -Seconds 4; 'zvfix-done'"})
        assert not (hasattr(r, "isError") and not r.isError), "客户端不应拿到成功结果"
        row = wait_history(cinst, "run_command", t0, lambda x: "suspected_disconnected" in str(x["result"]))
        # 断开被检测到的时刻有竞争：命令已跑完 → “已执行完毕但不计为完成”；
        # 尚未跑完 → X3 的取消路径提前结束命令树（tool_outcome=stopped_early，“未执行完毕”）。两者都不能算完成。
        assert row["ok"] == 0 and "CLIENT_DISCONNECTED" in row["result"]
        assert "不计为完成" in row["result"] or ('"tool_outcome": "stopped_early"' in row["result"] and "未执行完毕" in row["result"])
        assert not any(x["ok"] == 1 for x in cinst.history("run_command", t0))
        # (b) 等待中的工具：断开后尽快停止，记失败
        t1 = time.time()
        r2 = _drop_during(cinst, tun, "ui_wait", {"title": "zvfix-never-appears-xyz", "timeout": 60})
        row2 = wait_history(cinst, "ui_wait", t1, lambda x: "suspected_disconnected" in str(x["result"]), timeout=10)
        stopped_after = row2["ts"] - t1
        assert row2["ok"] == 0 and stopped_after < 8, f"断开后 {stopped_after:.1f}s 才停止"
        assert "客户端在 run_command 完成前断开连接" in cinst.log_text()
        Z.save_artifact("t015_tunnel_drop.json", {"run_command": json.loads(row["result"].split("：", 1)[1]),
                                                  "ui_wait_stopped_after_s": round(stopped_after, 2),
                                                  "client_saw": type(r).__name__})
    finally:
        tun.close()


# ---------------- T016 ----------------
def test_t016_cancel_releases_locks(cinst, site):
    o = ok_of(cinst.call("browser_open", {"url": site.url()}, headers=A))
    tok = o["browser_session"]

    async def cancel_after(tool, args, after=2.0):
        t = asyncio.create_task(cinst.acall(tool, args, headers=A, timeout=90))
        await asyncio.sleep(after)
        t.cancel()                      # 客户端取消：关闭 HTTP 连接
        with pytest.raises(BaseException):
            await t

    # 浏览器长等待被取消 → 会话锁立即释放
    t0 = time.time()
    asyncio.run(cancel_after("browser_action", {"action": "wait", "selector": "#never", "timeout": 60, "browser_session": tok}))
    row = wait_history(cinst, "browser_action", t0, lambda x: x["ok"] == 0, timeout=10)
    assert "suspected_disconnected" in row["result"] or "CANCELLED" in row["result"]
    t1 = time.time()
    ok_of(cinst.call("browser_inspect", {"mode": "text", "browser_session": tok}, headers=A))
    lock_wait = time.time() - t1
    assert lock_wait < 5, f"取消后会话锁仍被占用 {lock_wait:.1f}s"
    # 窗口等待被取消 → 线程退出、调度名额归还
    t2 = time.time()
    asyncio.run(cancel_after("ui_wait", {"title": "zvfix-never-appears-xyz", "timeout": 60}))
    row2 = wait_history(cinst, "ui_wait", t2, lambda x: x["ok"] == 0, timeout=10)
    time.sleep(1)
    st = ok_of(cinst.call("zero_runtime_status", {}))
    active = {k: v.get("active", 0) for k, v in st.get("pools", {}).items()}
    busy = {k: active.get(k, 0) for k in ("ui", "browser") if active.get(k, 0)}
    assert not busy, f"取消后仍有占用：{active}"
    ok_of(cinst.call("browser_close", {"browser_session": tok}, headers=A))
    assert profiles(cinst) == []
    hs = cinst.history("browser_action", t0) + cinst.history("ui_wait", t2)
    assert not any(r["ok"] == 1 for r in hs), "被取消的调用不能记为成功"
    Z.save_artifact("t016_cancel.json", {"browser_row": row["result"][:400], "ui_wait_row": row2["result"][:400],
                                         "lock_wait_s": round(lock_wait, 2), "pools": st.get("pools")})
