"""AC-17 batch 版并发压测：同一隔离实例上 2 个会话并发、连续跑 S1 batch（默认 10 分钟）。

检查：server.log 无 "database is locked"；每个成功的 S1 batch 恰好留下 4 条 ui_actions(tool=visual_batch) 审计
和 4 条 visual_events(batch_step)，审计总数 = 客户端成功步骤数（不丢审计）；前台窗口不变。
用法：python vspeed_stress.py --exe <隔离构建 ZERO.exe> --minutes 10 --out <目录>
"""
from __future__ import annotations

import argparse
import json
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import zvfix_env as Z  # noqa: E402
import vspeed_bench as VB  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--exe", required=True)
    ap.add_argument("--minutes", type=float, default=10)
    ap.add_argument("--sessions", type=int, default=2)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    inst = Z.Isolated("vspeed_stress", zero_exe=a.exe, policy={"ui.max_actions_per_min": "30"}).start()
    end = time.time() + a.minutes * 60
    rows, errs, lock = [], [], threading.Lock()
    d0 = VB.desktop_state()

    def worker(k: int):
        n = 0
        while time.time() < end:
            n += 1
            try:
                r = VB.run_s1(inst, "batch", f"zvfix-vspeed-stress-{k}")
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
        time.sleep(1)
        ok_runs = sum(1 for r in rows if r.get("ok"))
        audits = inst.gov("SELECT COUNT(*) AS n FROM ui_actions WHERE tool='visual_batch'")[0]["n"]
        audits_ok = inst.gov("SELECT COUNT(*) AS n FROM ui_actions WHERE tool='visual_batch' AND ok=1")[0]["n"]
        events = inst.gov("SELECT COUNT(*) AS n FROM visual_events WHERE event='batch_step'")[0]["n"]
        log = inst.log_path.read_text(encoding="utf-8", errors="replace")
    finally:
        inst.stop()
    d1 = VB.desktop_state()
    locked = log.count("database is locked")
    expect = ok_runs * len(VB.S1_STEPS)
    checks = {"no_database_locked": locked == 0, "all_runs_ok": not errs,
              "audit_matches_steps": audits_ok == expect and events >= expect, "foreground_unchanged": d0.get("fg") == d1.get("fg")}
    summ = {"minutes": a.minutes, "sessions": a.sessions, "runs": len(rows), "ok_runs": ok_runs, "expected_steps": expect,
            "ui_actions_visual_batch": audits, "ui_actions_ok": audits_ok, "batch_step_events": events, "database_locked": locked,
            "errors": errs[:10], "checks": checks, "pass": all(checks.values())}
    (out / "summary.json").write_text(json.dumps(summ, ensure_ascii=False, indent=1), encoding="utf-8")
    (out / "runs.jsonl").write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
    print(json.dumps({k: v for k, v in summ.items() if k != "errors"}, ensure_ascii=False))
    sys.exit(0 if summ["pass"] else 1)


if __name__ == "__main__":
    main()
