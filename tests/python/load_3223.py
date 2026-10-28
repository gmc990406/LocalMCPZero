"""T035 / 浸泡测试：10 个模拟网页 AI 会话按 3-2-2-3 混合负载持续运行（默认 30 分钟），期间注入用户干预、浏览器崩溃和一次取消。

  3 × GIS 分析   ：read_file / search_files / list_files 读同一份 GIS 数据目录；gis-0 另开一个隔离无头浏览器看本地"Web GIS"页
  2 × 记忆       ：memory_search / memory_save / memory_update（带 expected_revision）
  2 × 窗口观察   ：visual_start + visual_observe 各自的离屏、不激活测试窗口（真实 UIA Helper：隔离构建的 ZERO.exe）
  3 × 写代码     ：各自独立 git worktree 中 read_file → edit_file(expected_sha256) → run_command git；另有共享文件 CAS 追加

干预（按时长比例）：25% 移动 win-0；45% 最小化 win-0、50% 还原（SW_SHOWNOACTIVATE，只针对测试窗口）；40% 让 gis-0 的浏览器崩溃（CDP）；
60% 取消 win-1 的视觉会话（之后它新建会话继续）。

全部只在隔离实例里进行：端口 ≥18767（≠8766）、内存 Token、数据库为在线备份副本、浏览器/窗口均为本脚本自己启动；不抢前台。

用法：
  python tests/python/load_3223.py --minutes 30 --out %TEMP%\\zvfix_ui\\t035
  python tests/python/load_3223.py --minutes 1.5 --out %TEMP%\\zvfix_ui\\load_selftest     # 自测
输出：raw_calls.jsonl（每次调用一行指标）、resources.jsonl（每 5 秒服务进程/池/数据库采样）、summary.json（统计 + 验收检查），
全部检查通过时退出码 0。
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import random
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import sim_client as S  # noqa: E402  （导入时设置 NO_PROXY）
import zvfix_env as Z  # noqa: E402

SHA_RX = re.compile(r"SHA256=([0-9a-f]{64})")
REV_RX = re.compile(r"#(\d+) .*?版本 (\d+)")

# 各角色"预期内"的错误码（其余计为意外错误）
EXPECT = {
    "gis": ("QUEUE_FULL", "RESOURCE_BUSY"),
    "browser": ("BROWSER_CRASHED", "CDP_TIMEOUT", "BROWSER_RECOVERY_LIMIT", "QUEUE_FULL", "RESOURCE_BUSY"),
    "memory": ("REVISION_CONFLICT", "QUEUE_FULL", "RESOURCE_BUSY"),
    "window": ("QUEUE_FULL", "RESOURCE_BUSY"),
    "window_after_cancel": ("SESSION_CLOSED", "INVALID_STATE", "SESSION_TERMINAL", "NOT_FOUND"),
    "code": ("FILE_REVISION_CONFLICT", "QUEUE_FULL", "RESOURCE_BUSY"),
    "code_shared": ("FILE_REVISION_CONFLICT", "EDIT_NO_MATCH", "QUEUE_FULL", "RESOURCE_BUSY"),
}


def _json(text: str) -> dict:
    """工具结果正文中第一个 JSON 对象（其后可能跟着提示文字）"""
    try:
        return json.JSONDecoder().raw_decode(text[text.index("{"):])[0]
    except ValueError:
        return {}


def zero_exe() -> str:
    p = os.environ.get("ZVFIX_ZERO_EXE") or str(Path(tempfile.gettempdir()) / "zvfix_build_b" / "bin" / "ZERO" / "debug" / "ZERO.exe")
    if not Path(p).exists():
        raise SystemExit(f"需要隔离构建的 ZERO.exe（UIA Helper）：{p}")
    return p


def git(*a, cwd=None):
    r = subprocess.run(["git", "-c", "user.name=zvfix-load", "-c", "user.email=zvfix-load@localhost", *a], cwd=cwd,
                       capture_output=True, text=True, encoding="utf-8", errors="replace", creationflags=0x08000000 if os.name == "nt" else 0)
    if r.returncode:
        raise RuntimeError(f"git {a} 失败：{r.stderr[:300]}")
    return r.stdout


def make_fixtures(ws: Path, seed: int = 7):
    rnd = random.Random(seed)
    gis = ws / "gis"
    gis.mkdir(parents=True, exist_ok=True)
    uses = ["farmland", "forest", "urban", "water", "grass", "wetland"]
    for k in range(30):
        rows = ["id,x,y,landuse,area_m2"] + [f"{k*1000+j},{rnd.uniform(100,120):.6f},{rnd.uniform(20,40):.6f},landuse_{rnd.choice(uses)},"
                                             f"{rnd.uniform(10,9000):.1f}" for j in range(600)]
        (gis / f"parcels_{k:02d}.csv").write_text("\n".join(rows) + "\n", encoding="utf-8")
    proj = ws / "proj"
    (proj / "src").mkdir(parents=True, exist_ok=True)
    for i in range(3):
        (proj / "src" / f"mod_{i}.py").write_bytes(f'"""模块 {i}"""\ncounter = 0\n'.encode("utf-8"))
    (proj / "shared").mkdir(exist_ok=True)
    (proj / "shared" / "notes.md").write_bytes(b"# shared notes\n")          # LF：edit_file 按字节精确匹配
    git("init", "-q", "-b", "main", str(proj))
    git("add", "-A", cwd=proj)
    git("commit", "-q", "-m", "init", cwd=proj)
    for i in range(3):
        git("worktree", "add", "-q", "-b", f"ai{i}", str(ws / f"wt{i}"), cwd=proj)
    return gis, proj


def gis_digest(gis: Path) -> dict:
    import hashlib
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest()[:16] for p in sorted(gis.glob("*.csv"))}


async def _read_shared(p, tries=40):
    """测试客户端旁路直读共享文件：与服务端原子替换(os.replace)竞争时 Windows 会短暂拒绝访问，退避重试。"""
    for i in range(tries):
        try:
            return p.read_text(encoding="utf-8")
        except PermissionError:
            if i == tries - 1:
                raise
            await asyncio.sleep(min(0.01 * (2 ** i), 0.2))


class Load:
    def __init__(self, minutes: float, out: Path, seed: int = 1):
        self.minutes, self.out, self.rnd = minutes, out, random.Random(seed)
        self.recs: list = []
        self.samples: list = []
        self.events: list = []          # 干预时间线
        self.notes: dict = {}
        self.crash_at = self.cancel_at = None

    def ev(self, what: str, **kw):
        self.events.append({"ts": round(time.time(), 3), "t_rel_s": round(time.time() - self.t0, 1), "event": what, **kw})

    # ---------------- 会话行为 ----------------
    async def think(self):
        await asyncio.sleep(self.rnd.uniform(0.3, 1.5))

    async def gis(self, s: S.SimSession, idx: int):
        files = sorted(self.gis_dir.glob("*.csv"))
        browser = idx == 0
        if browser:
            await s.call("browser_open", {"url": self.site.url("gis?layer=parcels")}, expect=EXPECT["browser"])
        n = 0
        while time.time() < self.end:
            n += 1
            f = self.rnd.choice(files)
            a = self.rnd.randint(1, 500)
            await s.call("read_file", {"path": str(f), "start_line": a, "end_line": a + 60}, expect=EXPECT["gis"])
            if n % 3 == 0:
                await s.call("search_files", {"pattern": "landuse_(wetland|water)", "path": str(self.gis_dir),
                                              "glob": f"parcels_{self.rnd.randint(0, 2)}*.csv", "max_results": 100}, expect=EXPECT["gis"])
            if n % 7 == 0:
                await s.call("list_files", {"path": str(self.gis_dir)}, expect=EXPECT["gis"])
            if browser and n % 4 == 0:
                r = await s.call("browser_inspect", {"mode": "summary"}, expect=EXPECT["browser"])
                if not r["success"] and r.get("error_code") in ("BROWSER_CRASHED", "CDP_TIMEOUT"):
                    r["expected"] = self.crash_at is not None
                    r2 = await s.call("browser_open", {"url": self.site.url("gis?layer=parcels&reopen=1")}, expect=EXPECT["browser"])
                    self.ev("gis-0 浏览器崩溃后重新打开", ok=r2["success"], code=r2.get("error_code"))
            await self.think()

    async def memory(self, s: S.SimSession, idx: int):
        tag = f"zvfix-load-mem{idx}"
        r = await s.call("memory_save", {"content": f"load memory {idx} v0", "tags": tag}, expect=EXPECT["memory"])
        m = re.search(r"#(\d+)", r.get("_text", ""))
        mid = int(m.group(1)) if m else 0
        self.notes.setdefault("memory_ids", {})[s.sid] = mid
        last, n, conflicts = "", 0, 0
        while time.time() < self.end:
            n += 1
            r = await s.call("memory_search", {"query": "load memory", "tags": tag}, expect=EXPECT["memory"])
            rev = 0
            for mm in REV_RX.finditer(r.get("_text", "")):
                if int(mm.group(1)) == mid:
                    rev = int(mm.group(2))
            if mid and rev:
                content = f"load memory {idx} v{n}"
                u = await s.call("memory_update", {"memory_id": mid, "content": content, "expected_revision": rev}, expect=EXPECT["memory"])
                if u["success"]:
                    last = content
                # 偶尔用过期版本号更新：必须被拒绝（REVISION_CONFLICT），不能覆盖
                if n % 6 == 0:
                    c = await s.call("memory_update", {"memory_id": mid, "content": f"STALE {idx} {n}", "expected_revision": rev},
                                     expect=("REVISION_CONFLICT",))
                    if c.get("error_code") == "REVISION_CONFLICT":
                        conflicts += 1
                    elif c["success"]:
                        c["expected"] = False
            await self.think()
        self.notes.setdefault("memory_last", {})[s.sid] = {"id": mid, "last": last, "stale_rejected": conflicts}

    async def window(self, s: S.SimSession, idx: int):
        w = self.wins[idx]
        r = await s.call("visual_start", {"goal": f"load window {idx}", "hwnd": w.hwnd, "pid": w.pid}, expect=EXPECT["window"])
        sid = _json(r["_text"]).get("visual_session_id", "") if r["success"] else ""
        n, cancelled = 0, False
        while time.time() < self.end:
            n += 1
            if idx == 1 and not cancelled and self.cancel_at and time.time() >= self.cancel_at:
                c = await s.call("visual_cancel", {"visual_session_id": sid, "reason": "T035 中途取消"})
                self.ev("取消 win-1 视觉会话", ok=c["success"], code=c.get("error_code"))
                cancelled = True
                o = await s.call("visual_observe", {"visual_session_id": sid, "include": "status"}, expect=EXPECT["window_after_cancel"])
                self.notes["observe_after_cancel"] = {"success": o["success"], "code": o.get("error_code")}
                r = await s.call("visual_start", {"goal": "load window 1 (after cancel)", "hwnd": w.hwnd, "pid": w.pid}, expect=EXPECT["window"])
                sid = _json(r["_text"]).get("visual_session_id", "") if r["success"] else ""
            inc = "status,tree,screenshot" if n % 3 == 0 else "status,tree"
            await s.call("visual_observe", {"visual_session_id": sid, "include": inc}, expect=EXPECT["window"])
            await self.think()
        self.notes.setdefault("visual_sessions", {})[s.sid] = sid

    async def code(self, s: S.SimSession, idx: int):
        f = self.ws / f"wt{idx}" / "src" / f"mod_{idx}.py"
        shared = self.ws / "proj" / "shared" / "notes.md"
        edits = appends = conflicts = 0
        n = 0
        while time.time() < self.end:
            n += 1
            r = await s.call("read_file", {"path": str(f)}, expect=EXPECT["code"])
            m = SHA_RX.search(r.get("_text", ""))
            cur = re.search(r"counter = (\d+)", r.get("_text", ""))
            if m and cur:
                k = int(cur.group(1))
                e = await s.call("edit_file", {"path": str(f), "old_text": f"counter = {k}", "new_text": f"counter = {k + 1}",
                                               "expected_sha256": m.group(1)}, expect=EXPECT["code"])
                edits += e["success"]
            if n % 3 == 0:
                await s.call("run_command", {"command": f"git -C \"{self.ws / f'wt{idx}'}\" status --short", "timeout_seconds": 30},
                             expect=EXPECT["code"])
            if n % 4 == idx % 4:      # 共享文件：带 SHA 追加，冲突后重新读取再合并
                for _ in range(4):
                    r = await s.call("read_file", {"path": str(shared)}, expect=EXPECT["code"])
                    m = SHA_RX.search(r.get("_text", ""))
                    if not m:
                        break
                    txt = await _read_shared(shared)   # 服务端 os.replace 期间直接打开可能 PermissionError，重试
                    last = txt.rstrip("\n").split("\n")[-1]
                    e = await s.call("edit_file", {"path": str(shared), "old_text": last + "\n", "new_text": f"{last}\n- code-{idx} #{n}\n",
                                                   "expected_sha256": m.group(1)}, expect=EXPECT["code_shared"])
                    if e["success"]:
                        appends += 1
                        break
                    conflicts += e.get("error_code") in ("FILE_REVISION_CONFLICT", "EDIT_NO_MATCH")
            await self.think()
        self.notes.setdefault("code", {})[s.sid] = {"edits_ok": edits, "shared_appends_ok": appends, "shared_conflicts": conflicts}

    # ---------------- 干预与监控 ----------------
    async def interventions(self):
        dur = self.end - self.t0
        plan = [(0.25, "move"), (0.40, "crash"), (0.45, "minimize"), (0.50, "show"), (0.60, "cancel")]
        for frac, what in plan:
            await asyncio.sleep(max(0, self.t0 + dur * frac - time.time()))
            if what in ("move", "minimize", "show"):
                cmd = {"move": "shift 40 25", "minimize": "minimize", "show": "show"}[what]
                info = await asyncio.to_thread(self.wins[0].cmd, cmd)
                self.ev(f"win-0 {cmd}（测试窗口自身，不激活）", minimized=info.get("minimized"))
            elif what == "crash":
                from s2util import crash_browser, devtools_ports
                ports = devtools_ports(self.inst)
                if ports:
                    self.crash_at = time.time()  # 先置位：崩溃调用返回前已可能有调用拿到 BROWSER_CRASHED
                    m = await asyncio.to_thread(crash_browser, next(iter(ports.values())))
                    self.ev("gis-0 浏览器崩溃（CDP）", method=m)
                else:
                    self.ev("没有找到浏览器 DevTools 端口，跳过崩溃注入")
            elif what == "cancel":
                self.cancel_at = time.time()
                self.ev("请求取消 win-1")

    async def monitor(self, s: S.SimSession):
        pid = self.inst.proc.pid
        spid = S.server_pid(pid)                 # 资源采样对准真正的服务进程（不是 venv 启动器）
        self.notes["server_pid"] = {"launcher": pid, "server": spid}
        cpu0, t0 = None, time.time()
        while time.time() < self.end + 2:
            r = await s.call("zero_runtime_status", {})
            st = {}
            with contextlib.suppress(Exception):
                st = _json(r["_text"])
            ps = S.proc_stats(spid)
            now = time.time()
            if cpu0 is not None and ps:
                ps["cpu_pct"] = round((ps["cpu_s"] - cpu0[0]) / max(0.001, now - cpu0[1]) * 100, 1)
            if ps:
                cpu0 = (ps["cpu_s"], now)
            dbs = {}
            for p in self.inst.data.glob("*.db*"):
                with contextlib.suppress(OSError):        # -journal 等临时文件可能在 glob 与 stat 之间消失
                    dbs[p.name] = p.stat().st_size
            self.samples.append({"ts": round(now, 2), "t_rel_s": round(now - self.t0, 1), "server": ps,
                                 "tree": S.tree_counts(pid), "free_mem_mb": S.free_mem_mb(),
                                 "pools": {k: {"active": v.get("active"), "waiting": v.get("waiting")} for k, v in (st.get("pools") or {}).items()},
                                 "totals": st.get("totals"), "db_bytes": dbs})
            await asyncio.sleep(5)

    # ---------------- 主流程 ----------------
    async def run_async(self):
        url = self.inst.url
        roles = [("gis", i) for i in range(3)] + [("memory", i) for i in range(2)] + [("window", i) for i in range(2)] + \
                [("code", i) for i in range(3)]
        sessions = [S.SimSession(url, self.inst.token, f"zvfix-load-{r}-{i}", case="T035", sink=self.recs, role=r) for r, i in roles]
        mon = S.SimSession(url, self.inst.token, "zvfix-load-monitor", header="x-zero-conversation-id", case="monitor", sink=[])
        async with contextlib.AsyncExitStack() as st:
            for s in sessions + [mon]:
                await st.enter_async_context(s)
            self.t0 = time.time()
            self.end = self.t0 + self.minutes * 60
            fns = {"gis": self.gis, "memory": self.memory, "window": self.window, "code": self.code}
            async def guard(name, coro):
                try:
                    await coro
                except Exception as e:          # 单个角色脚本出错只记入结果，不拖垮其他会话
                    self.notes.setdefault("role_crash", {})[name] = repr(e)[:300]
            await asyncio.gather(*(guard(s.sid, fns[r](s, i)) for s, (r, i) in zip(sessions, roles)),
                                 guard("interventions", self.interventions()), guard("monitor", self.monitor(mon)))
            fin = await mon.call("zero_runtime_status", {})
            self.notes["final_status"] = _json(fin["_text"]).get("totals")
            self.notes["transport_errors"] = {s.sid: s.transport_errors for s in sessions}
        return sessions

    def run(self) -> dict:
        self.out.mkdir(parents=True, exist_ok=True)
        if S.free_mem_mb() and S.free_mem_mb() < 800:
            raise SystemExit(f"可用内存不足（{S.free_mem_mb()} MB），为避免影响本机其他程序，不启动压测")
        self.inst = Z.Isolated(f"load3223_{int(time.time())}", zero_exe=zero_exe())
        self.inst.start()
        from s2util import Site
        from s3util import FixtureWindow
        self.site = Site()
        self.wins = [FixtureWindow(), FixtureWindow()]
        fg0 = _fg_pid()
        try:
            self.ws = self.inst.root / "workspace"
            self.gis_dir, _ = make_fixtures(self.ws)
            before = gis_digest(self.gis_dir)
            sessions = asyncio.run(self.run_async())
            time.sleep(2)
            after = gis_digest(self.gis_dir)
            checks = self.checks(sessions, before, after)
        finally:
            for w in self.wins:
                w.close()
            self.site.close()
            self.inst.stop()
        cleanup = getattr(self.inst, "cleanup", {})
        checks["no_leftover_processes"] = {"pass": not cleanup.get("still_alive"), "stop": cleanup.get("stop"),
                                           "still_alive": cleanup.get("still_alive")}
        checks["foreground_not_ours"] = {"pass": _fg_pid() not in [w.pid for w in self.wins], "fg_pid_before": fg0, "fg_pid_after": _fg_pid()}
        S.write_jsonl(self.out / "raw_calls.jsonl", self.recs)
        with open(self.out / "resources.jsonl", "w", encoding="utf-8") as f:
            for x in self.samples:
                f.write(json.dumps(x, ensure_ascii=False) + "\n")
        summ = {"test_case_id": "T035", "test_env": f"isolated port {self.inst.port}, real UIA helper, headless browser",
                "minutes": self.minutes, "session_count": 10, "mix": "3 GIS / 2 memory / 2 window / 3 code",
                "calls": len(self.recs), "by_tool": S.summarize(self.recs), "by_role": S.summarize(self.recs, key=lambda r: r["role"]),
                "short_reads": S.summarize([r for r in self.recs if r["tool"] in ("read_file", "list_files")], key=lambda r: "read"),
                # 稳态：去掉开头 60 秒（浏览器 / Helper 冷启动、杀毒扫描新建的测试数据）；两组数字都报告
                "short_reads_steady": S.summarize([r for r in self.recs if r["tool"] in ("read_file", "list_files")
                                                   and r["ts_start"] >= self.t0 + min(60, self.minutes * 60 / 3)], key=lambda r: "read"),
                "client_max_overlap": S.max_overlap(self.recs), "resources": _res_summary(self.samples), "events": self.events,
                "notes": {k: v for k, v in self.notes.items()}, "checks": checks,
                "pass": all(c.get("pass") for c in checks.values())}
        (self.out / "summary.json").write_text(json.dumps(summ, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
        return summ

    def checks(self, sessions, before, after) -> dict:
        c = {}
        unexpected = [{k: v for k, v in r.items() if not k.startswith("_")} for r in self.recs if not r["expected"]]
        c["no_unexpected_errors"] = {"pass": not unexpected, "count": len(unexpected), "first": unexpected[:10]}
        c["no_disconnects"] = {"pass": not any(self.notes["transport_errors"].values()), "transport_errors": self.notes["transport_errors"]}
        fs = self.notes.get("final_status") or {}
        c["pools_drained"] = {"pass": fs.get("active") == 0 and fs.get("waiting") == 0, "final": fs}
        c["gis_data_untouched"] = {"pass": before == after, "files": len(after)}
        # 身份：每个模拟聊天恰好对应一个历史分组，且分组内调用数 = 客户端发出的调用数（不串号、不丢记录）
        # 历史记录在调用返回后才落库：最后一次调用可能还没写完，最多等 20 秒
        deadline = time.time() + 20
        while True:
            h = sqlite3.connect(f"file:{(self.inst.data / 'history.db').as_posix()}?mode=ro", uri=True, timeout=10)
            ident = {}
            try:
                for s in sessions:
                    rows = h.execute("SELECT id, calls FROM conversations WHERE upstream_id LIKE ?", (f"%{s.sid}",)).fetchall()
                    ident[s.sid] = {"groups": len(rows), "history_calls": sum(r[1] for r in rows), "client_calls": len(s.mine)}
            finally:
                h.close()
            ok = all(v["groups"] == 1 and v["history_calls"] == v["client_calls"] for v in ident.values())
            if ok or time.time() > deadline:
                break
            time.sleep(1)
        c["identity_attribution"] = {"pass": ok, "per_session": ident}
        # 写代码：每个 worktree 的计数器 = 成功的 edit_file 次数（无丢失更新）；共享文件追加行数 = 成功追加次数
        code = self.notes.get("code", {})
        wt = {}
        for i in range(3):
            k = int(re.search(r"counter = (\d+)", (self.ws / f"wt{i}" / "src" / f"mod_{i}.py").read_text(encoding="utf-8")).group(1))
            wt[i] = {"counter": k, "edits_ok": code.get(f"zvfix-load-code-{i}", {}).get("edits_ok")}
        lines = sum(1 for x in (self.ws / "proj" / "shared" / "notes.md").read_text(encoding="utf-8").splitlines() if x.startswith("- code-"))
        appends = sum(v.get("shared_appends_ok", 0) for v in code.values())
        c["no_lost_updates"] = {"pass": all(v["counter"] == v["edits_ok"] for v in wt.values()) and lines == appends,
                                "worktrees": wt, "shared_lines": lines, "shared_appends_ok": appends,
                                "shared_conflicts_detected": sum(v.get("shared_conflicts", 0) for v in code.values())}
        # 记忆：最终内容 = 自己最后一次成功写入；过期版本写入全部被拒
        m = sqlite3.connect(f"file:{(self.inst.data / 'memory.db').as_posix()}?mode=ro", uri=True)
        mem = {}
        try:
            for sid, v in (self.notes.get("memory_last") or {}).items():
                row = m.execute("SELECT content FROM memories WHERE id=?", (v["id"],)).fetchone()
                mem[sid] = {**v, "db": row[0] if row else None}
        finally:
            m.close()
        c["memory_no_dirty_write"] = {"pass": bool(mem) and all(x["db"] == x["last"] and x["last"] for x in mem.values()), "per_session": mem}
        ev = [e["event"] for e in self.events]
        c["interventions_done"] = {"pass": any("崩溃" in e for e in ev) and any("取消" in e for e in ev) and any("minimize" in e for e in ev),
                                   "events": ev, "observe_after_cancel": self.notes.get("observe_after_cancel")}
        per_role = S.summarize(self.recs, key=lambda r: r["session_id"])
        c["every_session_progressed"] = {"pass": all(v["success"] >= 3 for v in per_role.values()),
                                         "success_per_session": {k: v["success"] for k, v in per_role.items()},
                                         "all_10_present": len(per_role) == 10}
        c["every_session_progressed"]["pass"] &= len(per_role) == 10
        c["no_script_crash"] = {"pass": not self.notes.get("role_crash"), "role_crash": self.notes.get("role_crash")}
        return c


def _res_summary(samples: list) -> dict:
    if not samples:
        return {}
    srv = [x["server"] for x in samples if x.get("server")]
    first, last = (srv[0], srv[-1]) if srv else ({}, {})
    waits = [x["totals"]["waiting"] for x in samples if x.get("totals")]
    act = [x["totals"]["active"] for x in samples if x.get("totals")]
    def mx(key):
        return max((x.get(key, 0) for x in srv), default=None)
    db0, db1 = samples[0]["db_bytes"], samples[-1]["db_bytes"]
    return {"samples": len(samples), "server_working_set_mb": {"first": first.get("working_set_mb"), "last": last.get("working_set_mb"), "max": mx("working_set_mb")},
            "server_private_mb": {"first": first.get("private_mb"), "last": last.get("private_mb"), "max": mx("private_mb")},
            "server_handles": {"first": first.get("handles"), "last": last.get("handles"), "max": mx("handles")},
            "server_threads": {"first": first.get("threads"), "last": last.get("threads"), "max": mx("threads")},
            "cpu_pct_peak": mx("cpu_pct"), "queue_waiting_peak": max(waits, default=None), "active_peak": max(act, default=None),
            "helper_browser_procs_max": max((sum(x["tree"].values()) for x in samples), default=None),
            "tree_last": samples[-1]["tree"], "db_bytes_first": db0, "db_bytes_last": db1,
            "free_mem_mb_min": min(x["free_mem_mb"] for x in samples)}


def _fg_pid() -> int:
    if os.name != "nt":
        return 0
    import ctypes
    from ctypes import wintypes
    pid = wintypes.DWORD()
    ctypes.windll.user32.GetWindowThreadProcessId(ctypes.windll.user32.GetForegroundWindow(), ctypes.byref(pid))
    return pid.value


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="ZERO 10 会话 3-2-2-3 混合压测（隔离实例）")
    ap.add_argument("--minutes", type=float, default=30)
    ap.add_argument("--out", default=str(Path(tempfile.gettempdir()) / "zvfix_ui" / f"load_{time.strftime('%Y%m%d_%H%M%S')}"))
    ap.add_argument("--seed", type=int, default=1)
    a = ap.parse_args()
    res = Load(a.minutes, Path(a.out), a.seed).run()
    print(json.dumps({"pass": res["pass"], "calls": res["calls"], "out": a.out,
                      "checks": {k: v.get("pass") for k, v in res["checks"].items()},
                      "short_reads": res["short_reads"], "resources": res["resources"]}, ensure_ascii=False, indent=1))
    sys.exit(0 if res["pass"] else 1)
