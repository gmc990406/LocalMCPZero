"""阶段 2：T011 启动失败给出诊断并完成清理（候选回退、受限 stderr、退出码、trace_id、脱敏、不占名额）"""
import os
import sys
import time

import pytest
import zvfix_env as Z
from conftest import stub_helper_cmd
from s2util import HEX32, Site, err_of, ok_of, profiles

FAKE_SECRET = "zvfixFAKEtoken0123456789abcdef"     # 假凭据：用于验证 stderr 脱敏（不是真实 Token）


def fake_browser(root):
    root.mkdir(parents=True, exist_ok=True)
    f = root / "fake_browser.cmd"
    f.write_text("@echo off\r\n"
                 f"echo [fake] Authorization: Bearer {FAKE_SECRET} 1>&2\r\n"
                 "echo [fake] GPU process failed to start 1>&2\r\n"
                 "exit /b 7\r\n", encoding="utf-8")
    return str(f)


def real_browser():
    sys.path.insert(0, str(Z.RESOURCES))
    try:
        import zero_ui
        c = zero_ui.Browser.candidates()
    finally:
        sys.path.remove(str(Z.RESOURCES))
    if not c:
        pytest.skip("本机没有 Edge/Chrome")
    return c[0]


def test_t011_start_failure_diagnostics_and_cleanup():
    root = Z.env_root() / "t011_fake"
    fake = fake_browser(root)
    missing = str(root / "no_such_browser.exe")
    inst = Z.Isolated("stage2_t011", zero_exe=stub_helper_cmd(Z.env_root() / "stub"),
                      extra_env={"MCP_BROWSER_CANDIDATES": os.pathsep.join([missing, fake])}).start()
    site = Site()
    try:
        t0 = time.time()
        errs = []
        for _ in range(13):         # 超过 12 个名额：如果失败的会话没有释放，会变成 BROWSER_CAPACITY
            errs.append(err_of(inst.call("browser_open", {"url": site.url()})))
        e = errs[0]
        assert all(x["code"] == "BROWSER_START_FAILED" for x in errs), [x["code"] for x in errs]
        assert e["retryable"] is True and e["trace_id"] and e["next_actions"]
        at = e["data"]["attempts"]
        assert [a["exe"] for a in at] == ["no_such_browser.exe", "fake_browser.cmd"]
        assert at[0]["reason"] == "文件不存在"
        assert at[1]["exit_code"] == 7 and "GPU process failed" in at[1]["stderr_tail"]
        assert len(at[1]["stderr_tail"]) <= 1500
        blob = str(errs) + inst.log_text() + str(inst.history("browser_open", t0))
        assert FAKE_SECRET not in blob, "stderr 中的凭据必须脱敏"
        assert profiles(inst) == [], "失败后临时配置目录必须删除"
        hs = inst.history("browser_open", t0)
        assert len(hs) == 13 and all(r["ok"] == 0 and "BROWSER_START_FAILED" in r["result"] for r in hs)
        assert e["trace_id"] in inst.log_text()
        Z.save_artifact("t011_start_failed.json", {"error": e, "codes": [x["code"] for x in errs], "profiles_left": len(profiles(inst))})
    finally:
        site.close()
        inst.stop()
    # 回退：第一个候选失败、第二个（真实 Edge/Chrome）成功
    inst2 = Z.Isolated("stage2_t011b", zero_exe=stub_helper_cmd(Z.env_root() / "stub"),
                       extra_env={"MCP_BROWSER_CANDIDATES": os.pathsep.join([fake, real_browser()])}).start()
    site = Site()
    try:
        o = ok_of(inst2.call("browser_open", {"url": site.url()}))
        assert HEX32.fullmatch(o["browser_session"])
        fb = o["browser_fallback"]
        assert fb["failed"][0]["exe"] == "fake_browser.cmd" and fb["failed"][0]["exit_code"] == 7
        ok_of(inst2.call("browser_close", {"browser_session": o["browser_session"]}))
        assert profiles(inst2) == []
        Z.save_artifact("t011_fallback.json", {"fallback": fb, "mode": o["session_mode"]})
    finally:
        site.close()
        inst2.stop()
