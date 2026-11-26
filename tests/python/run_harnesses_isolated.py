"""在隔离环境里跑 3 个 .NET 测试程序（SupervisorHarness / GrokConfigHarness / StorageHarness）。

ZERO 的 shell 会注入 ZERO_DATA_ROOT 等生产存储路径；StorageHarness 会在 ZERO_DATA_ROOT 旁边建迁移夹具并做迁移，
所以必须剥掉所有 MCP_* / ZERO_* 变量，并把 ZERO_DATA_ROOT 指向一个全新的临时目录。
SupervisorHarness 的 MCP ping 用一个隔离实例（独立端口、内存 Token，Token 不打印）。
用法：python tests/python/run_harnesses_isolated.py --exe <隔离构建的 ZERO.exe> --out <日志目录>
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
_np = [x for x in os.environ.get("NO_PROXY", "").split(",") if x]          # 只连本机回环：绕开系统代理
os.environ["NO_PROXY"] = os.environ["no_proxy"] = ",".join(dict.fromkeys(_np + ["127.0.0.1", "localhost", "::1"]))
sys.path.insert(0, str(HERE))
import zvfix_env as Z  # noqa: E402

REPO = HERE.parent.parent


def clean_env() -> dict:
    return {k: v for k, v in os.environ.items() if not k.startswith(("MCP_", "ZERO_"))}


def run(name: str, project: str, env: dict, out: Path) -> dict:
    t0 = time.time()
    r = subprocess.run(["dotnet", "run", "--project", str(REPO / project)], cwd=str(REPO), env=env, capture_output=True,
                       text=True, encoding="utf-8", errors="replace", creationflags=0x08000000 if os.name == "nt" else 0)
    (out / f"{name}.log").write_text(r.stdout + "\n--- stderr ---\n" + r.stderr, encoding="utf-8")
    return {"name": name, "exit": r.returncode, "pass": r.returncode == 0, "seconds": round(time.time() - t0, 1)}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--exe", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    res = []
    inst = Z.Isolated("harness_supervisor", zero_exe=a.exe).start()
    try:
        env = clean_env()
        env.update(ZVFIX_PORT=str(inst.port), ZVFIX_TOKEN=inst.token)
        res.append(run("SupervisorHarness", "tests/supervisor_harness/SupervisorHarness.csproj", env, out))
    finally:
        inst.stop()
    res.append(run("GrokConfigHarness", "tests/isolated/GrokConfigHarness", clean_env(), out))
    root = Path(tempfile.mkdtemp(prefix="zspeed_storage_h_", dir=os.environ.get("ZSPEED_TMP") or None)) / "ZERO-Data"
    env = clean_env()
    env["ZERO_DATA_ROOT"] = str(root)
    res.append(run("StorageHarness", "tests/isolated/StorageHarness", env, out))
    summ = {"results": res, "storage_root": str(root), "pass": all(r["pass"] for r in res)}
    (out / "summary.json").write_text(json.dumps(summ, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps(summ, ensure_ascii=False, indent=1))
    sys.exit(0 if summ["pass"] else 1)


if __name__ == "__main__":
    main()
