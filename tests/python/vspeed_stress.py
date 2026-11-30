"""AC-17 batch 版并发压测：同一隔离实例上 2 个会话并发、连续跑 S1 batch（默认 10 分钟）。

检查：server.log 无 "database is locked"；每个成功的 S1 batch 恰好留下 4 条 ui_actions(tool=visual_batch) 审计
和 4 条 visual_events(batch_step)，审计总数 = 客户端成功步骤数（不丢审计）；前台窗口不变。
用法：python vspeed_stress.py --exe <隔离构建 ZERO.exe> --minutes 10 --out <目录>
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import zvfix_env as Z  # noqa: E402
import vspeed_bench as VB  # noqa: E402


def _ppid_map() -> dict:
    """pid -> 父 pid（Toolhelp 快照，只读）"""
    import ctypes
    from ctypes import wintypes

    class PE(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                    ("th32DefaultHeapID", ctypes.c_void_p), ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                    ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD),
                    ("szExeFile", ctypes.c_char * 260)]
    k = ctypes.windll.kernel32
    k.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
    snap = k.CreateToolhelp32Snapshot(2, 0)
    e = PE()
    e.dwSize = ctypes.sizeof(PE)
    out = {}
    ok = k.Process32First(ctypes.c_void_p(snap), ctypes.byref(e))
    while ok:
        out[e.th32ProcessID] = e.th32ParentProcessID
        ok = k.Process32Next(ctypes.c_void_p(snap), ctypes.byref(e))
    k.CloseHandle(ctypes.c_void_p(snap))
    return out


def _fg_pid() -> int:
    import ctypes
    from ctypes import wintypes
    pid = wintypes.DWORD()
    ctypes.windll.user32.GetWindowThreadProcessId(ctypes.windll.user32.GetForegroundWindow(), ctypes.byref(pid))
    return pid.value


def _ours(pid: int, me: int) -> bool:
    """pid 是否为本脚本进程树中的进程（测试窗口、无头浏览器、隔离服务、Helper）"""
    m = _ppid_map()
    seen = set()
    while pid and pid not in seen:
        if pid == me:
            return True
        seen.add(pid)
        pid = m.get(pid, 0)
    return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--exe", required=True)
    ap.add_argument("--minutes", type=float, default=10)
    ap.add_argument("--sessions", type=int, default=2)
    ap.add_argument("--scenario", choices=("S1", "S2"), default="S1")
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    inst = Z.Isolated("vspeed_stress", zero_exe=a.exe, policy={"ui.max_actions_per_min": "30"}).start()
    site = VB.FormSite()
    end = time.time() + a.minutes * 60
    rows, errs, lock = [], [], threading.Lock()
    d0 = VB.desktop_state()
    fg = {"samples": 0, "changes": 0, "ours": [], "last": _fg_pid()}
    stop_poll = threading.Event()

    def poll():                      # AC-20：每 50ms 取前台进程，记录是否落到本脚本启动的进程上
        me = os.getpid()
        while not stop_poll.is_set():
            p = _fg_pid()
            fg["samples"] += 1
            if p != fg["last"]:
                fg["changes"] += 1
                fg["last"] = p
                if _ours(p, me):
                    fg["ours"].append({"ts": round(time.time(), 1), "pid": p})
            stop_poll.wait(0.05)

    poller = threading.Thread(target=poll, daemon=True)
    poller.start()

    def worker(k: int):
        n = 0
        while time.time() < end:
            n += 1
            try:
                r = (VB.run_s1(inst, "batch", f"zvfix-vspeed-stress-{k}") if a.scenario == "S1"
                     else VB.run_s2(inst, "batch", f"zvfix-vspeed-stress-{k}", site.url))
                r.pop("log", None)
            except Exception as e:  # noqa: BLE001
                r = {"ok": False, "error": f"{type(e).__name__}: {str(e)[:300]}"}
            r.update(worker=k, n=n, ts=round(time.time(), 1))
            with lock:
                rows.append(r)
                if not r.get("ok"):
                    errs.append(r)

    try:
        ths = [threading.Thread(target=worker, args=(k,)) for k in range(a.sessions)]
        for t in ths:
            t.start()
        for t in ths:
            t.join()
        stop_poll.set()
        poller.join()
        time.sleep(1)
        ok_runs = sum(1 for r in rows if r.get("ok"))
        audits = inst.gov("SELECT COUNT(*) AS n FROM ui_actions WHERE tool='visual_batch'")[0]["n"]
        audits_ok = inst.gov("SELECT COUNT(*) AS n FROM ui_actions WHERE tool='visual_batch' AND ok=1")[0]["n"]
        events = inst.gov("SELECT COUNT(*) AS n FROM visual_events WHERE event='batch_step'")[0]["n"]
        log = inst.log_path.read_text(encoding="utf-8", errors="replace")
    finally:
        inst.stop()
        site.close()
    d1 = VB.desktop_state()
    locked = log.count("database is locked")
    expect = ok_runs * len(VB.S1_STEPS if a.scenario == "S1" else VB.S2_STEPS)
    checks = {"no_database_locked": locked == 0, "all_runs_ok": not errs,
              "audit_matches_steps": audits_ok == expect and events >= expect, "foreground_never_ours": not fg["ours"]}
    summ = {"minutes": a.minutes, "sessions": a.sessions, "runs": len(rows), "ok_runs": ok_runs, "expected_steps": expect,
            "ui_actions_visual_batch": audits, "ui_actions_ok": audits_ok, "batch_step_events": events, "database_locked": locked,
            "foreground": {k: v for k, v in fg.items() if k != "last"}, "fg_start_end_equal": d0.get("fg") == d1.get("fg"),
            "cursor_start_end_equal": d0.get("cursor") == d1.get("cursor"), "errors": errs[:10], "checks": checks, "pass": all(checks.values())}
    (out / "summary.json").write_text(json.dumps(summ, ensure_ascii=False, indent=1), encoding="utf-8")
    (out / "runs.jsonl").write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
    print(json.dumps({k: v for k, v in summ.items() if k != "errors"}, ensure_ascii=False))
    sys.exit(0 if summ["pass"] else 1)


if __name__ == "__main__":
    main()
