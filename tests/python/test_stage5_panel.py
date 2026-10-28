"""阶段 5：ZERO 视觉工作台「AI 视觉任务」面板 T039–T042、T045

做法：真实隔离 MCP 服务 + 真实 UIA Helper 产生视觉会话；面板用隔离构建的 ZERO.exe 离屏快照模式读取同一个测试库
（ZERO_GOV_DB / MCP_JOBDIR 指向隔离实例），导出面板状态 JSON 并保存截图。快照窗口在屏幕外、不激活、不进任务栏；
用户操作（暂停 / 恢复 / 取消）走 --vision-ctl，与面板按钮调用的是同一个 VisualSessionStore.Control。
"""
import ctypes
import json
import os
import sqlite3
import subprocess
import time
import uuid

import pytest
import zvfix_env as Z
from s3util import FixtureWindow, events, observe, real_helper, session_row, v

ART = Z.ARTIFACTS
TERMINAL = ("completed", "failed", "cancelled", "abandoned")
STATE_TEXT = {"created": "已创建", "initializing": "初始化中", "observing": "观察中", "acting": "执行中", "verifying": "验证中",
              "waiting_user": "等待用户", "paused": "已暂停", "recovering": "恢复中", "suspected_disconnected": "疑似失联",
              "completed": "已完成", "failed": "失败", "cancelled": "已取消", "abandoned": "已超时/疑似遗弃"}


def fg() -> int:
    return ctypes.windll.user32.GetForegroundWindow() if os.name == "nt" else 0


def fg_pid() -> int:
    if os.name != "nt":
        return 0
    pid = ctypes.c_ulong(0)
    ctypes.windll.user32.GetWindowThreadProcessId(fg(), ctypes.byref(pid))
    return int(pid.value)


def zero(args, env_extra, timeout=90, fg_stats=None):
    """运行隔离构建的 ZERO.exe 的测试 / 快照模式（单实例锁之前处理，不影响正在运行的 ZERO）。
    运行期间每 30ms 采样一次前台窗口所属进程：用户自己在操作电脑时前台本来就会变化，
    只有前台落到这个子进程上才算「快照抢了焦点」（fg_stats 里返回 samples / owned）。"""
    env = {k: v_ for k, v_ in os.environ.items()}
    env.update(env_extra)
    p = subprocess.Popen([real_helper(), *args], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         creationflags=0x08000000 if os.name == "nt" else 0)
    samples = owned = 0
    deadline = time.time() + timeout
    while p.poll() is None:
        if time.time() > deadline:
            p.terminate()  # 只结束本测试自己启动的隔离快照进程
            p.wait(10)
            raise TimeoutError(f"ZERO 快照/控制进程超时 {args[:1]}")
        samples += 1
        if fg_pid() == p.pid:
            owned += 1
        time.sleep(0.03)
    if fg_stats is not None:
        fg_stats.update(samples=samples, owned=owned)
    return p.returncode


@pytest.fixture(scope="module")
def inst():
    i = Z.Isolated("stage5_panel", zero_exe=real_helper()).start()
    yield i
    i.stop()


@pytest.fixture(scope="module")
def win():
    w = FixtureWindow()
    yield w
    w.close()


def panel_env(inst, db=None):
    return {"ZERO_GOV_DB": str(db or inst.data / "governance.db"), "MCP_JOBDIR": str(inst.jobs)}


def snapshot(inst, name, *extra, db=None, width=1280, height=800):
    png, dump = ART / f"{name}.png", ART / f"{name}.json"
    for p in (png, dump):
        p.unlink(missing_ok=True)
    before = fg()
    st = {}
    rc = zero([f"--snapshot-vision={png}", f"--width={width}", f"--height={height}", "--vision-mode=full", f"--dump-vision={dump}", *extra],
              panel_env(inst, db), fg_stats=st)
    after = fg()
    assert rc == 0 and dump.exists() and png.exists(), f"快照失败 rc={rc}"
    d = json.loads(dump.read_text(encoding="utf-8"))
    # 前台没有一次落到快照进程上才算没抢焦点；前后前台是否相同只作参考（用户自己切窗口也会变）
    d["_fg_before_after_same"] = before == after
    d["_fg_samples"], d["_fg_owned"] = st.get("samples", 0), st.get("owned", 0)
    d["_fg_same"] = st.get("owned", 0) == 0
    return d


def ctl(inst, action, sid, rev):
    out = ART / f"stage5_ctl_{action}_{sid[:8]}.json"
    out.unlink(missing_ok=True)
    zero([f"--vision-ctl={action}", f"--sid={sid}", f"--rev={rev}", f"--out={out}"], panel_env(inst))
    return json.loads(out.read_text(encoding="utf-8"))


def set_state(inst, sid, state, **cols):
    sets = {"state": state, "updated_at": time.time(), **cols}
    if state in TERMINAL:
        sets.setdefault("finished_at", time.time())
    q = ", ".join(f"{k}=?" for k in sets) + ", revision=revision+1"
    inst.gov_write(f"UPDATE visual_sessions SET {q} WHERE id=?", (*sets.values(), sid))


@pytest.fixture(scope="module")
def sessions(inst, win):
    """6 个会话：观察中（有截图）、等待用户、疑似失联（最后活动 10 分钟前）、已完成、失败、观察中（用于取消）"""
    ids = {}
    for k in ("obs", "wait", "lost", "done", "fail", "victim"):
        s = v(inst, "visual_start", {"goal": f"阶段5 面板 {k}", "hwnd": win.hwnd, "pid": win.pid})
        ids[k] = s["visual_session_id"]
    observe(inst, ids["obs"])
    set_state(inst, ids["wait"], "waiting_user", wait_reason="ai_pause", phase="等待用户确认")
    old = time.time() - 600
    set_state(inst, ids["lost"], "suspected_disconnected", disconnected_at=time.time(), activity_at=old, heartbeat_at=old)
    set_state(inst, ids["done"], "completed", outcome="completed", summary="已验证完成")
    set_state(inst, ids["fail"], "failed", outcome="failed", last_error_code="VERIFICATION_FAILED", last_error="界面未出现预期结果")
    time.sleep(6)          # 等一次巡检心跳（runtime.visual_health.full）
    return ids


def rows_by_id(d):
    return {r["id"]: r for r in d["rows"]}


# ---------------- T039 ----------------
def test_t039_panel_state_matches_db(inst, sessions):
    d = snapshot(inst, "stage5_t039", "--vision-section=tasks")
    Z.save_artifact("stage5_t039_dump.json", d)
    assert d["service_up"] is True, d["banner"]
    assert d["_fg_same"], "快照不能改变前台窗口"
    rows = rows_by_id(d)
    db = {r["id"]: r for r in inst.gov("SELECT id, state, revision FROM visual_sessions WHERE mode='full'")}
    for k, sid in sessions.items():
        if k in ("done", "fail"):
            continue                                   # 默认筛选“进行中/需关注”；结束的在 all 视图里核对
        assert sid in rows, f"{k} 不在面板列表"
        r = rows[sid]
        assert r["db_state"] == db[sid]["state"] and r["revision"] == db[sid]["revision"], (k, r, db[sid])
        if r["unknown"]:
            assert k == "lost" and r["state_text"] == "疑似失联", r
        else:
            assert r["state_text"] == STATE_TEXT[db[sid]["state"]], (k, r)
    d2 = snapshot(inst, "stage5_t039_all", "--vision-section=tasks", f"--select-session={sessions['done']}")
    rows = rows_by_id(d2)
    for k in ("done", "fail"):
        assert rows[sessions[k]]["state_text"] == STATE_TEXT[db[sessions[k]]["state"]]
    assert "VERIFICATION_FAILED" in rows[sessions["fail"]]["error"]
    assert d2["selected"] == sessions["done"] and "已完成" in d2["detail"]["state"]


# ---------------- T040 ----------------
def test_t040_pause_resume_cancel(inst, sessions):
    sid, other = sessions["obs"], sessions["wait"]
    other_before = session_row(inst, other)
    rev = session_row(inst, sid)["revision"]
    r = ctl(inst, "pause", sid, rev)
    assert r["ok"], r
    assert session_row(inst, sid)["state"] == "paused"
    stale = ctl(inst, "resume", sid, rev)                         # 旧 revision：拒绝
    assert not stale["ok"] and stale["code"] == "REVISION_CONFLICT", stale
    r = ctl(inst, "resume", sid, session_row(inst, sid)["revision"])
    assert r["ok"], r
    assert session_row(inst, sid)["state"] == "recovering"
    r = ctl(inst, "cancel", sessions["victim"], session_row(inst, sessions["victim"])["revision"])
    assert r["ok"], r
    assert session_row(inst, sessions["victim"])["state"] == "cancelled"
    evs = [e for e in events(inst, sid) if e["source"] == "user"]
    assert [e["to_state"] for e in evs][-2:] == ["paused", "recovering"], evs
    assert all(e["actor"] and e["reason"] and e["trigger"] for e in evs)
    other_after = session_row(inst, other)
    assert (other_after["state"], other_after["revision"]) == (other_before["state"], other_before["revision"]), "其他会话不能被打断"
    d = snapshot(inst, "stage5_t040", f"--select-session={sid}")
    assert d["selected"] == sid
    assert d["detail"]["timeline"] >= 4 and d["detail"]["thumb"] is True, d["detail"]
    assert "恢复中" in d["detail"]["state"]
    Z.save_artifact("stage5_t040_dump.json", d)


# ---------------- T041 ----------------
def test_t041_async_and_virtualized(inst, sessions):
    db = ART / "stage5_t041_governance.db"
    db.unlink(missing_ok=True)
    src = sqlite3.connect(str(inst.data / "governance.db"))
    dst = sqlite3.connect(str(db))
    src.backup(dst)
    src.close()
    cols = [r[1] for r in dst.execute("PRAGMA table_info(visual_sessions)")]
    tpl = dict(zip(cols, dst.execute("SELECT * FROM visual_sessions WHERE id=?", (sessions["obs"],)).fetchone()))
    now = time.time()
    states = ("observing", "acting", "waiting_user", "recovering", "completed", "failed")
    rows = []
    for i in range(3000):
        r = dict(tpl, id=uuid.uuid4().hex, goal=f"压测会话 {i}", state=states[i % len(states)], updated_at=now - i, revision=1)
        rows.append(tuple(r[c] for c in cols))
    dst.executemany(f"INSERT INTO visual_sessions({','.join(cols)}) VALUES({','.join('?' * len(cols))})", rows)
    ev = [(sessions["obs"], 1000 + k) for k in range(2000)]
    ecols = [r[1] for r in dst.execute("PRAGMA table_info(visual_events)")]
    etpl = dict(zip(ecols, dst.execute("SELECT * FROM visual_events WHERE session_id=? ORDER BY seq LIMIT 1", (sessions["obs"],)).fetchone()))
    erows = []
    for s_, seq in ev:
        e = dict(etpl, seq=seq, ts=now)
        if "id" in e:
            e["id"] = uuid.uuid4().hex if isinstance(etpl["id"], str) else None
        erows.append(tuple(e[c] for c in ecols))
    dst.executemany(f"INSERT INTO visual_events({','.join(ecols)}) VALUES({','.join('?' * len(ecols))})", erows)
    dst.commit()
    dst.close()
    t0 = time.time()
    d = snapshot(inst, "stage5_t041", "--vision-stress=1", "--select=ZVFIX", f"--select-session={sessions['obs']}", db=db)
    took = time.time() - t0
    Z.save_artifact("stage5_t041_dump.json", {k: d[k] for k in d if k != "rows"} | {"rows_sample": d["rows"][:3], "wall_s": took})
    assert d["list_items"] >= 400, d["list_items"]
    assert d["list_realized"] < 120, f"列表没有虚拟化：实例化 {d['list_realized']} 项"
    assert d["timeline_realized"] < 200, f"时间线没有虚拟化：{d['timeline_realized']}"
    assert d["max_ui_block_ms"] < 150, d["max_ui_block_ms"]
    assert d["max_dispatcher_gap_ms"] < 400, d["max_dispatcher_gap_ms"]
    assert d["stress_switches"] >= 20 and d["_fg_same"]


# ---------------- T042 ----------------
def test_t042_tray_dedupe_and_click_target(inst, sessions):
    out = ART / "stage5_t042_notifier.json"
    out.unlink(missing_ok=True)
    zero([f"--selftest-vision-notifier={out}"], {})
    r = json.loads(out.read_text(encoding="utf-8"))
    bad = [c for c in r["cases"] if not c["ok"]]
    assert r["ok"] and not bad, bad
    # 通知点击 → SelectVisualSession(sid)：已结束、不在默认筛选里的会话也要定位到
    d = snapshot(inst, "stage5_t042_click", f"--select-session={sessions['fail']}")
    assert d["selected"] == sessions["fail"], (d["selected"], d["filter"])


# ---------------- T045 ----------------
def test_t045_lost_and_service_down_never_completed(inst, sessions):
    d = snapshot(inst, "stage5_t045_lost", f"--select-session={sessions['lost']}")
    r = rows_by_id(d)[sessions["lost"]]
    assert r["unknown"] and r["state_text"] == "疑似失联" and "最后活动" in r["meta2"] and "当前状态未知" in r["meta2"], r
    assert "完成" not in r["state_text"]
    inst.stop()                                            # 服务中断：心跳不再更新
    stale = json.dumps({"ts": time.time() - 120, "pid": 0, "helpers": 0, "browsers": 0})
    con = sqlite3.connect(str(inst.data / "governance.db"))
    con.execute("UPDATE settings SET value=? WHERE key='runtime.visual_health.full'", (stale,))
    con.commit()
    con.close()
    d = snapshot(inst, "stage5_t045_down")
    assert d["service_up"] is False and d["banner"], d["banner"]
    db = {x["id"]: x["state"] for x in inst.gov("SELECT id, state FROM visual_sessions WHERE mode='full'")}
    for row in d["rows"]:
        if db[row["id"]] in TERMINAL:
            assert row["state_text"] == STATE_TEXT[db[row["id"]]]
        else:
            assert row["unknown"] and row["state_text"] == "未知 / 等待重接" and "上次已知" in row["meta2"], row
            assert "完成" not in row["state_text"]
    assert "MCP 未知 / 等待重接" in d["stats"][-1], d["stats"]
    assert d["detail"]["stats_stale"], "服务中断时统计前应显示「上次已知」"
    Z.save_artifact("stage5_t045_dump.json", d)


# ---------------- 截图（1280 / 1500） ----------------
@pytest.mark.parametrize("width", [1280, 1500])
def test_stage5_screenshots(inst, sessions, width):
    if inst.proc is None or inst.proc.poll() is not None:
        inst.relaunch()
        time.sleep(6)
    d = snapshot(inst, f"stage5_vision_{width}", f"--select-session={sessions['obs']}", width=width, height=860)
    assert d["tier"] == ("size-m" if width < 1500 else "size-l")
    assert (ART / f"stage5_vision_{width}.png").stat().st_size > 20000


# ---------------- UI 复审跟进：复制诊断网址打码 / 列表上限 50–5000 ----------------
def test_ui_followup_url_mask_and_list_limit():
    out = ART / "stage5_ui_mask.json"
    out.unlink(missing_ok=True)
    zero([f"--selftest-vision-mask={out}"], {})
    r = json.loads(out.read_text(encoding="utf-8"))
    bad = [c for c in r["cases"] if not c["ok"]]
    assert r["ok"] and not bad, bad
    # 自检里不能再出现路径 / 查询参数 / 用户名密码
    blob = json.dumps([c["got"] for c in r["cases"]], ensure_ascii=False)
    for secret in ("inbox", "id=42", "pw@", "secret.txt", "/a/b", "8443", "token=", "/secret", "q=1", "/x?",
                   "code=", "/reset", "9443", "#frag", "/admin", "key=1", "alice", "subject=", "q=2", "9000"):
        assert secret not in blob, secret
    kinds = {c["kind"] for c in r["cases"]}
    assert {"url", "browser_target", "diagnostics", "list_limit", "url_keep"} <= kinds, kinds
    # 第 3 轮：不带协议 / mailto / IPv6 都覆盖；普通中文和文件名不误伤
    inputs = " ".join(c["input"] for c in r["cases"] if c["kind"] == "url")
    for form in ("www.x.com/", "x.com/a?", "mailto:", "[2001:db8::1]", "192.168.1.5:"):
        assert form in inputs, form
    assert sum(1 for c in r["cases"] if c["kind"] == "url_keep") >= 5


# ---------------- UI 复审第 2/3 轮：窗口高 800 / 最小高 720 时时间线真正露在详情卡片内；字段顺序 ----------------
@pytest.mark.parametrize("width,height,min_visible", [(1120, 800, 90), (1280, 800, 90), (1120, 720, 80), (1120, 640, 44)])
def test_ui_round2_timeline_visible_at_height_800(inst, sessions, width, height, min_visible):
    # 选「失败」会话：字段最多（含错误行），最容易把时间线挤出去。用「可见高度」（卡片内容区底 − 时间线顶），不用布局高度
    d = snapshot(inst, f"stage5_round2_{width}x{height}", f"--select-session={sessions['fail']}", width=width, height=height)
    det = d["detail"]
    info = {k: det.get(k) for k in ("timeline_visible_height", "timeline_height", "card_height", "compact", "tiny", "thumb_col", "shot_hint")}
    assert det["timeline_visible_height"] >= min_visible, info
    assert det["shot_hint"] == det["compact"], info
    # 卡片高 < 400（TinyDetailHeight）进紧凑档：行最小高 40/66、字段区:时间线 1:1、元信息单行省略。
    # 1120x640 模拟主窗口 720 再加横幅（MCP 未知 / 紧急停止）后卡片更矮的情况
    if det["card_height"] < 400:
        assert det["tiny"] and det["meta_single_line"], info
    else:
        assert not det["tiny"], info
    if width < 1280:
        assert det["compact"] and det["thumb_col"] == 0, det       # size-s：截图列收起，字段占满整行
    labels = det["field_labels"]
    assert labels.index("开始 / 结束") == labels.index("最后活动") + 1, labels
    _check_trigger_single_line(det)
    assert d["_fg_same"], "快照抢了焦点"
    Z.save_artifact(f"stage5_round2_{width}x{height}_dump.json", d)


def _check_trigger_single_line(det):
    """UI 终审：size-s 与紧凑档下「触发方」列单行省略（全文在 ToolTip），时间线第一行完整露出不被裁切"""
    info = {k: det.get(k) for k in ("tiny", "compact", "trigger_single_line", "timeline_first_row_h", "timeline_visible_height")}
    if det["tiny"] or det["compact"]:
        assert det["trigger_single_line"], info
        assert 0 < det["timeline_first_row_h"] <= det["timeline_visible_height"], info
    else:
        assert not det["trigger_single_line"], info


# ---------------- UI 终审：主窗口最小高 720 + 横幅（MCP 未知）+ 有事件的会话 ----------------
def test_ui_final_720_banner_with_events(inst, sessions, tmp_path):
    if inst.proc is None or inst.proc.poll() is not None:
        inst.relaunch()
        time.sleep(6)
    # 用测试库的只读副本，把运行心跳改旧 → 面板顶部出现「MCP 未知 / 等待重接」横幅；不影响隔离实例本身
    copy = tmp_path / "governance_banner.db"
    src = sqlite3.connect(f"file:{inst.data / 'governance.db'}?mode=ro", uri=True)
    dst = sqlite3.connect(str(copy))
    src.backup(dst)
    src.close()
    stale = json.dumps({"ts": time.time() - 120, "pid": 0, "helpers": 0, "browsers": 0})
    dst.execute("UPDATE settings SET value=? WHERE key='runtime.visual_health.full'", (stale,))
    dst.commit()
    dst.close()
    d = snapshot(inst, "stage5_final_1120x720_banner", f"--select-session={sessions['fail']}", db=copy, width=1120, height=720)
    det = d["detail"]
    info = {k: det.get(k) for k in ("timeline", "timeline_visible_height", "card_height", "tiny", "compact",
                                     "trigger_single_line", "timeline_first_row_h")}
    assert d["service_up"] is False and d["banner"], d["banner"]
    assert det["timeline"] >= 3, info                       # 有事件
    assert det["tiny"] and det["compact"], info
    assert det["timeline_visible_height"] >= 44, info
    _check_trigger_single_line(det)
    assert d["_fg_same"], "快照抢了焦点"
    Z.save_artifact("stage5_final_1120x720_banner_dump.json", d)
