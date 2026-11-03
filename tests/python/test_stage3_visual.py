"""阶段 3：视觉任务会话 T017–T021（真实 UIA Helper + 离屏不激活的 Win32 测试窗口；网页用无头浏览器 + 本地页面）"""
import json
import time

import pytest
import zvfix_env as Z
from s2util import Site
from s3util import B, FixtureWindow, events, observe, real_helper, session_row, v, wait_state

REQ = ("reason", "trigger", "source", "actor")


@pytest.fixture(scope="module")
def vinst():
    i = Z.Isolated("stage3_visual", zero_exe=real_helper()).start()
    yield i
    i.stop()


@pytest.fixture()
def win():
    w = FixtureWindow()
    yield w
    w.close()


def _assert_events_complete(evs):
    assert evs, "没有事件"
    assert [e["seq"] for e in evs] == list(range(1, len(evs) + 1)), "seq 必须连续"
    assert all(evs[k]["ts"] <= evs[k + 1]["ts"] for k in range(len(evs) - 1)), "时间线必须单调"
    for e in evs:
        for k in REQ:
            assert (e[k] or "").strip(), f"事件 {e['seq']} {e['event']} 缺少 {k}"


# ---------------- T017 ----------------
def test_t017_start_binds_target(vinst, win):
    s = v(vinst, "visual_start", {"goal": "T017 绑定目标", "hwnd": win.hwnd, "pid": win.pid})
    sid = s["visual_session_id"]
    assert len(sid) == 32 and s["state"] == "observing" and s["kind"] == "desktop_uia"
    tg = s["target"]
    assert tg["hwnd"] == win.hwnd and tg["pid"] == win.pid and tg["title"] == "ZVFIX 视觉测试窗口" and tg["class"] == "ZvfixVisualFixture"
    assert s["owner_identified"] is True
    s2 = v(vinst, "visual_start", {"goal": "T017 第二个", "target_hint": "ZVFIX 视觉测试窗口"})
    assert s2["visual_session_id"] != sid and s2["target"]["hwnd"] == win.hwnd
    # 错误 PID → WINDOW_CHANGED；其他聊天不能读
    assert v(vinst, "visual_start", {"goal": "x", "hwnd": win.hwnd, "pid": win.pid + 1}, ok=False)["code"] == "WINDOW_CHANGED"
    assert v(vinst, "visual_status", {"visual_session_id": sid}, hdr=B, ok=False)["code"] == "VISUAL_SESSION_FORBIDDEN"
    # 未加入观测范围的进程不可访问
    G = vinst.gov_write
    G("INSERT INTO settings(key, value, updated) VALUES('ui.observe_mode.full','selected',0) ON CONFLICT(key) DO UPDATE SET value=excluded.value")
    G("INSERT INTO settings(key, value, updated) VALUES('ui.allowed_processes.full','notepad.exe',0) ON CONFLICT(key) DO UPDATE SET value=excluded.value")
    time.sleep(2.5)                             # 策略缓存 2 秒
    try:
        e = v(vinst, "visual_start", {"goal": "未授权", "hwnd": win.hwnd}, ok=False)
        assert e["code"] == "NOT_OBSERVED"
        e2 = v(vinst, "visual_observe", {"visual_session_id": sid}, ok=False)
        assert e2["code"] == "NOT_OBSERVED"
    finally:
        G("UPDATE settings SET value='all' WHERE key='ui.observe_mode.full'")
        time.sleep(2.5)
    rows = vinst.gov("SELECT id, kind, state, target_json FROM visual_sessions WHERE id IN (?,?)", (sid, s2["visual_session_id"]))
    assert len(rows) == 2
    for r in (sid, s2["visual_session_id"]):
        v(vinst, "visual_cancel", {"visual_session_id": r, "reason": "T017 结束"})
    Z.save_artifact("t017_start.json", {"start": s, "second": s2["visual_session_id"], "not_observed": e, "db": rows})


# ---------------- T018 ----------------
def test_t018_observe_step_verify_finish(vinst, win):
    s = v(vinst, "visual_start", {"goal": "T018 输入并点击确定", "hwnd": win.hwnd, "pid": win.pid})
    sid = s["visual_session_id"]
    o, png = observe(vinst, sid)
    assert o["source"] == "uia" and o["node_count"] > 0 and o["session"]["state"] == "observing"
    assert png and png[:8] == b"\x89PNG\r\n\x1a\n" and o["capture"]["freshness"] == "trusted"
    Z.save_artifact("t018_observe.png", png)
    wrev = o["window_revision"]
    st1 = v(vinst, "visual_step", {"visual_session_id": sid, "action": "set_value", "selector": "id=1001", "value": "北京",
                                   "expected": "value = 北京", "window_revision": wrev, "step_id": "t018-1"})
    assert st1["verified"] is True and st1["verification"]["passed"] is True
    st2 = v(vinst, "visual_step", {"visual_session_id": sid, "action": "invoke", "selector": "id=1002", "expected": "text = 已点击 1",
                                   "expected_selector": "id=1003", "window_revision": wrev, "step_id": "t018-2"})
    assert st2["verified"] is True
    assert win.cmd("info")["clicks"] == 1
    f = v(vinst, "visual_finish", {"visual_session_id": sid, "outcome": "completed", "summary": "输入北京并点击确定",
                                   "evidence": f"observation {o['observation_id']}"})
    assert f["state"] == "completed"
    evs = events(vinst, sid)
    _assert_events_complete(evs)
    names = [e["event"] for e in evs]
    seq = [x for x in names if x in ("created", "observed", "step_started", "step_verified", "finished") or x.startswith("state")]
    assert names[0] == "created"
    trans = [(e["from_state"], e["to_state"]) for e in evs if e["from_state"] != e["to_state"]]
    assert ("observing", "acting") in trans and ("verifying", "observing") in trans and trans[-1][1] == "completed"
    obs = vinst.gov("SELECT id, source, freshness, capture_file, sha256 FROM visual_observations WHERE session_id=?", (sid,))
    assert obs and obs[0]["capture_file"] and obs[0]["sha256"]
    row = session_row(vinst, sid)
    ev = json.loads(row["evidence_json"])
    assert [x.get("step_id") for x in ev[:2]] == ["t018-1", "t018-2"] and ev[-1]["assert"] == "finish_evidence"
    assert row["outcome"] == "completed"
    Z.save_artifact("t018_timeline.json", {"events": evs, "observations": obs, "evidence": ev, "names": names, "seq": seq})


# ---------------- T019 ----------------
def test_t019_dispatched_but_not_verified(vinst, win):
    s = v(vinst, "visual_start", {"goal": "T019 后置条件失败", "hwnd": win.hwnd, "pid": win.pid})
    sid = s["visual_session_id"]
    o, _ = observe(vinst, sid, "status,tree")
    e = v(vinst, "visual_step", {"visual_session_id": sid, "action": "invoke", "selector": "id=1002", "expected": "text = 已点击 99",
                                 "expected_selector": "id=1003", "timeout": 1.5, "window_revision": o["window_revision"]}, ok=False)
    assert e["code"] == "VERIFICATION_FAILED" and e["dispatched"] is True and e["verified"] is False and e["state"] == "recovering"
    assert win.cmd("info")["clicks"] >= 1, "动作确实已投递"
    # 不能被标记为完成
    f = v(vinst, "visual_finish", {"visual_session_id": sid, "outcome": "completed"}, ok=False)
    assert f["code"] == "VERIFICATION_REQUIRED", f
    # 恢复中直接 step 被拒绝（不自动重放有副作用的动作）
    r = v(vinst, "visual_step", {"visual_session_id": sid, "action": "invoke", "selector": "id=1002"}, ok=False)
    assert r["code"] == "OBSERVE_REQUIRED"
    row = session_row(vinst, sid)
    assert row["state"] == "recovering" and row["outcome"] in (None, "") and row["last_error_code"] == "VERIFICATION_FAILED"
    v(vinst, "visual_finish", {"visual_session_id": sid, "outcome": "failed", "summary": "T019 预期失败"})
    assert session_row(vinst, sid)["state"] == "failed"
    _assert_events_complete(events(vinst, sid))
    Z.save_artifact("t019_verification_failed.json", {"step_error": e, "finish_error": f, "row_state": row["state"]})


# ---------------- T020 ----------------
def test_t020_heartbeat_timeout_vs_task_lease(vinst, win):
    t = v(vinst, "task_create", {"title": "T020 视觉验收任务", "kind": "manual_plan"})
    s = v(vinst, "visual_start", {"goal": "T020 心跳超时", "hwnd": win.hwnd, "pid": win.pid, "task_id": t["task_id"]})
    sid = s["visual_session_id"]
    hb = v(vinst, "visual_heartbeat", {"visual_session_id": sid, "phase": "思考中"})
    hb2 = v(vinst, "visual_heartbeat", {"visual_session_id": sid})
    assert hb2.get("throttled") is True, "5 秒内重复心跳应被合并"
    old = time.time() - 200
    vinst.gov_write("UPDATE visual_sessions SET heartbeat_at=?, activity_at=?, created_at=? WHERE id=?", (old, old, old, sid))
    row = wait_state(vinst, sid, ("suspected_disconnected",), 15)
    assert row["state"] == "suspected_disconnected" and row["last_error_code"] == "HEARTBEAT_TIMEOUT"
    task = vinst.gov("SELECT state, lease_until FROM governance_tasks WHERE id=?", (t["task_id"],))[0]
    assert task["lease_until"] and task["lease_until"] > time.time(), "治理任务租约仍然有效"
    st = v(vinst, "visual_status", {"visual_session_id": sid})
    assert st["state"] == "suspected_disconnected" and st["freshness"]["label"] == "stale" and st["state"] != "completed"
    # 持有会话 ID 的客户端重新接入：observe → recovering → observing
    o, _ = observe(vinst, sid, "status")
    assert o["session"]["state"] == "observing"
    v(vinst, "visual_cancel", {"visual_session_id": sid, "reason": "T020 结束"})
    # 网页会话关闭 → BROWSER_LOST（疑似失联），不是完成
    site = Site()
    try:
        b = v(vinst, "browser_open", {"url": site.url("?t020=1")})
        s2 = v(vinst, "visual_start", {"goal": "T020 网页", "browser_session": b["browser_session"]})
        sid2 = s2["visual_session_id"]
        assert s2["kind"] == "browser_cdp"
        v(vinst, "browser_close", {"browser_session": b["browser_session"]})
        row2 = wait_state(vinst, sid2, ("suspected_disconnected",), 15)
        assert row2["state"] == "suspected_disconnected" and row2["last_error_code"] == "BROWSER_LOST"
        v(vinst, "visual_cancel", {"visual_session_id": sid2, "reason": "T020 结束"})
    finally:
        site.close()
    _assert_events_complete(events(vinst, sid))
    _assert_events_complete(events(vinst, sid2))
    Z.save_artifact("t020_disconnect.json", {"heartbeat": hb, "throttled": hb2, "row": {k: row[k] for k in ("state", "last_error_code")},
                                             "task_lease_left_s": task["lease_until"] - time.time(), "status_freshness": st["freshness"],
                                             "browser_row": {k: row2[k] for k in ("state", "last_error_code")},
                                             "events": events(vinst, sid) + events(vinst, sid2)})


# ---------------- T021 ----------------
def test_t021_restart_recovers_state_no_replay(win):
    i = Z.Isolated("stage3_t021", zero_exe=real_helper()).start()
    try:
        done = v(i, "visual_start", {"goal": "T021 已完成", "hwnd": win.hwnd, "pid": win.pid})["visual_session_id"]
        o, _ = observe(i, done, "status,tree")
        v(i, "visual_step", {"visual_session_id": done, "action": "set_value", "selector": "id=1001", "value": "T021",
                             "expected": "value = T021", "window_revision": o["window_revision"]})
        v(i, "visual_finish", {"visual_session_id": done, "outcome": "completed", "summary": "T021"})
        live = v(i, "visual_start", {"goal": "T021 进行中", "hwnd": win.hwnd, "pid": win.pid})["visual_session_id"]
        o, _ = observe(i, live, "status,tree")
        v(i, "visual_step", {"visual_session_id": live, "action": "invoke", "selector": "id=1002", "step_id": "t021-click",
                             "window_revision": o["window_revision"]})
        clicks = win.cmd("info")["clicks"]
        paused = v(i, "visual_start", {"goal": "T021 已暂停", "hwnd": win.hwnd, "pid": win.pid})["visual_session_id"]
        v(i, "visual_pause", {"visual_session_id": paused, "reason": "等用户"})
        before = {sid: (session_row(i, sid)["state"], len(events(i, sid))) for sid in (done, live, paused)}
        i.relaunch()
        assert i.cleanup.get("stop") == "graceful"
        after = {sid: session_row(i, sid)["state"] for sid in (done, live, paused)}
        assert after[done] == "completed" and after[paused] == "paused"
        assert after[live] == "suspected_disconnected"
        evl = events(i, live)
        assert evl[-1]["trigger"] == "service_start" and "SERVICE_RESTART" in evl[-1]["reason"]
        assert len(events(i, done)) == before[done][1], "终态会话的事件不变"
        # 重启后同一 step_id 不会重新执行；新动作要求先观察
        d = v(i, "visual_step", {"visual_session_id": live, "action": "invoke", "selector": "id=1002", "step_id": "t021-click"})
        assert d["duplicate"] is True and d["replayed"] is False
        assert v(i, "visual_step", {"visual_session_id": live, "action": "invoke", "selector": "id=1002"}, ok=False)["code"] == "OBSERVE_REQUIRED"
        assert win.cmd("info")["clicks"] == clicks, "重启后没有任何动作被重放"
        o2, _ = observe(i, live, "status")
        assert o2["session"]["state"] == "observing"
        chk = i.gov("PRAGMA integrity_check")
        assert chk[0]["integrity_check"] == "ok"
        for sid in (live, paused):
            v(i, "visual_cancel", {"visual_session_id": sid, "reason": "T021 结束"})
        Z.save_artifact("t021_restart.json", {"before": before, "after": after, "live_events": evl, "duplicate": d, "integrity": chk})
    finally:
        i.stop()
