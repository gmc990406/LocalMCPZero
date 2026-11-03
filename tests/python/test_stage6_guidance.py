"""阶段 6：AI 使用规则与错误指引（T043 / T044）、批次 1 遗留问题 O1 / O3 / O4，以及 visual.foreground_changed_policy 开关。

- T043：服务说明（initialize.instructions）与工具描述里不再出现“逐窗口授权”的旧说法；失败结果统一带 next_actions。
- T044：服务说明 / 工具描述包含视觉会话的使用规则（静态 + 动态检查）。真实 AI 是否遵守属于客户端行为，由测试工程师用真实网页 AI 冒烟测试，这里不声称“强制”。
- O1：每次调用都重新 initialize、但带 x-zero-conversation-id 的客户端，历史记录归入同一个 kind=chat 组。
- O3：取消/提前结束的措辞由 T015（test_stage2_cancel）覆盖；这里补一条静态检查。
- O4：run_command 的 Job Object 设置了 KILL_ON_JOB_CLOSE，且以 CREATE_SUSPENDED 启动后入作业（孙进程不漏网）。
- 前台变化策略：默认 report（只如实报告），fail 时按失败处理并转为等待用户（动作已发生，不重放）。
"""
import ast
import asyncio
import os
import re
import sqlite3
import subprocess
import sys
import time

import pytest
import zvfix_env as Z
from conftest import stub_helper_cmd
from s2util import err_of
from s3util import FixtureWindow, observe, session_row, v

RES = Z.RESOURCES
SRC = RES.parent
OLD_GRANT = ("逐 HWND", "逐HWND", "单独授权", "授权的窗口", "已授权的窗口", "逐个窗口授权", "授权窗口列表")
VISUAL_RULES = ("visual_start", "visual_observe", "visual_step", "expected", "visual_finish", "evidence",
                "waiting_user", "visual_resume", "visual_heartbeat", "next_actions", "不要", "前台")


@pytest.fixture(scope="module")
def g6():
    i = Z.Isolated("stage6_guidance").start()
    yield i
    i.stop()


async def _init_and_tools(inst):
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client
    async with streamablehttp_client(inst.url, headers=inst.headers()) as (r, w, _):
        async with ClientSession(r, w) as s:
            init = await s.initialize()
            tools = (await s.list_tools()).tools
            return init.instructions or "", {t.name: (t.description or "") for t in tools}


def _no_old_grant(text: str) -> list:
    return [w for w in OLD_GRANT if w in text and "不需要逐" not in text[max(0, text.find(w) - 6):text.find(w) + len(w)]]


# ---------------- T043 ----------------
def test_t043_instructions_and_tools_no_per_window_grant(g6):
    ins, tools = asyncio.run(_init_and_tools(g6))
    Z.save_artifact("t043_instructions.json", {"instructions": ins, "tools": {k: tools[k] for k in sorted(tools) if k.startswith(("ui_", "visual_"))}})
    assert ins, "initialize 没有返回 instructions"
    assert not _no_old_grant(ins), f"服务说明仍有逐窗口授权的旧说法：{_no_old_grant(ins)}"
    bad = {k: _no_old_grant(d) for k, d in tools.items() if _no_old_grant(d)}
    assert not bad, f"工具描述仍有逐窗口授权的旧说法：{bad}"
    assert "观测范围" in ins and "紧急停止" in ins
    # 权限说明文字（C# 侧）
    for f in ("Services/Permissions.cs", "PermissionWindow.xaml.cs"):
        t = (SRC / f).read_text(encoding="utf-8")
        assert "观测范围" in t and not _no_old_grant(t), f


def _codes_in_sources() -> set:
    pat = re.compile(r"""(?:_err|_gerr|GovError|UiError|_busy_error|_fail)\(\s*["']([A-Z][A-Z0-9_]{2,})["']""")
    codes = set()
    for f in ("server.py", "zero_visual.py", "zero_ui.py", "zero_gov.py"):
        codes |= set(pat.findall((RES / f).read_text(encoding="utf-8")))
    return codes


def _default_table() -> dict:
    tree = ast.parse((RES / "server.py").read_text(encoding="utf-8"))
    for n in tree.body:
        if isinstance(n, ast.Assign) and any(getattr(t, "id", "") == "DEFAULT_NEXT_ACTIONS" for t in n.targets):
            return {k.value: 1 for k in n.value.keys if isinstance(k, ast.Constant)}
    return {}


def test_t043_default_next_actions_cover_all_codes():
    """所有源码中抛出的错误码都有默认 next_actions（调用点没给时由 _norm_failure 补齐）"""
    table, codes = _default_table(), _codes_in_sources()
    missing = sorted(c for c in codes if c not in table)
    Z.save_artifact("t043_next_actions_coverage.json", {"codes": sorted(codes), "table": sorted(table), "missing": missing})
    assert len(codes) > 30 and not missing, f"缺少默认 next_actions 的错误码：{missing}"


def test_t043_live_errors_have_next_actions(g6):
    hdr = {"X-ZERO-Conversation-Id": "zvfix-s6-errors"}
    samples = {
        "visual_step_unknown": ("visual_step", {"visual_session_id": "0" * 32, "action": "invoke", "selector": "id=1"}),
        "visual_start_no_target": ("visual_start", {"goal": "无目标"}),
        "visual_finish_unknown": ("visual_finish", {"visual_session_id": "f" * 32, "outcome": "completed"}),
        "visual_observe_unknown": ("visual_observe", {"visual_session_id": "e" * 32}),
        "browser_open_blocked": ("browser_open", {"url": "file:///C:/Windows/win.ini"}),
        "visual_resume_unknown": ("visual_resume", {"visual_session_id": "d" * 32}),
    }
    out = {}
    for name, (tool, args) in samples.items():
        r = g6.call(tool, args, headers=hdr)
        e = err_of(r)
        out[name] = {k: e.get(k) for k in ("code", "next_actions", "trace_id", "retryable")}
        assert e.get("code") and e.get("trace_id"), name
        assert isinstance(e.get("next_actions"), list) and e["next_actions"] and all(str(x).strip() for x in e["next_actions"]), \
            f"{name} 没有 next_actions：{e}"
    Z.save_artifact("t043_live_errors.json", out)


# ---------------- T044 ----------------
def test_t044_visual_usage_rules_published(g6):
    """服务端能做到的部分：规则写进服务说明与工具描述；真实 AI 是否遵守由测试工程师的真实网页 AI 冒烟测试验证"""
    ins, tools = asyncio.run(_init_and_tools(g6))
    missing = [w for w in VISUAL_RULES if w not in ins]
    assert not missing, f"服务说明缺少视觉会话规则要素：{missing}"
    assert "不要" in ins and ("重放" in ins or "重复" in ins)
    for t in ("visual_start", "visual_observe", "visual_step", "visual_finish", "visual_resume", "visual_heartbeat"):
        assert t in tools and len(tools[t]) > 20, f"工具 {t} 缺少描述"
    assert "evidence" in tools["visual_finish"]
    # 服务端强制的部分（不先观察就执行 → OBSERVE_REQUIRED；无证据不能 completed）由 T018 / T021 覆盖


# ---------------- O1 ----------------
def test_o1_history_grouping_with_conversation_header(g6):
    conv = f"zvfix-o1-{int(time.time())}"
    hdr = {"X-ZERO-Conversation-Id": conv}
    t0 = time.time()
    for _ in range(15):            # 每次 call 都是新的 MCP 会话（重新 initialize）
        r = g6.call("system_info", {}, headers=hdr)
        assert not r.isError
    time.sleep(1.0)
    c = sqlite3.connect(f"file:{(g6.data / 'history.db').as_posix()}?mode=ro", uri=True)
    try:
        rows = c.execute("SELECT c.id, c.kind, c.upstream_id, COUNT(k.id) FROM calls k JOIN conversations c ON c.id=k.conv_id"
                         " WHERE k.tool='system_info' AND k.ts>=? GROUP BY c.id", (t0 - 1,)).fetchall()
    finally:
        c.close()
    Z.save_artifact("o1_grouping.json", {"conversation_header": conv, "groups": rows})
    assert len(rows) == 1, f"15 次重新 initialize 的调用应归入同一组：{rows}"
    gid, kind, up, n = rows[0]
    assert kind == "chat" and n == 15 and conv in up


# ---------------- O3 ----------------
def test_o3_cancel_wording_static():
    t = (RES / "server.py").read_text(encoding="utf-8")
    assert "stopped_early" in t
    assert "已取消（客户端断开或请求被取消）" in t


# ---------------- O4 ----------------
def _tree_job_ns() -> dict:
    src = (RES / "server.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "_TreeJob")
    ns = {"IS_WIN": os.name == "nt", "subprocess": subprocess, "contextlib": __import__("contextlib")}
    exec(compile(ast.Module(body=[cls], type_ignores=[]), "server.py:_TreeJob", "exec"), ns)
    return ns


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Object")
def test_o4_job_kill_on_close_catches_grandchild(tmp_path):
    """产品机制本身：命令进程立刻派生孙进程（CREATE_SUSPENDED 入作业后才运行，孙进程必在作业中）；
    关闭作业句柄（模拟 MCP 服务崩溃）→ 系统结束作业内全部进程。只涉及本测试自己启动的进程。"""
    J = _tree_job_ns()["_TreeJob"]
    py = getattr(sys, "_base_executable", "") or sys.executable
    marker = tmp_path / "gc.pid"
    # 标记文件路径经 argv 传递（不嵌进源码字符串，避免 Windows 路径里的反斜杠被当成转义）
    code = ("import subprocess,sys,time;"
            "p=subprocess.Popen([sys.executable,'-c','import time,os,sys;open(sys.argv[1],\"w\").write(str(os.getpid()));time.sleep(120)',sys.argv[1]]);"
            "time.sleep(120)")
    # popen 自己设置 CREATE_SUSPENDED；子进程继承 pytest 的（隐藏）控制台，不弹窗
    p, job = J.popen([py, "-c", code, str(marker)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        assert job.kill_on_close is True, "作业没有设置 KILL_ON_JOB_CLOSE"
        end = time.time() + 20
        while not marker.exists() and time.time() < end:
            time.sleep(0.2)
        assert marker.exists(), "孙进程没有启动"
        gc_pid = int(marker.read_text() or 0)
        assert job.alive() >= 2, f"孙进程不在作业中：alive={job.alive()}"
        gc_created = Z.proc_created(gc_pid)
        job.close()                                   # 模拟服务崩溃：只关闭作业句柄，不调用 kill
        p.wait(15)
        end = time.time() + 10
        while Z.pid_alive(gc_pid, gc_created) and time.time() < end:
            time.sleep(0.2)
        res = {"child_exit": p.returncode, "grandchild_alive": Z.pid_alive(gc_pid, gc_created)}
        Z.save_artifact("o4_job_kill_on_close.json", res)
        assert res["grandchild_alive"] is False
    finally:
        if p.poll() is None:
            job.kill()
            p.wait(10)


# ---------------- O2 ----------------
@pytest.mark.skipif(os.name != "nt", reason="Windows Job Object")
def test_o2_job_failure_is_recorded_not_silent():
    """作业加入失败不能悄悄吞掉：add() 返回 False 并写明原因；run_command 会写日志并在结果里提示"""
    J = _tree_job_ns()["_TreeJob"]
    job = J()
    try:
        assert job.h and job.error == "" and job.kill_on_close is True
        assert job.add(4) is False                      # System 进程：OpenProcess 必然被拒
        assert "失败" in job.error, job.error
    finally:
        job.close()
    src = (RES / "server.py").read_text(encoding="utf-8")
    assert "进程树作业异常" in src and "进程树清理机制异常" in src
    Z.save_artifact("o2_job_failure.json", {"add_system_pid": False, "error": job.error})


# ---------------- 前台变化策略开关 ----------------
@pytest.fixture()
def win():
    w = FixtureWindow()
    yield w
    w.close()


def _setting(inst, key, value):
    inst.gov_write("INSERT INTO settings(key, value, updated) VALUES(?,?,0) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
    time.sleep(2.5)


def test_foreground_changed_policy_flag(win):
    i = Z.Isolated("stage6_fgpolicy", zero_exe=stub_helper_cmd(Z.env_root() / "stub6")).start()
    try:
        pol = i.gov("SELECT value FROM settings WHERE key='visual.foreground_changed_policy'")
        assert not pol or pol[0]["value"] == "report"
        # 默认 report：成功，如实报告 foreground_changed
        sid = v(i, "visual_start", {"goal": "前台策略 report", "hwnd": win.hwnd, "pid": win.pid})["visual_session_id"]
        o, _ = observe(i, sid, "status,tree")
        r = v(i, "visual_step", {"visual_session_id": sid, "action": "invoke", "selector": "fgchange", "window_revision": o["window_revision"]})
        assert r["ok"] and r["foreground_changed"] is True and r.get("foreground_notice")
        # fail：按失败处理，转为等待用户，动作不重放
        _setting(i, "visual.foreground_changed_policy", "fail")
        o, _ = observe(i, sid, "status,tree")
        e = v(i, "visual_step", {"visual_session_id": sid, "action": "invoke", "selector": "fgchange", "window_revision": o["window_revision"]}, ok=False)
        assert e["code"] == "FOREGROUND_CHANGED" and e["replayed"] is False and e["next_actions"]
        row = session_row(i, sid)
        assert row["state"] == "waiting_user", row["state"]
        Z.save_artifact("fg_policy.json", {"report": r, "fail": {k: e.get(k) for k in ("code", "state", "next_actions", "replayed", "dispatched")},
                                           "state_after_fail": row["state"]})
    finally:
        i.stop()
