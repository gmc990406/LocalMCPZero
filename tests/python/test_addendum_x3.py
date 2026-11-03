"""追加 X3：运行状态统计与命令进程树清理（A3）。
- 恰好 1 个调用在执行时 waiting=0，active_calls 列出工具、会话、已运行时长；
- 同一会话排队时 waiting 只计排队中的调用，超过 20 秒计入 RESOURCE_BUSY；
- run_command 结束（正常 / 超时）后不留下子孙进程；
- 全部调用结束后 active 归零。"""
import asyncio
import json
import sys
import time
from pathlib import Path

import pytest
import zvfix_env as Z
from s2util import err_of, ok_of

BASE_PY = getattr(sys, "_base_executable", "") or sys.executable


@pytest.fixture(scope="module")
def x3():
    i = Z.Isolated("addendum_x3").start()
    yield i
    i.stop()
    Z.save_artifact("x3_cleanup.json", getattr(i, "cleanup", {}))


def _status(inst, h=None):
    return ok_of(inst.call("zero_runtime_status", {}, headers=h))


def _cmd(seconds: float) -> str:
    return f'& "{BASE_PY}" -c "import time; time.sleep({seconds})"; "done"'


def test_x3_single_call_waiting_zero(x3):
    async def run():
        t = asyncio.create_task(x3.acall("run_command", {"command": _cmd(4), "timeout_seconds": 30}, timeout=60))
        snap = None
        for _ in range(60):
            await asyncio.sleep(0.25)
            st = ok_of(await x3.acall("zero_runtime_status", {}))
            if st["pools"]["command"]["active"] == 1:
                await asyncio.sleep(0.6)
                snap = ok_of(await x3.acall("zero_runtime_status", {}))
                break
        r = await t
        return snap, r

    snap, r = asyncio.run(run())
    Z.save_artifact("x3_single_call.json", snap)
    assert snap, "run_command 没有出现在执行中"
    cmd = snap["pools"]["command"]
    assert cmd["active"] == 1 and cmd["waiting"] == 0, cmd
    assert snap["totals"]["waiting"] == 0 and snap["totals"]["active"] == 1, snap["totals"]
    [c] = snap["active_calls"]
    assert c["tool"] == "run_command" and c["pool"] == "command" and c["session"].startswith("zs-") and c["elapsed_ms"] >= 500, c
    assert "[退出码 0]" in Z.text_of(r)


def test_x3_queue_counts_only_waiting_and_resource_busy(x3):
    """同一对话（命令池每会话 2 个名额）同时发 3 个长命令：执行中 2、排队 1；排队超过 20 秒得到 RESOURCE_BUSY 并计数"""
    h = {"x-zero-conversation-id": "x3-queue"}
    before = _status(x3)["pools"]["command"]["resource_busy"]

    async def run():
        calls = [asyncio.create_task(x3.acall("run_command", {"command": _cmd(24), "timeout_seconds": 40}, headers=h, timeout=90))
                 for _ in range(3)]
        await asyncio.sleep(3)
        mid = ok_of(await x3.acall("zero_runtime_status", {}, headers=h))
        res = await asyncio.gather(*calls)
        return mid, res

    mid, res = asyncio.run(run())
    after = _status(x3)
    Z.save_artifact("x3_queue.json", {"during": mid, "after": after, "results": [Z.text_of(r)[:300] for r in res]})
    cmd = mid["pools"]["command"]
    assert cmd["active"] == 2 and cmd["waiting"] == 1, cmd
    assert len(mid["active_calls"]) == 2 and all(c["tool"] == "run_command" for c in mid["active_calls"])
    busy = [r for r in res if r.isError]
    assert len(busy) == 1 and err_of(busy[0])["code"] == "RESOURCE_BUSY", [Z.text_of(r)[:200] for r in res]
    assert after["pools"]["command"]["resource_busy"] == before + 1
    q = after["pools"]["command"]["queue_wait_ms"]
    assert q["count"] >= 3 and q["max"] < 20000 + 2000, q


def test_x3_run_command_reaps_grandchild(x3, tmp_path):
    """命令启动一个继承输出管道的孙进程后立即退出：run_command 很快返回，孙进程被清理"""
    pidf = tmp_path / "grandchild.pid"
    code = ("import subprocess,sys;"
            f"p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(90)']);"
            f"open(r'{pidf}','w').write(str(p.pid))")
    t0 = time.time()
    r = x3.call("run_command", {"command": f'& "{BASE_PY}" -c "{code}"; "parent-exit"', "timeout_seconds": 60}, timeout=90)
    dt = time.time() - t0
    out = Z.text_of(r)
    gpid = int(pidf.read_text())
    time.sleep(0.5)
    alive = Z.pid_alive(gpid)
    Z.save_artifact("x3_grandchild.json", {"elapsed_s": round(dt, 2), "grandchild_pid": gpid, "alive_after": alive, "output": out[:600]})
    assert "[退出码 0]" in out and "parent-exit" in out, out
    assert "已清理" in out, out
    assert dt < 15, dt
    assert not alive, f"孙进程 {gpid} 仍在运行"


def test_x3_run_command_timeout_kills_tree(x3, tmp_path):
    pidf = tmp_path / "child.pid"
    code = f"import os,time; open(r'{pidf}','w').write(str(os.getpid())); time.sleep(90)"
    t0 = time.time()
    out = Z.text_of(x3.call("run_command", {"command": f'& "{BASE_PY}" -c "{code}"', "timeout_seconds": 3}, timeout=60))
    dt = time.time() - t0
    cpid = int(pidf.read_text())
    time.sleep(0.5)
    Z.save_artifact("x3_timeout.json", {"elapsed_s": round(dt, 2), "child_pid": cpid, "alive_after": Z.pid_alive(cpid), "output": out[:400]})
    assert out.startswith("超时") and dt < 12, (dt, out)
    assert not Z.pid_alive(cpid)


def test_x3_all_idle_after_calls(x3):
    time.sleep(0.5)
    st = _status(x3)
    Z.save_artifact("x3_idle.json", st)
    assert st["active_calls"] == [] and st["totals"]["active"] == 0 and st["totals"]["waiting"] == 0, st["totals"]
    assert all(p["active"] == 0 and p["waiting"] == 0 for p in st["pools"].values())
    assert st["pools"]["command"]["completed"] >= 5          # 单个 1 + 排队 2（RESOURCE_BUSY 的那次未执行）+ 孙进程 1 + 超时 1


def test_x3_test_instances_leave_no_descendants():
    """本测试启动的隔离实例（含假 Helper）停止后，其全部子孙进程都已退出（只检查本实例自己的进程）"""
    from conftest import stub_helper_cmd
    from s2util import ok_of as _ok
    import ctypes
    h = ctypes.windll.user32.FindWindowW("Shell_TrayWnd", None)
    i = Z.Isolated("addendum_x3_stub", zero_exe=stub_helper_cmd(Z.env_root() / "stub_a")).start()
    try:
        if h:
            i.call("ui_wait", {"hwnd": int(h), "element": "timeout", "timeout": 0.5}, timeout=60)
        tree_live = Z.descendants(i.proc.pid)
    finally:
        i.stop()
    c = i.cleanup
    Z.save_artifact("x3_stub_cleanup.json", {"live_tree": tree_live, "cleanup": c})
    assert c["still_alive"] == [], c
    assert all(not Z.pid_alive(x["pid"], x["created"]) for x in tree_live)
