"""阶段 3/4 公共工具：真实 UIA Helper 路径、Win32 测试窗口进程、视觉会话调用封装。"""
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest
import zvfix_env as Z
from s2util import err_of, ok_of

HERE = Path(__file__).resolve().parent
A = {"X-ZERO-Conversation-Id": "zvfix-visual-A"}
B = {"X-ZERO-Conversation-Id": "zvfix-visual-B"}


def real_helper() -> str:
    """隔离构建出的 ZERO.exe（只以 --uia-helper 方式被 MCP 服务启动，不显示窗口、不占单实例锁）"""
    p = os.environ.get("ZVFIX_ZERO_EXE") or str(Path(tempfile.gettempdir()) / "zvfix_build_b" / "bin" / "ZERO" / "debug" / "ZERO.exe")
    if not Path(p).exists():
        pytest.skip(f"没有隔离构建的 ZERO.exe：{p}")
    return p


class FixtureWindow:
    """tests/python/win_fixture.py 的进程句柄：窗口放在虚拟屏幕之外、不激活"""

    def __init__(self):
        self.p = subprocess.Popen([sys.executable, "-u", str(HERE / "win_fixture.py")], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  text=True, encoding="utf-8", creationflags=0x08000000 if os.name == "nt" else 0)
        self.info = json.loads(self.p.stdout.readline())

    def cmd(self, line: str) -> dict:
        self.p.stdin.write(line + "\n")
        self.p.stdin.flush()
        self.info = json.loads(self.p.stdout.readline())
        return self.info

    @property
    def hwnd(self) -> int:
        return self.info["hwnd"]

    @property
    def pid(self) -> int:
        return self.info["pid"]

    def close(self):
        if self.p.poll() is None:
            try:
                self.cmd("quit")
            except Exception:
                pass
            try:
                self.p.wait(5)
            except subprocess.TimeoutExpired:
                self.p.terminate()          # 只结束本测试自己启动的窗口进程
                self.p.wait(5)


def v(inst, tool, args, hdr=A, ok=True):
    r = inst.call(tool, args, headers=hdr)
    if ok:
        return ok_of(r)
    e = err_of(r)
    # 视觉会话的错误细节（state / dispatched / changes …）在 data 里：展开到顶层方便断言，顶层字段优先
    return {**(e.get("data") or {}), **e}


def observe(inst, sid, include="status,tree,screenshot", hdr=A):
    """visual_observe：返回 (json, png 或 None)"""
    r = inst.call("visual_observe", {"visual_session_id": sid, "include": include}, headers=hdr)
    imgs = Z.images_of(r)
    return ok_of(r), (imgs[0] if imgs else None)


def events(inst, sid) -> list:
    return inst.gov("SELECT seq, event, from_state, to_state, reason, trigger, source, actor, revision, ts FROM visual_events"
                    " WHERE session_id=? ORDER BY seq", (sid,))


def session_row(inst, sid) -> dict:
    rows = inst.gov("SELECT * FROM visual_sessions WHERE id=?", (sid,))
    return rows[0] if rows else {}


def wait_state(inst, sid, states, timeout=20.0) -> dict:
    end = time.time() + timeout
    while True:
        r = session_row(inst, sid)
        if r.get("state") in states or time.time() > end:
            return r
        time.sleep(0.5)


def node(nodes, **kw):
    for n in nodes or []:
        if all(str(n.get(k)) == str(v_) for k, v_ in kw.items()):
            return n
    return None
