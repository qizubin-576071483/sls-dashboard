#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
quant_metrics.py — M1 情绪周期 / M3 抱团 vs 真龙头 / M5 分歧质量

红线（前序会话反复确认，破坏即作废）：
  * T 日可观测 -> 准入信号；T+1 才知的（竞价、修复、回封）只做出场，绝不进历史信号筛选
  * 不用 6 个离散标签，输出连续 cycle_score
  * 所有分位只用到 T 日为止的历史（expanding/rolling，不引用未来）
  * 数据源 = quant_store 落库的不复权日线，无概念成分映射 -> M3 明确标「同时性代理」

用法： python quant_metrics.py            # 输出 metrics.json
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import numpy as np
import pandas as pd

import quant_store as Q

HERE = Path(__file__).resolve().parent
OUT = HERE / "metrics.json"

WINDOW = 250        # 目标分位窗口；不足时按可用窗口降级并标注
MIN_HISTORY = 20    # 少于这个天数，分位不具统计意义，直接标「样本不足」


# ---------------------------------------------------------------- M1
def _pct_rank(s: pd.Series, window: int) -> float:
    """T 日值在【截至 T 日(含)】最近 window 个观测中的分位（0-1）。无未来函数。"""
    h = s.dropna().tail(window)
    if len(h) < 2:
        return 0.5
    return float((h <= h.iloc[-1]).mean())


def m1_cycle(breadth: pd.DataFrame) -> dict:
    """
    cycle_score 0-100：7 个宽度指标的滚动分位加权，方向统一为「越大=情绪越好」。
    权重与方向写死，避免事后调参；输出连续值 -> 仓位，退潮期硬闸门禁开。
    """
    if breadth.empty:
        return {"ok": False, "reason": "breadth 为空"}
    b = breadth.copy()
    # 方向：涨停家数/晋级率/溢价/红盘率/最高板/梯队 越大越好；炸板率/跌停家数 越小越好
    comps = [
        ("n_zt",        0.20, +1),
        ("promote_rate",0.20, +1),
        ("premium",     0.15, +1),
        ("red_rate",    0.10, +1),
        ("fail_rate",   0.15, -1),
        ("n_dt",        0.10, -1),
        ("ladder_levels",0.10, +1),
    ]
    n_days = len(b)
    eff_window = min(WINDOW, n_days)
    degraded = n_days < WINDOW
    insufficient = n_days < MIN_HISTORY

    scores, detail = [], {}
    for i in range(n_days):
        sl = b.iloc[: i + 1]                       # 关键：只用 T 日及之前
        vals, wsum = 0.0, 0.0
        for k, w, sign in comps:
            if k not in sl.columns:
                continue
            pr = _pct_rank(sl[k], eff_window)
            v = pr if sign > 0 else 1 - pr
            vals += w * v
            wsum += w
        scores.append(round(100 * vals / wsum, 1) if wsum else 50.0)
    b["cycle_score"] = scores

    last = b.iloc[-1]
    for k, w, sign in comps:
        pr = _pct_rank(b[k], eff_window)
        detail[k] = {"pctile": round(pr, 3), "weight": w, "direction": "正向" if sign > 0 else "反向",
                     "latest": (None if pd.isna(last[k]) else round(float(last[k]), 4))}

    # 连续映射：score -> 仓位上限（不设离散标签边界）
    s = float(last["cycle_score"])
    cap = 0.0 if s < 25 else (20.0 if s < 40 else (50.0 if s < 60 else (80.0 if s < 78 else 100.0)))
    gate = s >= 25                                 # 退潮/冰点禁开闸门
    action = "禁止开新仓" if not gate else ("轻仓试探" if cap <= 20 else "可参与，按分歧质量准入")

    return {
        "ok": True, "asOf": str(last["date"]),
        "cycle_score": s, "positionCapPct": cap, "gateAllowed": bool(gate), "action": action,
        "window": eff_window, "nDays": n_days,
        "degraded": degraded, "insufficient": insufficient,
        "declare": (f"分位窗口实际 {eff_window} 日（目标 {WINDOW}）；"
                    f"{'样本不足 ' + str(n_days) + ' 日，分位不具统计意义，仅供参考' if insufficient else '窗口未达 250 日，结论为样本内观察' if degraded else '窗口满足 250 日'}"),
        "components": detail,
        "series": [{"date": str(r.date), "score": float(r.cycle_score),
                    "n_zt": int(r.n_zt), "promote": (None if pd.isna(r.promote_rate) else round(float(r.promote_rate), 4)),
                    "fail": (None if pd.isna(r.fail_rate) else round(float(r.fail_rate), 4))}
                   for r in b.itertuples(index=False)],
    }


# ---------------------------------------------------------------- M3
def m3_drive(m0: pd.DataFrame) -> dict:
    """
    drive_score / consensus_gap。日线只能给【同时性代理】，不是因果带动性。
    五个代理里能算的：同板块涨停家数（此处用全市场同日涨停数做退化代理，明确标注）、
    个股相对全市场超额、历史带动性（过去 60 日「该股涨停 -> 次日全市场涨停家数变化」条件均值）。
    height 双轨：连板数 + 滚动 10 日涨停次数 / 区间涨幅。
    """
    if m0.empty:
        return {"ok": False, "reason": "m0 为空"}
    zt = m0[m0["is_limit_up"]].copy()
    if zt.empty:
        return {"ok": False, "reason": "库内无涨停样本"}
    latest = m0["date"].max()
    day = zt[zt["date"] == latest].copy()
    if day.empty:
        return {"ok": False, "reason": f"最新日 {latest} 无涨停"}

    # 同时性代理 1：当日全市场涨停家数（剔除自身）
    n_zt_day = day["code"].nunique()
    # 代理 2：个股当日涨幅相对全市场均值的超额
    mkt_mean = m0[m0["date"] == latest]["pct_use"].mean()
    # 代理 3：历史带动性 = 过去 60 交易日「该股涨停 -> 次日全市场涨停家数变化」条件均值
    hist_dates = sorted(m0["date"].unique())
    dpos = {d: i for i, d in enumerate(hist_dates)}
    by_code = {c: g for c, g in m0.groupby("code", sort=False)}
    counts = {d: int(g["is_limit_up"].sum()) for d, g in m0.groupby("date", sort=False)}
    win_start = hist_dates[max(0, len(hist_dates) - 61)]
    lead = {}
    for code, g in by_code.items():
        ups = g[(g["is_limit_up"]) & (g["date"] >= win_start)]["date"].tolist()
        deltas = []
        for d in ups:
            i = dpos[d]
            if i + 1 < len(hist_dates):
                deltas.append(counts.get(hist_dates[i + 1], 0) - counts.get(d, 0))
        lead[code] = float(np.mean(deltas)) if deltas else 0.0

    def _pctile_rank(v, arr):
        arr = np.asarray([x for x in arr if np.isfinite(x)], dtype=float)
        return 0.5 if len(arr) < 2 else float((arr <= v).mean())

    lead_vals = list(lead.values())
    rows = []
    for r in day.itertuples(index=False):
        # 高度双轨
        g = by_code.get(r.code)
        g = g.tail(10) if g is not None else g
        zt10 = int(g["is_limit_up"].sum()) if g is not None else 0
        rng_ret = float((g["close"].iloc[-1] / g["close"].iloc[0] - 1) * 100) if g is not None and len(g) > 1 else 0.0
        height_raw = 0.6 * r.boards + 0.4 * (zt10 * 10 + min(rng_ret, 100))
        # 带动性代理
        d_raw = (0.40 * (n_zt_day - 1) + 0.25 * max(0.0, float(r.pct_use) - float(mkt_mean))
                 + 0.35 * (lead.get(r.code, 0.0) + 20))
        rows.append({"code": r.code, "name": r.name, "boards": int(r.boards),
                     "zt10": zt10, "rangeRet10": round(rng_ret, 2),
                     "height_raw": round(height_raw, 2), "drive_raw": round(d_raw, 2),
                     "lead": round(lead.get(r.code, 0.0), 3),
                     "is_one_word": bool(r.is_one_word)})

    hs = [x["height_raw"] for x in rows]
    ds = [x["drive_raw"] for x in rows]
    for x in rows:
        x["heightPct"] = round(100 * _pctile_rank(x["height_raw"], hs))
        x["drivePct"] = round(100 * _pctile_rank(x["drive_raw"], ds))
        x["consensusGap"] = x["heightPct"] - x["drivePct"]
        x["verdict"] = ("抱团孤立标（高度领先但缺带动）" if x["consensusGap"] >= 30
                        else "共识龙头候选（高度与带动匹配）" if x["heightPct"] >= 60 and abs(x["consensusGap"]) < 25
                        else "跟随 / 待确认")
    rows.sort(key=lambda x: -x["heightPct"])

    return {
        "ok": True, "asOf": latest, "nZtDay": n_zt_day,
        "declare": ("M3 为【日线同时性代理】，非因果带动性：免费源无稳定概念成分映射，"
                    "「同板块涨停家数」退化为「全市场涨停家数」；历史带动性用"
                    "「该股涨停→次日全市场涨停家数变化」的条件均值，样本期不足 60 日的记为 0。"
                    "consensus_gap 只能用于排序观察，不能当买卖信号。"),
        "roles": rows[:20],
    }


# ---------------------------------------------------------------- M5
def market_width_pctile(m0: pd.DataFrame, window: int = 60) -> dict[str, float]:
    """
    每日涨停家数在【截至当日】滚动 window 日内的分位（0-1）。
    用途：M5「板块分」不能用绝对家数归一化——样本股票数变化时绝对阈值会失真，
    改用滚动分位可保持口径与样本规模无关，且严格无未来函数。
    """
    if m0.empty:
        return {}
    daily = m0.groupby("date", sort=True)["is_limit_up"].sum()
    out = {}
    for i, (d, v) in enumerate(daily.items()):
        h = daily.iloc[max(0, i - window + 1): i + 1]
        out[d] = float((h <= v).mean()) if len(h) >= 2 else 0.5
    return out


def m5_divergence(m0: pd.DataFrame, cycle: dict) -> dict:
    """
    T 日四项准入打分（位置/承接/板块/市场，各 25 分，门槛 70）+ 一票否决。
    全部字段 T 日收盘可观测；T+1 出场规则单列，绝不参与打分。
    """
    if m0.empty:
        return {"ok": False, "reason": "m0 为空"}
    latest = m0["date"].max()
    # 分歧识别：盘中触及涨停但收盘未封 或 曾涨停且炸板次数代理 -> 用 is_broken + 高振幅放量
    day = m0[(m0["date"] == latest) & (m0["is_limit_up"] | m0["is_broken"])].copy()
    if day.empty:
        return {"ok": False, "reason": f"{latest} 无涨停/炸板样本"}
    n_zt = int(day["is_limit_up"].sum())
    width_pct = market_width_pctile(m0).get(latest, 0.5)
    # 市场分用 T 日横截面红盘率，而非 M1 的 cycle_score。
    # 否则 M5 与周期闸门共线：闸门关闭日 M5 也必然低分，A/B 组会完全重合（B−A 恒为 0）。
    mkt_day = m0[m0["date"] == latest]
    red_rate = float((mkt_day["pct_use"] > 0).mean()) if len(mkt_day) else 0.5

    out = []
    for r in day.itertuples(index=False):
        # 位置分：板数越低越高（越低吸越有成本优势）
        pos = max(0.0, 25 - (r.boards - 1) * 6)
        # 承接分：收盘位置 + 量比 + 曾炸板回封
        take = 25 * (0.5 * float(r.close_pos) + 0.3 * min(float(r.vol_ratio) / 2, 1.0)
                     + (0.2 if (not r.is_limit_up and float(r.close_pos) > 0.6) else 0.0))
        # 板块分：当日市场宽度的滚动分位（无概念成分的退化代理，与样本规模无关）
        sec = 25 * width_pct
        # 市场分：T 日横截面红盘率（与 M1 时序分位正交，避免 A/B 组共线）
        mkt = 25 * red_rate
        total = round(pos + take + sec + mkt, 1)

        vetoes = []
        if r.boards >= 5:
            vetoes.append("高位 ≥5 板")
        if r.is_one_word:
            vetoes.append("严格一字板（买不进）")
        if float(r.vol_ratio) < 0.6:
            vetoes.append("缩量，无承接")
        if not cycle.get("gateAllowed", False):
            vetoes.append("周期闸门禁止开新仓")
        if float(r.close_pos) < 0.4:
            vetoes.append("收盘位置过低")
        allowed = (total >= 70) and not vetoes

        out.append({"code": r.code, "name": r.name, "boards": int(r.boards),
                    "parts": {"位置分": round(pos, 1), "承接分": round(take, 1),
                              "板块分": round(sec, 1), "市场分": round(mkt, 1)},
                    "total": total, "threshold": 70, "vetoes": vetoes, "allowed": bool(allowed),
                    "isOneWord": bool(r.is_one_word)})
    out.sort(key=lambda x: -x["total"])

    return {
        "ok": True, "asOf": latest, "nCandidates": len(out),
        "nAllowed": sum(1 for x in out if x["allowed"]),
        "declare": ("四项打分阈值（70/100）为待标定的初值，零统计证据；"
                    "板块分用当日涨停家数的滚动分位（无概念成分映射），市场分用 T 日横截面红盘率，"
                    "刻意不含 M1 cycle_score——否则 A/B 组会共线、对照实验失效（本次实测已发现并修正）。"
                    "本页 veto 含「周期闸门」，属决策面板口径；回测 A 组按定义不含闸门，闸门只在 B/C 组生效。"
                    "「允许」仅表示规则通过，不代表买入建议，须以 A/B/C 回测验证后才有效力。"),
        "tPlusOneExitOnly": ["竞价低开超阈值 → 无条件出", "开盘 30 分钟未翻红 → 证伪出",
                             "断板 / 未回封 → 出", "同板块后排同步走弱 → 出"],
        "redLine": "以上 T+1 规则只用于实盘出场，绝不写入历史入场筛选（未来函数红线）。",
        "candidates": out[:20],
    }


# ---------------------------------------------------------------- main
def main() -> int:
    c = Q.connect()
    m0 = Q.compute_m0(c)
    cal = [r[0] for r in c.execute("SELECT date FROM trade_calendar ORDER BY date")]
    breadth = Q.daily_breadth(m0, cal)
    m1 = m1_cycle(breadth)
    m3 = m3_drive(m0)
    m5 = m5_divergence(m0, m1)
    res = {
        "generatedAt": pd.Timestamp.now().strftime("%Y-%m-%d %H:%M:%S"),
        "coverage": {"nStocks": int(m0["code"].nunique()) if not m0.empty else 0,
                     "nDays": int(m0["date"].nunique()) if not m0.empty else 0,
                     "from": (str(m0["date"].min()) if not m0.empty else None),
                     "to": (str(m0["date"].max()) if not m0.empty else None)},
        "m1": m1, "m3": m3, "m5": m5,
        "breadthTail": breadth.tail(10).to_dict("records") if not breadth.empty else [],
    }
    OUT.write_text(json.dumps(res, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(f"metrics.json 已生成｜覆盖 {res['coverage']}")
    if m1.get("ok"):
        print(f"M1 cycle_score={m1['cycle_score']} 仓位上限={m1['positionCapPct']}% "
              f"闸门={'允许' if m1['gateAllowed'] else '禁止'}｜{m1['declare']}")
    if m3.get("ok"):
        print(f"M3 最新日涨停 {m3['nZtDay']} 只，输出 {len(m3['roles'])} 个角色（代理口径）")
    if m5.get("ok"):
        print(f"M5 候选 {m5['nCandidates']}，规则通过 {m5['nAllowed']}（未回测，不等于建议）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
