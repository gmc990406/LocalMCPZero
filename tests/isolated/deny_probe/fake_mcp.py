"""Fake stdio MCP server for the zero-cost --deny probe. Logs every JSON-RPC method; tool zlo_ping returns PONG."""
import json, sys, time
LOG = sys.argv[1]
def log(s):
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(time.strftime("%H:%M:%S ") + s + "\n")
log("START")
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    try:
        m = json.loads(line)
    except Exception:
        log("BADLINE"); continue
    meth, mid = m.get("method"), m.get("id")
    log("METHOD " + str(meth) + ((" " + json.dumps(m.get("params", {}).get("name"))) if meth == "tools/call" else ""))
    if mid is None:
        continue
    if meth == "initialize":
        res = {"protocolVersion": m.get("params", {}).get("protocolVersion", "2025-06-18"),
               "capabilities": {"tools": {}}, "serverInfo": {"name": "zero", "version": "probe"}}
    elif meth == "tools/list":
        res = {"tools": [{"name": "zlo_ping", "description": "zero-cost probe tool; returns PONG",
                          "inputSchema": {"type": "object", "properties": {}}}]}
    elif meth == "tools/call":
        log("CALL_EXECUTED"); res = {"content": [{"type": "text", "text": "PONG"}]}
    else:
        res = {}
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "result": res}) + "\n"); sys.stdout.flush()
