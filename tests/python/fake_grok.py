"""联调用的假 grok。只看参数和环境变量，不访问网络，不读凭据。

LIANTIAO_FAKE_MODE：ok（退出码 0，写出 JSON）、crash（立刻以 LIANTIAO_FAKE_EXIT 退出，默认 3）、
hang（拉起一个子进程后睡 LIANTIAO_FAKE_SLEEP 秒，默认 30）。
LIANTIAO_FAKE_COST：ok 模式写进 JSON 的 total_cost_usd。
LIANTIAO_FAKE_DUMP_ENV=1：只把 HTTP_PROXY / HTTPS_PROXY / NO_PROXY 写到工作目录的 env.txt。
ZERO_LIANTIAO_LOCAL_ONLY=1：ok 模式在退出前用提示词里的本地结果助手交回，不调用 MCP。
--help / --version / inspect 只回答能力探测，不睡眠、不拉起子进程、不写交回。
"""
from __future__ import annotations

import json
import os
import re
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


def _capability_probe() -> int | None:
    """版本和工具目录探测必须立刻返回。真任务的睡眠不能占用这次调用。"""
    if "--help" in sys.argv or "-h" in sys.argv:
        sys.stdout.write("usage: fake grok\noptions: --prompt-file --cwd --output-format json --no-subagents --always-approve\n")
        return 0
    if "--version" in sys.argv:
        sys.stdout.write("fake-grok 0\n")
        return 0
    if "inspect" in sys.argv:
        sys.stdout.write('{"mcpServers":[]}\n')
        return 0
    return None


def _quoted_token(text: str, pattern: str) -> str:
    matched = re.search(pattern, text)
    if not matched:
        return ""
    return matched.group(1) or matched.group(2) or ""


def _local_handoff() -> None:
    """隔离交回：按提示词里的本地结果助手写信封。不读凭证，不访问 MCP。"""
    if os.environ.get("ZERO_LIANTIAO_LOCAL_ONLY") != "1":
        return
    prompt_path = _arg("--prompt-file")
    if not prompt_path:
        return
    try:
        text = Path(prompt_path).read_text(encoding="utf-8")
    except OSError:
        return
    ctx = _quoted_token(text, r'--context\s+(?:"([^"]+)"|(\S+))')
    helper = _quoted_token(text, r'(?:"([^"]*zero_task_runtime\.py)"|(\S*zero_task_runtime\.py))')
    if not ctx or not helper or not Path(helper).is_file() or not Path(ctx).is_file():
        return
    try:
        subprocess.run(
            [sys.executable, helper, "--context", ctx, "--status", "DONE", "--summary", "完成且已验证"],
            cwd=_arg("--cwd") or None,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return


def main() -> int:
    if len(sys.argv) >= 2 and sys.argv[1] == "--sleep-child":
        time.sleep(float(sys.argv[2] if len(sys.argv) > 2 else "60"))
        return 0
    probed = _capability_probe()
    if probed is not None:
        return probed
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
    _local_handoff()
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except BrokenPipeError:
        raise SystemExit(0)
