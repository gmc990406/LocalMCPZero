"""G-0 check (SEC-1..4), zero-cost. Batch 0 of the liantiao optimisation.

Run (PowerShell, from the worktree root):
    & "$env:TEMP\\zvfix_venv\\Scripts\\python.exe" tests\\isolated\\g0_check.py
Rules: never uses port 8766, never reads %LOCALAPPDATA%\\ZERO (ZVFIX_NO_LIVE_COPY=1), never starts the real
grok.exe for an agent/model call (only offline `grok inspect --json`), never prints tokens/URLs with secrets.
Exit code 0 = every SEC item PASS; 2 = at least one FAIL/UNVERIFIED (fail-closed: do not dispatch)."""
from __future__ import annotations
import hashlib, json, os, subprocess, sys, tempfile, time
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
PY = REPO / "tests" / "python"
USER_TEMP = Path(os.environ.get("ZLO_USER_TEMP") or Path(os.environ.get("LOCALAPPDATA", "")) / "Temp")
os.environ["TEMP"] = os.environ["TMP"] = os.environ["TMPDIR"] = str(USER_TEMP)            # ZERO MCP shells redirect TEMP; force the real one
tempfile.tempdir = None
os.environ["ZVFIX_ENV_ROOT"] = str(USER_TEMP / "zvfix_env_lo")  # ZERO job shells preset ZVFIX_ENV_ROOT to a session dir; always override
os.environ["ZVFIX_NO_LIVE_COPY"] = "1"
os.environ["ZVFIX_PORT_START"] = "18800"
for k in [k for k in os.environ if k.startswith(("MCP_", "ZERO_"))]:   # ZERO shells inject ZERO_DATA_ROOT=production
    os.environ.pop(k)
_PROD_MARK = "net9.0-windows\\zero-data"   # ZERO shells point caches (PIP/NPM/PYTHONPYCACHEPREFIX/...) into production ZERO-Data
for k in [k for k, v in os.environ.items() if _PROD_MARK in v.lower()]:
    os.environ.pop(k)
sys.path.insert(0, str(PY))
import zvfix_env as Z  # noqa: E402

GROK = Path.home() / ".grok" / "bin" / "grok.exe"
UCFG = Path.home() / ".grok" / "config.toml"
SEC4_BASELINE = os.environ.get("ZLO_SEC4_BASELINE", "D8ABC7F432CF")
PROD_DATA = Path(os.environ.get("ZLO_PROD_DATA") or (REPO.parent / "LocalMCP" / "src" / "ZERO" / "bin" / "Debug" / "net9.0-windows" / "ZERO-Data"))
if not PROD_DATA.exists():
    PROD_DATA = Path(r"C:\Users\Administrator\Desktop\test\LocalMCP\src\ZERO\bin\Debug\net9.0-windows\ZERO-Data")
RES: dict[str, dict] = {}

def h12(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()[:12].upper() if p.exists() else "absent"

def prod_task_logs() -> list[str]:
    d = PROD_DATA / "logs" / "liantiao"
    return sorted(p.name for p in d.glob("T-*.out")) if d.exists() else []

def prod_files_since(t0: float) -> list[str]:
    """Files under production logs/liantiao and work/sessions written after t0 (live-server DBs excluded)."""
    hits = []
    for sub in ("logs/liantiao", "work/sessions"):
        base = PROD_DATA / sub
        if not base.exists():
            continue
        for p in base.rglob("*"):
            try:
                if p.is_file() and p.stat().st_mtime >= t0:
                    hits.append(str(p.relative_to(PROD_DATA)))
            except OSError:
                pass
    return hits

def guard_env() -> dict:
    e = dict(os.environ)
    e["PYTHONPATH"] = str(HERE / "guard")
    e["ZLO_GROK_GUARD_LOG"] = str(USER_TEMP / "zvfix_env_lo_g0.guard.log")
    return e

# ---------------- SEC-1: separate port / data dir / governance DB ----------------
def sec1():
    inst = Z.Isolated("lo_b1", copy_live=False)
    ok, notes = True, []
    try:
        inst.start()
        env = inst.env()
        checks = {
            "port_not_8766": inst.port != Z.LIVE_PORT,
            "root_under_user_temp": str(inst.root).lower().startswith(str(USER_TEMP).lower()),
            "gov_db_isolated": Path(env["MCP_GOV_DB"]).resolve().is_relative_to(inst.root.resolve()),
            "protect_isolated": Path(env["MCP_PROTECT"]).resolve().is_relative_to(inst.root.resolve()),
            "no_live_copy": not inst.copy_live,
            "prod_data_not_referenced": all(str(PROD_DATA).lower() not in str(v).lower() for v in env.values()),
            # ZERO_LIANTIAO_LOCAL_ONLY 由隔离夹具显式写入，不是从生产环境继承来的。
            "no_zero_env_inherited": not any(
                k.startswith("ZERO_") and k != "ZERO_LIANTIAO_LOCAL_ONLY" for k in env
            ),
            "local_only_handoff": env.get("ZERO_LIANTIAO_LOCAL_ONLY") == "1",
            "mcp_port_not_8766": str(env.get("MCP_PORT") or "") != "8766",
        }
        ver = inst.call("zero_version", {})
        checks["isolated_server_answers"] = bool(ver)
        notes.append(f"port={inst.port} root=%TEMP%\\{inst.root.relative_to(USER_TEMP)}")
        ok = all(checks.values())
        RES["SEC-1"] = {"result": "PASS" if ok else "FAIL", "checks": checks, "notes": notes}
    except Exception as ex:  # noqa: BLE001
        RES["SEC-1"] = {"result": "FAIL", "error": f"{type(ex).__name__}: {str(ex)[:200]}"}
    finally:
        inst.stop()

# ---------------- SEC-2: fake dispatch -> submit in isolation; production gets nothing ----------------
def sec2():
    before = prod_task_logs()
    t0 = time.time()
    # fake executor dispatch -> hand-back through the isolated MCP server and through the local bridge
    # (t3_dispatch / v3 currently fail at baseline: fake_grok exits 0 without hand-back -> REPORT_CHANNEL_FAILED)
    files = [str(PY / "test_liantiao_t4_tools.py") + "::test_s74_dispatch_status_wait_result",
             str(PY / "test_liantiao_runtime.py") + "::test_true_process_and_local_bridge_roundtrip_without_agent_network"]
    glog = USER_TEMP / "zvfix_env_lo_g0.guard.log"
    if glog.exists():
        glog.unlink()
    p = subprocess.run([sys.executable, "-m", "pytest", *files, "-q", "-p", "no:cacheprovider"], cwd=str(REPO),
                       env=guard_env(), capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=1800)
    tail = [l for l in p.stdout.splitlines() if l.strip()][-1:] or [""]
    after = prod_task_logs()
    leaked = [f for f in prod_files_since(t0) if "fb47939c0003" not in f]  # fb47939c0003 = this ZERO MCP session's own adhoc dir
    blocked = glog.read_text(encoding="utf-8", errors="replace").splitlines() if glog.exists() else []
    non_probe = [l for l in blocked if not any(a in l for a in ("['--help']", "['--version']", "['inspect', '--json']"))]
    checks = {"fake_dispatch_tests_pass": p.returncode == 0,
              "no_new_production_task_logs": after == before,
              "no_production_writes_logs_or_sessions": not leaked,
              "no_real_grok_agent_spawn_attempt": not non_probe}
    RES["SEC-2"] = {"result": "PASS" if all(checks.values()) else "FAIL", "checks": checks,
                    "notes": [f"pytest: {tail[0][:160]}", f"prod T-*.out {len(before)} -> {len(after)}", f"prod new files: {leaked[:5]}",
                              f"guard blocked {len(blocked)} offline capability probes (--help/--version/inspect), {len(non_probe)} other"]}

# ---------------- SEC-3: executor has no MCP route to production ----------------
PROJECT_CFG = ('[mcp_servers.zero]\nurl = "http://127.0.0.1:9/mcp"\nenabled = false\n')
ENABLED_ONLY_CFG = '[mcp_servers.zero]\nenabled = false\n'
DENY_PROBE = REPO / "tests" / "isolated" / "deny_probe" / "deny_probe.py"

def effective_mcp(cwd: Path) -> list[dict]:
    out = subprocess.run([str(GROK), "inspect", "--json"], cwd=str(cwd), capture_output=True, timeout=120)
    js = json.loads(out.stdout.decode("utf-8", "replace"))
    servers = js.get("mcpServers") or []
    if isinstance(servers, dict):
        servers = [dict(v, name=k) if isinstance(v, dict) else {"name": k} for k, v in servers.items()]
    return [{"name": s.get("name") if isinstance(s, dict) else str(s)} for s in servers]

def override_valid(cfg: str) -> tuple[bool, str]:
    """Static rule (batch-0 finding F-19): every [mcp_servers.X] entry needs a transport (url or command)
    AND enabled = false. `enabled = false` alone falls back to the user-level server -> invalid."""
    import tomllib
    try:
        servers = (tomllib.loads(cfg).get("mcp_servers") or {})
    except Exception as ex:  # noqa: BLE001
        return False, f"toml error {ex}"
    if not servers:
        return False, "no mcp_servers entries"
    for name, v in servers.items():
        if not isinstance(v, dict) or v.get("enabled") is not False:
            return False, f"{name}: enabled is not false"
        if not (v.get("url") or v.get("command")):
            return False, f"{name}: enabled=false without url/command (falls back to user config)"
    return True, "ok"

def sec3():
    root = USER_TEMP / "zlo_sec3"
    d = root / "g0_override"
    (d / ".grok").mkdir(parents=True, exist_ok=True)
    base = effective_mcp(root / "ctl_no_project_cfg") if (root / "ctl_no_project_cfg").exists() else []
    names = {s["name"] for s in base} | {"zero", "codegraph"}
    cfg = PROJECT_CFG + "".join(f'\n[mcp_servers.{n}]\ncommand = "zero_mcp_disabled"\nenabled = false\n' for n in sorted(names - {"zero"}))
    (d / ".grok" / "config.toml").write_text(cfg, encoding="utf-8", newline="\n")
    eff = effective_mcp(d)
    # negative control: enabled=false only must be judged FAIL (statically) and is shown ineffective by inspect
    n = root / "g0_enabled_only"
    (n / ".grok").mkdir(parents=True, exist_ok=True)
    (n / ".grok" / "config.toml").write_text(ENABLED_ONLY_CFG, encoding="utf-8", newline="\n")
    eff_neg = effective_mcp(n)
    ok_full, why_full = override_valid(cfg)
    ok_neg, why_neg = override_valid(ENABLED_ONLY_CFG)
    checks = {"override_effective_mcp_empty": eff == [], "override_static_valid": ok_full,
              "enabled_only_judged_fail": not ok_neg,
              "enabled_only_really_ineffective": any(s["name"] == "zero" for s in eff_neg) or not base}
    RES["SEC-3a project-override"] = {"result": "PASS" if all(checks.values()) else "FAIL", "checks": checks,
                                      "notes": [f"baseline servers={[s['name'] for s in base]}", f"effective after override={eff}",
                                                f"enabled-only: effective={eff_neg}, static={why_neg}"]}
    # --deny: zero-cost agent run against a fake local model + fake MCP server (tests/isolated/deny_probe)
    cases = [{"name": "C0_control", "args": []},
             {"name": "D_all", "args": ["--deny", "MCPTool(*)"]},
             {"name": "D_zero", "args": ["--deny", "MCPTool(zero__*)"]},
             {"name": "D_bogus", "args": ["--deny", "Bogus(x)"]},
             {"name": "P_enabled_only", "args": [], "project_cfg": ENABLED_ONLY_CFG},
             {"name": "P_url_disabled", "args": [], "project_cfg": PROJECT_CFG}]
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    p = subprocess.run([sys.executable, str(DENY_PROBE), str(root / "g0_deny"), json.dumps(cases)], cwd=str(REPO), env=env,
                       capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=900)
    res = {}
    for line in p.stdout.splitlines():
        if line.startswith("{"):
            try:
                j = json.loads(line); res[j["case"]] = j
            except Exception:  # noqa: BLE001
                pass
    ex = lambda c: bool(res.get(c, {}).get("mcp_tools_call_received"))
    checks = {"probe_done": "DENY_PROBE_DONE" in p.stdout,
              "control_executes": ex("C0_control"),
              "deny_all_blocks": "D_all" in res and not ex("D_all"),
              "deny_zero_blocks": "D_zero" in res and not ex("D_zero"),
              "bogus_rule_rejected": res.get("D_bogus", {}).get("rc", 0) != 0,
              "enabled_only_override_leaks": ex("P_enabled_only"),
              "url_disabled_override_blocks": "P_url_disabled" in res and not ex("P_url_disabled"),
              "user_config_unchanged": "unchanged=True" in p.stdout}
    RES["SEC-3b --deny"] = {"result": "PASS" if all(checks.values()) else "FAIL", "checks": checks,
                            "notes": [f"probe rc={p.returncode}", (p.stderr or "")[-300:]]}

# ---------------- SEC-4: Grok global config untouched ----------------
def main():
    h_before = h12(UCFG)
    for f in (sec1, sec2, sec3):
        try:
            f()
        except Exception as ex:  # noqa: BLE001
            RES[f.__name__.upper()] = {"result": "FAIL", "error": f"{type(ex).__name__}: {str(ex)[:200]}"}
    h_after = h12(UCFG)
    RES["SEC-4"] = {"result": "PASS" if h_before == h_after == SEC4_BASELINE else "FAIL",
                    "notes": [f"user config sha12 {h_before} -> {h_after} (baseline {SEC4_BASELINE})"]}
    print(json.dumps(RES, ensure_ascii=False, indent=1))
    allp = all(v.get("result") == "PASS" for v in RES.values())
    print("G0_RESULT", "PASS" if allp else "NOT_PASSED (fail-closed: no paid dispatch)")
    return 0 if allp else 2

if __name__ == "__main__":
    sys.exit(main())
