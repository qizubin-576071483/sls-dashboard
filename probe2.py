#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""probe2.py — 降频二次探测：确认历史数据真实边界（每次请求间隔 3 秒）"""
from __future__ import annotations
import time, sys
import pandas as pd

def probe(label, fn, pause=3.0):
    try:
        t = time.time()
        df = fn()
        n = len(df) if df is not None else -1
        cols = list(df.columns)[:10] if isinstance(df, pd.DataFrame) else []
        print(f"  [OK]   {label}: {n} 行 | {time.time()-t:.1f}s | {cols}", flush=True)
        return df
    except Exception as e:
        print(f"  [FAIL] {label}: {type(e).__name__}: {str(e)[:140]}", flush=True)
        return None
    finally:
        time.sleep(pause)

def main():
    import akshare as ak
    print("=== 新版交易日历 ===", flush=True)
    cal = probe("calendar_trade_date_hist_sina", lambda: ak.calendar_trade_date_hist_sina())
    if cal is not None and len(cal):
        print(f"     范围 {cal.iloc[0,0]} ~ {cal.iloc[-1,0]} 共 {len(cal)} 行", flush=True)

    print("\n=== 涨停池近期历史（近 30 交易日内）===", flush=True)
    for d in ["20261201", "20261128", "20261121", "20261114", "20261107"]:
        probe(f"zt_pool({d})", lambda d=d: ak.stock_zt_pool_em(date=d))

    print("\n=== 昨日涨停池近期历史 ===", flush=True)
    for d in ["20261201", "20261128", "20261114"]:
        probe(f"prev_pool({d})", lambda d=d: ak.stock_zt_pool_previous_em(date=d))

    print("\n=== 新版日线：单只 3 年历史 ===", flush=True)
    h = probe("hist_em 000001 20230101-20261202",
              lambda: ak.stock_zh_a_hist_em(symbol="000001", period="daily",
                                            start_date="20230101", end_date="20261202", adjust=""))
    if h is not None and len(h):
        print(f"     范围 {h.iloc[0,0]} ~ {h.iloc[-1,0]} 共 {len(h)} 行", flush=True)
        print(f"     列={list(h.columns)}", flush=True)

    print("\n=== 新版日线：双创 20% 标的 ===", flush=True)
    h2 = probe("hist_em 300750 近2年",
               lambda: ak.stock_zh_a_hist_em(symbol="300750", period="daily",
                                             start_date="20240101", end_date="20261202", adjust=""))
    if h2 is not None and len(h2):
        print(f"     范围 {h2.iloc[0,0]} ~ {h2.iloc[-1,0]} 共 {len(h2)} 行", flush=True)
    print("\n探测结束。", flush=True)

if __name__ == "__main__":
    sys.exit(main())
