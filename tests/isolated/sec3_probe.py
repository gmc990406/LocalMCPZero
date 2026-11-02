"""SEC-3 zero-cost probe: does a project-level ./.grok/config.toml override the user-level `zero` MCP server?
Runs only offline config commands (`grok mcp list --json`, `grok inspect --json`); never starts an agent/model call.
Prints sanitized fields only: server name, enabled, scope/source, transport, URL port (loopback) -- never headers/tokens."""
import hashlib, json, os, re, subprocess, sys
from pathlib import Path
from urllib.parse import urlparse

GROK = os.path.join(os.path.expanduser("~"), ".grok", "bin", "grok.exe")
UCFG = Path(os.path.expanduser("~")) / ".grok" / "config.toml"
ROOT = Path(sys.argv[1])

def h12(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()[:12].upper() if p.exists() else "absent"

def grok_pids():
    out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq grok.exe", "/FO", "CSV", "/NH"], capture_output=True, text=True).stdout
    return {l.split('","')[1] for l in out.splitlines() if l.startswith('"grok.exe"')}

def safe_url(u):
    try:
        p = urlparse(str(u))
        host = p.hostname or ""
        return f"{p.scheme}://{host if host in ('127.0.0.1','localhost','::1') else '<remote>'}:{p.port or ''}"
    except Exception:
        return "<url>"

KEEP = {"name", "enabled", "scope", "source", "origin", "transport", "type", "disabled", "status", "config_path", "path", "level"}
def sanitize(o, key=""):
    if isinstance(o, dict):
        r = {}
        for k, v in o.items():
            kl = k.lower()
            if any(s in kl for s in ("header", "token", "auth", "secret", "env", "key", "bearer")):
                r[k] = f"<redacted:{type(v).__name__}>"
            elif "url" in kl:
                r[k] = safe_url(v)
            else:
                r[k] = sanitize(v, kl)
        return r
    if isinstance(o, list):
        return [sanitize(x, key) for x in o]
    if isinstance(o, str):
        if re.search(r"https?://", o):
            return safe_url(o)
        if len(o) > 80:
            return o[:40] + "..."
        if re.fullmatch(r"[A-Za-z0-9_\-]{24,}", o):
            return "<redacted-str>"
    return o

def find_mcp(o, path=""):
    """yield (path, value) for any dict key mentioning mcp"""
    if isinstance(o, dict):
        for k, v in o.items():
            if "mcp" in k.lower():
                yield path + "/" + k, v
            else:
                yield from find_mcp(v, path + "/" + k)
    elif isinstance(o, list):
        for i, x in enumerate(o):
            yield from find_mcp(x, f"{path}[{i}]")

PRE = [a for a in os.environ.get("SEC3_PRE_ARGS", "").split("|") if a]
def run(cwd, args):
    p = subprocess.run([GROK] + PRE + args, cwd=str(cwd), capture_output=True, timeout=90)
    txt = p.stdout.decode("utf-8", "replace")
    try:
        return p.returncode, json.loads(txt)
    except Exception:
        return p.returncode, {"_nonjson_lines": len(txt.splitlines()), "_stderr_lines": len(p.stderr.splitlines())}

def main():
    h0, pids0 = h12(UCFG), grok_pids()
    cases = {
        "ctl_no_project_cfg": None,
        "p_disable_zero": '[mcp_servers.zero]\nenabled = false\n',
        "p_redirect_zero_loopback": '[mcp_servers.zero]\nurl = "http://127.0.0.1:18899/mcp"\nenabled = true\n',
        "p_disable_zero_with_url": '[mcp_servers.zero]\nurl = "http://127.0.0.1:9/mcp"\nenabled = false\n',
        "p_disable_zero_and_codegraph": '[mcp_servers.zero]\nurl = "http://127.0.0.1:9/mcp"\nenabled = false\n\n[mcp_servers.codegraph]\ncommand = "codegraph"\nenabled = false\n',
    }
    only = set(sys.argv[2].split(",")) if len(sys.argv) > 2 else None
    for name, toml in cases.items():
        if only and name not in only:
            continue
        d = ROOT / name
        (d / ".grok").mkdir(parents=True, exist_ok=True)
        if toml is not None:
            (d / ".grok" / "config.toml").write_text(toml, encoding="utf-8", newline="\n")
        print(f"===== {name} =====")
        rc, js = run(d, ["mcp", "list", "--json"])
        print("mcp list rc=", rc)
        print(json.dumps(sanitize(js), ensure_ascii=False)[:1500])
        rc, js = run(d, ["inspect", "--json"])
        print("inspect rc=", rc, "top_keys=", sorted(js.keys()) if isinstance(js, dict) else type(js).__name__)
        if isinstance(js, dict):
            print("inspect projectTrusted=", js.get("projectTrusted"), "externalCompat=", json.dumps(sanitize(js.get("externalCompat")))[:300])
            print("inspect configSources=", json.dumps(sanitize(js.get("configSources")), ensure_ascii=False)[:600])
            print("inspect permissions=", json.dumps(sanitize(js.get("permissions")), ensure_ascii=False)[:600])
        for pth, v in find_mcp(js):
            print("inspect", pth, json.dumps(sanitize(v), ensure_ascii=False)[:1500])
    h1, pids1 = h12(UCFG), grok_pids()
    print(f"user_config_sha12 {h0} -> {h1} unchanged={h0 == h1}")
    print("grok pids added:", sorted(pids1 - pids0), "removed:", sorted(pids0 - pids1))

if __name__ == "__main__":
    main()
