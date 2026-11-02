"""ZERO 视觉修复：隔离测试环境（只在 %TEMP% 下工作，绝不触碰运行中的 ZERO 实例）

- 端口：默认 18766 起（永不使用 8766）；
- Token：每次运行在内存中随机生成，只通过环境变量传给子进程，不写文件、不打印；
- 数据：用 SQLite 在线备份 API 把 %LOCALAPPDATA%\\ZERO 的 governance/memory/history 库复制到 %TEMP%\\zvfix_env\\<name>\\data
  （源库以只读 URI 打开，不修改生产库）；
- 运行目录：把 Resources 下的 server.py / zero_*.py / zero_schema.json 复制到隔离 runtime 目录后启动（与 EnvironmentSetup 一致）。
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
RESOURCES = REPO / "src" / "ZERO" / "Resources"
ARTIFACTS = Path(os.environ.get("ZERO_TEST_ARTIFACTS") or (REPO / "tests" / "artifacts"))
LIVE_PORT = 8766
SCRIPTS = ("server.py", "zero_gov.py", "zero_ui.py", "zero_visual.py", "zero_liantiao.py", "zero_accept.py", "zero_task_runtime.py", "zero_storage.py", "zero_events.py", "zero_clients.py", "zero_histq.py", "zero_schema.json",
           "zero_grok_capabilities.py", "zero_version.py")   # 第 0 批：WIP 新模块，缺它时隔离实例的联调模块无法导入
OPTIONAL_SCRIPTS = ("zero_build_info.json",)  # BeforeBuild 生成，未编译时可以没有
ALL_PERMS = ("file_read,file_write,system,screenshot,command,jobs,history,memory_read,memory_write,tasks,governance,"
             "ui_read,ui_capture,ui_control,browser_read,browser_control,liantiao")
TEST_POLICY = {"browser.headless": "1", "ui.stop": "0", "ui.observe_mode.full": "all",
               "browser.allow": "localhost,127.0.0.1,[::1]", "ui.max_captures_per_min": "200", "ui.max_actions_per_min": "200"}


def env_root() -> Path:
    return Path(os.environ.get("ZVFIX_ENV_ROOT") or (Path(tempfile.gettempdir()) / "zvfix_env"))


def live_data_dir() -> Path:
    return Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "ZERO"


def free_port(start: int = 0) -> int:
    """从 ZVFIX_PORT_START（默认 18766）起找空闲端口；与他人的隔离实例并行时可设为 18767 等"""
    start = start or int(os.environ.get("ZVFIX_PORT_START") or 18766)
    for p in range(start, start + 200):
        if p == LIVE_PORT:
            continue
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", p))
                return p
            except OSError:
                continue
    raise RuntimeError("没有可用端口")


def _backup(src: Path, dst: Path):
    """SQLite 在线备份：源库只读打开，生产库不会被修改"""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if not src.exists():
        return False
    s = sqlite3.connect(f"file:{src.as_posix()}?mode=ro", uri=True, timeout=10)
    d = sqlite3.connect(str(dst))
    try:
        s.backup(d)
    finally:
        d.close()
        s.close()
    return True


class Isolated:
    """一个隔离的 MCP 服务实例"""

    def __init__(self, name: str, resources: Path = RESOURCES, zero_exe: str = "", copy_live: bool = True,
                 policy: dict | None = None, port: int = 0, extra_env: dict | None = None, token: str = ""):
        self.name = name
        self.root = env_root() / name
        self.data = self.root / "data"
        self.runtime = self.root / "runtime"
        self.jobs = self.root / "jobs"
        self.resources = Path(resources)
        self.zero_exe = zero_exe
        # ZVFIX_NO_LIVE_COPY=1: never read %LOCALAPPDATA%\ZERO (batch-0 boundary); use empty DBs
        self.copy_live = copy_live and os.environ.get("ZVFIX_NO_LIVE_COPY") != "1"
        self.policy = dict(TEST_POLICY, **(policy or {}))
        self.port = port or free_port()
        assert self.port != LIVE_PORT, "隔离实例不能使用生产端口 8766"
        self.token = token or secrets.token_hex(24)          # 仅保存在内存中，不写文件、不打印
        assert len(self.token) >= 24, "Token 至少 24 个字符"
        self.extra_env = extra_env or {}
        self.proc: subprocess.Popen | None = None
        self.log_path = self.root / "server.log"

    # ---------- 准备 ----------
    def prepare(self):
        if self.root.exists():
            shutil.rmtree(self.root, ignore_errors=True)
        for d in (self.data, self.runtime, self.jobs, self.root / "workspace"):
            d.mkdir(parents=True, exist_ok=True)
        for f in SCRIPTS:
            shutil.copy2(self.resources / f, self.runtime / f)
        for f in OPTIONAL_SCRIPTS:
            src = self.resources / f
            if src.is_file():
                shutil.copy2(src, self.runtime / f)
        if self.copy_live:
            for db in ("governance.db", "memory.db", "history.db"):
                _backup(live_data_dir() / db, self.data / db)
        # 迁移 + 写测试策略（只写隔离副本）
        sys.path.insert(0, str(self.runtime))
        try:
            import importlib
            G = importlib.import_module("zero_gov")
            G = importlib.reload(G)
            for which in ("governance",):
                with contextlib.suppress(Exception):
                    G.migrate(str(self.data / "governance.db"), which)
            for k, v in self.policy.items():
                G.set_policy(str(self.data / "governance.db"), k, v)
        finally:
            sys.path.remove(str(self.runtime))
        return self

    def env(self) -> dict:
        # 第 0 批：ZERO MCP 的 shell 会注入 ZERO_DATA_ROOT 等生产存储路径；隔离实例必须剥掉，
        # 否则 zero_storage / 联调工作根目录会落到生产 ZERO-Data（system\storage.db、logs\liantiao、work\sessions）。
        e = {k: v for k, v in os.environ.items() if not k.startswith(("MCP_", "ZERO_"))}
        e.update({
            "MCP_TOKEN": self.token, "MCP_MODE": "full", "MCP_TRUST": "0", "MCP_PORT": str(self.port),
            "MCP_WORKSPACE": str(self.root / "workspace"), "MCP_JOBDIR": str(self.jobs), "MCP_PROTECT": str(self.data),
            "MCP_HISTORY_DB": str(self.data / "history.db"), "MCP_HISTORY_SHARE": "1",
            "MCP_MEMORY_DB": str(self.data / "memory.db"), "MCP_MEMORY_WRITE": "1",
            "MCP_PERMS": ALL_PERMS, "MCP_GOV_DB": str(self.data / "governance.db"),
            "MCP_ZERO_EXE": self.zero_exe, "MCP_HOST_PID": str(os.getpid()),
            "MCP_REQLOG": str(self.root / "diagnostics" / "requests.jsonl"),
            "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1", "PYTHONUNBUFFERED": "1",
            "MCP_ALLOW_SHUTDOWN": "1",          # 仅隔离实例：允许 stop() 通过已鉴权的 /zero/shutdown 优雅退出
        })
        e.update(self.extra_env)
        # 隔离服务只走本地结果助手。生产不设这个变量。端口必须避开 8766。
        if str(e.get("MCP_PORT") or "") == str(LIVE_PORT) or int(self.port) == LIVE_PORT:
            raise AssertionError("隔离实例不能使用生产端口 8766")
        e["ZERO_LIANTIAO_LOCAL_ONLY"] = "1"
        return e

    # ---------- 启停 ----------
    def start(self, timeout: float = 30):
        self.prepare()
        return self._launch(timeout)

    def relaunch(self, timeout: float = 30):
        """停止后用同一份隔离数据重新启动（不清空目录），用于验证服务重启后的持久状态"""
        self.stop()
        return self._launch(timeout)

    def _launch(self, timeout: float = 30):
        log = open(self.log_path, "ab")
        flags = 0x00000200 if os.name == "nt" else 0          # CREATE_NEW_PROCESS_GROUP：可用 CTRL_BREAK 优雅停止
        flags |= 0x08000000 if os.name == "nt" else 0         # CREATE_NO_WINDOW：不弹窗、不抢焦点
        self.proc = subprocess.Popen([sys.executable, "-u", str(self.runtime / "server.py")], cwd=str(self.runtime),
                                     env=self.env(), stdout=log, stderr=subprocess.STDOUT, creationflags=flags)
        end = time.time() + timeout
        while time.time() < end:
            if self.proc.poll() is not None:
                raise RuntimeError(f"隔离服务启动失败（exit {self.proc.returncode}），日志：{self.log_path}")
            with contextlib.suppress(OSError), socket.create_connection(("127.0.0.1", self.port), timeout=0.3):
                return self
            time.sleep(0.2)
        self.stop()
        raise RuntimeError("隔离服务启动超时")

    def stop(self):
        """只停止本实例自己启动的进程（按 PID）：先用 CDP Browser.close 优雅关闭本实例的无头浏览器，再停止隔离 Python 服务，
        最后确认它启动过的子孙进程（如假 Helper）都已退出；清理记录写到 tests/artifacts/cleanup_<name>.json"""
        close_browsers(self.jobs)
        p = self.proc
        if not p or p.poll() is not None:
            return
        tree = descendants(p.pid)              # 停止前记录本实例的全部子孙进程（PID + 创建时间，防止 PID 复用误伤）
        # 优雅停止：POST 已鉴权的 /zero/shutdown（仅 MCP_ALLOW_SHUTDOWN=1 的隔离实例有效）→ uvicorn should_exit，进程自行退出。
        # 只有优雅退出超时，才按 PID 结束本测试自己启动的隔离 Python 进程。
        how = "graceful"
        try:
            import urllib.request
            req = urllib.request.Request(f"http://127.0.0.1:{self.port}/zero/shutdown", data=b"{}", method="POST",
                                         headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=5).read()
            p.wait(15)
        except Exception:
            how = "terminate_fallback"
            if p.poll() is None:
                p.terminate()
                with contextlib.suppress(subprocess.TimeoutExpired):
                    p.wait(10)
        self.cleanup = reap(tree)
        self.cleanup["stop"] = how
        with contextlib.suppress(Exception):
            save_artifact(f"cleanup_{self.name}.json", dict(self.cleanup, server_pid=p.pid, exit_code=p.returncode))

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/mcp"

    def headers(self, extra: dict | None = None) -> dict:
        return {"Authorization": f"Bearer {self.token}", **(extra or {})}

    def log_text(self) -> str:
        with contextlib.suppress(Exception):
            return redact(self.log_path.read_text(encoding="utf-8", errors="replace"), self.token)
        return ""

    # ---------- MCP 客户端 ----------
    async def acall(self, tool: str, args: dict | None = None, headers: dict | None = None, timeout: float = 120):
        from mcp import ClientSession
        from mcp.client.streamable_http import streamablehttp_client
        async with streamablehttp_client(self.url, headers=self.headers(headers)) as (r, w, _):
            async with ClientSession(r, w) as s:
                await s.initialize()
                return await asyncio.wait_for(s.call_tool(tool, args or {}), timeout)

    def call(self, tool: str, args: dict | None = None, headers: dict | None = None, timeout: float = 120):
        return asyncio.run(self.acall(tool, args, headers, timeout))

    async def alist_tools(self):
        from mcp import ClientSession
        from mcp.client.streamable_http import streamablehttp_client
        async with streamablehttp_client(self.url, headers=self.headers()) as (r, w, _):
            async with ClientSession(r, w) as s:
                await s.initialize()
                return [t.name for t in (await s.list_tools()).tools]

    # ---------- 读取隔离库 ----------
    def history(self, tool: str, since: float = 0) -> list:
        c = sqlite3.connect(str(self.data / "history.db"))
        try:
            return [dict(zip(("ts", "tool", "ok", "result"), r)) for r in
                    c.execute("SELECT ts, tool, ok, result FROM calls WHERE tool=? AND ts>=? ORDER BY id", (tool, since))]
        finally:
            c.close()

    def ui_audit(self, tool: str, since: float = 0) -> list:
        c = sqlite3.connect(str(self.data / "governance.db"))
        try:
            return [dict(zip(("ts", "tool", "action", "ok", "detail"), r)) for r in
                    c.execute("SELECT ts, tool, action, ok, detail FROM ui_actions WHERE tool=? AND ts>=? ORDER BY id", (tool, since))]
        finally:
            c.close()


    def gov(self, sql: str, args: tuple = ()) -> list:
        """只读查询隔离治理库（visual_sessions / visual_events 等）"""
        c = sqlite3.connect(f"file:{(self.data / 'governance.db').as_posix()}?mode=ro", uri=True, timeout=10)
        c.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in c.execute(sql, args)]
        finally:
            c.close()

    def gov_write(self, sql: str, args: tuple = ()):
        """测试专用：直接改隔离副本（例如把心跳时间调旧以模拟超时），绝不用于生产库"""
        assert str(env_root()) in str(self.data), "只允许修改隔离副本"
        c = sqlite3.connect(str(self.data / "governance.db"), timeout=10)
        try:
            c.execute(sql, args)
            c.commit()
        finally:
            c.close()


# ---------- 子孙进程（只在 Windows 上需要；只处理本实例自己启动的进程） ----------
def _proc_table() -> dict:
    """{pid: (ppid, exe 名)}，用 Toolhelp32 快照"""
    if os.name != "nt":
        return {}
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
    out = {}
    try:
        e = PE()
        e.dwSize = ctypes.sizeof(PE)
        ok = k.Process32FirstW(ctypes.c_void_p(h), ctypes.byref(e))
        while ok:
            out[int(e.th32ProcessID)] = (int(e.th32ParentProcessID), e.szExeFile)
            ok = k.Process32NextW(ctypes.c_void_p(h), ctypes.byref(e))
    finally:
        k.CloseHandle(ctypes.c_void_p(h))
    return out


def proc_created(pid: int) -> int:
    """进程创建时间（FILETIME 整数）；进程不存在或已退出返回 0"""
    if os.name != "nt":
        return 0
    import ctypes
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenProcess.restype = ctypes.c_void_p
    h = k.OpenProcess(0x1000, False, pid)              # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return 0
    try:
        code = ctypes.c_ulong()
        if k.GetExitCodeProcess(ctypes.c_void_p(h), ctypes.byref(code)) and code.value != 259:   # 259 = STILL_ACTIVE
            return 0
        t = [ctypes.c_ulonglong() for _ in range(4)]
        if not k.GetProcessTimes(ctypes.c_void_p(h), *[ctypes.byref(x) for x in t]):
            return 0
        return int(t[0].value)
    finally:
        k.CloseHandle(ctypes.c_void_p(h))


def pid_alive(pid: int, created: int = 0) -> bool:
    c = proc_created(pid)
    return bool(c) and (not created or c == created)


def descendants(root_pid: int) -> list:
    """root_pid 的全部子孙进程 [{pid, exe, created}]；要求子进程晚于父进程创建（排除 PID 复用造成的假父子关系）"""
    table = _proc_table()
    born = {root_pid: proc_created(root_pid)}
    out, todo = [], [root_pid]
    while todo:
        parent = todo.pop()
        for pid, (ppid, exe) in table.items():
            if ppid != parent or pid in born:
                continue
            c = proc_created(pid)
            if not c or c < born[parent]:
                continue
            born[pid] = c
            out.append({"pid": pid, "exe": exe, "created": c})
            todo.append(pid)
    return out


def reap(tree: list, grace: float = 8.0) -> dict:
    """等待记录下的子孙进程自行退出（假 Helper 在 stdin 关闭/父进程退出后会自己退出）；
    宽限期后仍存活的，按精确 PID + 创建时间结束（只针对本实例自己启动的进程）"""
    end = time.time() + grace
    alive = list(tree)
    while alive and time.time() < end:
        alive = [x for x in alive if pid_alive(x["pid"], x["created"])]
        if alive:
            time.sleep(0.25)
    stopped = []
    if alive and os.name == "nt":
        import ctypes
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.OpenProcess.restype = ctypes.c_void_p
        for x in alive:
            if not pid_alive(x["pid"], x["created"]):
                continue
            h = k.OpenProcess(0x0001 | 0x1000, False, x["pid"])
            if h:
                try:
                    if proc_created(x["pid"]) == x["created"] and k.TerminateProcess(ctypes.c_void_p(h), 1):
                        stopped.append(x)
                finally:
                    k.CloseHandle(ctypes.c_void_p(h))
        time.sleep(0.5)
    left = [x for x in tree if pid_alive(x["pid"], x["created"])]
    return {"descendants": tree, "exited_by_themselves": [x for x in tree if x not in stopped and x not in left],
            "stopped_by_pid": stopped, "still_alive": left}


def close_browsers(root: Path) -> list:
    """对 root 下各 profile 中的 DevToolsActivePort 发送 CDP Browser.close（优雅关闭，仅限隔离实例自己的浏览器）"""
    import urllib.request
    closed = []
    for pf in Path(root).glob("**/DevToolsActivePort"):
        with contextlib.suppress(Exception):
            port = int(pf.read_text().split()[0])
            info = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=3).read())
            sys.path.insert(0, str(RESOURCES))
            try:
                from zero_ui import WS
            finally:
                sys.path.remove(str(RESOURCES))
            ws = WS(info["webSocketDebuggerUrl"])
            ws.send(json.dumps({"id": 1, "method": "Browser.close"}))
            with contextlib.suppress(Exception):
                ws.recv()
            ws.close()
            closed.append(port)
    if closed:
        time.sleep(1.5)
    return closed


def redact(s: str, *secrets_: str) -> str:
    for x in secrets_:
        if x:
            s = s.replace(x, "***")
    return s


def text_of(result) -> str:
    return "\n".join(getattr(c, "text", "") for c in result.content if getattr(c, "type", "") == "text")


def images_of(result) -> list:
    import base64
    return [base64.b64decode(c.data) for c in result.content if getattr(c, "type", "") == "image"]


def save_artifact(name: str, obj) -> Path:
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    p = ARTIFACTS / name
    if isinstance(obj, (bytes, bytearray)):
        p.write_bytes(obj)
    else:
        p.write_text(json.dumps(obj, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    return p
