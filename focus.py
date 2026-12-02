#!/usr/bin/env python3.11
# -*- coding: utf-8 -*-
"""
focus.py — 从当日涨停池真实识别「题材 / 龙头」，并生成连板梯队。

不依赖 akshare，只吃 refresh.fetch_pools() 返回的 DataFrame，供 refresh.py /
fetch_daily.py（GitHub Actions）复用，因此题材与龙头是**每日自动重算**的，
不是本机算一次的静态快照。

口径（写死，避免随复盘文章漂移）：
  · 题材 = 东财涨停池「所属行业」原文聚合。接口返回的是行业短名（如「房地产开」），
    未做概念成分映射，所以这是「行业方向」，不是「概念题材」，不冒充概念识别。
  · 热度趋势 = 当日该行业涨停家数 vs 昨日涨停池该行业家数（↑ / ↓ / →）。
    昨日涨停池本身就带「所属行业」，无需额外请求，CI 不会因此多被限流。
  · 龙头 = 连板数排序。height = 连板数 / 全场最高板；
    drive（带动性）= 该股所属行业当日涨停家数 / 全场最热行业家数（板块跟随度）；
    consensus_gap = height − drive：gap 大 = 抱团孤立标，gap 小 = 有板块跟随的共识龙头。
  · 风险标签来自 首封/最后封板时间、炸板次数、换手率、封板资金/流通市值，全部为
    T 日收盘后可观测数据，不含任何 T+1 信息。
  · themes[].verify / 结论性文字均为「次日待验证项」，不是已发生的事实。
"""
from __future__ import annotations

import math


def _col(df, *names):
    """返回第一个存在的列名，找不到返回 None。"""
    if df is None or len(df) == 0:
        return None
    for n in names:
        if n in df.columns:
            return n
    return None


def _money(x) -> str:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return "—"
    if abs(v) >= 1e8:
        return f"{v / 1e8:.2f}亿"
    if abs(v) >= 1e4:
        return f"{v / 1e4:.0f}万"
    return f"{v:.0f}元"


def _hhmm(v) -> str:
    s = str(v).strip().zfill(6)[:6]
    return f"{s[:2]}:{s[2:4]}" if s.isdigit() and len(s) >= 4 else str(v)


def _num_series(df, col, default=0.0):
    import pandas as pd
    if col is None:
        return pd.Series([default] * len(df), index=df.index)
    return pd.to_numeric(df[col], errors="coerce").fillna(default)


def _str_series(df, col, default=""):
    import pandas as pd
    if col is None:
        return pd.Series([default] * len(df), index=df.index)
    return df[col].astype(str).str.strip()


def build_focus(zt, pv=None, zb=None) -> dict:
    """返回 {ok, themes, roles, ladder, headline, note}。缺列时降级，绝不抛异常打挂 CI。"""
    import pandas as pd

    out = {
        "ok": False, "themes": [], "roles": [], "ladder": [],
        "headline": "", "note": "", "reason": "",
    }
    if zt is None or len(zt) == 0:
        out["reason"] = "涨停池为空"
        return out

    cc = _col(zt, "代码", "code", "symbol")
    nc = _col(zt, "名称", "name")
    ic = _col(zt, "所属行业", "industry")
    if cc is None or nc is None or ic is None:
        out["reason"] = "涨停池缺少 代码/名称/所属行业 字段"
        return out

    bc = _col(zt, "连板数", "board_count", "连续涨停")
    sc = _col(zt, "封板资金", "seal_amount")
    ac = _col(zt, "成交额", "amount")
    fc = _col(zt, "流通市值", "float_mv")
    tc = _col(zt, "换手率", "turnover")
    kc = _col(zt, "炸板次数", "broken_count")
    fic = _col(zt, "首次封板时间", "first_seal_time")
    lic = _col(zt, "最后封板时间", "last_seal_time")

    n = len(zt)
    t = pd.DataFrame(index=zt.index)
    t["code"] = zt[cc].astype(str).str.strip().str.zfill(6)
    t["name"] = zt[nc].astype(str).str.replace(r"\s+", "", regex=True)
    t["ind"] = _str_series(zt, ic, "未分类").replace({"": "未分类", "nan": "未分类"})
    t["board"] = _num_series(zt, bc, 1).clip(1, 30).astype(int)
    t["seal"] = _num_series(zt, sc, 0.0).clip(lower=0)
    t["amount"] = _num_series(zt, ac, 0.0).clip(lower=0)
    t["float_mv"] = _num_series(zt, fc, 0.0).clip(lower=0)
    t["turn"] = _num_series(zt, tc, 0.0).clip(lower=0)
    t["broken"] = _num_series(zt, kc, 0.0).clip(lower=0)
    t["first"] = _str_series(zt, fic, "")
    t["last"] = _str_series(zt, lic, "")

    max_board = int(t["board"].max()) or 1
    n_zt = len(t)

    # ---- 连板梯队（带真实个股名）
    ladder = []
    for b in sorted(t["board"].unique(), reverse=True):
        grp = t[t["board"] == b]
        names = "、".join(grp["name"].tolist()[:4])
        if len(grp) > 4:
            names += f" 等 {len(grp)} 家"
        ladder.append({
            "board": int(b), "count": int(len(grp)),
            "label": f"{int(b)}板" if b > 1 else "首板", "names": names,
        })

    # ---- 昨日 / 炸板 的行业分布（用于趋势与分歧，不额外抓数据）
    def ind_counts(df):
        if df is None or len(df) == 0:
            return {}
        c = _col(df, "所属行业", "industry")
        if c is None:
            return {}
        s = df[c].astype(str).str.strip()
        return s.value_counts().to_dict()

    prev_ind = ind_counts(pv)
    zb_ind = ind_counts(zb)

    # ---- 题材聚合
    agg = (t.groupby("ind")
             .agg(zt=("code", "size"), maxBoard=("board", "max"),
                  seal=("seal", "sum"), amount=("amount", "sum"),
                  broken=("broken", "sum"))
             .reset_index()
             .sort_values(["zt", "maxBoard", "seal"], ascending=False))
    max_zt = int(agg["zt"].max()) or 1
    main_cut = max(3, math.ceil(max_zt * 0.6))

    themes = []
    for r in agg.head(6).to_dict("records"):
        ind = r["ind"]
        ztn = int(r["zt"])
        prev = int(prev_ind.get(ind, 0))
        trend = "↑" if ztn > prev else ("↓" if ztn < prev else "→")
        mb = int(r["maxBoard"])
        level, ltype = (("主线", "main") if (ztn >= main_cut and mb >= 2)
                        else ("活跃分支", "sub") if ztn >= 2
                        else ("孤立标", "purple"))
        heat = int(round(ztn / max_zt * 100))
        members = t[t["ind"] == ind].sort_values(["board", "seal"], ascending=False)
        recs = members.to_dict("records")
        leaders = [f"{x['name']}({int(x['board'])}板)" for x in recs[:3]]
        leader_names = {x["name"] for x in recs[:3]}
        middle = [x["name"] for x in sorted(recs, key=lambda y: -y["amount"])
                  if x["name"] not in leader_names][:2]
        broken_zb = int(zb_ind.get(ind, 0))

        status = (f"{ztn} 家涨停，最高 {mb} 板；较昨日 {prev} 家 {trend}，"
                  f"炸板池另有 {broken_zb} 家")
        detail = (f"合计封单 {_money(r['seal'])}、成交额 {_money(r['amount'])}，"
                  f"池内炸板 {int(r['broken'])} 次。"
                  f"口径：按东财涨停池「所属行业」原文聚合（行业短名，非概念成分映射），"
                  f"热度 {heat} 为相对全场最热方向 {max_zt} 家的比例。")

        branches = []
        for b in sorted(members["board"].unique(), reverse=True):
            g = members[members["board"] == b]
            branches.append({
                "name": f"{int(b)}板梯队" if b > 1 else "首板梯队",
                "tag": "高度" if b >= 3 else ("连板" if b > 1 else "跟风"),
                "zt": int(len(g)),
                "state": (f"{'、'.join(g['name'].tolist()[:5])}；"
                          f"封单合计 {_money(g['seal'].sum())}，炸板 {int(g['broken'].sum())} 次"),
            })
        front = leaders[0] if leaders else "前排"
        verify = (f"次日看 {front} 能否晋级、该方向是否继续有新增涨停、"
                  f"炸板池 {broken_zb} 家是否修复（待验证项，非结论）")

        themes.append({
            "name": ind, "level": level, "levelType": ltype, "heat": heat,
            "trend": trend, "zt": ztn, "status": status, "detail": detail,
            "leaders": leaders, "middle": middle, "branches": branches,
            "verify": verify,
        })

    # ---- 龙头 / 角色
    ind_size = t.groupby("ind").size()
    max_ind = int(ind_size.max()) or 1
    cand = t.sort_values(["board", "seal"], ascending=False).head(6)

    roles = []
    for x in cand.to_dict("records"):
        ind = x["ind"]
        followers = int(ind_size.get(ind, 1))
        height = int(round(x["board"] / max_board * 100))
        drive = int(round(followers / max_ind * 100))
        gap = height - drive
        verdict = ("抱团孤立标" if gap > 45
                   else "偏抱团" if gap > 20
                   else "共识龙头（有板块跟随）")
        ind_max_board = int(t[t["ind"] == ind]["board"].max())
        role = ("空间龙 / 最高标" if x["board"] == max_board
                else "板块龙" if (followers >= 2 and x["board"] == ind_max_board)
                else "连板梯队" if x["board"] > 1 else "首板")

        flags = []
        if x["first"] == "092500" and x["last"] == "092500" and x["broken"] == 0:
            flags.append("一字/T字，无换手检验")
        if x["broken"] >= 3:
            flags.append(f"炸板 {int(x['broken'])} 次，封板不稳")
        if x["turn"] > 25:
            flags.append(f"换手 {x['turn']:.1f}%，分歧大")
        if x["float_mv"] > 0 and x["seal"] / x["float_mv"] < 0.01:
            flags.append("封单占流通市值 <1%")
        if followers == 1:
            flags.append("板块仅 1 家涨停，无跟随")
        if x["board"] == 1:
            flags.append("首板，无高度优势")
        if str(x["last"]) >= "140000" and str(x["last"]).isdigit():
            flags.append("尾盘回封，封板偏弱")
        if not flags:
            flags.append("按本口径无显著风险标签")

        memo = (f"{ind} 方向今日 {followers} 家涨停；{int(x['board'])} 板、"
                f"封单 {_money(x['seal'])}、首封 {_hhmm(x['first'])}、"
                f"炸板 {int(x['broken'])} 次、换手 {x['turn']:.2f}%。"
                f"height {height} − drive {drive} = gap {gap}："
                f"{'板块跟随不足，偏抱团孤立' if gap > 20 else '有板块跟随，属共识型'}。"
                f"drive 用「所属行业涨停家数」作板块跟随度代理，非因果带动性。")

        roles.append({
            "code": x["code"], "name": x["name"], "role": role,
            "boards": f"{int(x['board'])}板", "turnover": f"{x['turn']:.2f}%",
            "seal": _money(x["seal"]), "height": height, "drive": drive,
            "verdict": verdict, "flags": flags, "memo": memo,
        })

    top = agg.iloc[0]
    top_leader = cand.iloc[0]
    out["headline"] = (
        f"今日 {n_zt} 家涨停、最高 {max_board} 板；"
        f"「{top['ind']}」{int(top['zt'])} 家涨停居首（较昨日 {int(prev_ind.get(top['ind'], 0))} 家），"
        f"{top_leader['name']} {int(top_leader['board'])} 板为空间龙。"
    )
    out["note"] = (
        "题材 = 东财涨停池「所属行业」原文聚合（行业短名，非概念成分映射），"
        "热度趋势对比昨日涨停池同行业家数；龙头 = 连板数排序，"
        "drive = 所属行业当日涨停家数（板块跟随度代理，非因果带动性），"
        "gap = height − drive 用于区分抱团孤立标与共识龙头。"
        "全部为 T 日收盘后可观测数据，不含 T+1 信息；「次日验证」是待检项而非结论。"
    )
    out.update({"ok": True, "themes": themes, "roles": roles, "ladder": ladder})
    return out
