"""汇总 vspeed_bench 结果（AC-2～AC-6）：每组每场景 3 次的调用次数、端到端、客户端侧耗时、服务端侧耗时中位数与降幅。

服务端侧耗时取隔离实例 history.db 的 calls.ms（每次工具调用在服务端的处理时长；改前版本没有 timings_ms，两边用同一口径），
不含 RATE_LIMITED 被拒的调用。每个场景第一段为预热，不计入。
用法：python vspeed_report.py --bench <zspeed_bench 目录> --env <ZVFIX_ENV_ROOT> --map base_old_A=vspeed_base_old_A ... --out x.json
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import statistics
from pathlib import Path


def segments(db: Path):
    c = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
    rows = c.execute("SELECT ts, tool, args, result, ok, ms FROM calls ORDER BY id").fetchall()
    c.close()
    seg = {"S1": [], "S2": []}
    cur, scn = None, None
    for ts, tool, args, res, ok, ms in rows:
        try:
            a = json.loads(args)
        except ValueError:
            a = {}
        s1_start = tool == "visual_start" and bool(a.get("hwnd")) and not a.get("browser_session")
        if tool == "browser_open" or s1_start:
            if cur is not None:
                seg[scn].append(cur)
            scn = "S2" if tool == "browser_open" else "S1"
            cur = {"ms": 0, "ok": False}
        if cur is None:
            continue
        if not ok and "RATE_LIMITED" in (res or ""):
            continue
        cur["ms"] += ms
        if tool == "visual_finish" and ok:
            cur["ok"] = True
    if cur is not None:
        seg[scn].append(cur)
    # 去掉预热（每个场景第一段），只统计成功的跑次
    return {k: [x["ms"] / 1000 for x in v[1:] if x["ok"]] for k, v in seg.items()}


def med(v):
    return round(statistics.median(v), 3) if v else None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bench", required=True)
    ap.add_argument("--env", required=True)
    ap.add_argument("--map", nargs="+", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    out = {}
    for m in a.map:
        name, inst = m.split("=")
        b = json.loads((Path(a.bench) / f"{name}.json").read_text(encoding="utf-8"))
        srv = segments(Path(a.env) / inst / "data" / "history.db")
        for scn, d in b["runs"].items():
            rows = d["rows"]
            ok_rows = [r for r in rows if r.get("ok")]
            out[f"{name}:{scn}"] = {"success": d["success"], "runs": len(rows),
                                    "calls": med([r["calls"] for r in ok_rows]), "e2e_s": med([r["e2e_s"] for r in ok_rows]),
                                    "client_local_s": med([r["local_s"] for r in ok_rows]), "server_local_s": med(srv.get(scn, [])),
                                    "server_local_runs": [round(x, 3) for x in srv.get(scn, [])],
                                    "e2e_runs": [r["e2e_s"] for r in rows], "rate_limited": sum(r.get("rate_limited", 0) for r in rows),
                                    "fg_unchanged": all(r.get("fg_unchanged", True) for r in ok_rows),
                                    "cursor_unchanged": all(r.get("cursor_unchanged", True) for r in ok_rows)}
    Path(a.out).write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    for k, v in out.items():
        print(k, json.dumps({x: v[x] for x in ("success", "calls", "e2e_s", "client_local_s", "server_local_s", "rate_limited", "fg_unchanged", "cursor_unchanged")}))


if __name__ == "__main__":
    main()
