"""手动启动一个隔离 ZERO MCP 服务（不影响运行中的 ZERO / 8766）

用法（PowerShell）：
    $env:ZVFIX_TOKEN = '<自己生成的至少 24 位随机串>'   # 不会被打印或写入文件
    tests\\isolated\\start_isolated.ps1 [-Port 18766] [-Name manual]
连接地址：http://127.0.0.1:<Port>/mcp ，请求头 Authorization: Bearer <ZVFIX_TOKEN>
按 Ctrl+C 停止（会先用 CDP 优雅关闭本实例的无头浏览器）。
"""
import argparse
import asyncio
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import zvfix_env as Z  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=18766)
    ap.add_argument("--name", default="manual")
    ap.add_argument("--no-live-copy", action="store_true", help="不复制生产数据库（使用空库）")
    ap.add_argument("--seconds", type=int, default=0, help="冒烟测试：运行 N 秒后自动停止（0 = 一直运行）")
    a = ap.parse_args()
    token = os.environ.get("ZVFIX_TOKEN", "")
    if len(token) < 24:
        sys.exit("请先设置环境变量 ZVFIX_TOKEN（至少 24 个字符）；它不会被打印")
    if a.port == Z.LIVE_PORT:
        sys.exit("隔离实例禁止使用生产端口 8766")
    inst = Z.Isolated(a.name, port=a.port, token=token, copy_live=not a.no_live_copy).start()
    print(f"隔离实例已启动：PID={inst.proc.pid} URL={inst.url} 数据目录={inst.root}")
    print("认证：Authorization: Bearer <ZVFIX_TOKEN>（或 http://127.0.0.1:%d/<ZVFIX_TOKEN>/mcp）；按 Ctrl+C 停止" % a.port)
    try:
        end = time.time() + a.seconds if a.seconds else None
        while inst.proc.poll() is None and (end is None or time.time() < end):
            time.sleep(1)
        if end and inst.proc.poll() is None:
            n = len(asyncio.run(inst.alist_tools()))
            print(f"冒烟检查：工具数 {n}，{a.seconds} 秒到，停止隔离实例")
            return
        print(f"隔离服务已退出，exit={inst.proc.returncode}，日志：{inst.log_path}")
    except KeyboardInterrupt:
        pass
    finally:
        inst.stop()


if __name__ == "__main__":
    main()
