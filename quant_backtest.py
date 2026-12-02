#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
quant_backtest.py — A/B/C 对照实验（检验「周期闸门」和「区分抱团/真龙头」各值多少钱）

实验设计（前序会话定死，不得事后改）：
  A = 只按 M5 分歧质量打分入场
  B = A + 退潮/冰点禁开闸门（M1 gate）
  C = B + 只做 drive_score 前 20%（M3）
  R = B + 每日【随机】抽前 20%（与 C 等交易数的安慰剂对照，多种子重复）
  比较：总收益、最大回撤、卡玛、分周期收益、交易数
  B−A 量化「周期定位」的价值；C−B 量化「区分抱团/真龙头」的价值
  C−R 证伪：C 的改善是否只是「少交易 = 少暴露」，而非 drive 排序真的选对股
  先验（可证伪）：改善主要来自 B（避亏），不是 C（选对）

修掉的四处失真：
  1 一字板买不进       -> T+1 开盘若一字涨停则放弃该笔（不假设成交）
  2 T+1 未建模         -> 信号在 T 日收盘产生，最早 T+1 开盘成交
  3 涨停价统一 ×1.1    -> 按板块 9.8/19.8/29.8/4.8 判涨停与可买
  4 净值按成本计价     -> 每日按【全持仓】收盘价 mark-to-market

另加：滑点 + 佣金 + 印花税；walk-forward 样本外切分；零样本/样本不足明确标注。
所有输出均为【样本内历史模拟】，不构成任何收益预期或投资建议。
"""
from __future__ import annotations

import json
import math
from pathlib import Path

import numpy as np
import pandas as pd

import quant_store as Q
from quant_metrics import market_width_pctile

HERE = Path(__file__).resolve().parent
OUT = HERE / "backtest.json"
METRICS = HERE / "metrics.json"

HOLD_DAYS = 3            # 固定持有 3 个交易日（避免出场规则引入 T+1 信息）
RISK_FRACTION = 0.05     # 单笔投入 = 当前总权益的固定比例；避免满仓把现金分光导致后续信号买不进
SLIPPAGE = 0.002         # 单边滑点
COMMISSION = 0.0003      # 单边佣金
STAMP = 0.0005           # 卖出印花税
TOP_DRIVE_PCT = 0.20     # C 组：drivePct 前 20%
N_SEEDS = 20             # R 组随机种子数（等交易数安慰剂对照）

# 价格映射构建约占单次 run_one 大半耗时（20 万行 × 4 张 dict）。
# R 组要跑 N_SEEDS 次，这里按数据对象缓存一次，避免重复扫描全表。
_PX_CACHE: dict[int, dict] = {}


def _prepare(m0: pd.DataFrame) -> dict:
    key = id(m0)
    if key in _PX_CACHE:
        return _PX_CACHE[key]
    dates = sorted(m0["date"].unique())
    ctx = {
        "dates": dates,
        "di": {d: i for i, d in enumerate(dates)},
        "close": {}, "open": {}, "lim": {}, "prev_close": {},
    }
    for r in m0.itertuples(index=False):
        k = (r.code, r.date)
        ctx["close"][k] = r.close
        ctx["open"][k] = r.open
        ctx["lim"][k] = r.thr
        ctx["prev_close"][k] = r.prev_close
    _PX_CACHE.clear()          # 只保留最近一份，防止不同数据集串味
    _PX_CACHE[key] = ctx
    return ctx


def _m5_score_row(m0: pd.DataFrame, r, gate: bool, width_pct: float, red_rate: float) -> dict:
    pos = max(0.0, 25 - (r.boards - 1) * 6)
    take = 25 * (0.5 * float(r.close_pos) + 0.3 * min(float(r.vol_ratio) / 2, 1.0)
                 + (0.2 if (not r.is_limit_up and float(r.close_pos) > 0.6) else 0.0))
    # 与 quant_metrics.m5_divergence 严格同口径
    sec = 25 * width_pct
    mkt = 25 * red_rate          # T 日横截面红盘率，绝不用 cycle_score（否则 A/B 共线）
    total = pos + take + sec + mkt
    vetoes = (r.boards >= 5) or r.is_one_word or (float(r.vol_ratio) < 0.6) or (float(r.close_pos) < 0.4)
    return {"total": total, "pass": total >= 70 and not vetoes, "gate": gate}


def build_signals(m0: pd.DataFrame, breadth: pd.DataFrame) -> pd.DataFrame:
    """逐日生成 T 日信号；cycle_score 用【截至 T 日】的扩张分位，无未来函数。"""
    if m0.empty or breadth.empty:
        return pd.DataFrame()
    b = breadth.set_index("date")
    # M1 扩张分位（与 quant_metrics 同口径）
    comps = [("n_zt", .20, 1), ("promote_rate", .20, 1), ("premium", .15, 1),
             ("red_rate", .10, 1), ("fail_rate", .15, -1), ("n_dt", .10, -1),
             ("ladder_levels", .10, 1)]
    scores, gates = {}, {}
    for i, (d, _) in enumerate(b.iterrows()):
        sl = b.iloc[: i + 1]
        vals, wsum = 0.0, 0.0
        for k, w, sgn in comps:
            h = sl[k].dropna()
            pr = float((h <= h.iloc[-1]).mean()) if len(h) >= 2 else 0.5
            vals += w * (pr if sgn > 0 else 1 - pr)
            wsum += w
        sc = 100 * vals / wsum if wsum else 50.0
        scores[d] = sc
        gates[d] = sc >= 25

    # drive（历史带动性）逐日重算，避免用全样本 lead 造成前视
    # 性能：按 code 预分组 + 日期位置索引，避免逐候选全表扫描（否则 300×464 会跑几分钟）
    hist = sorted(m0["date"].unique())
    pos = {d: i for i, d in enumerate(hist)}
    by_date = {d: g for d, g in m0.groupby("date", sort=False)}
    by_code = {c: g for c, g in m0.groupby("code", sort=False)}
    counts = {d: int(g["is_limit_up"].sum()) for d, g in by_date.items()}
    width_pct = market_width_pctile(m0)          # 与展示口径一致，严格只用 T 日及之前
    rows = []
    for idx, d in enumerate(hist):
        day = by_date[d]
        cand = day[day["is_limit_up"] | day["is_broken"]]
        if cand.empty:
            continue
        n_zt = int(day["is_limit_up"].sum())
        cs, gate = scores.get(d, 50.0), gates.get(d, False)
        win_start = hist[max(0, idx - 60)]
        mkt_mean = float(day["pct_use"].mean()) if day["pct_use"].notna().any() else 0.0
        red_rate = float((day["pct_use"] > 0).mean()) if day["pct_use"].notna().any() else 0.5
        for r in cand.itertuples(index=False):
            g = by_code.get(r.code)
            # 只用 d 及之前的涨停日，条件均值无未来函数
            ups = [] if g is None else g[(g["is_limit_up"]) & (g["date"] >= win_start) &
                                          (g["date"] <= d)]["date"].tolist()
            deltas = []
            for u in ups:
                j = pos[u]
                if j + 1 <= idx:
                    deltas.append(counts.get(hist[j + 1], 0) - counts.get(u, 0))
            lead = float(np.mean(deltas)) if deltas else 0.0
            drive_raw = 0.40 * (n_zt - 1) + 0.25 * max(0.0, float(r.pct_use) - mkt_mean) + 0.35 * (lead + 20)
            sig = _m5_score_row(m0, r, gate, width_pct.get(d, 0.5), red_rate)
            rows.append(dict(date=d, code=r.code, name=r.name, total=sig["total"],
                             passM5=sig["pass"], gate=gate, cycle=cs,
                             drive_raw=drive_raw, boards=int(r.boards),
                             is_one_word=bool(r.is_one_word)))
    sig = pd.DataFrame(rows)
    if sig.empty:
        return sig
    # 每日 drive 分位（同日横截面，无前视）
    sig["drivePct"] = sig.groupby("date")["drive_raw"].rank(pct=True)
    return sig


def run_one(m0: pd.DataFrame, sig: pd.DataFrame, mode: str,
            split_date: str | None, seed: int = 0) -> dict:
    """事件驱动回测：T 信号 -> T+1 开盘买（一字则放弃）-> 持有 HOLD_DAYS -> 收盘卖。
    mode=R：从 B 组信号里每日随机抽 TOP_DRIVE_PCT 比例，作为「等交易数随机对照」，
    用来检验 C 组的改善究竟来自 drive_score 选股，还是仅仅因为交易次数少。"""
    ctx = _prepare(m0)
    dates, di = ctx["dates"], ctx["di"]
    close_map, open_map = ctx["close"], ctx["open"]
    lim_map, prev_close_map = ctx["lim"], ctx["prev_close"]

    trades, equity = [], []
    cash, holdings = 1.0, {}     # holdings: code -> (shares, entry_price, exit_idx)
    s = sig.copy()
    if mode in ("B", "C", "R"):
        s = s[s["gate"]]
    if mode == "C":
        s = s[s["drivePct"] >= 1 - TOP_DRIVE_PCT]
    elif mode == "R":
        # 与 C 完全相同的「每日前 20%」筛选结构，只把排序依据换成随机数。
        # 这样交易数与 C 基本对齐，唯一差异就是「按 drive 选」还是「随机选」。
        rng = np.random.default_rng(seed)
        s = s.copy()
        s["_rand"] = rng.random(len(s))
        s["_randPct"] = s.groupby("date")["_rand"].rank(pct=True)
        s = s[s["_randPct"] >= 1 - TOP_DRIVE_PCT]

    by_entry = {}
    for r in s.itertuples(index=False):
        if not r.passM5:
            continue
        j = di.get(r.date)
        if j is None or j + 1 >= len(dates):
            continue
        entry_d = dates[j + 1]                       # 修 #2：T+1 才可成交
        if split_date and entry_d < split_date:
            continue                                   # 样本外段
        by_entry.setdefault(entry_d, []).append(r.code)
    for d in by_entry:
        by_entry[d] = list(dict.fromkeys(by_entry[d]))    # 同日同股去重

    exits = {}                                       # exit_idx -> [code]
    for i, d in enumerate(dates):
        # 样本外：只统计 split_date 及之后的净值，前段不进结果（表述与实现一致）
        counted = (split_date is None) or (d >= split_date)
        # 1) 先按当日收盘价 mark-to-market（修 #4：全持仓，不按成本）
        mtm = cash + sum(sh * close_map.get((cd, d), ep) for cd, (sh, ep, _) in holdings.items())
        if counted:
            equity.append((d, mtm))
        equity_ref = mtm                               # 当日总权益，用于单笔风险预算
        # 2) 当日到期平仓（收盘价，扣印花税）
        for cd in exits.pop(i, []):
            if cd in holdings:
                sh, ep, _ = holdings.pop(cd)
                p = close_map.get((cd, d))
                if p:
                    cash += sh * p * (1 - SLIPPAGE - COMMISSION - STAMP)
        # 3) 新开仓（T+1 开盘；一字板买不进则放弃，修 #1/#3）
        pending = by_entry.get(d, [])
        # 单笔风险预算：总权益 × 固定比例，且不超过可用现金。
        # 不按「当日现金 / 信号数」全部分光——那会让 cash 长期归零，后续信号买不进，
        # 对照实验会失真（本次实测已发现并修正）。
        alloc_fixed = min(equity_ref * RISK_FRACTION, cash) if cash > 0 else 0.0
        for cd in pending:
            if cd in holdings:
                continue
            o = open_map.get((cd, d))
            pc = prev_close_map.get((cd, d))
            thr = lim_map.get((cd, d), 9.8)
            if o is None or pc is None or not np.isfinite(pc) or pc <= 0:
                continue
            # 开盘一字涨停 → 买不进，放弃（不是按涨停价假设成交）
            if (o / pc - 1) * 100 >= thr - 0.5:
                continue
            alloc = min(alloc_fixed, cash)
            if alloc <= 0:
                continue
            buy_px = o * (1 + SLIPPAGE)
            sh = alloc * (1 - COMMISSION) / buy_px
            holdings[cd] = (sh, buy_px, i + HOLD_DAYS)
            cash -= alloc
            exits.setdefault(i + HOLD_DAYS, []).append(cd)
            trades.append({"entry": d, "code": cd, "signalDate": dates[i - 1] if i > 0 else d})

    eq = pd.Series([v for _, v in equity], index=[d for d, _ in equity])
    if eq.empty:
        return {"mode": mode, "ok": False, "reason": "无净值序列"}
    eq = eq / eq.iloc[0]                              # 样本外段归一化为 1.0 起算
    ret = eq.iloc[-1] / eq.iloc[0] - 1
    peak = eq.cummax()
    mdd = float((eq / peak - 1).min())
    years = max(len(eq) / 250, 1 / 250)
    cagr = (eq.iloc[-1] / eq.iloc[0]) ** (1 / years) - 1
    calmar = (cagr / abs(mdd)) if mdd < -1e-9 else None
    return {"mode": mode, "ok": True, "trades": len(trades), "totalReturn": round(float(ret), 4),
            "maxDrawdown": round(mdd, 4), "cagr": round(float(cagr), 4),
            "calmar": (round(calmar, 3) if calmar is not None else None),
            "equity": [{"date": d, "v": round(float(v), 4)} for d, v in eq.items()]}


def main() -> int:
    c = Q.connect()
    m0 = Q.compute_m0(c)
    cal = [r[0] for r in c.execute("SELECT date FROM trade_calendar ORDER BY date")]
    breadth = Q.daily_breadth(m0, cal)
    if m0.empty or breadth.empty:
        OUT.write_text(json.dumps({"ok": False, "reason": "库内无日线/宽度数据"}, ensure_ascii=False), encoding="utf-8")
        print("回测未执行：库内无数据")
        return 0

    sig = build_signals(m0, breadth)
    n_days = len(breadth)
    split = None
    if n_days >= 60:
        split = str(breadth["date"].iloc[int(n_days * 0.7)])   # 70/30 walk-forward
    results = {m: run_one(m0, sig, m, split) for m in ("A", "B", "C")}

    # ---- 随机对照组 R：证伪「C 的改善只是少交易 = 少暴露」 ----
    # C 组交易数远少于 B，C−B 的差值里混着「交易次数」和「选股依据」两个变量。
    # R 组把选股依据换成随机数、保持同样的每日前 20% 结构，从而把两个变量拆开。
    r_runs = [run_one(m0, sig, "R", split, seed=s) for s in range(N_SEEDS)]
    r_ok = [r for r in r_runs if r.get("ok")]

    def _dist(vals):
        a = np.asarray(vals, dtype=float)
        if a.size == 0:
            return None
        return {k: round(float(v), 4) for k, v in (
            ("mean", a.mean()), ("median", np.median(a)),
            ("p05", np.percentile(a, 5)), ("p95", np.percentile(a, 95)),
            ("min", a.min()), ("max", a.max()))}

    ret_dist = _dist([r["totalReturn"] for r in r_ok])
    mdd_dist = _dist([r["maxDrawdown"] for r in r_ok])
    tr_dist = _dist([float(r["trades"]) for r in r_ok])
    c = results["C"]
    c_ret = c.get("totalReturn")
    r_rets = [r["totalReturn"] for r in r_ok]
    better = (round(float(np.mean(np.asarray(r_rets) < c_ret)), 4)
              if c_ret is not None and r_rets else None)

    # 把 C−B 拆成「少交易」与「选股」两部分：C−B = (R−B) + (C−R)
    # 否则 C−B 这个数字会被误读成「区分抱团/真龙头值 30 个点」，而其中大头只是少暴露。
    b_ret = results["B"].get("totalReturn")
    cb = round(c_ret - b_ret, 4) if c_ret is not None and b_ret is not None else None
    rb = round(ret_dist["mean"] - b_ret, 4) if ret_dist and b_ret is not None else None
    cr = round(c_ret - ret_dist["mean"], 4) if ret_dist and c_ret is not None else None

    def _share(x):
        return round(x / cb, 4) if (cb is not None and abs(cb) > 1e-9 and x is not None) else None

    sh_fewer, sh_sel = _share(rb), _share(cr)
    attribution = {
        "formula": "C−B = (R−B) + (C−R)：把 C 相对 B 的改善拆成「等比例少交易/少暴露」与「drive 选股」两部分",
        "C_minus_B": cb,
        "R_minus_B_fewerTrades": rb,
        "C_minus_R_selection": cr,
        "shareFewerTrades": sh_fewer,
        "shareSelection": sh_sel,
        "note": "占比为样本内点估计，非统计分解；R 组交易数与 C 组基本对齐才使该拆分有意义。",
    }

    if better is None or ret_dist is None:
        verdict = "随机对照组未产出有效净值，无法判定 C 组改善的来源。"
    elif c_ret > ret_dist["p95"] and better >= 0.95:
        verdict = (f"C 组收益 {c_ret} 高于随机组 95 分位 {ret_dist['p95']}，"
                   f"且优于 {better:.0%} 的随机组：在本样本内 drive 排序提供了超出「少交易」的选股信息。"
                   f"但 C−B 的 {cb} 里约 {(sh_fewer or 0):.0%} 来自「等比例少交易 / 少暴露」"
                   f"（R−B = {rb}），仅约 {(sh_sel or 0):.0%} 可归因于选股（C−R = {cr}）。"
                   "仍属样本内观察、未做显著性检验，且仅卡在 95% 边界，不构成策略有效性证明。")
    elif better >= 0.8:
        verdict = (f"C 组收益 {c_ret} 仅高于 {better:.0%} 的随机组（随机均值 {ret_dist['mean']}），"
                   "略有优势但证据弱，尚不能排除「少暴露」是主因。")
    else:
        verdict = (f"C 组收益 {c_ret} 落在随机组分布内（仅优于 {better:.0%} 的随机组，"
                   f"随机均值 {ret_dist['mean']}、区间 {ret_dist['min']} ~ {ret_dist['max']}）："
                   "C 相对 B 的改善主要可由「等比例少交易 / 少暴露」解释，"
                   "不能归因于 drive_score 选股有效。")

    random_ctrl = {
        "purpose": "证伪：C 组交易数大幅少于 B，改善是否只因「少暴露」，而非 drive 排序选对股",
        "design": "与 C 完全相同的「每日前 20%」筛选结构，仅把排序键由 drivePct 换成随机数；"
                  "入场/出场/成本/资金分配/样本外切分与 C 逐项一致",
        "seeds": N_SEEDS, "nValid": len(r_ok),
        "tradeCountDist": tr_dist,
        "totalReturnDist": ret_dist,
        "maxDrawdownDist": mdd_dist,
        "C_vs_R": {
            "totalReturn": (round(c_ret - ret_dist["mean"], 4)
                            if c_ret is not None and ret_dist else None),
            "maxDrawdown": (round(c.get("maxDrawdown") - mdd_dist["mean"], 4)
                            if c.get("maxDrawdown") is not None and mdd_dist else None),
            "percentileVsRandom": better,
        },
        "attribution": attribution,
        "verdict": verdict,
        "samples": [{"seed": i, "trades": r["trades"],
                     "totalReturn": r["totalReturn"], "maxDrawdown": r["maxDrawdown"]}
                    for i, r in enumerate(r_runs) if r.get("ok")],
    }

    def diff(x, y, key):
        a, b = results[x].get(key), results[y].get(key)
        return None if a is None or b is None else round(b - a, 4)

    res = {
        "ok": True, "generatedAt": pd.Timestamp.now().strftime("%Y-%m-%d %H:%M:%S"),
        "coverage": {"nStocks": int(m0["code"].nunique()), "nDays": n_days,
                     "from": str(m0["date"].min()), "to": str(m0["date"].max())},
        "params": {"holdDays": HOLD_DAYS, "riskFraction": RISK_FRACTION,
                   "slippage": SLIPPAGE, "commission": COMMISSION,
                   "stamp": STAMP, "topDrivePct": TOP_DRIVE_PCT,
                   "nRandomSeeds": N_SEEDS,
                   "oosSplit": split, "oosMeaning": "仅用后 30% 区间做样本外检验，前 70% 不进结果" if split else "样本不足，未做样本外切分"},
        "signals": {"total": len(sig), "passM5": int(sig["passM5"].sum()) if not sig.empty else 0},
        "results": results,
        "randomControl": random_ctrl,
        "diff": {"B-A totalReturn": diff("A", "B", "totalReturn"),
                 "B-A maxDrawdown": diff("A", "B", "maxDrawdown"),
                 "C-B totalReturn": diff("B", "C", "totalReturn"),
                 "C-B maxDrawdown": diff("B", "C", "maxDrawdown"),
                 "C-Rmean totalReturn": random_ctrl["C_vs_R"]["totalReturn"],
                 "C-Rmean maxDrawdown": random_ctrl["C_vs_R"]["maxDrawdown"]},
        "declare": [
            "本结果为【样本内历史模拟】，覆盖股票数与交易日见 coverage，非全市场、未含退市股，存在幸存者偏差。",
            "M5 阈值 70/100、M1 闸门 25 分、C 组前 20%、单笔 5% 风险预算均为未标定的初值，未做参数寻优；零统计显著性检验。",
            "一字板买不进、T+1 成交、按板块涨跌停价、全持仓收盘价净值、滑点/佣金/印花税已建模。",
            "资金分配修正记录：初版按「当日现金/信号数」分光导致 cash 长期归零、后续信号买不进，"
            "A/B 组假性重合；改为单笔固定风险预算后差异才真实显现。",
            "样本外段起点可能带有切分日前建立的持仓（未强制清仓），净值已按段首归一化。",
            "结论只回答「B−A / C−B 的差值方向」，不回答「这套策略能不能赚钱」。",
            f"随机对照组 R 共 {N_SEEDS} 个种子：与 C 等交易数、仅把 drive 排序换成随机，"
            "用于把「选股有效」与「只是少交易 / 少暴露」拆开；详见 randomControl。",
            f"随机对照组结论：{verdict}",
        ],
    }
    OUT.write_text(json.dumps(res, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(f"backtest.json 已生成｜覆盖 {res['coverage']}｜信号 {res['signals']}")
    for m in ("A", "B", "C"):
        r = results[m]
        print(f"  {m}: 交易 {r.get('trades')} 笔｜收益 {r.get('totalReturn')}｜"
              f"最大回撤 {r.get('maxDrawdown')}｜卡玛 {r.get('calmar')}")
    print(f"  差值 B−A 收益 {res['diff']['B-A totalReturn']} / 回撤 {res['diff']['B-A maxDrawdown']}")
    print(f"  差值 C−B 收益 {res['diff']['C-B totalReturn']} / 回撤 {res['diff']['C-B maxDrawdown']}")
    if ret_dist:
        print(f"  R 随机对照 {len(r_ok)} 组｜交易数均值 {tr_dist['mean']}｜"
              f"收益均值 {ret_dist['mean']}（{ret_dist['min']} ~ {ret_dist['max']}，p95 {ret_dist['p95']}）｜"
              f"回撤均值 {mdd_dist['mean']}")
        print(f"  C−R 收益 {random_ctrl['C_vs_R']['totalReturn']} / 回撤 "
              f"{random_ctrl['C_vs_R']['maxDrawdown']}｜C 优于 "
              f"{(better or 0):.0%} 的随机组")
        print(f"  归因 C−B={cb}：少交易 {rb}（{(sh_fewer or 0):.0%}） + "
              f"选股 {cr}（{(sh_sel or 0):.0%}）")
    print(f"  判定：{verdict}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
