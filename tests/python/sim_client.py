"""阶段 7：模拟 AI 客户端（同 User-Agent、不同聊天标识的多个 MCP 会话）与指标/资源采样工具。

- 每个 SimSession 维持一条长连接的 MCP 会话（streamable HTTP），按 ChatGPT 的方式在请求头带 x-openai-session
  （或 x-zero-conversation-id），所有会话使用同一个 mcp 客户端 User-Agent —— 用来验证"同 UA 不同聊天"不会串号或单线程排队；
- 每次调用记录一条指标（05 测试矩阵字段）：test_case_id, session_id, tool, success, error_code, retry_after, trace_id,
  end_to_end_ms, ts_start/ts_end；原始记录写 JSONL，统计用 summarize()；
- 只连本机回环地址：导入时把 127.0.0.1/localhost 加入 NO_PROXY（系统代理 127.0.0.1:7890 不变）；
- Token 只从调用方内存或环境变量 ZVFIX_SIM_TOKEN 读取，不写文件、不打印。

命令行（对已启动的隔离实例做一次同工具并发冒烟）：
  $env:ZVFIX_SIM_TOKEN=<隔离实例 token>   # 不要用生产 token
  python tests/python/sim_client.py --port 18767 --sessions 10 --tool read_file --args '{"path": "C:/…/x.txt"}' --rounds 5
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import re
import statistics
import time

_np = [x for x in os.environ.get("NO_PROXY", "").split(",") if x]
os.environ["NO_PROXY"] = os.environ["no_proxy"] = ",".join(dict.fromkeys(_np + ["127.0.0.1", "localhost", "::1"]))


def parse_error(text: str) -> dict:
    """从 isError 结果文本中取出 JSON 错误体（code / trace_id / retry_after …）"""
    with contextlib.suppress(Exception):
        return json.JSONDecoder().raw_decode(text[text.index("{"):])[0]
    return {"code": "UNPARSED", "message": text[:200]}


_SOFT_RX = re.compile(r"^未修改 \[([A-Z_]+)\]")


def soft_error(tool: str, text: str) -> str:
    """部分工具把"未生效"作为普通文本返回（isError=False），例如 memory_update 的 REVISION_CONFLICT、
    edit_file 找不到 old_text。压测统计时按未成功计，避免把没生效的调用算成成功"""
    m = _SOFT_RX.match(text or "")
    if m:
        return m.group(1)
    if tool == "edit_file" and (text.startswith("未找到 old_text") or text.startswith("文件不存在") or "old_text 出现了" in text):
        return "EDIT_NO_MATCH"
    return ""


def text_of(result) -> str:
    return "\n".join(getattr(c, "text", "") for c in result.content if getattr(c, "type", "") == "text")


class SimSession:
    """一个模拟的 AI 聊天：长连接 MCP 会话 + 稳定聊天标识"""

    def __init__(self, url: str, token: str, sid: str, header: str = "x-openai-session", case: str = "", sink: list | None = None,
                 role: str = ""):
        self.url, self.sid, self.case, self.role = url, sid, case, role
        self._h = {"Authorization": f"Bearer {token}", header: sid}
        self.recs: list = sink if sink is not None else []
        self.mine: list = []
        self._stack = None
        self.s = None
        self.transport_errors = 0
        self.teardown_cancelled = False

    async def __aenter__(self):
        from mcp import ClientSession
        from mcp.client.streamable_http import streamablehttp_client
        self._stack = contextlib.AsyncExitStack()
        r, w, _ = await self._stack.enter_async_context(streamablehttp_client(self.url, headers=self._h, timeout=30,
                                                                               sse_read_timeout=600))
        self.s = await self._stack.enter_async_context(ClientSession(r, w))
        await self.s.initialize()
        return self

    async def __aexit__(self, *exc):
        try:
            await self._stack.aclose()
        except Exception:
            pass
        except asyncio.CancelledError:
            # mcp 客户端库关闭时（DELETE 结束会话）偶发内部取消域外泄；只在本任务并未被外部取消时吞掉，并记一笔
            task = asyncio.current_task()
            if task is not None and task.cancelling():
                raise
            self.teardown_cancelled = True

    async def call(self, tool: str, args: dict | None = None, timeout: float = 120, expect: tuple = ()) -> dict:
        """调用工具并记录指标；expect 为该场景下"预期内"的错误码（如 QUEUE_FULL、REVISION_CONFLICT）"""
        t0 = time.time()
        p0 = time.perf_counter()
        rec = {"test_case_id": self.case, "session_id": self.sid, "role": self.role, "tool": tool, "ts_start": round(t0, 3)}
        try:
            r = await asyncio.wait_for(self.s.call_tool(tool, args or {}), timeout)
            txt = text_of(r)
            rec["success"] = not r.isError
            if r.isError:
                e = parse_error(txt)
                rec.update(error_code=e.get("code"), trace_id=e.get("trace_id"),
                           retry_after=e.get("retry_after") or (e.get("data") or {}).get("retry_after"))
            if rec["success"]:
                soft = soft_error(tool, txt)
                if soft:
                    rec.update(success=False, error_code=soft, soft_error=True)
            rec["_text"] = txt
        except asyncio.TimeoutError:
            rec.update(success=False, error_code="CLIENT_TIMEOUT")
        except Exception as ex:          # 传输层失败（连接被断开等）：单独计数，压测要求为 0
            self.transport_errors += 1
            rec.update(success=False, error_code="TRANSPORT_ERROR", detail=type(ex).__name__)
        rec["end_to_end_ms"] = round((time.perf_counter() - p0) * 1000, 1)
        rec["ts_end"] = round(time.time(), 3)
        rec["expected"] = rec["success"] or rec.get("error_code") in expect
        self.mine.append(rec)
        self.recs.append(rec)
        return rec


def pct(vals, p: float):
    v = sorted(vals)
    if not v:
        return None
    k = (len(v) - 1) * p / 100
    f = int(k)
    c = min(f + 1, len(v) - 1)
    return round(v[f] + (v[c] - v[f]) * (k - f), 1)


def summarize(recs: list, key=lambda r: r["tool"]) -> dict:
    out = {}
    groups: dict = {}
    for r in recs:
        groups.setdefault(key(r), []).append(r)
    for k, rs in sorted(groups.items()):
        ok = [r["end_to_end_ms"] for r in rs if r["success"]]
        codes: dict = {}
        for r in rs:
            if not r["success"]:
                codes[r.get("error_code")] = codes.get(r.get("error_code"), 0) + 1
        out[k] = {"count": len(rs), "success": len(ok), "errors": codes,
                  "unexpected": sum(1 for r in rs if not r["expected"]),
                  "p50_ms": pct(ok, 50), "p95_ms": pct(ok, 95), "p99_ms": pct(ok, 99), "max_ms": max(ok) if ok else None,
                  "mean_ms": round(statistics.mean(ok), 1) if ok else None}
    return out


def write_jsonl(path, recs: list):
    with open(path, "w", encoding="utf-8") as f:
        for r in recs:
            f.write(json.dumps({k: v for k, v in r.items() if not k.startswith("_")}, ensure_ascii=False) + "\n")


def max_overlap(recs: list) -> int:
    """客户端视角的最大同时在途调用数"""
    ev = sorted([(r["ts_start"], 1) for r in recs] + [(r["ts_end"], -1) for r in recs], key=lambda x: (x[0], x[1]))
    cur = best = 0
    for _, d in ev:
        cur += d
        best = max(best, cur)
    return best


# ---------------- 进程资源采样（Windows，ctypes，无需 psutil） ----------------
def proc_stats(pid: int) -> dict:
    """工作集 / 私有字节（MB）、句柄数、线程数、CPU 时间（秒）"""
    if os.name != "nt":
        return {}
    import ctypes
    from ctypes import wintypes

    class PMC(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD), ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t), ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t), ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t), ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    psapi = ctypes.WinDLL("psapi")
    k.OpenProcess.restype = ctypes.c_void_p
    h = k.OpenProcess(0x1000 | 0x0010, False, pid)
    if not h:
        return {}
    try:
        m = PMC()
        m.cb = ctypes.sizeof(PMC)
        psapi.GetProcessMemoryInfo(ctypes.c_void_p(h), ctypes.byref(m), m.cb)
        hc = wintypes.DWORD()
        k.GetProcessHandleCount(ctypes.c_void_p(h), ctypes.byref(hc))
        t = [ctypes.c_ulonglong() for _ in range(4)]
        k.GetProcessTimes(ctypes.c_void_p(h), *[ctypes.byref(x) for x in t])
        cpu = (t[2].value + t[3].value) / 1e7
    finally:
        k.CloseHandle(ctypes.c_void_p(h))
    threads = 0
    with contextlib.suppress(Exception):
        threads = _threads_of(pid)
    return {"working_set_mb": round(m.WorkingSetSize / 2**20, 1), "private_mb": round(m.PagefileUsage / 2**20, 1),
            "peak_working_set_mb": round(m.PeakWorkingSetSize / 2**20, 1), "handles": hc.value, "threads": threads,
            "cpu_s": round(cpu, 2)}


def _threads_of(pid: int) -> int:
    import ctypes
    from ctypes import wintypes

    class PE(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                    ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                    ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD),
                    ("szExeFile", ctypes.c_wchar * 260)]
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    h = k.CreateToolhelp32Snapshot(0x2, 0)
    try:
        e = PE()
        e.dwSize = ctypes.sizeof(PE)
        ok = k.Process32FirstW(ctypes.c_void_p(h), ctypes.byref(e))
        while ok:
            if e.th32ProcessID == pid:
                return int(e.cntThreads)
            ok = k.Process32NextW(ctypes.c_void_p(h), ctypes.byref(e))
    finally:
        k.CloseHandle(ctypes.c_void_p(h))
    return 0


def server_pid(pid: int) -> int:
    """venv 的 python.exe 在 Windows 上是启动器，真正跑服务的是它的 python.exe 子进程；资源采样要对准后者"""
    import zvfix_env as Z
    kids = [d for d in Z.descendants(pid) if d["exe"].lower() == "python.exe"]
    return min(kids, key=lambda d: d["created"])["pid"] if kids else pid


def tree_counts(pid: int) -> dict:
    """隔离服务的子孙进程按可执行文件名计数（浏览器 / Helper 数量）"""
    import zvfix_env as Z
    out: dict = {}
    for d in Z.descendants(pid):
        out[d["exe"].lower()] = out.get(d["exe"].lower(), 0) + 1
    return out


def free_mem_mb() -> int:
    if os.name != "nt":
        return 0
    import ctypes

    class MS(ctypes.Structure):
        _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong), ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong), ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong), ("e", ctypes.c_ulonglong)]
    m = MS()
    m.dwLength = ctypes.sizeof(MS)
    ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
    return int(m.ullAvailPhys / 2**20)


# ---------------- 命令行冒烟 ----------------
async def _cli(a):
    token = os.environ.get("ZVFIX_SIM_TOKEN", "")
    if not token:
        raise SystemExit("请在环境变量 ZVFIX_SIM_TOKEN 中提供隔离实例的 token（不要用生产 token）")
    if a.port == 8766:
        raise SystemExit("拒绝连接生产端口 8766")
    url = f"http://127.0.0.1:{a.port}/mcp"
    recs: list = []
    sessions = [SimSession(url, token, f"{a.prefix}-{i}", case="sim_cli", sink=recs) for i in range(a.sessions)]
    async with contextlib.AsyncExitStack() as st:
        for s in sessions:
            await st.enter_async_context(s)
        args = json.loads(a.args)
        for _ in range(a.rounds):
            await asyncio.gather(*(s.call(a.tool, args) for s in sessions))
    print(json.dumps({"sessions": a.sessions, "rounds": a.rounds, "max_overlap": max_overlap(recs),
                      "summary": summarize(recs)}, ensure_ascii=False, indent=1))
    if a.out:
        write_jsonl(a.out, recs)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="ZERO 隔离实例的多会话模拟客户端")
    ap.add_argument("--port", type=int, required=True)
    ap.add_argument("--sessions", type=int, default=10)
    ap.add_argument("--tool", default="read_file")
    ap.add_argument("--args", default="{}")
    ap.add_argument("--rounds", type=int, default=3)
    ap.add_argument("--prefix", default="zvfix-sim")
    ap.add_argument("--out", default="")
    asyncio.run(_cli(ap.parse_args()))
