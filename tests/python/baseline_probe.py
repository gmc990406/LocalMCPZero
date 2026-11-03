"""阶段 0 基线探针：在隔离实例上调用 screenshot / browser_open / ui_wait / browser_action(wait)，
记录 MCP 返回（isError、文本摘要）与隔离历史库 / UI 审计中的 ok 值。

用法（PowerShell，在 worktree 根目录）：
  & "$env:TEMP\\zvfix_venv\\Scripts\\python.exe" tests\\python\\baseline_probe.py --label before
输出：tests/artifacts/baseline_<label>.json（已脱敏，不含 Token）
"""
import argparse
import http.server
import json
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import zvfix_env as Z  # noqa: E402

PAGE = b"<!doctype html><title>zvfix test</title><h1 id=t>ZERO vision fix test page</h1><button id=b onclick=\"this.textContent='clicked'\">btn</button>"


class _H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(PAGE)

    def log_message(self, *a):
        pass


def serve_page():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}/"


def summarize(r, inst):
    imgs = Z.images_of(r)
    txt = Z.redact(Z.text_of(r), inst.token)
    return {"isError": bool(r.isError), "images": len(imgs),
            "png_ok": [b[:8] == b"\x89PNG\r\n\x1a\n" for b in imgs], "text": txt[:600]}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", default="before")
    ap.add_argument("--resources", default=str(Z.RESOURCES))
    a = ap.parse_args()
    srv, page = serve_page()
    inst = Z.Isolated(f"baseline_{a.label}", resources=Path(a.resources)).start()
    out = {"label": a.label, "port": inst.port, "started": time.strftime("%Y-%m-%d %H:%M:%S"), "calls": []}
    t0 = time.time()
    cases = [
        ("screenshot", {"monitor": 0}),
        ("screenshot", {"monitor": 99}),
        ("browser_open", {"url": page, "browser_session": "geo-phase2-human"}),
        ("browser_open", {"url": page}),
        ("browser_action", {"action": "wait", "selector": "#does-not-exist", "timeout": 1}),
        ("ui_wait", {"hwnd": 0, "title": "zvfix-不存在的窗口-7f3a", "timeout": 1}),
    ]
    try:
        for tool, args in cases:
            ts = time.time()
            try:
                r = inst.call(tool, args, timeout=90)
                rec = summarize(r, inst)
            except Exception as e:  # 传输层错误
                rec = {"exception": f"{type(e).__name__}: {Z.redact(str(e), inst.token)[:400]}"}
            rec.update(tool=tool, args=args, elapsed_ms=int((time.time() - ts) * 1000))
            out["calls"].append(rec)
        with __import__("contextlib").suppress(Exception):
            inst.call("browser_close", {})
        time.sleep(0.5)
        out["history"] = {t: [{"ok": h["ok"], "result": Z.redact(h["result"], inst.token)[:200]} for h in inst.history(t, t0)]
                          for t in ("screenshot", "browser_open", "browser_action", "ui_wait")}
        out["ui_audit"] = {t: [{"ok": u["ok"], "action": u["action"], "detail": u["detail"][:160]} for u in inst.ui_audit(t, t0)]
                           for t in ("browser_open", "browser_action")}
    finally:
        inst.stop()
        srv.shutdown()
        out["server_log_tail"] = inst.log_text()[-1500:]
    p = Z.save_artifact(f"baseline_{a.label}.json", out)
    print(json.dumps({k: v for k, v in out.items() if k != "server_log_tail"}, ensure_ascii=False, indent=1))
    print("saved", p)


if __name__ == "__main__":
    main()
