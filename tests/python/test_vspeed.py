"""视觉工作台提速（feature/vision-speed）验收测试：AC-1、AC-7～AC-12、AC-14、AC-15、AC-19、AC-26、AC-27，及 S1/S2 两组限速冒烟。

真实 UIA Helper（隔离构建的 ZERO.exe）+ 离屏、不激活的 Win32 测试窗口；AC-10 用假 Helper 模拟卡死。
所有实例都是隔离实例（端口 18766 起，数据在 %TEMP%），不读 %LOCALAPPDATA%\\ZERO。
"""
import json
import threading
import time

import pytest
import zvfix_env as Z
from conftest import stub_helper_cmd
from s3util import FixtureWindow, real_helper, session_row, v

HDR = {"X-ZERO-Conversation-Id": "zvfix-vspeed-A"}
FIELDS = ("total", "precheck", "rate_check", "policy_read", "db_read", "db_write", "lock", "helper_roundtrip", "helper_internal",
          "tree", "capture", "encode", "save_file", "verify", "wait", "after_state", "serialize")
INFO_ONLY = ("total", "helper_internal")


def call(inst, tool, args, hdr=HDR, ok=True):
    return v(inst, tool, args, hdr=hdr, ok=ok)


def setting(inst, key, value, wait=2.5):
    inst.gov_write("INSERT INTO settings(key, value, updated) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated=excluded.updated",
                   (key, value, time.time()))
    time.sleep(wait)                                 # 策略缓存 2 秒


@pytest.fixture(scope="module")
def vs():
    i = Z.Isolated("vspeed", zero_exe=real_helper(), policy={"visual.max_retries": "5"}).start()
    yield i
    i.stop()


@pytest.fixture()
def win():
    w = FixtureWindow()
    yield w
    w.close()


def start(inst, w, goal, hdr=HDR):
    sid = call(inst, "visual_start", {"goal": goal, "hwnd": w.hwnd, "pid": w.pid}, hdr)["visual_session_id"]
    o = call(inst, "visual_observe", {"visual_session_id": sid}, hdr)
    return sid, o


def value_of(inst, sid, hdr=HDR, aid="1001"):
    o = call(inst, "visual_observe", {"visual_session_id": sid}, hdr)
    n = next((n for n in o["nodes"] if n.get("id") == aid), {})
    return n.get("value", ""), o


def stage_sum(tm):
    return sum(tm[k] for k in FIELDS if k not in INFO_ONLY) + int(tm.get("action") or 0)


# ---------------- AC-1：timings_ms ----------------
def test_ac1_timings_fields_and_audit(vs, win):
    sid, o = start(vs, win, "AC-1 计时")
    samples = [o["timings_ms"]]
    for k in range(9):
        r = call(vs, "visual_step", {"visual_session_id": sid, "action": "set_value", "selector": "id=1001", "value": f"v{k}",
                                     "expected": f"value = v{k}", "window_revision": o["window_revision"]})
        tm = r["timings_ms"]
        samples.append(tm)
        ev = vs.gov("SELECT detail_json FROM visual_events WHERE session_id=? AND detail_json LIKE ? ORDER BY seq DESC LIMIT 1",
                    (sid, f'%{r["step_id"]}%'))
        assert ev and json.loads(ev[0]["detail_json"])["timings_ms"] == tm, "审计 detail_json 中的计时应与返回值相同"
        o2 = call(vs, "visual_observe", {"visual_session_id": sid})
        samples.append(o2["timings_ms"])
        row = vs.gov("SELECT detail_json FROM visual_observations WHERE id=?", (o2["observation_id"],))
        assert json.loads(row[0]["detail_json"])["timings_ms"] == o2["timings_ms"]
    assert len(samples) >= 19
    bad = []
    for tm in samples:
        assert all(k in tm for k in FIELDS) and set(tm["counters"]) >= {"db_write_tx", "db_read", "helper_calls", "payload_bytes", "image_bytes"}
        diff = abs(stage_sum(tm) - tm["total"])
        if diff > max(0.10 * tm["total"], 2):
            bad.append((tm["total"], stage_sum(tm)))
    Z.save_artifact("vspeed_ac1_timings.json", samples)
    assert not bad, f"各阶段之和与 total 相差超过 10%：{bad}"
    # AC-18：单步成功路径写事务 ≤2
    assert max(t["counters"]["db_write_tx"] for t in samples[1::2]) <= 2


# ---------------- AC-14 / AC-15 / AC-12：observe 默认值、精简树、差分、兼容 ----------------
def test_ac14_ac15_compact_tree_diff_and_autocapture(vs, win):
    r = vs.call("visual_start", {"goal": "AC-15", "hwnd": win.hwnd, "pid": win.pid}, headers=HDR)
    sid = json.loads(Z.text_of(r))["visual_session_id"]
    res = vs.call("visual_observe", {"visual_session_id": sid}, headers=HDR)
    assert not Z.images_of(res), "observe 默认不截图"
    o = json.loads(Z.text_of(res)[Z.text_of(res).index("{"):])
    assert o["tree_format"] == "compact" and o["node_count"] <= 80 and o["capture"]["freshness"] == "not_requested"
    ids = {n.get("id") for n in o["nodes"]}
    assert {"1001", "1002", "1003", "1004"} <= ids or {"1001", "1002", "1004"} <= ids, ids
    call(vs, "visual_step", {"visual_session_id": sid, "action": "set_value", "selector": "id=1001", "value": "差分", "expected": "value = 差分",
                             "window_revision": o["window_revision"]})
    d = call(vs, "visual_observe", {"visual_session_id": sid, "diff_since": o["observation_id"]})
    p1001 = next(n["path"] for n in o["nodes"] if n.get("id") == "1001")
    assert d["diff"]["fallback"] is False and p1001 in d["diff"]["changed"], d["diff"]
    assert len(d["diff"]["added"]) + len(d["diff"]["changed"]) + len(d["diff"]["removed"]) <= 2, d["diff"]
    assert all(n["path"] in d["diff"]["changed"] + d["diff"]["added"] for n in d["nodes"])
    # 验证失败 → 自动补图（capture.reason=verify_failed），下一次 observe 不再重复补
    e = call(vs, "visual_step", {"visual_session_id": sid, "action": "set_value", "selector": "id=1001", "value": "x", "expected": "value = 不可能",
                                 "timeout": 0.5, "window_revision": d["window_revision"]}, ok=False)
    assert e["code"] == "VERIFICATION_FAILED" and e["capture"]["reason"] == "verify_failed" and e["capture"]["freshness"] == "trusted", e.get("capture")
    # AC-12：显式旧默认值 → 字段是旧版超集，节点数为完整树
    res = vs.call("visual_observe", {"visual_session_id": sid, "include": "status,tree,screenshot", "tree_format": "full", "max_items": 200,
                                     "screenshot_width": 1280}, headers=HDR)
    full = json.loads(Z.text_of(res)[Z.text_of(res).index("{"):])
    assert Z.images_of(res)
    old_fields = {"ok", "observation_id", "source", "window", "window_revision", "changes", "capture", "nodes", "node_count", "truncated", "session",
                  "next_actions", "notice"}
    assert old_fields <= set(full), old_fields - set(full)
    assert {"freshness", "file", "sha256", "width", "height", "bytes", "confidence", "scale", "original_size"} <= set(full["capture"])
    assert full["tree_format"] == "full" and full["node_count"] == len(full["nodes"]) >= o["node_count"]
    assert full["capture"]["width"] <= 1280
    # AC-16：默认宽度 ≤1024、区域截图尺寸、JPEG
    res = vs.call("visual_observe", {"visual_session_id": sid, "include": "status,screenshot"}, headers=HDR)
    c = json.loads(Z.text_of(res)[Z.text_of(res).index("{"):])["capture"]
    assert c["freshness"] == "trusted" and c["width"] <= 1024
    res = vs.call("visual_observe", {"visual_session_id": sid, "include": "status,screenshot", "region": "10,10,120,60"}, headers=HDR)
    c = json.loads(Z.text_of(res)[Z.text_of(res).index("{"):])["capture"]
    assert (c["width"], c["height"]) == (120, 60), c
    res = vs.call("visual_observe", {"visual_session_id": sid, "include": "status,screenshot", "image_format": "jpeg"}, headers=HDR)
    c = json.loads(Z.text_of(res)[Z.text_of(res).index("{"):])["capture"]
    assert c["format"] == "jpeg" and c.get("quality", 85) >= 80 and Z.images_of(res)[0][:2] == b"\xff\xd8", c


# ---------------- AC-7：batch 失败即停 ----------------
def test_ac7_batch_stops_on_failure(vs, win):
    sid, o = start(vs, win, "AC-7 失败即停")
    steps = [
        {"action": "set_value", "selector": "id=1001", "value": "第一步", "expected": "value = 第一步"},
        {"action": "toggle", "selector": "id=1004", "expected": "toggle = on"},
        {"action": "invoke", "selector": "id=1002", "expected": "text = 不可能出现", "expected_selector": "id=1003", "timeout": 1},
        {"action": "set_value", "selector": "id=1001", "value": "第四步", "expected": "value = 第四步"},
        {"action": "toggle", "selector": "id=1004", "expected": "toggle = off"},
        {"action": "invoke", "selector": "id=1002", "expected": "text = 已点击 2", "expected_selector": "id=1003"},
    ]
    e = call(vs, "visual_batch", {"visual_session_id": sid, "steps": steps, "window_revision": o["window_revision"]}, ok=False)
    assert e["code"] == "VERIFICATION_FAILED" and e["failed_at"] == 3 and e["steps_completed"] == 2, e
    assert [x["index"] for x in e["not_executed"]] == [4, 5, 6]
    assert e["capture"]["reason"] == "verify_failed" and e["capture"]["freshness"] == "trusted", e["capture"]
    assert e["stopped_by"] == "failure" and e["failed"]["replayed"] is False and e["failed"]["dispatched"] is True
    info = win.cmd("info")
    assert info["clicks"] == 1, "第 3 步点了一次，第 6 步不能执行"
    call(vs, "visual_observe", {"visual_session_id": sid})      # 恢复中 → observing
    val, _ = value_of(vs, sid)
    assert val == "第一步", "第 4 步不能执行"
    assert e["timings_ms"]["counters"]["db_write_tx"] <= 2 + e["steps_total"], e["timings_ms"]


# ---------------- AC-8 / AC-9：紧急停止 1 秒内生效 ----------------
def test_ac8_ac9_emergency_stop_within_1s(win):
    flag = Z.env_root() / "vspeed_stop" / "stop.flag"
    flag.unlink(missing_ok=True)                      # 上次失败可能留下停止标志文件，先清掉
    i = Z.Isolated("vspeed_stop", zero_exe=real_helper(), extra_env={"MCP_STOP_FLAG": str(flag)}).start()
    try:
        i.gov_write("INSERT INTO settings(key, value, updated) VALUES('ui.stop','0',?) ON CONFLICT(key) DO UPDATE SET value='0', updated=excluded.updated", (time.time(),))
        time.sleep(2.5)                               # 策略缓存 2 秒
        lat = []
        for k in range(5):
            sid, o = start(i, win, f"AC-8 第 {k + 1} 次")
            steps = [{"action": "set_value", "selector": "id=1001", "value": f"s{k}", "expected": f"value = s{k}"},
                     {"action": "invoke", "selector": "id=1002", "expected": "element_visible", "expected_selector": "name=永远不会出现的控件",
                      "timeout": 10},
                     {"action": "toggle", "selector": "id=1004", "expected": "toggle = on"}]
            mark = {}

            def stopper():
                time.sleep(1.5)
                flag.parent.mkdir(parents=True, exist_ok=True)
                mark["t"] = time.perf_counter()
                flag.write_text("test", encoding="utf-8")       # 模拟 WPF：先写标志文件，再写库
                i.gov_write("INSERT INTO settings(key, value, updated) VALUES('ui.stop','1',?) ON CONFLICT(key) DO UPDATE SET value='1', updated=excluded.updated",
                            (time.time(),))
            th = threading.Thread(target=stopper)
            th.start()
            e = call(i, "visual_batch", {"visual_session_id": sid, "steps": steps, "window_revision": o["window_revision"]}, ok=False)
            t_ret = time.perf_counter()
            th.join()
            lat.append(round((t_ret - mark["t"]) * 1000))
            assert e.get("stopped_by") == "emergency_stop" and e["code"] == "EMERGENCY_STOP", e
            assert [x["index"] for x in e["not_executed"]] == [3]
            assert win.cmd("info")["clicks"] == k + 1, e      # 第 2 步的 invoke 已发出（不强行中断），第 3 步没执行
            assert session_row(i, sid)["state"] == "paused"
            # AC-9：停止后新的调用 1 秒内被拒绝并有审计
            t0 = time.perf_counter()
            e2 = call(i, "visual_step", {"visual_session_id": sid, "action": "toggle", "selector": "id=1004", "expected": "toggle = on"}, ok=False)
            assert e2["code"] in ("EMERGENCY_STOP", "SESSION_PAUSED") and time.perf_counter() - t0 < 1.0
            n_audit = len(i.gov("SELECT id FROM ui_actions WHERE detail LIKE '%EMERGENCY_STOP%'"))
            assert n_audit >= 1
            # 解除：先写库再删文件（与 WPF 相同）
            i.gov_write("UPDATE settings SET value='0', updated=? WHERE key='ui.stop'", (time.time(),))
            flag.unlink(missing_ok=True)
            time.sleep(0.3)
            call(i, "visual_cancel", {"visual_session_id": sid, "reason": "AC-8 清理"})
        Z.save_artifact("vspeed_ac8_latency_ms.json", lat)
        assert max(lat) <= 1000, lat
    finally:
        i.stop()


# ---------------- AC-10：有副作用步骤不自动重放（假 Helper 卡死） ----------------
def test_ac10_no_replay_on_helper_hang(win):
    i = Z.Isolated("vspeed_stub", zero_exe=stub_helper_cmd(Z.env_root() / "stub_vspeed")).start()
    try:
        sid = call(i, "visual_start", {"goal": "AC-10", "hwnd": win.hwnd, "pid": win.pid})["visual_session_id"]
        o = call(i, "visual_observe", {"visual_session_id": sid})
        steps = [{"action": "invoke", "selector": "id=1002", "expected": "element_visible", "expected_selector": "id=1003"},
                 {"action": "invoke", "selector": "hang", "expected": "element_visible", "expected_selector": "id=1003", "timeout": 1},
                 {"action": "invoke", "selector": "id=1002", "expected": "element_visible", "expected_selector": "id=1003"}]
        args = {"visual_session_id": sid, "steps": steps, "batch_id": "ac10-batch", "window_revision": o["window_revision"]}
        e = call(i, "visual_batch", args, ok=False)
        assert e["failed_at"] == 2 and e["outcome_unknown"] is True and e["replayed"] is False, e
        assert e["failed"]["code"] == "HELPER_TIMEOUT" and [x["index"] for x in e["not_executed"]] == [3]
        c1 = win.cmd("info")["clicks"]
        assert c1 <= 1
        e2 = call(i, "visual_batch", args, ok=False)
        assert e2.get("duplicate") is True and e2["failed_at"] == 2 and e2["replayed"] is False, e2
        assert win.cmd("info")["clicks"] == c1, "相同 batch_id 不能重复执行"
    finally:
        i.stop()


# ---------------- AC-11：整批校验 ----------------
def test_ac11_batch_validation_rejects_whole_batch(vs, win):
    sid, o = start(vs, win, "AC-11")
    good = {"action": "set_value", "selector": "id=1001", "value": "x", "expected": "value = x"}
    base = {"visual_session_id": sid, "window_revision": o["window_revision"]}
    e21 = call(vs, "visual_batch", dict(base, steps=[good] * 21), ok=False)      # R2：含副作用的批上限 20（visual.batch_max_steps_side_effect）
    assert e21["code"] == "BAD_ARGUMENT" and "visual.batch_max_steps_side_effect" in json.dumps(e21, ensure_ascii=False), e21
    assert call(vs, "visual_batch", dict(base, steps=[good, {"action": "invoke", "selector": "id=1002"}]), ok=False)["code"] == "EXPECTED_REQUIRED"
    assert call(vs, "visual_batch", dict(base, steps=[good, {"action": "eval", "selector": "id=1002", "expected": "value = 1"}]), ok=False)["code"] == "BAD_ACTION"
    assert call(vs, "visual_batch", dict(base, steps=[dict(good, side_effect="irreversible"), good]), ok=False)["code"] == "IRREVERSIBLE_NOT_LAST"
    setting(vs, "ui.max_side_effect_actions_per_min", "3")
    try:
        e = call(vs, "visual_batch", dict(base, steps=[good] * 4), ok=False)
        assert e["code"] in ("RATE_LIMITED", "BAD_ARGUMENT"), e
    finally:
        setting(vs, "ui.max_side_effect_actions_per_min", "120")
    assert win.cmd("info")["clicks"] == 0
    val, _ = value_of(vs, sid)
    assert val == "", "整批拒绝时一步也不能执行"


# ---------------- AC-19 / AC-26：分级限速 ----------------
def test_ac19_ac26_rate_tiers(win):
    i = Z.Isolated("vspeed_rate", zero_exe=real_helper(), policy={"ui.max_actions_per_min": "30", "visual.max_retries": "50"}).start()
    try:
        # AC-26：单步 visual_step 仍受旧键 30
        ha = {"X-ZERO-Conversation-Id": "zvfix-vspeed-rate-A"}
        sid, o = start(i, win, "AC-26 旧键", ha)
        for k in range(30):
            call(i, "visual_step", {"visual_session_id": sid, "action": "set_value", "selector": "id=1001", "value": f"a{k}", "expected": f"value = a{k}"}, ha)
        e = call(i, "visual_step", {"visual_session_id": sid, "action": "set_value", "selector": "id=1001", "value": "a31", "expected": "value = a31"}, ha, ok=False)
        assert e["code"] == "RATE_LIMITED" and float(e["retry_after_s"]) > 0, e
        r = call(i, "visual_batch", {"visual_session_id": sid, "steps": [{"action": "set_value", "selector": "id=1001", "value": f"b{k}",
                                                                           "expected": f"value = b{k}"} for k in range(10)]}, ha)
        assert r["ok"] and r["steps_completed"] == 10, "batch 不受旧键 30 限制"
        # AC-19：同一客户端 1 分钟内前 120 个有副作用步骤不被限速（上面已用 10 个），第 121 个被拒绝
        t0 = time.time()
        for b in range(11):
            r = call(i, "visual_batch", {"visual_session_id": sid, "steps": [{"action": "set_value", "selector": "id=1001", "value": f"c{b}-{k}",
                                                                               "expected": f"value = c{b}-{k}"} for k in range(10)]}, ha)
            assert r["ok"], r
        assert time.time() - t0 < 55, "需要在 1 分钟窗口内完成"
        e = call(i, "visual_batch", {"visual_session_id": sid, "steps": [{"action": "set_value", "selector": "id=1001", "value": "x", "expected": "value = x"}]},
                 ha, ok=False)
        assert e["code"] == "RATE_LIMITED" and float(e["retry_after_s"]) > 0, e
        # 观察类不受 120 档影响；无副作用步骤也不计入
        call(i, "visual_observe", {"visual_session_id": sid}, ha)
        r = call(i, "visual_batch", {"visual_session_id": sid, "steps": [{"action": "set_value", "selector": "id=1001", "value": "y",
                                                                           "expected": "value = y", "side_effect": "none"}]}, ha)
        assert r["ok"] and r["rate"]["side_effect_counted"] == 0
        # AC-26：旧键改为 200 后，连续 31 次 visual_step 不被旧键拒绝（新会话标识，避开上面的计数）
        setting(i, "ui.max_actions_per_min", "200")
        hb = {"X-ZERO-Conversation-Id": "zvfix-vspeed-rate-B"}
        sid2, _ = start(i, win, "AC-26 旧键 200", hb)
        for k in range(31):
            call(i, "visual_step", {"visual_session_id": sid2, "action": "set_value", "selector": "id=1001", "value": f"d{k}", "expected": f"value = d{k}"}, hb)
    finally:
        i.stop()


# ---------------- AC-27 / AC-13：说明文字 ----------------
def test_ac27_descriptions_mention_limit_and_batch(vs):
    src = (Z.RESOURCES / "zero_visual.py").read_text(encoding="utf-8")
    srv = (Z.RESOURCES / "server.py").read_text(encoding="utf-8")
    import ast
    tree = ast.parse(src)
    doc = {f.name: ast.get_docstring(f) or "" for f in tree.body if isinstance(f, ast.FunctionDef)}
    assert "ui.max_actions_per_min" in doc["visual_step"] and "30" in doc["visual_step"] and "visual_batch" in doc["visual_step"]
    assert "优先" in doc["visual_step"]
    assert "不受 ui.max_actions_per_min" in doc["visual_batch"] and "优先" in doc["visual_batch"]
    assert "visual_step 仍受 ui.max_actions_per_min" in srv and "多步操作优先使用 visual_batch" in srv
    ch = Z.REPO / "docs" / "vision-speed" / "CHANGELOG.md"
    t = ch.read_text(encoding="utf-8")
    assert "visual_step 仍受 ui.max_actions_per_min" in t and "多步操作优先使用 visual_batch" in t
    import asyncio
    assert "visual_batch" in asyncio.run(vs.alist_tools())


# ---------------- §7.1 冒烟：S1/S2 × 组 A/B（改后 batch 与逐步 step 各 1 次） ----------------
@pytest.mark.parametrize("group", ["A", "B"])
def test_smoke_scenarios_groups(group):
    import vspeed_bench as VB
    exe = real_helper()
    for script in ("step", "batch"):
        r = VB.bench(f"smoke{group}", script, Z.RESOURCES, exe, group, runs=1, warmup=False)
        for scn, d in r["runs"].items():
            assert d["success"] == 1, (scn, script, group, d["rows"])
            row = d["rows"][0]
            if script == "batch":
                assert row["rate_limited"] == 0, "组 A 下 batch 不能因旧键 30 被拒绝"
