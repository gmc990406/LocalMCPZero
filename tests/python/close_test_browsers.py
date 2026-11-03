"""清理隔离测试遗留的无头浏览器：只处理 %TEMP%\\zvfix_env 下 profile 的 DevToolsActivePort，用 CDP Browser.close 优雅关闭"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import zvfix_env as Z  # noqa: E402

if __name__ == "__main__":
    print("closed devtools ports:", Z.close_browsers(Z.env_root()))
