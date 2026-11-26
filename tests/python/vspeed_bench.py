"""ZERO 视觉工作台提速：S1/S2 固定场景基准（零 Token 脚本化客户端，§7.1）。

- S1：Win32 测试窗口 win_fixture.py（离屏、不激活）8 步剧本：读初始状态 → Edit 写入文本 → 验证值 → 勾选复选框 → 验证
  → 点「确定」→ 验证标签「已点击 1」→ 再追加文本并验证。
- S2：本地表单 tests/fixtures/form/（姓名、电话、城市下拉、同意复选、备注 + 提交，提交后页面显示回执），无头浏览器。
- 剧本版本：
  old   —— 改前写法：visual_observe（旧默认 include=status,tree,screenshot）与 visual_step 交替；
  step  —— P1：逐步 visual_step（靠 after_state，不再每步 observe；observe 用新默认）；
  batch —— P2：一次 visual_batch。
- 记录：MCP 工具调用次数、端到端耗时、本机侧耗时（各次调用的客户端耗时之和，不含 RATE_LIMITED 等待）、
  timings_ms.total 之和（新版才有）、RATE_LIMITED 次数与等待秒数、成功与否；前台窗口与鼠标位置前后对比（AC-20）。

命令行（隔离实例，端口 18766 起，数据在 %TEMP%）：
  python vspeed_bench.py --label before --script old --resources <b0bbcf1 Resources> --exe <基线 ZERO.exe> --group A --runs 3 --out x.json
"""
from __future__ import annotations

import argparse
import ctypes
import functools
import http.server
import json
import os
import statistics
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
_np = [x for x in os.environ.get("NO_PROXY", "").split(",") if x]          # 只连本机回环：绕开系统代理
os.environ["NO_PROXY"] = os.environ["no_proxy"] = ",".join(dict.fromkeys(_np + ["127.0.0.1", "localhost", "::1"]))
sys.path.insert(0, str(HERE))
import zvfix_env as Z  # noqa: E402
from s2util import err_of, ok_of  # noqa: E402

FORM = Z.REPO / "tests" / "fixtures" / "form"
GROUPS = {"A": "30", "B": "200"}
u32 = ctypes.windll.user32 if os.name == "nt" else None


class _Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *a):
        pass


class FormSite:
    def __init__(self, root: Path = FORM):
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(_Quiet, directory=str(root)))
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}/index.html"

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


def desktop_state() -> dict:
    """AC-20：用户前台窗口句柄与真实鼠标位置（只读）"""
    if not u32:
        return {}

    class PT(ctypes.Structure):
        _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]
    p = PT()
    u32.GetCursorPos(ctypes.byref(p))
    return {"fg": int(u32.GetForegroundWindow() or 0), "cursor": [p.x, p.y]}


class Client:
    """记录每次 MCP 调用；RATE_LIMITED 时按 retry_after_s（旧版没有则 2 秒）等待后重试，等待时间单独统计"""

    def __init__(self, inst, conv: str):
        self.inst, self.hdr = inst, {"X-ZERO-Conversation-Id": conv}
        self.calls = 0
        self.local = 0.0
        self.server_total = 0
        self.rate_limited = 0
        self.rate_wait = 0.0
        self.log = []

    def call(self, tool: str, args: dict, ok: bool = True):
        while True:
            t0 = time.perf_counter()
            r = self.inst.call(tool, args, headers=self.hdr)
            dt = time.perf_counter() - t0
            self.calls += 1
            if r.isError:
                e = err_of(r)
                if e.get("code") == "RATE_LIMITED":
                    self.rate_limited += 1
                    w = float(e.get("retry_after_s") or (e.get("data") or {}).get("retry_after_s") or 2.0)
                    self.rate_wait += w
                    self.log.append({"tool": tool, "ms": round(dt * 1000), "code": "RATE_LIMITED", "wait_s": w})
                    time.sleep(w)
                    continue
                self.local += dt
                self.log.append({"tool": tool, "ms": round(dt * 1000), "code": e.get("code")})
                if ok:
                    raise AssertionError(f"{tool} 失败：{json.dumps(e, ensure_ascii=False)[:600]}")
                return e
            self.local += dt
            d = ok_of(r)
            tm = d.get("timings_ms") or {}
            self.server_total += int(tm.get("total") or 0)
            self.log.append({"tool": tool, "ms": round(dt * 1000), "server_ms": tm.get("total")})
            return d


# ---------------- S1：桌面测试窗口 ----------------
S1_STEPS = [
    {"action": "set_value", "selector": "id=1001", "value": "你好", "expected": "value = 你好"},
    {"action": "toggle", "selector": "id=1004", "expected": "toggle = on"},
    {"action": "invoke", "selector": "id=1002", "expected": "text = 已点击 1", "expected_selector": "id=1003"},
    {"action": "type", "selector": "id=1001", "value": " 世界", "expected": "value = 你好 世界"},
]


def run_s1(inst, script: str, conv: str) -> dict:
    from s3util import FixtureWindow
    w = FixtureWindow()
    c = Client(inst, conv)
    d0 = desktop_state()
    t0 = time.perf_counter()
    ok = False
    try:
        sid = c.call("visual_start", {"goal": "S1 基准", "hwnd": w.hwnd, "pid": w.pid})["visual_session_id"]
        if script == "old":
            o = c.call("visual_observe", {"visual_session_id": sid, "include": "status,tree,screenshot"})
            for s in S1_STEPS:
                c.call("visual_step", dict(s, visual_session_id=sid, window_revision=o["window_revision"]))
                o = c.call("visual_observe", {"visual_session_id": sid, "include": "status,tree,screenshot"})
        elif script == "step":
            o = c.call("visual_observe", {"visual_session_id": sid})
            for s in S1_STEPS:
                c.call("visual_step", dict(s, visual_session_id=sid, window_revision=o["window_revision"]))
        else:
            o = c.call("visual_observe", {"visual_session_id": sid})
            c.call("visual_batch", {"visual_session_id": sid, "steps": S1_STEPS, "window_revision": o["window_revision"]})
        info = w.cmd("info")
        assert info["clicks"] == 1, info
        c.call("visual_finish", {"visual_session_id": sid, "outcome": "completed", "summary": "S1 完成", "evidence": "已点击 1；值 = 你好 世界"})
        ok = True
    finally:
        e2e = time.perf_counter() - t0
        w.close()
    d1 = desktop_state()
    return _rec("S1", script, c, e2e, ok, d0, d1)


# ---------------- S2：本地网页表单 ----------------
S2_STEPS = [
    {"action": "fill", "selector": "#name", "value": "张三", "expected": "value = 张三"},
    {"action": "fill", "selector": "#phone", "value": "13800000000", "expected": "value = 13800000000"},
    {"action": "select", "selector": "#city", "value": "北京", "expected": "value = bj"},
    {"action": "check", "selector": "#agree", "value": "true", "expected": "dom_count >= 1", "expected_selector": "#agree:checked"},
    {"action": "fill", "selector": "#note", "value": "视觉提速基准", "expected": "value = 视觉提速基准"},
    {"action": "click", "selector": "#submit", "expected": "text ~= 已提交", "expected_selector": "#receipt"},
]


def run_s2(inst, script: str, conv: str, url: str) -> dict:
    c = Client(inst, conv)
    d0 = desktop_state()
    t0 = time.perf_counter()
    ok, bs = False, None
    try:
        bs = c.call("browser_open", {"url": url})["browser_session"]
        sid = c.call("visual_start", {"goal": "S2 基准", "browser_session": bs})["visual_session_id"]
        if script == "old":
            o = c.call("visual_observe", {"visual_session_id": sid, "include": "status,tree,screenshot"})
            for s in S2_STEPS:
                c.call("visual_step", dict(s, visual_session_id=sid))
                o = c.call("visual_observe", {"visual_session_id": sid, "include": "status,tree,screenshot"})
        elif script == "step":
            o = c.call("visual_observe", {"visual_session_id": sid})
            for s in S2_STEPS:
                c.call("visual_step", dict(s, visual_session_id=sid))
        else:
            o = c.call("visual_observe", {"visual_session_id": sid})
            c.call("visual_batch", {"visual_session_id": sid, "steps": S2_STEPS, "window_revision": o["window_revision"]})
        c.call("visual_finish", {"visual_session_id": sid, "outcome": "completed", "summary": "S2 完成", "evidence": "回执：已提交"})
        ok = True
    finally:
        if bs:
            c.call("browser_close", {"browser_session": bs}, ok=False)
        e2e = time.perf_counter() - t0
    d1 = desktop_state()
    return _rec("S2", script, c, e2e, ok, d0, d1)


def _rec(scn, script, c: Client, e2e, ok, d0, d1) -> dict:
    return {"scenario": scn, "script": script, "ok": ok, "calls": c.calls - c.rate_limited, "calls_incl_rate_limited": c.calls,
            "e2e_s": round(e2e, 3), "local_s": round(c.local, 3), "server_total_ms": c.server_total, "rate_limited": c.rate_limited,
            "rate_wait_s": round(c.rate_wait, 1), "fg_unchanged": d0.get("fg") == d1.get("fg"), "cursor_unchanged": d0.get("cursor") == d1.get("cursor"),
            "log": c.log}


def median(rows, k):
    vals = [r[k] for r in rows]
    return statistics.median(vals) if vals else None


def bench(label: str, script: str, resources: Path, exe: str, group: str, runs: int = 3, scenarios=("S1", "S2"), warmup: bool = True) -> dict:
    pol = {"ui.max_actions_per_min": GROUPS[group]}
    inst = Z.Isolated(f"vspeed_{label}_{script}_{group}", resources=resources, zero_exe=exe, policy=pol).start()
    site = FormSite()
    out = {"label": label, "script": script, "group": group, "policy": pol, "runs": {}}
    try:
        n = 0
        for scn in scenarios:
            fn = (lambda conv: run_s1(inst, script, conv)) if scn == "S1" else (lambda conv: run_s2(inst, script, conv, site.url))
            if warmup:          # 预热一次不计入（两边都做：Helper / 浏览器冷启动不算进对比）
                fn(f"vspeed-warm-{scn}")
            rows = []
            for k in range(runs):
                n += 1
                try:
                    rows.append(fn("vspeed-bench"))     # 同一会话标识：组 A 下限速按真实客户端累计
                except AssertionError as e:
                    rows.append({"scenario": scn, "script": script, "ok": False, "error": str(e)[:300], "calls": 0, "e2e_s": 0, "local_s": 0,
                                 "server_total_ms": 0, "rate_limited": 0, "rate_wait_s": 0})
            out["runs"][scn] = {"rows": rows, "median": {k: median(rows, k) for k in ("calls", "e2e_s", "local_s", "server_total_ms")},
                                "success": sum(1 for r in rows if r.get("ok"))}
    finally:
        site.close()
        inst.stop()
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", required=True)
    ap.add_argument("--script", choices=("old", "step", "batch"), required=True)
    ap.add_argument("--resources", default=str(Z.RESOURCES))
    ap.add_argument("--exe", required=True)
    ap.add_argument("--group", choices=("A", "B"), required=True)
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--scenarios", default="S1,S2")
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    r = bench(a.label, a.script, Path(a.resources), a.exe, a.group, a.runs, tuple(a.scenarios.split(",")))
    Path(a.out).write_text(json.dumps(r, ensure_ascii=False, indent=1), encoding="utf-8")
    for scn, d in r["runs"].items():
        print(scn, a.label, a.script, a.group, "success", d["success"], "median", json.dumps(d["median"], ensure_ascii=False))


if __name__ == "__main__":
    main()
