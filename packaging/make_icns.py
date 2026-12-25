#!/usr/bin/env python3
"""Create a missing macOS icon from ``app.png``, or replace it with --force.

The checked-in ``app.icns`` is the chosen application icon. Source transfers
can change file timestamps, so a newer PNG must not silently replace it.
"""

from __future__ import annotations

import argparse
from pathlib import Path

from PIL import Image

SIZES = [(16, 16), (32, 32), (64, 64), (128, 128), (256, 256), (512, 512), (1024, 1024)]


def main(*, force: bool = False) -> int:
    assets = Path(__file__).resolve().parent.parent / "src" / "pdf_book_tool" / "assets"
    source = assets / "app.png"
    target = assets / "app.icns"
    if target.is_file() and not force:
        print(f"保留现有 {target.name}（{target.stat().st_size:,} 字节）")
        return 0
    if not source.is_file():
        print(f"缺少源图：{source}")
        return 1
    with Image.open(source) as image:
        image.convert("RGBA").save(target, format="ICNS", sizes=SIZES)
    print(f"已生成 {target.name}（{target.stat().st_size:,} 字节）")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--force", action="store_true", help="从 app.png 明确重建并替换现有图标")
    raise SystemExit(main(force=parser.parse_args().force))
