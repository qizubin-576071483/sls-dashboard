#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""probe_data.py — 数据可得性探测（只读，不写任何快照）

目的：在动手实现 M1/M3/M5/A-B-C 之前，先弄清楚本机 akshare 到底能拿到多少历史，
避免把「拿不到」的东西假装算出来了。采样请求，控制频率。
"""
from __future__ import annotations
import sys, time
import pandas as pd

def line(*args):
    print(*args, flush=True)

def probe(label, fn):
    t = time.time()
    try:
        df = fn()
        n = len(df) if df is not None else -1
        cols = list(df.columns)[:8] if isinstance(df, pd.DataFrame) else []
        line(f"  [OK]   {label}: {n} 行 | {time.time()-t:.1f}s | 列={cols}")
        return df
    except Exception as e:
        line(f"  [FAIL] {label}: {type(e).__name__}: {str(e)[:120]}")
        return None
    finally:
        time.sleep(0.8)

def main():
    import akshare as ak
    line("akshare", ak.__version__ if hasattr(ak, "__version__") else "?")
    line(f"pandas {pd.__version__}")
    line()

    line("=== 1. 交易日历 ===")
    cal = probe("tool_trade_date_hist_sina", lambda: ak.tool_trade_date_hist_sina())
    if cal is not None and len(cal):
        line(f"     范围 {cal.iloc[0,0]} ~ {cal.iloc[-1,0]}，共 {len(cal)} 个交易日")
    line()

    line("=== 2. 涨停池历史深度（M1 的关键）===")
    for d in ["20261202", "20261103", "20260902", "20260602", "20251202", "20250602"]:
        probe(f"stock_zt_pool_em({d})", lambda d=d: ak.stock_zt_pool_em(date=d))
    line()

    line("=== 3. 昨日涨停池历史深度 ===")
    for d in ["20261202", "20260902", "20251202"]:
        probe(f"stock_zt_pool_previous_em({d})", lambda d=d: ak.stock_zt_pool_previous_em(date=d))
    line()

    line("=== 4. 炸板/跌停池历史深度（已知 30 日限制，验证）===")
    for d in ["20261202", "20261103", "20260902"]:
        probe(f"stock_zt_pool_zbgc_em({d})", lambda d=d: ak.stock_zt_pool_zbgc_em(date=d))
    line()

    line("=== 5. 单只股票日线（M3/M5/回测的基础）===")
    h = probe("stock_zh_a_hist 000001 3年",
              lambda: ak.stock_zh_a_hist(symbol="000001", period="daily",
                                         start_date="20230101", end_date="20261202", adjust=""))
    if h is not None and len(h):
        line(f"     范围 {h.iloc[0,0]} ~ {h.iloc[-1,0]}")
        line(f"     列={list(h.columns)}")
    line()

    line("=== 6. 板块/行业成分（M3 带动性）===")
    probe("stock_board_industry_name_em", lambda: ak.stock_board_industry_name_em())
    line()

    line("=== 7. 全市场股票列表（含退市股处理）===")
    probe("stock_info_a_code_name", lambda: ak.stock_info_a_code_name())
    line("探测结束（只读）。")

if __name__ == "__main__":
    sys.exit(main())
