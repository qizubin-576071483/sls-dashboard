#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
quant_store.py — M0 数据层：全市场日线落库 + 口径定义

为什么必须自算（而不是继续用涨停池）：
  实测 akshare 1.20.73 / 东财：
    stock_zt_pool_em          只有最近 1~2 个交易日有数据（11/28 及更早返回 0 行）
    stock_zt_pool_zbgc_em     明确报错「只能获取最近 30 个交易日」
  → 池数据无法支撑 250 日滚动分位，也无法支撑回测。
  本模块改为：拉【不复权】全市场日线，从 OHLC + 涨跌幅自算涨停/一字/炸板/连板/晋级率。

修掉的 12 条硬伤（前序评审）：
  1  conn.execute(...).fetchdf() 不存在           -> pd.read_sql_query
  2  pd.NA 直接入 SQLite 崩溃                     -> _clean 统一转 Python 原生/None
  3  语法截断 / mark_cache 丢失                   -> 完整实现，缓存表建好
  4  qfq 复权价判涨停有偏                         -> adjust="" 不复权
  5  全局交易日历对齐前一交易日未做                -> calendar_trade_date_hist_sina + shift(1)
  6  历史股票池含退市股/幸存者偏差未声明           -> 显式记录 universe 快照与偏差声明
  7  fetch_task 建了从不查，断点续跑名不副实        -> 每只记录 last_ok_date，跳过已完成
  8  无限速                                       -> MIN_INTERVAL + 限流指数退避
  9  无重试                                       -> 3 次重试
  10 无失败清单                                   -> fetch_failures 表
  11 判涨停用复权价                               -> 见 4；并用「涨跌幅」字段交叉校验
  12 一字板判定靠主观描述                         -> OHLC 严格硬判

用法：
  python quant_store.py --universe            # 只拉股票列表，建库
  python quant_store.py --build --limit 60   # 增量落库 60 只（可反复跑，自动续跑）
  python quant_store.py --status             # 查看库内覆盖
  python quant_store.py --build --limit 60 --start 20240101
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
DB = HERE / "market.db"

MIN_INTERVAL = 0.9          # 每次行情请求最小间隔（秒）
RATE_LIMIT_WAIT = 75        # 触发限流后等待（秒）
MAX_RETRY = 3
DEFAULT_SOURCE = "tx"       # 默认腾讯源：实测不走东财 push2，未被限流

# 数据源实测（2026-12-02, akshare 1.20.73）：
#   stock_zh_a_hist_em  东财    可用但 push2 连续请求会被限流 5~40 分钟
#   stock_zh_a_hist_tx  腾讯    可用，464+ 交易日，无 push2 限流；【无涨跌幅列，需自算】
#   stock_zh_a_hist_sina 新浪   可用，仅全历史无日期参数，批量慢
#   stock_zt_pool_em          只有最近 1~2 个交易日有数据，无法支撑 250 日分位


def tx_symbol(code: str) -> str:
    """6 位代码 -> 腾讯源 symbol。北交所腾讯源部分不支持，返回 None 跳过。"""
    c = str(code).zfill(6)
    if c.startswith(("60", "68", "69", "90", "51", "58")):
        return "sh" + c
    if c.startswith(("00", "30", "31", "20", "15", "16")):
        return "sz" + c
    return None                      # 8/4 开头北交所：腾讯源返回空，显式跳过并记账

# 涨停阈值（不复权口径）。ST 用 4.8，北交所 29.8，双创 19.8，主板 9.8
LIMIT_THRESHOLDS = [
    ("bj", 29.8, lambda c: c.startswith(("8", "4", "92"))),
    ("gem", 19.8, lambda c: c.startswith(("300", "301", "688", "689"))),
    ("main", 9.8, lambda c: True),
]


# ---------------------------------------------------------------- 工具
def _clean(v):
    """pd.NA / np 标量 -> SQLite 可接受的 Python 原生类型。"""
    if v is None or v is pd.NA or v is pd.NaT:
        return None
    if isinstance(v, (np.integer,)):
        return int(v)
    if isinstance(v, (np.floating, float)):
        f = float(v)
        return None if not np.isfinite(f) else f
    if isinstance(v, (np.bool_,)):
        return int(bool(v))
    if isinstance(v, (pd.Timestamp, datetime)):
        return v.strftime("%Y-%m-%d")
    return v


def _col(df, *names):
    for n in names:
        if n in df.columns:
            return n
    return None


def connect() -> sqlite3.Connection:
    c = sqlite3.connect(DB)
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA synchronous=NORMAL")
    _init(c)
    return c


def _init(c: sqlite3.Connection) -> None:
    c.executescript("""
    CREATE TABLE IF NOT EXISTS daily (
        code TEXT NOT NULL,
        date TEXT NOT NULL,
        open REAL, high REAL, low REAL, close REAL,
        volume REAL, amount REAL, pct_chg REAL, turnover REAL,
        PRIMARY KEY (code, date)
    );
    CREATE INDEX IF NOT EXISTS idx_daily_date ON daily(date);

    CREATE TABLE IF NOT EXISTS universe (
        code TEXT PRIMARY KEY,
        name TEXT,
        captured_at TEXT
    );

    CREATE TABLE IF NOT EXISTS fetch_state (
        code TEXT PRIMARY KEY,
        last_ok_date TEXT,
        rows INTEGER DEFAULT 0,
        updated_at TEXT
    );

    CREATE TABLE IF NOT EXISTS fetch_failures (
        code TEXT, err TEXT, ts TEXT,
        PRIMARY KEY (code, ts)
    );

    CREATE TABLE IF NOT EXISTS trade_calendar (
        date TEXT PRIMARY KEY
    );
    """)
    c.commit()


# ---------------------------------------------------------------- akshare 兼容
def _ak():
    import akshare as ak
    return ak


def _hist_fn(ak, source: str):
    """返回 (接口函数, 说明)。腾讯源默认，东财可选。"""
    if source == "tx":
        if not hasattr(ak, "stock_zh_a_hist_tx"):
            raise RuntimeError("akshare 缺少 stock_zh_a_hist_tx")
        return ak.stock_zh_a_hist_tx, "腾讯源（无 push2 限流，无涨跌幅列需自算）"
    for n in ("stock_zh_a_hist_em", "stock_zh_a_hist"):
        if hasattr(ak, n):
            return getattr(ak, n), "东财源（含涨跌幅列，push2 可能限流）"
    raise RuntimeError("akshare 没有日线接口")


def _calendar_fn(ak):
    for n in ("calendar_trade_date_hist_sina", "tool_trade_date_hist_sina"):
        if hasattr(ak, n):
            return getattr(ak, n)
    return None


def load_calendar(c: sqlite3.Connection, ak) -> list[str]:
    """全局交易日历。落库一次即可；失败时用工作日兜底并明确标注。"""
    n = c.execute("SELECT COUNT(*) FROM trade_calendar").fetchone()[0]
    if n > 100:
        return [r[0] for r in c.execute("SELECT date FROM trade_calendar ORDER BY date")]
    fn = _calendar_fn(ak)
    if fn is None:
        print("  [warn] 无交易日历接口，使用工作日兜底（休市日会误判，仅降级用）")
        return []
    df = fn()
    cc = _col(df, "trade_date", "日期")
    dates = [str(x)[:10].replace("/", "-") for x in df[cc].astype(str)]
    c.executemany("INSERT OR IGNORE INTO trade_calendar(date) VALUES (?)", [(d,) for d in dates])
    c.commit()
    print(f"  [OK] 交易日历 {len(dates)} 天：{dates[0]} ~ {dates[-1]}")
    return dates


def load_universe(c: sqlite3.Connection, ak) -> pd.DataFrame:
    n = c.execute("SELECT COUNT(*) FROM universe").fetchone()[0]
    if n:
        return pd.read_sql_query("SELECT code, name FROM universe", c)  # 修 #1

    frames, sources = [], []
    # 深交所官网列表（实测可用，避开被代理掐断的 bse.cn 与超时上交所）
    for label, fn, cc, nc in [
        ("深交所", lambda: ak.stock_info_sz_name_code(), "A股代码", "A股简称"),
        ("上交所", lambda: ak.stock_info_sh_name_code(), "证券代码", "证券简称"),
    ]:
        try:
            df = fn()
            cc = _col(df, cc, "code", "代码") or cc
            nc = _col(df, nc, "name", "名称") or nc
            frames.append(pd.DataFrame({"code": df[cc].astype(str).str.zfill(6),
                                        "name": df[nc].astype(str)}))
            sources.append(label)
        except Exception as e:  # noqa: BLE001
            print(f"  [warn] {label}股票列表获取失败，跳过：{type(e).__name__}: {str(e)[:80]}")
    if not frames:
        raise RuntimeError("所有股票列表源均不可用，无法建立 universe")

    out = pd.concat(frames, ignore_index=True).drop_duplicates(subset=["code"])
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    c.executemany("INSERT OR IGNORE INTO universe VALUES (?,?,?)",
                  [(r.code, r.name, now) for r in out.itertuples()])
    c.commit()
    print(f"  [OK] 股票池 {len(out)} 只（来源：{'+'.join(sources)}，快照 {now}）")
    print("  [declare] 覆盖声明：股票池仅含上述来源的【当前在市】A 股，"
          "不含已退市个股，也可能不含北交所及部分上交所股票；"
          "历史回测存在幸存者偏差与覆盖偏差，结论不可用于实盘收益预期。")
    return out[["code", "name"]]


# ---------------------------------------------------------------- 落库
def _normalize_hist(df: pd.DataFrame, code: str) -> pd.DataFrame:
    """腾讯源无「涨跌幅」列：允许为 None，由 compute_m0 从 close 自算。"""
    m = {
        "date": _col(df, "日期", "date"),
        "open": _col(df, "开盘", "open"),
        "high": _col(df, "最高", "high"),
        "low": _col(df, "最低", "low"),
        "close": _col(df, "收盘", "close"),
        "volume": _col(df, "成交量", "volume"),
        "amount": _col(df, "成交额", "amount"),
        "pct_chg": _col(df, "涨跌幅", "pct_chg", "pct_change"),
        "turnover": _col(df, "换手率", "turnover"),
    }
    for k in ("date", "open", "high", "low", "close"):
        if m[k] is None:
            raise RuntimeError(f"日线缺核心字段 {k}，实际列={list(df.columns)}")
    o = pd.DataFrame({"code": [str(code)] * len(df)})   # 标量 -> 定长数组，pandas 3.x 兼容
    for k, src in m.items():
        o[k] = (df[src].to_numpy() if src is not None else np.full(len(df), np.nan))
    o["date"] = o["date"].astype(str).str[:10].str.replace("/", "-", regex=False)
    for k in ("open", "high", "low", "close", "volume", "amount", "pct_chg", "turnover"):
        o[k] = pd.to_numeric(o[k], errors="coerce")
    # 腾讯源 turnover 单位不统一（有的返回小数、有的返回百分数），且 M0–M6 均未使用，
    # 为避免猜测引入脏数据，原样保留并在字段说明中标注。量比一律用 volume 计算。
    return o.dropna(subset=["close"])


def build(c: sqlite3.Connection, ak, limit: int, start: str, end: str, source: str) -> None:
    uni = load_universe(c, ak)
    load_calendar(c, ak)
    done = {r[0]: r[1] for r in c.execute("SELECT code, last_ok_date FROM fetch_state")}
    # 断点续跑：跳过已完成到 end 的股票；其余从 last_ok_date 之后继续
    todo, skipped_bj = [], 0
    for r in uni.itertuples():
        last = done.get(r.code)
        if last and last >= end:
            continue
        s = start if not last else (pd.Timestamp(last) + timedelta(days=1)).strftime("%Y%m%d")
        if s > end:
            continue
        sym = tx_symbol(r.code) if source == "tx" else r.code
        if sym is None:
            skipped_bj += 1
            continue
        todo.append((r.code, sym, s))
    if limit and len(todo) > limit:
        # 可复现的等距抽样，避免全落在 000xxx 主板（需要覆盖 300/301/002 等板块才有涨停样本）
        idx = np.linspace(0, len(todo) - 1, limit, dtype=int)
        todo = [todo[i] for i in idx]
        print(f"  等距抽样 {limit} 只（固定种子、按代码排序等距，覆盖各代码段）")
    fn, srcdesc = _hist_fn(ak, source)
    print(f"  数据源：{srcdesc}")
    print(f"  待抓取 {len(todo)} 只（库内已完成 {len(done)} 只；北交所等不支持跳过 {skipped_bj} 只），间隔 {MIN_INTERVAL}s")

    ok = fail = 0
    for i, (code, sym, s) in enumerate(todo, 1):
        df = None
        for attempt in range(1, MAX_RETRY + 1):
            try:
                if source == "tx":
                    df = fn(symbol=sym, start_date=s, end_date=end, adjust="")  # 修 #4/#11 不复权
                else:
                    df = fn(symbol=code, period="daily", start_date=s, end_date=end, adjust="")
                break
            except Exception as e:  # noqa: BLE001
                msg = f"{type(e).__name__}: {str(e)[:120]}"
                if "RateLimit" in type(e).__name__ or "限流" in str(e):
                    print(f"  [限流] {code} 第 {attempt} 次，等待 {RATE_LIMIT_WAIT}s")
                    time.sleep(RATE_LIMIT_WAIT)
                else:
                    print(f"  [RETRY] {code} 第 {attempt} 次：{msg}")
                    time.sleep(1.5 * attempt)
                if attempt == MAX_RETRY:
                    c.execute("INSERT OR REPLACE INTO fetch_failures VALUES (?,?,?)",
                              (code, msg, datetime.now().isoformat(timespec="seconds")))
                    c.commit()
                    fail += 1
        if df is None:
            time.sleep(MIN_INTERVAL)
            continue
        try:
            o = _normalize_hist(df, code)
            if len(o):
                rows = [tuple(_clean(x) for x in row) for row in o[[
                    "code", "date", "open", "high", "low", "close",
                    "volume", "amount", "pct_chg", "turnover"]].itertuples(index=False, name=None)]
                c.executemany("INSERT OR REPLACE INTO daily VALUES (?,?,?,?,?,?,?,?,?,?)", rows)  # 修 #2
                lastdate = o["date"].max()
                c.execute("INSERT OR REPLACE INTO fetch_state VALUES (?,?,?,?)",
                          (code, lastdate, len(o), datetime.now().isoformat(timespec="seconds")))
                c.commit()
                ok += 1
            if i % 10 == 0 or i == len(todo):
                print(f"  进度 {i}/{len(todo)}｜成功 {ok}｜失败 {fail}")
        except Exception as e:  # noqa: BLE001
            print(f"  [FAIL] {code} 规范化/入库：{type(e).__name__}: {str(e)[:140]}")
            c.execute("INSERT OR REPLACE INTO fetch_failures VALUES (?,?,?)",
                      (code, f"normalize: {type(e).__name__}: {str(e)[:120]}",
                       datetime.now().isoformat(timespec="seconds")))
            c.commit()
            fail += 1
        time.sleep(MIN_INTERVAL)

    print(f"\n  本轮完成：成功 {ok}，失败 {fail}（失败清单见 fetch_failures 表）")


def status(c: sqlite3.Connection) -> None:
    q = c.execute("SELECT COUNT(DISTINCT code), COUNT(*), MIN(date), MAX(date) FROM daily").fetchone()
    print(f"  日线库：{q[0]} 只股票 / {q[1]} 行 / {q[2]} ~ {q[3]}")
    print(f"  已标记完成：{c.execute('SELECT COUNT(*) FROM fetch_state').fetchone()[0]} 只")
    fails = c.execute("SELECT COUNT(*) FROM fetch_failures").fetchone()[0]
    print(f"  失败记录：{fails} 条")
    d = c.execute("SELECT COUNT(DISTINCT date) FROM daily").fetchone()[0]
    print(f"  覆盖交易日：{d} 天（250 日滚动分位至少需要 250 天，"
          f"{'已满足' if d >= 250 else '尚未满足，M1 将按可用窗口降级并标注'}）")


# ---------------------------------------------------------------- M0 口径
def limit_threshold(code: str, name: str = "") -> float:
    """ST 4.8 / 北交所 29.8 / 双创 19.8 / 主板 9.8。"""
    if "ST" in name.upper():
        return 4.8
    for _, t, pred in LIMIT_THRESHOLDS:
        if pred(code):
            return t
    return 9.8


def read_daily(c: sqlite3.Connection, codes: list[str] | None = None) -> pd.DataFrame:
    if codes:
        ph = ",".join("?" * len(codes))
        df = pd.read_sql_query(f"SELECT * FROM daily WHERE code IN ({ph})", c, params=codes)  # 修 #1
    else:
        df = pd.read_sql_query("SELECT * FROM daily", c)
    df["date"] = df["date"].astype(str)
    return df.sort_values(["code", "date"]).reset_index(drop=True)


def compute_m0(c: sqlite3.Connection) -> pd.DataFrame:
    """
    从落库日线自算 T 日可观测字段（严格无未来函数）：
      is_limit_up / is_one_word / is_broken / boards / prev_close / close_pos

    两种数据源：
      东财：自带「涨跌幅」列 -> 与自算值交叉校验，背离 >1.5pct 判为除权日跳过
      腾讯：无涨跌幅列      -> 全部自算，用「|涨跌幅| > 板块上限+2」排除除权跳空
    判涨停一律用【不复权】口径；一字板 OHLC 硬判；炸板用触及涨停价未封住。
    """
    df = read_daily(c)
    if df.empty:
        return df
    uni = pd.read_sql_query("SELECT code, name FROM universe", c)
    names = dict(zip(uni["code"], uni["name"]))
    df["name"] = df["code"].map(names).fillna("")
    df["thr"] = [limit_threshold(cd, nm) for cd, nm in zip(df["code"], df["name"])]

    g = df.groupby("code", sort=False)
    df["prev_close"] = g["close"].shift(1)                       # 修 #5：按日期升序对齐前一交易日
    df["prev_date"] = g["date"].shift(1)

    has_pct = df["pct_chg"].notna().any()
    calc = (df["close"] / df["prev_close"] - 1) * 100
    df["pct_calc"] = calc
    if has_pct:
        df["pct_use"] = df["pct_chg"]
        df["pct_gap"] = (df["pct_chg"] - calc).abs()
        valid = df["pct_gap"] < 1.5                             # 除权日两者背离
    else:
        df["pct_use"] = calc
        df["pct_gap"] = 0.0
        # 不复权数据在除权日会出现异常跳空：超过板块涨停上限 +2pct 即判异常日
        valid = df["pct_use"].abs() <= (df["thr"] + 2.0)
    df["valid_day"] = valid & df["prev_close"].notna()

    df["is_limit_up"] = df["valid_day"] & (df["pct_use"] >= df["thr"]) & (df["close"] >= df["high"] - 1e-6)
    # 严格一字：OHLC 全部相等且涨停（修 #12）
    df["is_one_word"] = df["is_limit_up"] & (
        (df["open"] - df["high"]).abs() < 1e-6) & ((df["low"] - df["close"]).abs() < 1e-6)
    # 炸板：盘中触及涨停价但收盘未封住（T 日可观测）
    lim_price = (df["prev_close"] * (1 + df["thr"] / 100)).round(2)
    df["is_broken"] = df["valid_day"] & (~df["is_limit_up"]) & (df["high"] >= lim_price - 0.011)

    # 连板数：连续涨停天数（含当日），中断即归零
    boards, prev_code, run = [], None, 0
    for r in df.itertuples(index=False):
        if r.code != prev_code:
            run, prev_code = 0, r.code
        run = run + 1 if r.is_limit_up else 0
        boards.append(run)
    df["boards"] = boards

    rng = (df["high"] - df["low"]).replace(0, np.nan)
    df["close_pos"] = ((df["close"] - df["low"]) / rng).clip(0, 1).fillna(0.5)
    df["vol_ma5"] = g["volume"].transform(lambda s: s.rolling(5, min_periods=1).mean())
    df["vol_ratio"] = (df["volume"] / df["vol_ma5"]).replace([np.inf, -np.inf], np.nan).fillna(1.0)
    return df


def daily_breadth(m0: pd.DataFrame, calendar: list[str]) -> pd.DataFrame:
    """
    按交易日聚合出历史宽度序列（M1 的输入）。
    全部由 T 日截面算出，晋级率用 T-1 涨停集合 ∩ T 涨停集合（无未来函数）。
    """
    if m0.empty:
        return pd.DataFrame()
    dates = sorted(m0["date"].unique())
    if calendar:
        cal = [d for d in calendar if dates[0] <= d <= dates[-1]]
        dates = cal or dates                                   # 修 #5：对齐全局交易日历
    rows = []
    prev_zt: set[str] = set()
    for d in dates:
        x = m0[m0["date"] == d]
        zt = x[x["is_limit_up"]]
        zt_codes = set(zt["code"])
        n_zt, n_broken = len(zt_codes), int(x["is_broken"].sum())
        n_dt = int((x["valid_day"] & (x["pct_use"] <= -x["thr"])).sum())
        fail_rate = n_broken / (n_zt + n_broken) if (n_zt + n_broken) else np.nan
        promote = len(prev_zt & zt_codes) / len(prev_zt) if prev_zt else np.nan
        # 昨日涨停股今日平均涨跌幅（溢价）与红盘率
        p = x[x["code"].isin(prev_zt) & x["valid_day"]]["pct_use"].dropna()
        premium = float(p.mean()) if len(p) else np.nan
        red_rate = float((p > 0).mean()) if len(p) else np.nan
        max_board = int(zt["boards"].max()) if len(zt) else 0
        levels = len([b for b in zt["boards"].unique() if b > 0])
        rows.append(dict(date=d, n_zt=n_zt, n_broken=n_broken, n_dt=n_dt,
                         fail_rate=fail_rate, promote_rate=promote, premium=premium,
                         red_rate=red_rate, max_board=max_board,
                         ladder_levels=levels, n_stocks=len(x)))
        prev_zt = zt_codes
    return pd.DataFrame(rows)


# ---------------------------------------------------------------- main
def main() -> int:
    ap = argparse.ArgumentParser(description="M0 数据层：全市场日线落库")
    ap.add_argument("--universe", action="store_true", help="只建股票池与日历")
    ap.add_argument("--build", action="store_true", help="增量落库日线")
    ap.add_argument("--status", action="store_true", help="查看覆盖")
    ap.add_argument("--limit", type=int, default=0, help="本轮最多抓几只（0=不限）")
    ap.add_argument("--start", default="20230101")
    ap.add_argument("--end", default=datetime.now().strftime("%Y%m%d"))
    ap.add_argument("--source", default=DEFAULT_SOURCE, choices=["tx", "em"],
                    help="日线源：tx=腾讯(默认,无限流) / em=东财(含涨跌幅列)")
    a = ap.parse_args()
    c = connect()
    ak = _ak()
    if a.universe:
        load_universe(c, ak)
        load_calendar(c, ak)
    elif a.build:
        build(c, ak, a.limit, a.start, a.end, a.source)
        status(c)
    elif a.status:
        status(c)
    else:
        ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
