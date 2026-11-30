"""T005 / T016 用的假 UIA Helper（替代 ZERO.exe --uia-helper）：逐行读 JSON 请求，按 selector 模拟不同故障。

selector：
  hang     —— 读到请求后不再响应（模拟目标程序卡死 → HELPER_TIMEOUT）；外壳进程被结束后自行退出，最长 60 秒
  timeout  —— 返回 {"ok":false,"code":"TIMEOUT"}（条件未满足）
  crash    —— 往 stderr 写一行（含假 Token，验证脱敏）后以退出码 3 退出（→ HELPER_CRASH）
  garbage  —— 输出无法解析的内容（→ UIA_ERROR）
  fgchange —— act 成功，但报告 foreground_changed=true（模拟动作把目标窗口带到前台，验证 visual.foreground_changed_policy）
  never    —— wait 一直不满足：直到 timeout_ms 到期（TIMEOUT）或 stop_file 出现（EMERGENCY_STOP，视觉提速 BR-15）
  rd_value / rd_text / rd_wm / rd_crlf / rd_long / rd_none —— read 命令（R2 读取链）：分别返回 value_pattern / text_pattern / wm_gettext / 带 CRLF 的 wm_gettext /
           超长（truncated）/ READ_UNSUPPORTED
  wl_pattern / wl_readonly / wl_bg —— act 返回 PATTERN_UNSUPPORTED / READ_ONLY / BACKGROUND_UNSUPPORTED（白名单错误，R2 F3）
  legacy   —— act 成功，acted_via=legacy_default_action
其他 tree/find/wait 请求立即返回 ok。
batch 命令（视觉提速 §6.7）：逐个子步按上面的 selector 规则模拟（子步 selector 或其 wait.selector 为 hang 时卡死）。
"""
import ctypes
import json
import os
import sys
import time


def _wait_parent(limit_s: float):
    """模拟卡死：不响应，直到父进程（.cmd 外壳）被 ZERO 结束或超过 limit_s，然后自行退出，不留孤儿进程"""
    if os.name == "nt":
        k = ctypes.windll.kernel32
        h = k.OpenProcess(0x00100000, False, os.getppid())     # SYNCHRONIZE
        if h:
            k.WaitForSingleObject(h, int(limit_s * 1000))
            k.CloseHandle(h)
            return
    time.sleep(limit_s)


def _wait_never(q: dict) -> dict:
    end = time.time() + (q.get("timeout_ms") or 5000) / 1000
    stop = q.get("stop_file") or ""
    while time.time() < end:
        if stop and os.path.exists(stop):
            return {"ok": False, "code": "EMERGENCY_STOP", "message": "stub: stop_file"}
        time.sleep(0.03)
    return {"ok": False, "code": "TIMEOUT", "message": "stub: never"}


WL = {"wl_pattern": ("PATTERN_UNSUPPORTED", "stub: 元素不支持该动作"), "wl_readonly": ("READ_ONLY", "stub: 元素只读"),
      "wl_bg": ("BACKGROUND_UNSUPPORTED", "stub: 后台不支持")}
READS = {"rd_value": ("VAL", "value_pattern"), "rd_text": ("TXT", "text_pattern"), "rd_wm": ("WM", "wm_gettext"), "rd_crlf": ("a\r\nb", "wm_gettext"),
         "rd_long": ("x" * 10, "wm_gettext")}


def _batch(q: dict) -> dict:
    res = []
    stop = q.get("stop_file") or ""
    for i, sp in enumerate(q.get("steps") or []):
        if stop and os.path.exists(stop):
            return {"ok": True, "batch_ok": False, "stopped": "emergency_stop", "failed_index": i, "code": "EMERGENCY_STOP", "results": res}
        w = sp.get("wait") or {}
        if sp.get("selector") in WL:
            code, msg = WL[sp["selector"]]
            res.append({"ok": False, "dispatched": False, "code": code, "message": msg, "elapsed_ms": 1})
            return {"ok": True, "batch_ok": False, "failed_index": i, "code": code, "results": res}
        if "hang" in (sp.get("selector"), w.get("selector")):
            _wait_parent(60)
            sys.exit(0)
        r = {"ok": True, "action": sp.get("action"), "method": "stub", "acted_via": "stub", "dispatched": True, "elapsed_ms": 1}
        if w:
            wr = _wait_never(dict(w, stop_file=stop)) if w.get("selector") in ("never", "timeout") else {"ok": True, "state": w.get("state")}
            if not wr["ok"]:
                r.update(ok=False, code=wr["code"], message=wr["message"])
                res.append(r)
                return {"ok": True, "batch_ok": False, "failed_index": i, "code": wr["code"], "results": res,
                        "stopped": "emergency_stop" if wr["code"] == "EMERGENCY_STOP" else None}
        res.append(r)
    return {"ok": True, "batch_ok": True, "results": res, "stopped": None}


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        q = json.loads(line)
        sel = q.get("selector", "")
        if sel == "hang":
            _wait_parent(60)
            return
        if sel == "crash":
            sys.stderr.write("stub helper crashed; Authorization: Bearer zvfixFAKEtokenFAKEtokenFAKE0000\n")
            sys.stderr.flush()
            sys.exit(3)
        if sel == "garbage":
            print("not-json <<<", flush=True)
            continue
        if q.get("cmd") == "read" and sel in READS | {"rd_none": None}:
            if sel == "rd_none":
                out = {"ok": False, "code": "READ_UNSUPPORTED", "message": "stub: 三种读取方式都不可用"}
            else:
                txt, via = READS[sel]
                out = {"ok": True, "text": txt, "read_via": via, "truncated": sel == "rd_long", "length": len(txt)}
            print(json.dumps(out, ensure_ascii=False), flush=True)
            continue
        if q.get("cmd") == "act" and sel in WL:
            code, msg = WL[sel]
            print(json.dumps({"ok": False, "code": code, "message": msg}, ensure_ascii=False), flush=True)
            continue
        if q.get("cmd") == "act" and sel == "legacy":
            print(json.dumps({"ok": True, "action": q.get("action"), "method": "uia", "acted_via": "legacy_default_action"}), flush=True)
            continue
        if q.get("cmd") == "batch":
            print(json.dumps(_batch(q), ensure_ascii=False), flush=True)
            continue
        if q.get("cmd") == "capture":
            out = {"ok": False, "code": "BAD_COMMAND", "message": "stub: capture 未实现（Python 退回 PNG 截图）"}
            print(json.dumps(out, ensure_ascii=False), flush=True)
            continue
        if sel == "never" and q.get("cmd") == "wait":
            print(json.dumps(_wait_never(q), ensure_ascii=False), flush=True)
            continue
        if sel == "timeout":
            out = {"ok": False, "code": "TIMEOUT", "message": f"等待 {q.get('timeout_ms')} 毫秒后仍未满足条件：stub"}
        elif sel == "fgchange":
            out = {"ok": True, "action": q.get("action"), "method": "invoke", "foreground_changed": True}
        elif q.get("cmd") == "tree":
            out = {"ok": True, "nodes": [], "count": 0, "truncated": False}
        else:
            out = {"ok": True, "state": q.get("state"), "elapsed_ms": 1}
        print(json.dumps(out, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
