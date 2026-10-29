"""联调用的假 grok。只看参数和环境变量，不访问网络，不读凭据。

LIANTIAO_FAKE_MODE：ok（退出码 0，写出 JSON）、crash（立刻以 LIANTIAO_FAKE_EXIT 退出，默认 3）、
hang（拉起一个子进程后睡 LIANTIAO_FAKE_SLEEP 秒，默认 30）。
LIANTIAO_FAKE_COST：ok 模式写进 JSON 的 total_cost_usd。
LIANTIAO_FAKE_DUMP_ENV=1：只把 HTTP_PROXY / HTTPS_PROXY / NO_PROXY 写到工作目录的 env.txt。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path


def _arg(name: str, default: str = "") -> str:
    if name not in sys.argv:
        return default
    i = sys.argv.index(name)
    if i + 1 >= len(sys.argv):
        return default
    return sys.argv[i + 1]


def main() -> int:
    if len(sys.argv) >= 2 and sys.argv[1] == "--sleep-child":
        time.sleep(float(sys.argv[2] if len(sys.argv) > 2 else "60"))
        return 0
    if "--help" in sys.argv or "-h" in sys.argv:
        sys.stdout.write("usage: fake grok\noptions: --prompt-file --cwd --output-format json --no-subagents --always-approve\n")
        return 0
    cwd = _arg("--cwd") or os.getcwd()
    Path(cwd).mkdir(parents=True, exist_ok=True)
    if os.environ.get("LIANTIAO_FAKE_DUMP_ENV") == "1":
        lines = [
            "HTTP_PROXY=" + os.environ.get("HTTP_PROXY", ""),
            "HTTPS_PROXY=" + os.environ.get("HTTPS_PROXY", ""),
            "NO_PROXY=" + os.environ.get("NO_PROXY", ""),
        ]
        Path(cwd, "env.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    mode = os.environ.get("LIANTIAO_FAKE_MODE", "ok").strip().lower()
    sleep = float(os.environ.get("LIANTIAO_FAKE_SLEEP", "0.4" if mode != "hang" else "30"))
    if mode == "crash":
        return int(os.environ.get("LIANTIAO_FAKE_EXIT", "3"))
    if mode == "hang":
        child = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "--sleep-child", "60"])
        Path(cwd, "child.pid").write_text(str(child.pid), encoding="ascii")
        time.sleep(sleep)
        return 0
    time.sleep(sleep)
    if mode == "fail":
        sys.stdout.write('{"text":"fail"}\n')
        return int(os.environ.get("LIANTIAO_FAKE_EXIT", "1"))
    cost = float(os.environ.get("LIANTIAO_FAKE_COST", "0.02"))
    sys.stdout.write(json.dumps({"text": "ok", "total_cost_usd": cost}, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except BrokenPipeError:
        raise SystemExit(0)
