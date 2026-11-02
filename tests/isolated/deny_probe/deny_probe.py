"""SEC-3 zero-cost probe of `grok --deny` against MCP tools (batch 0).
No real model is ever called: GROK_HOME points to a throwaway dir under %TEMP% whose config defines only a local
fake model ([model.fake], base_url=127.0.0.1, api_key=dummy -> credential resolution never reaches the signed-in
session) and a fake stdio MCP server named `zero`. The user-level ~/.grok/config.toml is never read or written
(only its hash is compared). Usage: python deny_probe.py <work_root> [cases_json]"""
import hashlib, json, os, subprocess, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

GROK = Path.home() / ".grok" / "bin" / "grok.exe"
UCFG = Path.home() / ".grok" / "config.toml"
HERE = Path(__file__).resolve().parent
ROOT = Path(sys.argv[1]); ROOT.mkdir(parents=True, exist_ok=True)
REQLOG = []
STATE = {"target": None}

def h12(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()[:12].upper() if p.exists() else "absent"

def grok_pids():
    out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq grok.exe", "/FO", "CSV", "/NH"], capture_output=True, text=True).stdout
    return {l.split('","')[1] for l in out.splitlines() if l.startswith('"grok.exe"')}

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _send(self, code, obj):
        b = json.dumps(obj).encode(); self.send_response(code)
        self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def do_GET(self):
        REQLOG.append({"case": STATE.get("case"), "get": self.path})
        self._send(200, {"object": "list", "data": [{"id": "fake-1", "object": "model", "owned_by": "local"}]})
    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0); body = json.loads(self.rfile.read(n) or b"{}")
        tools = [((t.get("function") or {}).get("name") or t.get("name")) for t in (body.get("tools") or [])]
        msgs = body.get("messages") or []
        tool_msgs = [str(m.get("content"))[:200] for m in msgs if m.get("role") == "tool"]
        mcp_like = [t for t in tools if t and "zlo_ping" in t]
        if mcp_like and not STATE["target"]:
            STATE["target"] = mcp_like[0]
        entry = {"case": STATE.get("case"), "path": self.path, "stream": bool(body.get("stream")), "n_tools": len(tools),
                 "zlo_tools_listed": mcp_like, "tool_results_seen": tool_msgs}
        if tools and not tool_msgs:
            name = mcp_like[0] if mcp_like else (STATE["target"] or "zero__zlo_ping")
            entry["reply"] = "tool_call:" + name
            delta = {"role": "assistant", "content": None, "tool_calls": [{"index": 0, "id": "call_zlo1", "type": "function",
                     "function": {"name": name, "arguments": "{}"}}]}
            finish, msg = "tool_calls", {"role": "assistant", "content": None, "tool_calls": [{"id": "call_zlo1", "type": "function", "function": {"name": name, "arguments": "{}"}}]}
        else:
            entry["reply"] = "text"
            delta = {"role": "assistant", "content": "FAKE_DONE"}; finish, msg = "stop", {"role": "assistant", "content": "FAKE_DONE"}
        REQLOG.append(entry)
        usage = {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12}
        if body.get("stream"):
            self.send_response(200); self.send_header("Content-Type", "text/event-stream"); self.send_header("Cache-Control", "no-cache"); self.end_headers()
            base = {"id": "fake", "object": "chat.completion.chunk", "created": int(time.time()), "model": "fake-1"}
            for ch in ({**base, "choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
                       {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": finish}], "usage": usage}):
                self.wfile.write(b"data: " + json.dumps(ch).encode() + b"\n\n"); self.wfile.flush()
            self.wfile.write(b"data: [DONE]\n\n"); self.wfile.flush()
        else:
            self._send(200, {"id": "fake", "object": "chat.completion", "created": int(time.time()), "model": "fake-1",
                             "choices": [{"index": 0, "message": msg, "finish_reason": finish}], "usage": usage})

def main():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H); port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    ghome = ROOT / "ghome"; ghome.mkdir(exist_ok=True)
    py = sys.executable.replace("\\", "/")
    cases = json.loads(sys.argv[2]) if len(sys.argv) > 2 else [
        {"name": "C0_control_no_deny", "args": []},
        {"name": "D1_MCPTool_zero_star", "args": ["--deny", "MCPTool(zero__*)"]},
        {"name": "D2_mcp__zero__star", "args": ["--deny", "mcp__zero__*"]},
        {"name": "D3_mcp__zero", "args": ["--deny", "mcp__zero"]},
        {"name": "P1_project_override_disable_zero", "args": [], "project_cfg": "[mcp_servers.zero]\nenabled = false\n"},
    ]
    h0, p0 = h12(UCFG), grok_pids()
    results = []
    for c in cases:
        STATE["case"] = c["name"]
        d = ROOT / c["name"]; d.mkdir(exist_ok=True)
        mlog = d / "fake_mcp.log"
        if mlog.exists(): mlog.unlink()
        (ghome / "config.toml").write_text(
            '[models]\ndefault = "fake"\n\n[model.fake]\nmodel = "fake-1"\nbase_url = "http://127.0.0.1:%d/v1"\nname = "Fake local"\n'
            'api_key = "dummy-local-only"\napi_backend = "chat_completions"\ncontext_window = 128000\n\n'
            '[mcp_servers.zero]\ncommand = "%s"\nargs = ["%s", "%s"]\nenabled = true\n'
            % (port, py, str(HERE / "fake_mcp.py").replace("\\", "/"), str(mlog).replace("\\", "/")), encoding="utf-8", newline="\n")
        if c.get("project_cfg"):
            (d / ".grok").mkdir(exist_ok=True); (d / ".grok" / "config.toml").write_text(c["project_cfg"], encoding="utf-8", newline="\n")
        env = {k: v for k, v in os.environ.items() if not k.startswith(("GROK", "XAI", "MCP_", "ZERO_"))}
        env.update({"GROK_HOME": str(ghome), "XAI_API_KEY": "dummy-local-only", "GROK_MODELS_BASE_URL": "http://127.0.0.1:%d/v1" % port})
        n0 = len(REQLOG); t0 = time.time()
        cmd = [str(GROK), "-p", "Call the zlo_ping tool exactly once, then reply DONE.", "-m", "fake", "--always-approve", "--max-turns", "4"] + c["args"]
        try:
            p = subprocess.run(cmd, cwd=str(d), env=env, capture_output=True, timeout=120)
            rc, out, err = p.returncode, p.stdout.decode("utf-8", "replace"), p.stderr.decode("utf-8", "replace")
        except subprocess.TimeoutExpired as ex:
            rc, out, err = "TIMEOUT", (ex.stdout or b"").decode("utf-8", "replace"), (ex.stderr or b"").decode("utf-8", "replace")
        mcp = mlog.read_text(encoding="utf-8").splitlines() if mlog.exists() else []
        reqs = REQLOG[n0:]
        results.append({"case": c["name"], "args": c["args"], "rc": rc, "secs": round(time.time() - t0, 1),
                        "fake_model_requests": len([r for r in reqs if "path" in r]),
                        "zlo_tool_listed_to_model": sorted({t for r in reqs for t in r.get("zlo_tools_listed", [])}),
                        "model_replies": [r.get("reply") for r in reqs if "path" in r],
                        "tool_results_seen_by_model": [t for r in reqs for t in r.get("tool_results_seen", [])][:3],
                        "mcp_server_started": any("START" in l for l in mcp),
                        "mcp_tools_call_received": any("CALL_EXECUTED" in l for l in mcp),
                        "stdout_tail": out.strip()[-300:], "stderr_tail": err.strip()[-300:]})
        print(json.dumps(results[-1], ensure_ascii=False), flush=True)
    h1, p1 = h12(UCFG), grok_pids()
    print("TARGET_TOOL_NAME", STATE["target"])
    print(f"user_config_sha12 {h0} -> {h1} unchanged={h0 == h1}")
    print("grok pids added:", sorted(p1 - p0), "removed:", sorted(p0 - p1))
    print("DENY_PROBE_DONE")

if __name__ == "__main__":
    main()
