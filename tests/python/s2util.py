"""阶段 2 测试公用：本机测试网页、CDP 崩溃注入、假隧道（TCP 代理）。只作用于隔离实例自己的进程与端口。"""
from __future__ import annotations

import asyncio
import contextlib
import http.server
import json
import re
import socket
import threading
import time
import urllib.request
from pathlib import Path

import zvfix_env as Z

PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>ZVFIX 测试页</title></head><body>
<h1 id="h">ZVFIX</h1><input id="name" placeholder="名字"><button id="go" onclick="
document.getElementById('out').textContent='你好，'+document.getElementById('name').value;">问候</button>
<p id="out"></p><p id="who"></p>
<script>document.getElementById('who').textContent=location.search;</script></body></html>"""


class _H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        b = PAGE.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def log_message(self, *a):
        pass


class Site:
    """只监听 127.0.0.1 的测试网页"""
    def __init__(self):
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _H)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def url(self, q: str = "") -> str:
        return f"http://127.0.0.1:{self.port}/{q}"

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


def err_of(res) -> dict:
    assert res.isError, f"应为 isError，实际：{Z.text_of(res)[:400]}"
    t = Z.text_of(res)
    return json.JSONDecoder().raw_decode(t[t.index("{"):])[0]


def ok_of(res) -> dict:
    assert not res.isError, Z.text_of(res)[:600]
    t = Z.text_of(res)
    return json.JSONDecoder().raw_decode(t[t.index("{"):])[0]


def profiles(inst) -> list:
    return sorted(p for p in (inst.jobs / "browser").glob("profile_*") if p.is_dir()) if (inst.jobs / "browser").exists() else []


def devtools_ports(inst) -> dict:
    out = {}
    for p in profiles(inst):
        with contextlib.suppress(Exception):
            out[p.name] = int((p / "DevToolsActivePort").read_text().split()[0])
    return out


def cdp_browser(port: int, method: str):
    """向隔离实例自己的浏览器（按 DevTools 端口）发送浏览器级 CDP 命令"""
    import sys
    info = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=3).read())
    sys.path.insert(0, str(Z.RESOURCES))
    try:
        from zero_ui import WS
    finally:
        sys.path.remove(str(Z.RESOURCES))
    ws = WS(info["webSocketDebuggerUrl"])
    ws.send(json.dumps({"id": 1, "method": method}))
    with contextlib.suppress(Exception):
        ws.s.settimeout(3)
        ws.recv()
    with contextlib.suppress(Exception):
        ws.close()


def crash_browser(port: int, timeout: float = 10, methods=("Browser.crash", "Browser.close")) -> str:
    """模拟浏览器意外退出：默认先 Browser.crash，若进程未退出再 Browser.close（都是 CDP 命令，不强杀进程）。
    对 ZERO 来说两者都是“非 browser_close 发起的 DevTools 断开”，走同一条崩溃检测路径。"""
    for m in methods:
        with contextlib.suppress(Exception):
            cdp_browser(port, m)
        end = time.time() + timeout
        while time.time() < end:
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=1).read()
            except Exception:
                time.sleep(0.8)      # 让 ZERO 的读线程记录崩溃
                return m
            time.sleep(0.2)
    raise AssertionError("浏览器没有退出")


class FakeTunnel:
    """假隧道：本机 TCP 代理，drop() 立即切断所有连接，模拟 Cloudflare 隧道中断"""
    def __init__(self, target_port: int):
        self.target = target_port
        self.conns: list = []
        self.loop = asyncio.new_event_loop()
        self.ready = threading.Event()
        self.port = 0
        self.call_seen = threading.Event()   # 客户端的 tools/call 请求已经转发给服务端
        threading.Thread(target=self._run, daemon=True).start()
        self.ready.wait(5)

    def _run(self):
        asyncio.set_event_loop(self.loop)

        async def pipe(r, w, upstream=False):
            with contextlib.suppress(Exception):
                while True:
                    d = await r.read(65536)
                    if not d:
                        break
                    if upstream and b'"tools/call"' in d:
                        self.call_seen.set()
                    w.write(d)
                    await w.drain()
            with contextlib.suppress(Exception):
                w.close()

        async def handle(cr, cw):
            sr, sw = await asyncio.open_connection("127.0.0.1", self.target)
            self.conns += [cw, sw]
            await asyncio.gather(pipe(cr, sw, True), pipe(sr, cw))

        async def main():
            self.server = await asyncio.start_server(handle, "127.0.0.1", 0)
            self.port = self.server.sockets[0].getsockname()[1]
            self.ready.set()
            await self.server.serve_forever()
        with contextlib.suppress(Exception):
            self.loop.run_until_complete(main())

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/mcp"

    def drop(self):
        def _d():
            for w in self.conns:
                with contextlib.suppress(Exception):
                    w.transport.abort()
            self.conns.clear()
        self.loop.call_soon_threadsafe(_d)

    def close(self):
        self.drop()
        self.loop.call_soon_threadsafe(self.server.close)


async def acall_url(url: str, inst, tool: str, args: dict, headers: dict | None = None, timeout: float = 60):
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client
    async with streamablehttp_client(url, headers=inst.headers(headers)) as (r, w, _):
        async with ClientSession(r, w) as s:
            await s.initialize()
            return await asyncio.wait_for(s.call_tool(tool, args), timeout)


def wait_history(inst, tool: str, since: float, pred, timeout: float = 15) -> dict:
    end = time.time() + timeout
    rows = []
    while time.time() < end:
        rows = inst.history(tool, since)
        for r in rows:
            if pred(r):
                return r
        time.sleep(0.3)
    raise AssertionError(f"{timeout}s 内没有符合条件的 {tool} 历史记录：{[(r['ok'], str(r['result'])[:160]) for r in rows]}")


HEX32 = re.compile(r"[0-9a-f]{32}")
