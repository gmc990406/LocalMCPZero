"""AC-16 编码耗时对比：同一画面（自己的离屏测试窗口 PrintWindow 截一帧），改前 = 旧 zero_ui._rgb + _png(level 6)，
改后 = 新 zero_ui._rgb + _png(level 1)。各重复 N 次取中位数。另用一帧 1920×1080 合成界面图对比，避免窗口太小时差异不明显。
用法：python vspeed_encode.py --old <b0bbcf1 Resources> --new <新 Resources> --out x.json
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import statistics
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))


def load(name: str, res: Path):
    sys.path.insert(0, str(res))
    try:
        spec = importlib.util.spec_from_file_location(name, res / "zero_ui.py")
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        return m
    finally:
        sys.path.remove(str(res))


def bench(fn, n):
    ts = []
    for _ in range(n):
        t0 = time.perf_counter()
        fn()
        ts.append((time.perf_counter() - t0) * 1000)
    return round(statistics.median(ts), 2)


def synth(w=1920, h=1080) -> bytes:
    row = bytearray()
    for x in range(w):
        v = 240 if (x // 160) % 2 else 250
        row += bytes((v, v, v, 255))
    out = bytearray()
    for y in range(h):
        r = bytearray(row)
        if y % 40 < 22:                       # 模拟一行行文字/控件
            for x in range(40, w - 40, 7):
                if (x * 31 + y * 17) % 5 < 2:
                    r[x * 4:x * 4 + 3] = b"\x30\x30\x30"
        out += r
    return bytes(out)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--old", required=True)
    ap.add_argument("--new", required=True)
    ap.add_argument("--n", type=int, default=15)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    old, new = load("zero_ui_old", Path(a.old)), load("zero_ui_new", Path(a.new))
    from s3util import FixtureWindow
    w = FixtureWindow()
    try:
        bgra, W, H, ow, oh = new.capture(w.hwnd, 0)
    finally:
        w.close()
    res = {}
    for label, (buf, bw, bh) in {"fixture_window": (bgra, ow, oh), "synthetic_1920x1080": (synth(), 1920, 1080)}.items():
        o = bench(lambda: old._png(old._rgb(buf), bw, bh), a.n)
        n = bench(lambda: new._png(new._rgb(buf), bw, bh, 1), a.n)
        res[label] = {"size": [bw, bh], "old_ms": o, "new_ms": n, "reduction_pct": round((1 - n / o) * 100, 1) if o else None}
    res["pass"] = all(v["reduction_pct"] >= 50 for v in res.values() if isinstance(v, dict))
    Path(a.out).write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps(res, ensure_ascii=False))


if __name__ == "__main__":
    main()
