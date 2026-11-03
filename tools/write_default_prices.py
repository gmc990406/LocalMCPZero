"""把内置默认价格表写到调用者指定的路径。

ZERO 启动时不会自动创建 <数据根>/liantiao/opt/prices.json。opt 目录只由用户修改。
需要落盘时显式传入路径，例如：

    python tools/write_default_prices.py D:\\ZERO-Data\\liantiao\\opt\\prices.json

cache_creation 与 input 同价，并标明 uncalibrated。output 已含 reasoning，不单独计费。
USD / 百万 token。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src" / "ZERO" / "Resources"))

import zero_liantiao as LT  # noqa: E402


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("用法: python tools/write_default_prices.py <输出路径>")
        print("不会自动写入数据根。请把路径指到 <数据根>/liantiao/opt/prices.json。")
        return 2
    dest = Path(argv[1])
    dest.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(LT.default_prices_document(), ensure_ascii=False, indent=2) + "\n"
    dest.write_text(text, encoding="utf-8")
    print(dest)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
