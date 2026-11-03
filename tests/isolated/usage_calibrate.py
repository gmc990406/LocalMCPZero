"""Batch-0 (read-only): reconcile per-call `usage` events vs the `end` event in Grok .out logs,
and back-solve unit prices from total_cost_usd. Prints numbers only (no session ids, signatures, text)."""
import json, sys, glob, os, itertools
from pathlib import Path

LOGDIR = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(".")
F = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens", "reasoning_tokens")

def load(p):
    ev = []
    with open(p, "rb") as f:
        for line in f:
            line = line.strip()
            if not line.startswith(b"{"):
                continue
            try:
                ev.append(json.loads(line))
            except Exception:
                pass
    return ev

rows = []
for p in sorted(LOGDIR.glob("T-*.out")):
    ev = load(p)
    us = [e for e in ev if e.get("type") == "usage"]
    end = [e for e in ev if e.get("type") == "end"]
    s = {k: 0 for k in F}
    for e in us:
        u = e.get("usage") if isinstance(e.get("usage"), dict) else e
        for k in F:
            s[k] += int(u.get(k) or 0)
    r = {"task": p.stem, "n_usage": len(us), "has_end": bool(end), "sum": s}
    if end:
        e = end[-1]
        u = e.get("usage") or {}
        r["end"] = {k: int(u.get(k) or 0) for k in F + ("total_tokens",)}
        r["cost"] = e.get("total_cost_usd"); r["ticks"] = e.get("total_cost_usd_ticks")
        r["num_turns"] = e.get("num_turns")
        mu = e.get("modelUsage") or {}
        r["models"] = {m: {k: v for k, v in (d or {}).items() if isinstance(v, (int, float))} for m, d in mu.items()}
    rows.append(r)

print("== usage reconciliation ==")
for r in rows:
    line = f"{r['task']} usage_events={r['n_usage']} end={'Y' if r['has_end'] else 'N'}"
    if r["has_end"]:
        diff = {k: r["end"][k] - r["sum"][k] for k in F}
        ok = all(v == 0 for v in diff.values())
        e = r["end"]
        tot_wo_r = e["input_tokens"] + e["cache_read_input_tokens"] + e["cache_creation_input_tokens"] + e["output_tokens"]
        line += (f" match={'OK' if ok else 'DIFF ' + json.dumps({k: v for k, v in diff.items() if v})}"
                 f" total={e['total_tokens']} in+cr+cc+out={tot_wo_r} (+reasoning={tot_wo_r + e['reasoning_tokens']})"
                 f" reasoning<=output={e['reasoning_tokens'] <= e['output_tokens']} turns={r['num_turns']} cost={r['cost']} ticks={r['ticks']}")
    else:
        line += " sum=" + json.dumps(r["sum"])
    print(line)

print("== modelUsage ==")
for r in rows:
    for m, d in (r.get("models") or {}).items():
        print(r["task"], m, json.dumps(d, sort_keys=True))

# price back-solve: cost = a*in_uncached + b*cache_read + c*output (+ d*cache_creation if any)
# input_tokens semantics checked both ways: (A) input excludes cache_read, (B) input includes cache_read
data = [r for r in rows if r.get("has_end") and r.get("cost")]
print("== price back-solve (USD per 1M tokens) ==  tasks_with_cost=", len(data))
def solve(rows_, mode):
    import fractions
    X, y = [], []
    for r in rows_:
        e = r["end"]
        inp = e["input_tokens"] - (e["cache_read_input_tokens"] if mode == "B" else 0)
        X.append([inp, e["cache_read_input_tokens"], e["output_tokens"]]); y.append(float(r["cost"]))
    # least squares via normal equations (3x3)
    n = 3
    A = [[sum(X[i][a] * X[i][b] for i in range(len(X))) for b in range(n)] for a in range(n)]
    B = [sum(X[i][a] * y[i] for i in range(len(X))) for a in range(n)]
    M = [A[i] + [B[i]] for i in range(n)]
    for c in range(n):
        piv = max(range(c, n), key=lambda r_: abs(M[r_][c]))
        if abs(M[piv][c]) < 1e-30:
            return None
        M[c], M[piv] = M[piv], M[c]
        for r_ in range(n):
            if r_ != c:
                f = M[r_][c] / M[c][c]
                M[r_] = [M[r_][k] - f * M[c][k] for k in range(n + 1)]
    sol = [M[i][n] / M[i][i] for i in range(n)]
    res = [y[i] - sum(sol[k] * X[i][k] for k in range(n)) for i in range(len(X))]
    return [s * 1e6 for s in sol], res
for mode in ("A", "B"):
    out = solve(data, mode)
    if not out:
        print(mode, "singular / not enough independent tasks"); continue
    sol, res = out
    print(f"mode {mode} (input {'excl' if mode=='A' else 'incl'} cache_read): in={sol[0]:.4f} cache_read={sol[1]:.4f} out={sol[2]:.4f}  max_abs_residual_usd={max(abs(x) for x in res):.6f}")
# candidate check against common list prices
CANDS = {"p_in_0.20_cr_0.05_out_1.50": (0.20, 0.05, 1.50), "p_in_0.30_cr_0.075_out_0.50": (0.30, 0.075, 0.50),
         "p_in_3_cr_0.75_out_15": (3.0, 0.75, 15.0), "p_in_2_cr_0.5_out_10": (2.0, 0.5, 10.0)}
for r in data:
    e = r["end"]
    for mode in ("A", "B"):
        inp = e["input_tokens"] - (e["cache_read_input_tokens"] if mode == "B" else 0)
        for name, (a, b, c) in CANDS.items():
            est = (inp * a + e["cache_read_input_tokens"] * b + e["output_tokens"] * c) / 1e6
            if abs(est - float(r["cost"])) <= max(1e-6, 0.005 * float(r["cost"])):
                print("candidate-fit", r["task"], mode, name, f"est={est:.6f} cost={r['cost']}")
