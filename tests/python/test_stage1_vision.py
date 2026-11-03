"""阶段 1：T002–T005（截图有效、参数反馈、HTTP 记录、Helper 超时四层一致）"""
import asyncio
import json
import struct
import time
import zlib

import pytest
import zvfix_env as Z


def png_info(png: bytes):
    """独立校验 PNG：签名、块 CRC、IHDR→IDAT→IEND、解压后数据量与宽高一致"""
    assert png[:8] == b"\x89PNG\r\n\x1a\n", "PNG 签名错误"
    pos, types, idat, size = 8, [], b"", None
    while pos < len(png):
        ln = struct.unpack(">I", png[pos:pos + 4])[0]
        typ, data = png[pos + 4:pos + 8], png[pos + 8:pos + 8 + ln]
        crc = struct.unpack(">I", png[pos + 8 + ln:pos + 12 + ln])[0]
        assert zlib.crc32(typ + data) & 0xFFFFFFFF == crc, f"{typ} CRC 错误"
        types.append(typ)
        if typ == b"IHDR":
            size = struct.unpack(">IIBB", data[:10])
        if typ == b"IDAT":
            idat += data
        pos += 12 + ln
    assert types[0] == b"IHDR" and types[-1] == b"IEND" and b"IDAT" in types
    w, h, depth, ctype = size
    bpp = {2: 3, 6: 4}[ctype]
    assert len(zlib.decompress(idat)) == h * (1 + w * bpp)
    return w, h


def err_of(res) -> dict:
    assert res.isError, f"应为 isError，实际：{Z.text_of(res)[:300]}"
    t = Z.text_of(res)
    return json.JSONDecoder().raw_decode(t[t.index("{"):])[0]   # FastMCP 可能加 "Error executing tool x: " 前缀


def last_history(inst, tool, since, wait=5.0):
    # 未执行的调用（工具不存在/参数错误）在响应发出后才异步写入历史，负载高时可能晚几百毫秒，这里短暂轮询
    deadline = time.time() + wait
    rows = inst.history(tool, since)
    while not rows and time.time() < deadline:
        time.sleep(0.2)
        rows = inst.history(tool, since)
    assert rows, f"history 中没有 {tool} 记录"
    return rows[-1]


# ---------------- T002 ----------------
def test_t002_full_desktop_png(inst):
    t0 = time.time()
    res = inst.call("screenshot", {"monitor": 0, "max_width": 1600})
    assert not res.isError, Z.text_of(res)[:300]
    imgs = Z.images_of(res)
    assert len(imgs) == 1
    w, h = png_info(imgs[0])
    meta = json.loads(Z.text_of(res).split("\n", 1)[1].split("\n\n（ZERO")[0])
    assert meta["ok"] is True and meta["monitor"] == 0 and [w, h] == meta["image_size"]
    Z.save_artifact("t002_monitor0.png", imgs[0])
    assert last_history(inst, "screenshot", t0)["ok"] == 1


# ---------------- T003 ----------------
def test_t003_specific_monitor_png(inst):
    t0 = time.time()
    res = inst.call("screenshot", {"monitor": 1, "max_width": 1280})
    assert not res.isError, Z.text_of(res)[:300]
    w, h = png_info(Z.images_of(res)[0])
    assert w <= 1280
    Z.save_artifact("t003_monitor1.png", Z.images_of(res)[0])
    assert last_history(inst, "screenshot", t0)["ok"] == 1


@pytest.mark.parametrize("monitor", [99, -1])
def test_t003_bad_monitor_feedback(inst, monitor):
    t0 = time.time()
    e = err_of(inst.call("screenshot", {"monitor": monitor}))
    assert e["code"] == "BAD_ARGUMENT" and e["ok"] is False and e["trace_id"] and e["retryable"] is False
    assert "monitor" in e["message"]
    row = last_history(inst, "screenshot", t0)
    assert row["ok"] == 0 and e["trace_id"] in row["result"]


# ---------------- T004 ----------------
def test_t004_http_recording_unknown_tool(inst):
    t0 = time.time()
    res = inst.call("zvfix_no_such_tool", {"x": 1})
    assert res.isError
    row = last_history(inst, "zvfix_no_such_tool", t0)
    assert row["ok"] == 0 and "调用未执行" in row["result"]


def test_t004_http_recording_bad_args(inst):
    t0 = time.time()
    res = inst.call("screenshot", {"monitor": "abc"})
    assert res.isError
    row = last_history(inst, "screenshot", t0)
    assert row["ok"] == 0


def test_t004_success_still_recorded(inst):
    t0 = time.time()
    res = inst.call("system_info", {})
    assert not res.isError
    assert last_history(inst, "system_info", t0)["ok"] == 1


# ---------------- T005 ----------------
def _assert_four_layers(inst, tool, e, t0):
    """MCP isError（e）→ history ok=0（同 trace_id）→ ui_actions ok=0（视觉工作台界面数据源，同 trace_id）"""
    row = last_history(inst, tool, t0)
    assert row["ok"] == 0 and e["trace_id"] in row["result"]
    audit = [a for a in inst.ui_audit(tool, t0) if e["trace_id"] in (a["detail"] or "")]
    assert audit and audit[-1]["ok"] == 0, f"ui_actions 没有失败记录：{inst.ui_audit(tool, t0)}"


def test_t005_helper_hang_is_failure_everywhere(inst, tray_hwnd):
    t0 = time.time()
    res = inst.call("ui_wait", {"hwnd": tray_hwnd, "element": "hang", "timeout": 0.5}, timeout=60)
    e = err_of(res)
    assert e["code"] == "HELPER_TIMEOUT" and e["retryable"] is True
    assert e["data"]["helper_pid"] > 0
    _assert_four_layers(inst, "ui_wait", e, t0)
    # 卡死的 Helper 已被替换：下一次调用正常
    ok = inst.call("ui_inspect", {"hwnd": tray_hwnd, "max_depth": 1})
    assert not ok.isError, Z.text_of(ok)[:300]


def test_t005_condition_timeout_is_failure(inst, tray_hwnd):
    t0 = time.time()
    e = err_of(inst.call("ui_wait", {"hwnd": tray_hwnd, "element": "timeout", "timeout": 0.5}))
    assert e["code"] == "TIMEOUT" and e["retryable"] is True
    _assert_four_layers(inst, "ui_wait", e, t0)


def test_t005_title_wait_timeout_is_failure(inst):
    t0 = time.time()
    e = err_of(inst.call("ui_wait", {"hwnd": 0, "title": "zvfix-不存在的窗口-7f3a", "timeout": 1}))
    assert e["code"] == "TIMEOUT"
    _assert_four_layers(inst, "ui_wait", e, t0)


def test_t005_helper_crash_redacted(inst, tray_hwnd):
    t0 = time.time()
    e = err_of(inst.call("ui_wait", {"hwnd": tray_hwnd, "element": "crash", "timeout": 0.5}))
    assert e["code"] == "HELPER_CRASH"
    tail = e["data"]["stderr_tail"]
    assert "zvfixFAKEtoken" not in tail, "stderr 中的 Token 必须脱敏"
    _assert_four_layers(inst, "ui_wait", e, t0)


def test_t005_garbage_output(inst, tray_hwnd):
    t0 = time.time()
    e = err_of(inst.call("ui_wait", {"hwnd": tray_hwnd, "element": "garbage", "timeout": 0.5}))
    assert e["code"] == "UIA_ERROR"
    _assert_four_layers(inst, "ui_wait", e, t0)


def test_t005_one_hung_helper_does_not_block_others(inst, tray_hwnd):
    async def run():
        hang = asyncio.create_task(inst.acall("ui_wait", {"hwnd": tray_hwnd, "element": "hang", "timeout": 0.5}, timeout=60))
        await asyncio.sleep(2)
        t = time.time()
        r = await inst.acall("ui_inspect", {"hwnd": tray_hwnd, "max_depth": 1})
        quick = time.time() - t
        h = await hang
        return r, quick, h
    r, quick, h = asyncio.run(run())
    assert not r.isError and quick < 8, f"其他观察请求被卡住 {quick:.1f}s"
    assert err_of(h)["code"] == "HELPER_TIMEOUT"
