"""T005 / T016 用的假 UIA Helper（替代 ZERO.exe --uia-helper）：逐行读 JSON 请求，按 selector 模拟不同故障。

selector：
  hang     —— 读到请求后不再响应（模拟目标程序卡死 → HELPER_TIMEOUT）；外壳进程被结束后自行退出，最长 60 秒
  timeout  —— 返回 {"ok":false,"code":"TIMEOUT"}（条件未满足）
  crash    —— 往 stderr 写一行（含假 Token，验证脱敏）后以退出码 3 退出（→ HELPER_CRASH）
  garbage  —— 输出无法解析的内容（→ UIA_ERROR）
  fgchange —— act 成功，但报告 foreground_changed=true（模拟动作把目标窗口带到前台，验证 visual.foreground_changed_policy）
其他 tree/find/wait 请求立即返回 ok。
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
