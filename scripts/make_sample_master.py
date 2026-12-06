#!/usr/bin/env python3
"""生成演示用 RAW 母盘。

用法：
    python scripts/make_sample_master.py [--path data/sample-master.raw] [--size-mib 32]

该脚本只依赖标准库与 app 包；Docker 构建时会执行它把样盘烤进镜像。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from app.sample import SAMPLE_SIZE_MIB, build_sample_master  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="生成 GPT 灾备副本服务的演示样盘")
    parser.add_argument(
        "--path",
        default=str(REPO_ROOT / "data" / "sample-master.raw"),
        help="输出 RAW 路径（默认 data/sample-master.raw）",
    )
    parser.add_argument("--size-mib", type=int, default=SAMPLE_SIZE_MIB)
    args = parser.parse_args()

    info = build_sample_master(args.path, size_mib=args.size_mib)
    print(json.dumps(info, ensure_ascii=False, indent=2))
    print(f"\n[ok] 样盘已生成：{info['path']}（{info['size_bytes']} 字节）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
