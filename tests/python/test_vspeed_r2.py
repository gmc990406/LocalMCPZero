"""视觉工作台第二轮提速（R2）验收测试：读取链 / 快速失败 / 白名单 / 换行 / 预热 / launch / save_text / close_launched /
observe / 限额 / acted_via / fallback / timing_ledger。

stub 实例用假 Helper（selector 决定行为，见 stub_uia_helper.py）；real 实例用隔离构建的真实 UIA Helper + 离屏 Win32 测试窗口。
launch 相关用例会启动真实的 notepad.exe（SW_SHOWNOACTIVATE，不抢前台），用例结束一定清理自己启动的进程。
所有实例都是隔离实例（端口 18766 起，数据在 %TEMP%），不读 %LOCALAPPDATA%\\ZERO。
"""
import ctypes
import json
import os
import sys
import time
from pathlib import Path

import pytest
import zvfix_env as Z
from conftest import stub_helper_cmd
from s3util import FixtureWindow, real_helper, v

HDR = {"X-ZERO-Conversation-Id": "zvfix-r2-A"}
NOTEPAD = r"C:\Windows\System32\notepad.exe"
u32 = ctypes.windll.user32
k32 = ctypes.windll.kernel32


def pid_alive(pid: int) -> bool:
    k32.OpenProcess.restype = ctypes.c_void_p
    h = k32.OpenProcess(0x1000, False, int(pid))
    if not h:
        return False
    try:
        code = ctypes.c_ulong(0)
        k32.GetExitCodeProcess(ctypes.c_void_p(h), ctypes.byref(code))
        return code.value == 259
    finally:
        k32.CloseHandle(ctypes.c_void_p(h))


def kill_pids(*pids):
    for p in pids:
        if p and pid_alive(p):
            os.system(f"taskkill /PID {int(p)} /F >nul 2>&1")


def call(inst, tool, args, hdr=HDR, ok=True):
    return v(inst, tool, args, hdr=hdr, ok=ok)


def setting(inst, key, value, wait=2.5):
    inst.gov_write("INSERT INTO settings(key, value, updated) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated=excluded.updated",
                   (key, value, time.time()))
    time.sleep(wait)


@pytest.fixture(scope="module")
def stub():
    save = Z.env_root() / "r2_save"
    save.mkdir(parents=True, exist_ok=True)
    i = Z.Isolated("vspeed_r2_stub", zero_exe=stub_helper_cmd(Z.env_root() / "stub_r2"),
                   policy={"visual.max_retries": "3", "visual.save_roots": str(save)}).start()
    i.save_root = save
    yield i
    i.stop()


@pytest.fixture(scope="module")
def real():
    i = Z.Isolated("vspeed_r2_real", zero_exe=real_helper(), policy={"visual.max_retries": "5"}).start()
    yield i
    i.stop()


@pytest.fixture()
def win():
    w = FixtureWindow()
    yield w
    w.close()


def start(inst, w, goal, hdr=HDR, **extra):
    r = call(inst, "visual_start", dict({"goal": goal, "hwnd": w.hwnd, "pid": w.pid}, **extra), hdr)
    return r["visual_session_id"], r


def step(inst, sid, hdr=HDR, ok=True, **kw):
    return call(inst, "visual_step", dict({"visual_session_id": sid}, **kw), hdr, ok=ok)


def batch(inst, sid, steps, hdr=HDR, ok=True, **kw):
    return call(inst, "visual_batch", dict({"visual_session_id": sid, "steps": steps}, **kw), hdr, ok=ok)


def state_of(inst, sid):
    rows = inst.gov("SELECT state, retry_count FROM visual_sessions WHERE id=?", (sid,))
    return rows[0]["state"], rows[0]["retry_count"]


# ================= 换行（F4）：\n、\r\n、双重转义、raw =================
@pytest.fixture(scope="module")
def V():
    sys.path.insert(0, str(Z.RESOURCES))
    import zero_visual
    return zero_visual


def test_newline_cases(V):
    f = V._apply_newline
    assert f("a\nb")[0] == "a\r\nb"                              # 真实 LF → 控件需要的 CRLF
    assert f("a\r\nb")[0] == "a\r\nb"                            # 已是 CRLF 不翻倍
    assert f("a\\nb")[0] == "a\r\nb"                             # 一重转义（模型经 JSON 传来的字面 \n）
    assert f("a\\\\nb")[0] == "a\r\nb"                           # 双重转义
    assert f("a\\r\\nb")[0] == "a\r\nb" and f("a\\\\r\\\\nb")[0] == "a\r\nb"
    assert f("a\nb", "lf")[0] == "a\nb" and f("a\r\nb", "lf")[0] == "a\nb"
    assert f("a\nb", "cr")[0] == "a\rb" and f("a\nb", "crlf")[0] == "a\r\nb"
    out, info = f("a\\nb", raw=True)                              # raw：一字不改
    assert out == "a\\nb" and info["raw"] is True and info["newline_applied"] == "raw"
    out, info = f("x" * 200 + "\n" + "y" * 200)
    assert info["written_length"] == len(out) == 401 + 1 and len(info["preview_head"]) <= 80 and len(info["preview_tail"]) <= 80
    assert info["newline_applied"] == "crlf" and f("没有换行")[1]["newline_applied"] == "none"
    with pytest.raises(Exception):
        f("a", "bogus")


def test_set_value_newline_end_to_end(real, win):
    sid, _ = start(real, win, "R2 换行")
    r = step(real, sid, action="set_value", selector="id=1001", value="第一行\\n第二行\r\n第三行", expected="value = 第一行\n第二行\n第三行")
    assert r["ok"] and r["newline_applied"] == "crlf" and r["written_length"] == len("第一行\r\n第二行\r\n第三行"), r
    assert r["verification"]["passed"] and r["verification"]["read_via"] in ("value_pattern", "text_pattern", "wm_gettext")
    r = step(real, sid, action="set_value", selector="id=1001", value="a\\nb", raw=True, expected="value = a\\nb")
    assert r["raw"] is True and r["newline_applied"] == "raw" and r["ok"], r


# ================= 读取链（F1）：Value / Text / WM_GETTEXT =================
@pytest.mark.parametrize("sel,via,text", [("rd_value", "value_pattern", "VAL"), ("rd_text", "text_pattern", "TXT"), ("rd_wm", "wm_gettext", "WM")])
def test_read_chain_paths(stub, win, sel, via, text):
    sid, _ = start(stub, win, f"R2 读取链 {sel}")
    r = step(stub, sid, action="invoke", selector=sel, expected=f"value = {text}")
    assert r["verification"]["read_via"] == via and r["ok"], r
    # text 断言在 Edit/Document 控件上同样走读取链（stub 不区分类型，只验证 read_via 透传）
    r = batch(stub, sid, [{"action": "invoke", "selector": sel, "expected": f"value = {text}", "expected_selector": sel}])
    assert r["ok"] and r["completed"][0]["read_via"] == via, r


def test_read_crlf_normalized_and_truncated_flag(stub, win):
    sid, _ = start(stub, win, "R2 读取链 CRLF")
    r = step(stub, sid, action="invoke", selector="rd_crlf", expected="value = a\nb")
    assert r["ok"] and r["verification"]["read_via"] == "wm_gettext"
    r = step(stub, sid, action="invoke", selector="rd_long", expected="value = xxxxxxxxxx")
    assert r["ok"] and r["verification"]["truncated"] is True


def test_real_edit_text_assertion_is_content_not_name(real, win):
    sid, _ = start(real, win, "R2 AC-26")
    step(real, sid, action="set_value", selector="id=1001", value="内容ABC", expected="value = 内容ABC")
    r = step(real, sid, action="invoke", selector="id=1002", expected_selector="id=1001", expected="text = 内容ABC", timeout=1)
    assert r["ok"] and r["verification"]["read_via"] in ("value_pattern", "text_pattern", "wm_gettext"), r


# ================= 快速失败（F2）+ 白名单（F3） =================
def test_read_unsupported_fast_fail_and_not_counted(stub, win):
    sid, _ = start(stub, win, "R2 READ_UNSUPPORTED")
    t0 = time.time()
    e = step(stub, sid, ok=False, action="invoke", selector="rd_none", expected="value = x", timeout=10)
    client_s = time.time() - t0
    assert e["code"] == "READ_UNSUPPORTED" and e["suggestion"] and e["resume_from_step"] and e["duplicate_report"] is False, e
    assert e["timing_ledger"]["wall_ms"] < 300, e["timing_ledger"]          # 服务端 300 ms 内；10 秒超时没有被用掉
    assert client_s < 5, client_s
    assert state_of(stub, sid) == ("observing", 0)
    for k in range(5):            # 重复 5 次也不计重试、不进 waiting_user
        e2 = step(stub, sid, ok=False, action="invoke", selector="rd_none", expected="value = x", step_id="")
        assert e2["code"] == "READ_UNSUPPORTED"
    assert state_of(stub, sid) == ("observing", 0)
    # 同一步同一错误只报一次：之后 duplicate_report=true
    assert e2["duplicate_report"] is True
    assert stub.ui_audit("visual_whitelist"), "白名单命中要写日志/审计"


@pytest.mark.parametrize("sel,code", [("wl_pattern", "PATTERN_UNSUPPORTED"), ("wl_readonly", "READ_ONLY"), ("wl_bg", "BACKGROUND_UNSUPPORTED")])
def test_whitelist_act_errors_step_and_batch(stub, win, sel, code):
    sid, _ = start(stub, win, f"R2 白名单 {code}")
    e = step(stub, sid, ok=False, action="invoke", selector=sel, expected="element_visible")
    assert e["code"] == code and e["whitelist"] is True and e["suggestion"] and state_of(stub, sid) == ("observing", 0), e
    # batch：第 2 步命中，不计重试，立即返回 suggestion / resume_from_step，会话仍可继续
    steps = [{"action": "scroll_into_view", "selector": "ok1"}, {"action": "invoke", "selector": sel, "expected": "element_visible"}]
    e = batch(stub, sid, steps, ok=False)
    assert e["code"] == code and e["failed_at"] == 2 and e["resume_from_step"] == 2 and e["suggestion"], e
    assert state_of(stub, sid) == ("observing", 0)
    r = batch(stub, sid, [{"action": "scroll_into_view", "selector": "ok2"}])
    assert r["ok"], "白名单错误后无需 observe 即可继续"


def test_real_timeout_still_counts_retry(stub, win):
    sid, _ = start(stub, win, "R2 真超时仍计重试")
    e = step(stub, sid, ok=False, action="invoke", selector="rd_value", expected="value = 不会等于", timeout=0.6)
    assert e["code"] == "VERIFICATION_FAILED", e
    assert state_of(stub, sid) == ("recovering", 1)
    call(stub, "visual_observe", {"visual_session_id": sid})
    for _ in range(2):
        e = step(stub, sid, ok=False, action="invoke", selector="rd_value", expected="value = 不会等于", timeout=0.6)
        if state_of(stub, sid)[0] == "recovering":
            call(stub, "visual_observe", {"visual_session_id": sid})
    assert e["code"] == "RETRY_EXHAUSTED" and state_of(stub, sid)[0] == "waiting_user"


def test_real_helper_read_unsupported_on_button_fast(real, win):
    sid, _ = start(real, win, "R2 真 Helper 读不了")
    e = step(real, sid, ok=False, action="scroll_into_view", selector="id=1002", expected="value = x", timeout=10)
    assert e["code"] in ("PATTERN_UNSUPPORTED", "READ_UNSUPPORTED") and e.get("suggestion"), e
    assert e["timing_ledger"]["wall_ms"] < 300, e["timing_ledger"]
    assert state_of(real, sid)[1] == 0, "白名单错误不计重试"


# ================= 预热（F5）/ timing_ledger（F10）/ fallback（F12）/ acted_via（F11） =================
def test_warm_ledger_and_jsonl(stub, win):
    sid, r = start(stub, win, "R2 预热与账本")
    assert r["helper_warmed"] is True and isinstance(r["helper_warm_ms"], int)
    led = r["timing_ledger"]
    assert {"wall_ms", "server_ms", "since_prev_call_ms", "tool", "visual_session_id", "ts_start", "ts_end"} <= set(led) and led["tool"] == "visual_start"
    o = call(stub, "visual_observe", {"visual_session_id": sid})
    s = step(stub, sid, action="invoke", selector="ok", expected="element_visible")
    b = batch(stub, sid, [{"action": "scroll_into_view", "selector": "ok"}])
    st = call(stub, "visual_status", {"visual_session_id": sid})
    fin = call(stub, "visual_finish", {"visual_session_id": sid, "outcome": "completed", "evidence": "ledger"})
    leds = [x["timing_ledger"] for x in (o, s, b, st, fin)]
    assert [x["tool"] for x in leds] == ["visual_observe", "visual_step", "visual_batch", "visual_status", "visual_finish"]
    assert all(x["since_prev_call_ms"] is not None and x["wall_ms"] >= 0 and x["ts_end"] >= x["ts_start"] for x in leds)
    jl = Path(r["output_dir"]) / "timing_ledger.jsonl"
    rows = [json.loads(t) for t in jl.read_text(encoding="utf-8").splitlines()]
    assert [x["tool"] for x in rows][-5:] == ["visual_observe", "visual_step", "visual_batch", "visual_status", "visual_finish"] and len(rows) == 6
    e = call(stub, "visual_step", {"visual_session_id": sid, "action": "invoke", "selector": "ok"}, ok=False)       # 终态会话报错也带账本
    assert e["timing_ledger"]["tool"] == "visual_step"


def test_fallback_defined_but_ignored(stub, win):
    sid, _ = start(stub, win, "R2 fallback")
    r = step(stub, sid, action="scroll_into_view", selector="ok", fallback=[{"action": "invoke", "selector": "x"}])
    assert r["fallback_ignored"] is True
    b = batch(stub, sid, [{"action": "scroll_into_view", "selector": "ok", "fallback": [{"action": "invoke", "selector": "x"}]}])
    assert b["fallback_ignored"] is True and b["completed"][0]["fallback_ignored"] is True
    assert "fallback_ignored" not in batch(stub, sid, [{"action": "scroll_into_view", "selector": "ok"}])


def test_acted_via_stub_and_real(stub, real, win):
    sid, _ = start(stub, win, "R2 acted_via stub")
    r = step(stub, sid, action="invoke", selector="legacy", expected="element_visible")
    assert r["acted_via"] == "legacy_default_action"
    b = batch(stub, sid, [{"action": "invoke", "selector": "legacy", "expected": "element_visible"}])
    assert b["completed"][0]["acted_via"] in ("legacy_default_action", "stub")
    sid2, _ = start(real, win, "R2 acted_via real")
    r = step(real, sid2, action="set_value", selector="id=1001", value="v", expected="value = v")
    assert r["acted_via"] in ("wm_settext", "value_pattern") and r["result"]["method"] in ("native_message", "uia"), r
    r = step(real, sid2, action="invoke", selector="id=1002", expected="element_visible")
    assert r["acted_via"] in ("wm_command_click", "invoke_pattern"), r


# ================= 限额（F9） =================
def test_limits_defaults_and_config(stub, win):
    sid, _ = start(stub, win, "R2 限额")
    ro = lambda n: [{"action": "scroll_into_view", "selector": f"ok{k}"} for k in range(n)]
    assert batch(stub, sid, ro(11))["steps_completed"] == 11                      # 旧上限 10，现在只读批可到 30
    assert batch(stub, sid, ro(30))["steps_completed"] == 30
    e = batch(stub, sid, ro(31), ok=False)
    assert e["code"] == "BAD_ARGUMENT" and e["limit_key"] == "visual.batch_max_steps_readonly" and "visual.batch_max_steps_readonly" in e["message"]
    se = lambda n: [{"action": "invoke", "selector": f"ok{k}", "expected": "element_visible"} for k in range(n)]
    assert batch(stub, sid, se(20))["steps_completed"] == 20
    e = batch(stub, sid, se(21), ok=False)
    assert e["code"] == "BAD_ARGUMENT" and e["limit_key"] == "visual.batch_max_steps_side_effect"
    e = batch(stub, sid, ro(25) + se(1) , ok=False)                               # 含副作用步骤的批上限 20
    assert e["code"] == "BAD_ARGUMENT" and e["limit_key"] == "visual.batch_max_steps_side_effect"
    setting(stub, "visual.batch_max_steps_readonly", "5")
    setting(stub, "visual.batch_max_steps_side_effect", "3", wait=0.2)
    try:
        assert batch(stub, sid, ro(5))["steps_completed"] == 5
        e = batch(stub, sid, ro(6), ok=False)
        assert e["code"] == "BAD_ARGUMENT" and e["limit"] == 5
        assert batch(stub, sid, se(3))["steps_completed"] == 3
        e = batch(stub, sid, se(4), ok=False)
        assert e["code"] == "BAD_ARGUMENT" and e["limit"] == 3
    finally:
        setting(stub, "visual.batch_max_steps_readonly", "30")
        setting(stub, "visual.batch_max_steps_side_effect", "20", wait=0.2)
    keys = json.loads((Z.RESOURCES / "zero_schema.json").read_text(encoding="utf-8"))
    flat = json.dumps(keys)
    assert '"visual.batch_max_steps_readonly": "30"' in flat and '"visual.batch_max_steps_side_effect": "20"' in flat


# ================= observe（F8） =================
def test_observe_modes_real(real, win):
    sid, _ = start(real, win, "R2 observe")
    call(real, "visual_observe", {"visual_session_id": sid})
    r = batch(real, sid, [{"action": "set_value", "selector": "id=1001", "value": "diffA", "expected": "value = diffA"}])
    ob = r["observe"]
    assert ob["mode"] == "diff" and len(ob["nodes"]) <= 40 and r["capture"]["freshness"] == "not_requested", ob
    assert any(n.get("id") == "1001" for n in ob["nodes"]) and r["after_state"] is not None, "diff 带变化节点，并与 after_state 并存"
    assert call(real, "visual_batch", {"visual_session_id": sid, "observe": "none",
                                       "steps": [{"action": "set_value", "selector": "id=1001", "value": "n", "expected": "value = n"}]})["observe"] is None
    full = call(real, "visual_batch", {"visual_session_id": sid, "observe": "full",
                                       "steps": [{"action": "set_value", "selector": "id=1001", "value": "f", "expected": "value = f"}]})["observe"]
    assert full["mode"] == "full" and full["nodes"] and len(full["nodes"]) <= 80
    e = batch(real, sid, [{"action": "set_value", "selector": "id=1001", "value": "bad", "expected": "value = 不可能", "timeout": 0.5}], ok=False)
    assert e["code"] == "VERIFICATION_FAILED" and 0 < len(e["error_subtree"]) <= 40 and e.get("after_state") is not None, e
    assert call(real, "visual_batch", {"visual_session_id": sid, "observe": "bogus", "steps": []}, ok=False)["code"] == "BAD_ARGUMENT"


# ================= launch（F6）：规则 / 审计 / 脱离作业树 / 生命周期（BR-12 / BR-13 / BR-24） =================
def fg() -> int:
    return int(u32.GetForegroundWindow() or 0)


def launch_session(inst, goal, hdr=HDR, **kw):
    r = call(inst, "visual_start", dict({"goal": goal, "launch": {"command": NOTEPAD}}, **kw), hdr)
    return r["visual_session_id"], r


def test_launch_not_allowed_cases(stub, win):
    sid, _ = start(stub, win, "R2 launch 禁止清单")
    zero_exe = stub.zero_exe if stub.zero_exe.lower().endswith("zero.exe") else r"C:\Program Files\ZERO\ZERO.exe"
    bad = ["lsass", "lsass.exe", r"C:\Windows\System32\lsass.exe", "winlogon", "csrss.exe", "services", "smss", "wininit",
           "zero.exe", "ZERO", zero_exe, "foo.exe", r".\notepad.exe", r"..\x\evil.exe", "cmd", "powershell"]
    for c in bad:
        e = call(stub, "visual_start", {"goal": "x", "launch": {"command": c}}, ok=False)
        assert e["code"] == "LAUNCH_NOT_ALLOWED", (c, e)
        e = batch(stub, sid, [{"action": "launch", "command": c}], ok=False)
        assert e["code"] == "LAUNCH_NOT_ALLOWED", (c, e)
    e = call(stub, "visual_start", {"goal": "x", "launch": {"command": "notepad.exe", "args": ["--uia-helper"]}}, ok=False)
    assert e["code"] == "LAUNCH_NOT_ALLOWED"
    assert state_of(stub, sid)[1] == 0, "被拒绝的 launch 不计重试"
    rows = stub.ui_audit("visual_launch")
    assert len([x for x in rows if not x["ok"]]) >= len(bad), "禁止清单命中要记审计"


def test_launch_absolute_path_audit_survive_and_cancel(stub):
    p0 = []
    try:
        before = fg()
        t0 = time.time()
        sid, r = launch_session(stub, "R2 launch 绝对路径")
        p0 += [r["launch"]["launched_pid"], r["launch"]["pid"]]
        L = r["launch"]
        assert L["detached"] is True and L["session_owned"] is True and L["pid"] and L["hwnd"] and L["process"].lower() == "notepad.exe", L
        assert r["launched"][0]["pid"] == L["pid"] and r["launched"][0]["running"] is True, "会话状态带 pid / launched 列表"
        assert pid_alive(L["pid"])
        assert fg() != L["hwnd"] or before == L["hwnd"], "launch 不能抢前台"
        audit = [x for x in stub.ui_audit("visual_launch", since=t0) if x["ok"]]
        assert audit and NOTEPAD.lower() in audit[0]["detail"].lower() and f"pid={L['launched_pid']}" in audit[0]["detail"], audit
        # 不经 run_command 作业树：之后再跑 run_command（它结束时会清理自己启动的子进程），launch 的进程仍在
        rc = stub.call("run_command", {"command": "echo r2"}, headers=HDR)
        assert pid_alive(L["pid"]), "run_command 结束清理不应波及 launch 的进程"
        # 正常完成：保留窗口（BR-13）
        call(stub, "visual_observe", {"visual_session_id": sid})
        call(stub, "visual_finish", {"visual_session_id": sid, "outcome": "completed", "evidence": "launch"})
        assert pid_alive(L["pid"]), "完成后保留窗口"
        kill_pids(*p0)
        # 取消：结束 launch 起来的进程
        sid2, r2 = launch_session(stub, "R2 launch 取消")
        p1 = r2["launch"]["pid"]
        p0.append(p1)
        c = call(stub, "visual_cancel", {"visual_session_id": sid2})
        end = time.time() + 5
        while pid_alive(p1) and time.time() < end:
            time.sleep(0.1)
        assert not pid_alive(p1) and c.get("terminated_launched"), c
    finally:
        kill_pids(*p0)


def test_launch_failure_keeps_window_and_emergency_stop_terminates(stub):
    pids = []
    try:
        sid, r = launch_session(stub, "R2 失败保留窗口")
        pids.append(r["launch"]["pid"])
        e = step(stub, sid, ok=False, action="invoke", selector="never", expected="element_visible", timeout=0.5)
        assert e["code"] in ("VERIFICATION_FAILED", "RETRY_EXHAUSTED"), e
        assert pid_alive(r["launch"]["pid"]), "失败时保留窗口"
        call(stub, "visual_cancel", {"visual_session_id": sid})
        kill_pids(*pids)
        sid, r = launch_session(stub, "R2 紧急停止")
        pids.append(r["launch"]["pid"])
        setting(stub, "ui.stop", "1", wait=0.2)
        end = time.time() + 20
        while pid_alive(r["launch"]["pid"]) and time.time() < end:
            time.sleep(0.3)
        assert not pid_alive(r["launch"]["pid"]), "紧急停止应结束本会话 launch 的进程"
    finally:
        setting(stub, "ui.stop", "0", wait=0.2)
        kill_pids(*pids)


def test_close_launched_owner_rules(stub, win):
    pids = []
    try:
        sid, r = launch_session(stub, "R2 close_launched")
        pids.append(r["launch"]["pid"])
        other, _ = start(stub, win, "R2 另一个会话")
        e = batch(stub, other, [{"action": "close_launched", "pid": r["launch"]["pid"]}], ok=False)
        assert e["code"] == "LAUNCH_PID_NOT_OWNED" and pid_alive(r["launch"]["pid"]), e
        e = batch(stub, sid, [{"action": "close_launched", "pid": os.getpid()}], ok=False)
        assert e["code"] == "LAUNCH_PID_NOT_OWNED"
        e = batch(stub, sid, [{"action": "close_launched", "pid": r["launch"]["pid"]}, {"action": "scroll_into_view", "selector": "ok"}], ok=False)
        assert e["code"] == "IRREVERSIBLE_NOT_LAST" and pid_alive(r["launch"]["pid"])
        b = batch(stub, sid, [{"action": "close_launched", "pid": r["launch"]["pid"]}])
        assert b["completed"][0]["result"]["closed"] is True and b["completed"][0]["acted_via"] == "wm_close", b
        end = time.time() + 5
        while pid_alive(r["launch"]["pid"]) and time.time() < end:
            time.sleep(0.1)
        assert not pid_alive(r["launch"]["pid"])
    finally:
        kill_pids(*pids)


def test_launch_relative_step_inside_session(stub, win):
    sid, _ = start(stub, win, "R2 launch 作为步骤")
    pids = []
    try:
        b = batch(stub, sid, [{"action": "launch", "command": "notepad.exe", "expected": "title ~= "}])
        res = b["completed"][0]["result"]
        pids.append(res["pid"])
        assert res["detached"] is True and res["session_owned"] is True and pid_alive(res["pid"])
        st = call(stub, "visual_status", {"visual_session_id": sid})
        lst = st.get("launched") or (st.get("session") or {}).get("launched")
        assert lst and any(x["pid"] == res["pid"] for x in lst), st
    finally:
        kill_pids(*pids)


# ================= save_text（F7） =================
def test_save_text_rules(stub, win):
    sid, r = start(stub, win, "R2 save_text")
    out_dir = Path(r["output_dir"])
    b = batch(stub, sid, [{"action": "save_text", "selector": "rd_crlf"}])
    res = b["completed"][0]["result"]
    f = Path(res["path"])
    assert f.parent == out_dir and f.read_bytes() == b"a\r\nb" and res["bytes_written"] == 4 and res["char_length"] == 4
    assert res["read_via"] == "wm_gettext" and res["verified"] is True
    tgt = str(out_dir / "named.txt")
    assert batch(stub, sid, [{"action": "save_as", "selector": "rd_wm", "path": tgt}])["ok"]
    e = batch(stub, sid, [{"action": "save_as", "selector": "rd_wm", "path": tgt}], ok=False)
    assert e["code"] == "FILE_EXISTS" and Path(tgt).read_text(encoding="utf-8") == "WM"
    assert batch(stub, sid, [{"action": "save_as", "selector": "rd_value", "path": tgt, "overwrite": True}])["ok"]
    assert Path(tgt).read_text(encoding="utf-8") == "VAL"
    assert batch(stub, sid, [{"action": "save_as", "selector": "rd_crlf", "path": str(out_dir / "lf.txt"), "newline": "lf"}])["ok"]
    assert (out_dir / "lf.txt").read_bytes() == b"a\nb"
    # 允许的自定义目录（策略 visual.save_roots）
    ok_path = str(stub.save_root / "custom.txt")
    assert batch(stub, sid, [{"action": "save_as", "selector": "rd_wm", "path": ok_path, "overwrite": True}])["ok"]
    # 路径限制：生产/本地 ZERO 数据、Windows、实例数据目录、仓库源码、.. 逃逸
    la = os.environ.get("LOCALAPPDATA", r"C:\Users\x\AppData\Local")
    repo_file = str(Path(__file__).resolve().parents[2] / "src" / "x.txt")
    for bad in [la + r"\ZERO\x.txt", r"C:\Windows\x.txt", str(out_dir.parents[2] / "x.txt"), str(out_dir.parents[2] / "system" / "x.txt"), repo_file, str(out_dir / ".." / ".." / "escape.txt"),
                r"C:\Users\Public\x.txt"]:
        e = call(stub, "visual_batch", {"visual_session_id": sid, "steps": [{"action": "save_as", "selector": "rd_wm", "path": bad}]}, ok=False)
        assert e["code"] == "PATH_NOT_ALLOWED", (bad, e)
    # 不可逆 / 写文件动作必须在最后
    e = batch(stub, sid, [{"action": "save_text", "selector": "rd_wm"}, {"action": "scroll_into_view", "selector": "ok"}], ok=False)
    assert e["code"] == "IRREVERSIBLE_NOT_LAST"
    # 读不出内容 / 超长
    assert batch(stub, sid, [{"action": "save_text", "selector": "rd_none"}], ok=False)["code"] == "READ_UNSUPPORTED"
    assert batch(stub, sid, [{"action": "save_text", "selector": "rd_long"}], ok=False)["code"] == "READ_TRUNCATED"
    # visual_step 单步也可用
    call(stub, "visual_observe", {"visual_session_id": sid})
    s = step(stub, sid, action="save_text", selector="rd_value")
    assert Path(s["result"]["path"]).read_text(encoding="utf-8") == "VAL" and s["acted_via"] == "server_file_write"


def test_save_text_output_dir_param(stub, win):
    d = stub.save_root / "sess_dir"
    sid, r = start(stub, win, "R2 output_dir", output_dir=str(d))
    assert r["output_dir"] == str(d.resolve())
    res = batch(stub, sid, [{"action": "save_text", "selector": "rd_value"}])["completed"][0]["result"]
    assert Path(res["path"]).parent == d.resolve()
    e = call(stub, "visual_start", {"goal": "x", "hwnd": win.hwnd, "pid": win.pid, "output_dir": r"C:\Windows\Temp\zz"}, ok=False)
    assert e["code"] == "PATH_NOT_ALLOWED"
