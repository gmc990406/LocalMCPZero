"""pytest 公共夹具：隔离 ZERO MCP 实例（端口 ≠ 8766、内存 Token、数据库副本），测试结束优雅停止。"""
import ctypes
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import zvfix_env as Z  # noqa: E402

# 本机开着系统代理（如 127.0.0.1:7890）时，httpx 会从注册表读到代理、把发往隔离实例 127.0.0.1 的请求也转给代理（返回 502）。
# 测试只连本机隔离实例，统一把回环地址排除在代理之外；不改系统代理设置。
import os  # noqa: E402
_np = [x for x in os.environ.get("NO_PROXY", "").split(",") if x]
os.environ["NO_PROXY"] = os.environ["no_proxy"] = ",".join(dict.fromkeys(_np + ["127.0.0.1", "localhost", "::1"]))


def stub_helper_cmd(root: Path) -> str:
    """生成调用假 Helper 的 .cmd（ZERO 以 `<exe> --uia-helper` 启动它）"""
    root.mkdir(parents=True, exist_ok=True)
    cmd = root / "stub_helper.cmd"
    # 用基础解释器（不是 venv 启动器），这样 Helper 外壳被结束时假 Helper 能察觉并退出
    py = getattr(sys, "_base_executable", "") or sys.executable
    cmd.write_text(f'@"{py}" -u "{Path(__file__).resolve().parent / "stub_uia_helper.py"}" %*\r\n', encoding="utf-8")
    return str(cmd)


@pytest.fixture(scope="session")
def inst():
    """带假 UIA Helper 的隔离实例"""
    exe = stub_helper_cmd(Z.env_root() / "stub")
    i = Z.Isolated("pytest", zero_exe=exe).start()
    yield i
    i.stop()


@pytest.fixture(scope="session")
def tray_hwnd():
    """任务栏窗口句柄：只读目标（不点击、不置前）"""
    h = ctypes.windll.user32.FindWindowW("Shell_TrayWnd", None)
    if not h:
        pytest.skip("找不到任务栏窗口")
    return int(h)
