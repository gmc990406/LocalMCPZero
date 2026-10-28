"""阶段 2：T014 MCP 自愈（ServiceSupervisor：退避、单飞、上限放弃、探针恢复、对隔离实例的 MCP ping）"""
import json
import os
import subprocess
import tempfile
from pathlib import Path

import pytest
import zvfix_env as Z
from conftest import stub_helper_cmd

HARNESS = Path(__file__).resolve().parents[1] / "supervisor_harness" / "SupervisorHarness.csproj"


def test_t014_supervisor_self_heal():
    out = Path(os.environ.get("ZVFIX_HARNESS_OUT") or (Path(tempfile.gettempdir()) / "zvfix_build_harness"))   # 只构建到 %TEMP%；并行时用不同目录
    b = subprocess.run(["dotnet", "build", str(HARNESS), "-c", "Debug", "--artifacts-path", str(out), "-nologo", "-v", "q"],
                       capture_output=True, text=True, encoding="utf-8", errors="replace", creationflags=0x08000000)
    assert b.returncode == 0, b.stdout[-3000:] + b.stderr[-2000:]
    exe = next(out.rglob("SupervisorHarness.exe"))
    inst = Z.Isolated("stage2_t014", zero_exe=stub_helper_cmd(Z.env_root() / "stub")).start()
    try:
        env = dict(os.environ, ZVFIX_PORT=str(inst.port), ZVFIX_TOKEN=inst.token)
        r = subprocess.run([str(exe)], capture_output=True, text=True, encoding="utf-8", errors="replace",
                           env=env, timeout=180, creationflags=0x08000000)
        assert inst.token not in r.stdout + r.stderr
        res = json.loads(r.stdout[r.stdout.index("{"):])
        Z.save_artifact("t014_supervisor.json", res)
        bad = [x for x in res["results"] if not x["ok"]]
        assert r.returncode == 0 and not bad, json.dumps(bad, ensure_ascii=False)
        assert "ZERO-HealthProbe" not in (inst.root / "diagnostics" / "requests.jsonl").read_text(encoding="utf-8", errors="replace") \
            if (inst.root / "diagnostics" / "requests.jsonl").exists() else True
    finally:
        inst.stop()
