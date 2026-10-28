"""阶段 4：后台 UIA 视觉执行与恢复（T006–T008、T022–T025、T027 UIA 部分、T028）。

真实 UIA Helper（隔离构建的 ZERO.exe --uia-helper）+ 离屏、不激活的 Win32 测试窗口（win_fixture.py）。
所有窗口都在虚拟屏幕之外，测试过程中不置前、不还原任何窗口；每个用例都检查前台窗口没有被改变。
"""
import asyncio
import ctypes
import json
import time

import pytest
import zvfix_env as Z
from conftest import stub_helper_cmd
from s2util import err_of
from s3util import FixtureWindow, events, observe, real_helper, session_row, v, wait_state

u32 = ctypes.windll.user32 if hasattr(ctypes, "windll") else None


def fg() -> int:
    return int(u32.GetForegroundWindow() or 0)


def fg_pid() -> int:
    pid = ctypes.c_ulong(0)
    u32.GetWindowThreadProcessId(ctypes.c_void_p(fg()), ctypes.byref(pid))
    return int(pid.value)


def no_steal(win) -> bool:
    """前台没有被切到测试目标窗口（这台电脑有人在用，前台本身可能随用户操作变化，所以不比较“前后是否相同”）"""
    return fg() != win.hwnd and fg_pid() != win.pid


@pytest.fixture(scope="module")
def ui4():
    i = Z.Isolated("stage4_uia", zero_exe=real_helper(), policy={"visual.max_retries": "3"}).start()
    yield i
    i.stop()


@pytest.fixture()
def win():
    w = FixtureWindow()
    yield w
    w.close()


def start(inst, w, goal):
    s = v(inst, "visual_start", {"goal": goal, "hwnd": w.hwnd, "pid": w.pid})
    o, _ = observe(inst, s["visual_session_id"], "status,tree")
    return s["visual_session_id"], o


def cancel(inst, sid, why):
    r = inst.call("visual_cancel", {"visual_session_id": sid, "reason": why}, headers={"X-ZERO-Conversation-Id": "zvfix-visual-A"})
    return not r.isError


def setting(inst, key, value):
    inst.gov_write("INSERT INTO settings(key, value, updated) VALUES(?,?,0) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
    time.sleep(2.5)                                 # 策略缓存 2 秒


# ---------------- T008 ----------------
def test_t008_invalid_targets_stable_codes(ui4, win):
    sid, o = start(ui4, win, "T008 无效元素")
    e1 = v(ui4, "visual_step", {"visual_session_id": sid, "action": "invoke", "selector": "id=99999", "window_revision": o["window_revision"]}, ok=False)
    assert e1["code"] == "ELEMENT_NOT_FOUND" and e1["trace_id"] and e1["replayed"] is False and e1["next_actions"]
    assert win.cmd("info")["clicks"] == 0, "无效元素不能误操作其他控件"
    o, _ = observe(ui4, sid, "status,tree")
    e2 = v(ui4, "visual_step", {"visual_session_id": sid, "action": "focus", "selector": "id=1001"}, ok=False)
    assert e2["code"] == "FOREGROUND_FORBIDDEN"
    e3 = v(ui4, "visual_step", {"visual_session_id": sid, "action": "eval", "selector": "id=1001"}, ok=False)
    assert e3["code"] == "BAD_ACTION"
    # 不存在的窗口 / PID 不符
    e4 = v(ui4, "visual_start", {"goal": "x", "hwnd": 1, "pid": win.pid}, ok=False)
    assert e4["code"] in ("WINDOW_NOT_FOUND", "WINDOW_CHANGED", "BAD_ARGUMENT")
    e5 = v(ui4, "visual_start", {"goal": "x", "hwnd": win.hwnd, "pid": win.pid + 1}, ok=False)
    assert e5["code"] == "WINDOW_CHANGED"
    # 禁止进程（观测范围外）
    setting(ui4, "ui.observe_mode.full", "selected")
    setting(ui4, "ui.allowed_processes.full", "notepad.exe")
    try:
        e6 = v(ui4, "visual_observe", {"visual_session_id": sid}, ok=False)
        assert e6["code"] == "NOT_OBSERVED"
    finally:
        setting(ui4, "ui.observe_mode.full", "all")
    assert win.cmd("info")["clicks"] == 0 and no_steal(win)
    cancel(ui4, sid, "T008 结束")
    Z.save_artifact("t008_invalid.json", {"element_not_found": e1, "forbidden_action": e2, "bad_action": e3, "bad_hwnd": e4,
                                          "pid_mismatch": e5, "not_observed": e6})


# ---------------- T007 / T025 ----------------
def test_t007_t025_minimized_uia_only(ui4, win):
    sid, o = start(ui4, win, "T007 最小化")
    o1, png1 = observe(ui4, sid)
    assert png1 and o1["capture"]["freshness"] == "trusted"
    win.cmd("minimize")
    o2, png2 = observe(ui4, sid)
    assert png2 is None, "最小化时不得返回图像"
    assert o2["capture"]["code"] == "CAPTURE_UNAVAILABLE" and o2["capture"]["freshness"] == "unavailable"
    assert o2["source"] == "uia" and o2["node_count"] > 0, "UIA 可访问时控件树仍然可读"
    assert "minimized" in o2["changes"] and o2["window_revision"] == o1["window_revision"] + 1 and o2.get("stale_note")
    assert o2["window"]["minimized"] is True
    assert any("画面不可用" in x for x in o2["next_actions"])
    obs = ui4.gov("SELECT freshness, capture_file, detail_json FROM visual_observations WHERE session_id=? ORDER BY ts DESC LIMIT 1", (sid,))[0]
    assert obs["freshness"] == "unavailable" and not obs["capture_file"] and "CAPTURE_UNAVAILABLE" in obs["detail_json"]
    # 后台 Value 模式在最小化时仍可执行；物理输入转等待用户
    st = v(ui4, "visual_step", {"visual_session_id": sid, "action": "set_value", "selector": "id=1001", "value": "后台",
                                "expected": "value = 后台", "window_revision": o2["window_revision"]})
    assert st["verified"] is True
    assert no_steal(win), "不能抢前台"
    snap = json.loads(session_row(ui4, sid)["window_json"])
    assert snap["minimized"] is True, "ZERO 不能还原最小化窗口"
    cancel(ui4, sid, "T007 结束")
    Z.save_artifact("t007_t025_minimized.json", {"trusted": o1["capture"], "minimized": {k: o2[k] for k in ("capture", "changes", "window_revision",
                                                 "node_count", "stale_note", "next_actions")}, "db_observation": obs, "background_step": st["verification"]})


# ---------------- T022 ----------------
def test_t022_background_invoke_no_focus_steal(ui4, win):
    sid, o = start(ui4, win, "T022 后台操作")
    assert o["window"]["foreground"] is False
    st = v(ui4, "visual_step", {"visual_session_id": sid, "action": "invoke", "selector": "id=1002", "expected": "text = 已点击 1",
                                "expected_selector": "id=1003", "window_revision": o["window_revision"]})
    assert st["verified"] is True and win.cmd("info")["clicks"] == 1
    assert no_steal(win)
    # 物理输入（无 selector 的 click / keys）：窗口不在前台 → 等待用户，不投递
    e = v(ui4, "visual_step", {"visual_session_id": sid, "action": "keys", "value": "{ENTER}", "window_revision": o["window_revision"]}, ok=False)
    assert e["code"] == "WAITING_FOR_FOREGROUND" and e["state"] == "waiting_user"
    row = session_row(ui4, sid)
    assert row["state"] == "waiting_user" and "前台" in row["wait_reason"]
    assert win.cmd("info")["clicks"] == 1 and no_steal(win), "物理输入没有被投递，也没有抢前台"
    e2 = v(ui4, "visual_step", {"visual_session_id": sid, "action": "invoke", "selector": "id=1002"}, ok=False)
    assert e2["code"] == "WAITING_USER"
    cancel(ui4, sid, "T022 结束")
    Z.save_artifact("t022_background.json", {"invoke": st["verification"], "physical": e, "while_waiting": e2["code"], "foreground_unchanged": True})


# ---------------- T023 ----------------
@pytest.mark.parametrize("change", ["shift -40 -10", "move -1 0 560 300", "minimize"])
def test_t023_geometry_change_invalidates_coordinates(ui4, win, change):
    sid, o = start(ui4, win, f"T023 {change}")
    win.cmd(change)
    e = v(ui4, "visual_step", {"visual_session_id": sid, "action": "invoke", "selector": "id=1002", "window_revision": o["window_revision"]}, ok=False)
    assert e["code"] == "COORDINATES_STALE" and e["state"] == "recovering" and e["changes"]
    assert win.cmd("info")["clicks"] == 0, "旧坐标作废后不能继续盲点"
    assert v(ui4, "visual_step", {"visual_session_id": sid, "action": "invoke", "selector": "id=1002"}, ok=False)["code"] == "OBSERVE_REQUIRED"
    o2, _ = observe(ui4, sid, "status,tree")
    assert o2["window_revision"] > o["window_revision"] and o2["session"]["state"] == "observing"
    # 旧 window_revision 仍被拒绝；新值可以执行
    e2 = v(ui4, "visual_step", {"visual_session_id": sid, "action": "invoke", "selector": "id=1002", "window_revision": o["window_revision"]}, ok=False)
    assert e2["code"] == "COORDINATES_STALE"
    o3, _ = observe(ui4, sid, "status,tree")
    st = v(ui4, "visual_step", {"visual_session_id": sid, "action": "invoke", "selector": "id=1002", "expected": "text = 已点击 1",
                                "expected_selector": "id=1003", "window_revision": o3["window_revision"]})
    assert st["verified"] is True and win.cmd("info")["clicks"] == 1
    cancel(ui4, sid, "T023 结束")
    Z.save_artifact(f"t023_{change.split()[0]}.json", {"stale": e, "changes": e["changes"], "revisions": [o["window_revision"], o2["window_revision"]],
                                                       "stale_again": e2["code"], "after_reobserve": st["verification"]})


# ---------------- T024 ----------------
def test_t024_reopen_not_reused(ui4, win):
    sid, o = start(ui4, win, "T024 重开窗口")
    old = win.hwnd
    win.cmd("reopen")
    assert win.hwnd != old
    e = v(ui4, "visual_step", {"visual_session_id": sid, "action": "invoke", "selector": "id=1002", "window_revision": o["window_revision"]}, ok=False)
    assert e["code"] == "WINDOW_CHANGED" and e["state"] == "recovering"
    assert win.cmd("info")["clicks"] == 0, "旧句柄失效时动作没有执行"
    o2, _ = observe(ui4, sid, "status,tree")
    assert o2.get("code") == "WINDOW_REPLACED" and o2["window"]["hwnd"] == win.hwnd and "hwnd" in o2["changes"]
    assert o2["window_revision"] > o["window_revision"]
    evs = events(ui4, sid)
    assert any(x["event"] == "window_rebound" for x in evs), "重新绑定必须留下事件"
    cancel(ui4, sid, "T024 结束")
    # 同名窗口有多个：不能猜，转等待用户
    w2, w3 = FixtureWindow(), FixtureWindow()
    try:
        sid2, o4 = start(ui4, w2, "T024 歧义")
        w2.cmd("quit")
        e2 = v(ui4, "visual_observe", {"visual_session_id": sid2, "include": "status"}, ok=False)
        assert e2["code"] == "WINDOW_NOT_FOUND" and e2["state"] == "waiting_user"
        assert w3.cmd("info")["clicks"] == 0 and win.cmd("info")["clicks"] == 0
        cancel(ui4, sid2, "T024 结束")
    finally:
        w2.close()
        w3.close()
    Z.save_artifact("t024_reopen.json", {"window_changed": e, "rebound": {k: o2.get(k) for k in ("code", "rebound", "changes", "window_revision")},
                                         "ambiguous": e2})


# ---------------- T027（UIA 部分）----------------
def test_t027_retry_cap_to_waiting_user(ui4, win):
    sid, o = start(ui4, win, "T027 重试上限")
    codes = []
    for k in range(3):
        e = v(ui4, "visual_step", {"visual_session_id": sid, "action": "set_value", "selector": "id=1001", "value": f"x{k}",
                                   "expected": "value = 永远不会出现", "timeout": 1, "window_revision": o["window_revision"]}, ok=False)
        codes.append((e["code"], e["state"], e.get("retry_count")))
        if e["state"] == "waiting_user":
            break
        o, _ = observe(ui4, sid, "status,tree")
    assert codes[-1][0] == "RETRY_EXHAUSTED" and codes[-1][1] == "waiting_user" and len(codes) == 3
    assert [c[0] for c in codes[:-1]] == ["VERIFICATION_FAILED"] * 2
    row = session_row(ui4, sid)
    assert row["state"] == "waiting_user" and "RETRY_EXHAUSTED" in row["wait_reason"]
    # 等待用户时不再执行任何动作（防无限循环）
    assert v(ui4, "visual_step", {"visual_session_id": sid, "action": "invoke", "selector": "id=1002"}, ok=False)["code"] == "WAITING_USER"
    assert win.cmd("info")["clicks"] == 0
    # 用户处理后恢复：重试计数清零、必须先观察
    r = v(ui4, "visual_resume", {"visual_session_id": sid})
    assert r["session"]["state"] == "recovering" and r["session"]["retry_count"] == 0
    cancel(ui4, sid, "T027 结束")
    Z.save_artifact("t027_uia_retry_cap.json", {"codes": codes, "wait_reason": row["wait_reason"]})


# ---------------- T028 ----------------
def test_t028_emergency_stop(ui4, win):
    sid, o = start(ui4, win, "T028 紧急停止")
    sid_b, _ = start(ui4, win, "T028 另一个会话")
    setting(ui4, "ui.stop", "1")
    try:
        e = v(ui4, "visual_step", {"visual_session_id": sid, "action": "invoke", "selector": "id=1002", "window_revision": o["window_revision"]}, ok=False)
        assert e["code"] in ("EMERGENCY_STOP", "SESSION_PAUSED")
        row = wait_state(ui4, sid, ("paused",), 20)
        row_b = wait_state(ui4, sid_b, ("paused",), 20)
        assert row["state"] == "paused" and row["wait_reason"] == "EMERGENCY_STOP"
        assert row_b["state"] == "paused" and row_b["wait_reason"] == "EMERGENCY_STOP"
        assert win.cmd("info")["clicks"] == 0, "紧急停止后没有任何点击"
        e2 = v(ui4, "visual_step", {"visual_session_id": sid, "action": "invoke", "selector": "id=1002"}, ok=False)
        assert e2["code"] in ("SESSION_PAUSED", "EMERGENCY_STOP")     # 紧急停止期间优先返回 EMERGENCY_STOP
        e3 = v(ui4, "visual_resume", {"visual_session_id": sid}, ok=False)
        assert e3["code"] in ("USER_PAUSED", "EMERGENCY_STOP")
        ev = [x for x in events(ui4, sid) if x["to_state"] == "paused"][-1]
        assert ev["source"] == "user" and "EMERGENCY_STOP" in ev["reason"]
    finally:
        setting(ui4, "ui.stop", "0")
    # 解除后 AI 仍不能自行恢复用户/紧急停止暂停的会话
    assert v(ui4, "visual_resume", {"visual_session_id": sid}, ok=False)["code"] == "USER_PAUSED"
    assert win.cmd("info")["clicks"] == 0
    for s in (sid, sid_b):
        cancel(ui4, s, "T028 结束")
    Z.save_artifact("t028_emergency_stop.json", {"step": e, "paused_step": e2["code"], "resume": e3, "event": ev})


# ---------------- T006 ----------------
def test_t006_hung_helper_replaced_others_serve(win):
    """假 Helper：某个 Helper 卡死 → 30 秒超时后只替换它（HELPER_TIMEOUT + trace_id），其他 Helper 同时继续服务"""
    i = Z.Isolated("stage4_t006", zero_exe=stub_helper_cmd(Z.env_root() / "stub4")).start()
    try:
        s1 = v(i, "visual_start", {"goal": "T006 卡死", "hwnd": win.hwnd, "pid": win.pid})["visual_session_id"]
        s2 = v(i, "visual_start", {"goal": "T006 其他", "hwnd": win.hwnd, "pid": win.pid})["visual_session_id"]
        o1, _ = observe(i, s1, "status,tree")
        hdr = {"X-ZERO-Conversation-Id": "zvfix-visual-A"}

        async def run():
            hang = asyncio.create_task(i.acall("visual_step", {"visual_session_id": s1, "action": "invoke", "selector": "hang",
                                                               "window_revision": o1["window_revision"]}, headers=hdr, timeout=90))
            await asyncio.sleep(2)
            lat = []
            for _ in range(5):
                t = time.time()
                r = await i.acall("visual_observe", {"visual_session_id": s2, "include": "status,tree"}, headers=hdr)
                lat.append(round(time.time() - t, 3))
                assert not r.isError, Z.text_of(r)[:300]
            return await hang, lat
        h, lat = asyncio.run(run())
        e0 = err_of(h)
        e = {**(e0.get("data") or {}), **e0}
        assert e["code"] == "HELPER_TIMEOUT" and e["trace_id"] and e["helper_pid"] > 0
        assert e["outcome_unknown"] is True and e["replayed"] is False and e["state"] == "recovering"
        assert max(lat) < 8, f"其他 Helper 被卡住：{lat}"
        o, _ = observe(i, s1, "status,tree")        # 卡死的 Helper 已被替换，下一次调用正常
        assert o["session"]["state"] == "observing"
        Z.save_artifact("t006_helper_hang.json", {"error": e, "other_latency_s": lat})
    finally:
        i.stop()
