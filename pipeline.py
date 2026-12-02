#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
pipeline.py — 本机一键流水线（在【本机】跑，不在 GitHub 跑）

分工（重要）：
  本机    = 计算引擎：落库全市场日线 → M1/M3/M5 → A/B/C/R 回测 → 注入 data.js
  GitHub  = 分发引擎：每交易日收盘后只更新四池宽度指标，不重算量化、不覆盖 quant 区块

原因：GitHub Actions 的出口 IP 连不上东财（未实测，风险高），
      且全市场日线落库 + 回测是重活，15 分钟 CI 超时不够，也不适合在 CI 里 debug。

用法：
  python pipeline.py                 # 全链路（用已有 market.db，不重新抓）
  python pipeline.py --build 300    # 先增量落库 300 只，再全链路
  python pipeline.py --check        # 只做自检，不写文件
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent


def run(step: str, args: list[str]) -> int:
    print("\n" + "=" * 66)
    print(f"  {step}")
    print("=" * 66, flush=True)
    r = subprocess.run([sys.executable] + args, cwd=HERE)
    if r.returncode != 0:
        print(f"  [FAIL] {step} 退出码 {r.returncode}，流水线中止（不继续伪造后续结果）")
    return r.returncode


def main() -> int:
    ap = argparse.ArgumentParser(description="本机量化流水线")
    ap.add_argument("--build", type=int, default=0, metavar="N", help="先增量落库 N 只")
    ap.add_argument("--start", default="20240101")
    ap.add_argument("--check", action="store_true", help="只自检")
    a = ap.parse_args()

    if a.check:
        return run("数据层自检", ["quant_store.py", "--status"])

    if a.build:
        if run(f"增量落库 {a.build} 只（腾讯源，复权=无）",
               ["quant_store.py", "--build", "--limit", str(a.build), "--start", a.start]):
            return 1

    steps = [
        ("M0 自检 + 宽度序列", ["quant_store.py", "--status"]),
        ("M1/M3/M5 指标计算", ["quant_metrics.py"]),
        ("A/B/C/R 对照回测", ["quant_backtest.py"]),
        ("注入 data.js", ["quant_inject.py"]),
    ]
    for name, args in steps:
        if run(name, args):
            return 1

    print("\n" + "=" * 66)
    print("  流水线完成。产物：metrics.json / backtest.json / data.js")
    print("  下一步：git add -A && git commit && git push（把量化结果同步到 GitHub Pages）")
    print("=" * 66)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
