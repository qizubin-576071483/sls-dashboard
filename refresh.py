#!/usr/bin/env python3.11
# -*- coding: utf-8 -*-
"""
refresh.py — 情绪看板数据刷新（本地运行）

设计原则（按前序约定，不冒充已完成）：
  1. 拉不到数据 -> 明确报错并【保留旧 data.js】，绝不用估算值填充。
  2. 只更新「能从涨停/跌停/炸板/昨日涨停池直接算出」的字段。
  3. 题材 / 龙头 / 连板梯队 -> 由 focus.py 从涨停池「所属行业 + 连板数 +
     封板资金 + 首封/最后封板时间 + 炸板次数」真实聚合，每日随本脚本（及 CI）重算。
     口径是「行业方向」而非概念成分映射，不冒充概念题材识别。
  4. 分歧打分 / 中军独立管线 / L2 竞价 / 次日计划 -> 仍未实现，明确保留标注。
  5. cycle_score / 周期判定 / 仓位 -> 由本机量化模块（quant_metrics.py）算出，
     本脚本【不自动改写】，只在 headline 里引用其结果。

用法：
  python refresh.py --check          # 只测接口连通性，不写文件
  python refresh.py --live           # 拉真实数据，成功才重写 data.js
  python refresh.py --live --date 20261202
  python refresh.py --demo           # 把状态标记回退为「演示快照」

依赖： pip install akshare pandas
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
DATA_JS = HERE / "data.js"
sys.path.insert(0, str(HERE))
import focus  # noqa: E402  — 题材/龙头真实计算模块（与 CI 共用）

HEAD = """/* ============================================================
 * data.js — 情绪看板数据快照（严格 JSON，由 refresh.py 维护）
 * 每天更新：python refresh.py --live
 * ============================================================ */
"""


# ---------------------------------------------------------------- 读 / 写
def load_dashboard() -> dict:
    if not DATA_JS.exists():
        raise RuntimeError("data.js 不存在，请先保留初始快照文件")
    text = DATA_JS.read_text(encoding="utf-8")
    marker = "window.DASH_DATA ="
    if marker not in text:
        raise RuntimeError("data.js 格式异常：找不到 window.DASH_DATA =")
    obj = text.split(marker, 1)[1].strip().rstrip().rstrip(";")
    return json.loads(obj)


def save_dashboard(d: dict) -> None:
    # 写临时文件再原子替换，避免中途失败把快照写坏
    tmp = HERE / "data.js.tmp"
    tmp.write_text(HEAD + "window.DASH_DATA = " + json.dumps(d, ensure_ascii=False, indent=2) + ";\n",
                   encoding="utf-8")
    tmp.replace(DATA_JS)


# ---------------------------------------------------------------- akshare
def _ak():
    try:
        import akshare as ak
        return ak
    except ImportError:
        raise RuntimeError("未安装 akshare：pip install akshare pandas")


def _col(df, *names):
    """字段兼容：不同 akshare 版本列名可能是中文或英文。"""
    for n in names:
        if n in df.columns:
            return n
    return None


def _fetch_one(fn, label: str, retries: int = 3):
    last = None
    for i in range(retries):
        try:
            df = fn()
            if df is None:
                raise RuntimeError("接口返回 None")
            print(f"  [OK]   {label}: {len(df)} 行")
            return df
        except Exception as e:                       # noqa: BLE001
            last = e
            print(f"  [RETRY]{label} 第 {i+1}/{retries} 次失败: {type(e).__name__}: {str(e)[:100]}")
            if i + 1 < retries:
                time.sleep(1.5 * (i + 1))
    raise RuntimeError(f"{label} 拉取失败（已重试 {retries} 次）：{type(last).__name__}: {str(last)[:160]}")


def fetch_pools(date: str) -> dict:
    ak = _ak()
    print(f"拉取 {date} 的东财池数据 …")
    return {
        "zt":   _fetch_one(lambda: ak.stock_zt_pool_em(date=date), "涨停池"),
        "dt":   _fetch_one(lambda: ak.stock_zt_pool_dtgc_em(date=date), "跌停池"),
        "zb":   _fetch_one(lambda: ak.stock_zt_pool_zbgc_em(date=date), "炸板池"),
        "prev": _fetch_one(lambda: ak.stock_zt_pool_previous_em(date=date), "昨日涨停池"),
    }


# ---------------------------------------------------------------- 清洗 / 指标
def clean(df, code_names=("代码", "code", "symbol")) -> tuple:
    """按代码去重 + 异常值截断。返回 (清洗后 df, 去重前行数)。"""
    import pandas as pd
    if df is None or len(df) == 0:
        return pd.DataFrame(), 0
    raw_n = len(df)
    d = df.copy()
    cc = _col(d, *code_names)
    if cc is None:
        raise RuntimeError("数据缺少代码字段，无法去重（这是必须处理的一步）")
    d[cc] = d[cc].astype(str).str.strip().str.zfill(6)
    d = d.drop_duplicates(subset=[cc])
    for c in ("炸板次数", "炸板数"):
        if c in d.columns:
            d[c] = pd.to_numeric(d[c], errors="coerce").fillna(0).clip(upper=10)
    return d, raw_n


def compute(pools: dict) -> dict:
    """只算池数据能直接给出的指标；口径在此写死，不随复盘文章漂移。"""
    import pandas as pd

    zt, zt_raw = clean(pools["zt"])
    dt, _ = clean(pools["dt"])
    zb, _ = clean(pools["zb"])
    pv, _ = clean(pools["prev"])

    zt_code = _col(zt, "代码", "code", "symbol")
    pv_code = _col(pv, "代码", "code", "symbol")

    n_zt, n_zb, n_dt = len(zt), len(zb), len(dt)
    # 口径：炸板率 = 炸板 / (涨停 + 炸板)，涨停与炸板按代码去重后的家数
    fail_rate = n_zb / (n_zt + n_zb) if (n_zt + n_zb) else None
    # 口径：晋级率 = 昨日涨停池 ∩ 今日涨停 / 昨日涨停池
    if pv_code and zt_code and len(pv):
        promote = len(set(pv[pv_code]) & set(zt[zt_code])) / len(set(pv[pv_code]))
    else:
        promote = None
    # 昨日涨停溢价：昨日涨停股「今日」平均涨跌幅 + 红盘率
    premium, red_rate = None, None
    pc = _col(pv, "涨跌幅", "pct_change", "change_percent")
    if pc is not None and len(pv):
        s = pd.to_numeric(pv[pc], errors="coerce").dropna()
        if len(s):
            premium = float(s.mean())
            red_rate = float((s > 0).mean())

    max_board, ladder = 0, []
    bc = _col(zt, "连板数", "board_count", "连续涨停")
    if bc is not None and n_zt:
        b = pd.to_numeric(zt[bc], errors="coerce").fillna(1).astype(int)
        max_board = int(b.max())
        vc = b.value_counts().sort_index(ascending=False)
        ladder = [{"board": int(k), "count": int(v), "label": f"{int(k)}板" if k > 1 else "首板",
                   "names": "—"} for k, v in vc.items()]
        levels = len([x for x in ladder if x["count"] > 0])
        ladder_full = f"{levels}/{max_board} 级" if max_board else "—"
    else:
        ladder_full = "—"

    # 题材 / 龙头 / 带名字的连板梯队：全部来自当日涨停池的真实字段，每日重算。
    # focus 内部对缺列做降级，绝不让 CI 因为一个非关键字段变红。
    f = focus.build_focus(zt, pv, zb)
    if f.get("ok"):
        ladder = f["ladder"]

    return {
        "raw_zt_rows": zt_raw, "n_zt": n_zt, "n_dt": n_dt, "n_zb": n_zb,
        "fail_rate": fail_rate, "promote_rate": promote,
        "premium": premium, "red_rate": red_rate,
        "max_board": max_board, "ladder": ladder, "ladder_full": ladder_full,
        "themes": f.get("themes", []), "roles": f.get("roles", []),
        "focusOk": bool(f.get("ok")), "focusHeadline": f.get("headline", ""),
        "focusNote": f.get("note", ""), "focusReason": f.get("reason", ""),
    }


# ---------------------------------------------------------------- 合并
def merge(d: dict, m: dict, date: str) -> dict:
    def pct(x, nd=1):
        return "—" if x is None else f"{x*100:.{nd}f}"

    c = d["cycle"]
    updates = {
        "涨停家数（去重）": (str(m["n_zt"]), "家", f"接口原始 {m['raw_zt_rows']} 行，去重后 {m['n_zt']} 只"),
        "炸板率":           (pct(m["fail_rate"]), "%", f"口径：炸板 {m['n_zb']} / (涨停 {m['n_zt']} + 炸板 {m['n_zb']})，已去重"),
        "连板晋级率":       (pct(m["promote_rate"], 2), "%", "口径：昨日涨停池 ∩ 今日涨停 / 昨日涨停池"),
        "跌停家数":         (str(m["n_dt"]), "家", "跌停池按代码去重"),
        "最高连板":         (str(m["max_board"]), "板", "来自涨停池「连板数」字段"),
        "梯队完整度":       (m["ladder_full"], "", f"最高板 {m['max_board']}，板级分布见「周期与梯队」"),
    }
    if m["premium"] is not None:
        updates["昨日涨停溢价"] = (f"{m['premium']:.2f}", "%",
                                  f"昨日涨停股今日平均涨跌幅；红盘率 {pct(m['red_rate'])}%")

    for item in c["metrics"]:
        if item["k"] in updates:
            v, unit, raw = updates[item["k"]]
            item["v"], item["unit"], item["raw"] = v, unit, raw
            # 清掉历史每次刷新叠加的前缀；来源统一由 meta.dataSource 标注，
            # 不再往 note 追加，避免每日 CI 把文案越滚越长。
            for _p in ("✅ 本项由本地数据源重算（refresh.py）。",
                       "✅ 本项由本地数据源重算（GitHub Actions）。"):
                item["note"] = (item.get("note") or "").replace(_p, "")
            item["tone"] = "flat"
    if m["ladder"]:
        c["ladder"] = m["ladder"]

    # 题材 / 龙头：真值覆盖演示样板，页面结构不变（字段名与渲染逻辑完全复用）。
    if m.get("focusOk"):
        d["themes"] = m["themes"]
        d["roles"] = m["roles"]
        c["headline"] = (m["focusHeadline"]
                         + f"（情绪周期 M1 {c.get('score', '—')} 分 · 仓位上限 {c.get('position', '—')}%）")
        _base = (c.get("note") or "").split("【题材/龙头口径】")[0].strip()
        c["note"] = (_base + " 【题材/龙头口径】" + m["focusNote"]).strip()
        d["gapNote"] = m["focusNote"]
    else:
        print(f"[warn] 题材/龙头未生成（{m.get('focusReason') or '未知原因'}），保留原值并在状态中标注")

    # 若本机量化模块已接入，保留其状态标记，只补充本次四池刷新信息，避免把已算出的
    # M1/M3/M5/回测说回「演示结构」。
    has_quant = isinstance(d.get("quant"), dict) and d["quant"].get("m1", {}).get("ok")
    d["meta"]["verified"] = True
    # 修：此前只更新 verified / generatedAt，未同步 asOf，导致「数据已刷新但标注仍是旧日期」。
    # 兼容 YYYYMMDD 与 YYYY-MM-DD 两种写法；异常时保留原值，绝不写入错误日期。
    ds = str(date).replace("-", "")
    if len(ds) == 8 and ds.isdigit():
        d["meta"]["asOf"] = f"{ds[:4]}-{ds[4:6]}-{ds[6:]}"
    focus_ok = bool(m.get("focusOk"))
    if has_quant:
        d["meta"]["statusLabel"] = "本地四池刷新 + 题材/龙头 + 量化已接入"
        d["meta"]["dataSource"] = "四池/题材/龙头：akshare 东财涨停池 / 情绪周期：本机 SQLite 日线 M1"
        d["meta"]["note"] = (
            f"{date} 的涨停/跌停/炸板/晋级率，以及题材、龙头、连板梯队均已从东财涨停池真实重算"
            + ("（按所属行业与连板数聚合，每日随 CI 更新）" if focus_ok else "（题材/龙头本轮未生成）")
            + "；M1/M3/M5 与 A/B/C/R 回测来自本机量化计算（见「量化与回测」页），本次刷新不重算也不覆盖。"
            "口径边界：题材是行业方向、非概念成分映射；L2 竞价、中军独立管线、分歧打分与次日计划仍未实现，保留演示标注。"
        )
    else:
        d["meta"]["statusLabel"] = "本地数据源已接入（部分字段）"
        d["meta"]["dataSource"] = "akshare 东财池 · 本地重算"
        d["meta"]["note"] = (
            f"{date} 的涨停/跌停/炸板/昨日涨停池已从本地数据源重算；"
            + ("题材、龙头、连板梯队已由涨停池真实聚合；" if focus_ok else "题材/龙头本轮未生成；")
            + "分歧打分、中军独立管线、L2、次日计划、回测仍为演示结构，未从数据算出。"
        )
    d["meta"]["generatedAt"] = time.strftime("%Y-%m-%d %H:%M")
    return d


# 说明：refresh.py 负责「当日四池宽度指标 + 题材/龙头/连板梯队」的每日重算。
# M1/M3/M5/M6 已由 quant_metrics.py / quant_backtest.py 从本机 SQLite 日线算出，
# 结果经 quant_inject.py 写入 data.js 的 quant 区块，本脚本不触碰、不覆盖。
NOT_IMPLEMENTED = [
    ("概念成分映射与题材热度 2σ 突增检测", "当前为东财「所属行业」聚合 + 日环比趋势；行业短名会拆散「华为昇腾」等概念，未做概念成分映射"),
    ("M4 中军独立识别管线", "当前 themes[].middle 仅用成交额最大的成分股作代理；缺成交额分位、MA20/60、分歧日超额、破位判定"),
    ("次日计划自动生成", "观察池与条件表仍为人工样板，零回测，不自动生成"),
    ("L2 竞价 9:20 / 首板潮 / 封单变化 / 盘中急杀 / 回封耗时", "免费日线不可得，需分钟或 L2 行情"),
    ("M0 全市场 + 250 日完整覆盖", "需持续增量落库；当前覆盖范围见 quant.coverageText"),
]
ALREADY_IMPLEMENTED = [
    "题材识别：涨停池「所属行业」真实聚合，含涨停家数、最高板、合计封单、炸板次数、日环比趋势（focus.py）",
    "龙头识别：连板数排序 + 板块跟随度 drive + consensus_gap 区分抱团孤立标/共识龙头，风险标签来自首封时间/炸板/换手/封单占比（focus.py）",
    "连板梯队：按连板数分组并列出真实个股名（focus.py）",
    "M0 口径：不复权日线、按板块判涨停、OHLC 硬判一字、去重、交易日历对齐（quant_store.py）",
    "M1 cycle_score：滚动分位连续值 + 退潮禁开闸门（quant_metrics.py）",
    "M3 drive_score / consensus_gap：日线同时性代理（quant_metrics.py）",
    "M5 分歧质量：T 日四项准入 + 一票否决（quant_metrics.py）",
    "M6 A/B/C 对照回测 + R 随机对照：已修一字买不进 / T+1 / 板块涨跌停价 / 全持仓净值 / 资金分配（quant_backtest.py）",
]


def report_not_implemented():
    print("\n--- 已由量化模块算出（本脚本不覆盖）---")
    for s in ALREADY_IMPLEMENTED:
        print(f"  [OK]   {s}")
    print("\n--- 以下为【部分实现 / 仍未实现】的边界，页面如实标注，未伪造 ---")
    for n, why in NOT_IMPLEMENTED:
        print(f"  [TODO] {n}: {why}")
    print("  [红线] T 日可观测 → 准入；T+1 才知 → 只做出场，绝不进历史信号筛选。\n")


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description="情绪看板数据刷新")
    ap.add_argument("--date", default=time.strftime("%Y%m%d"), help="交易日 YYYYMMDD")
    ap.add_argument("--check", action="store_true", help="只测接口连通性，不写文件")
    ap.add_argument("--live", action="store_true", help="拉真实数据并更新 data.js")
    ap.add_argument("--demo", action="store_true", help="把状态标记回退为演示快照")
    a = ap.parse_args()

    if a.demo:
        d = load_dashboard()
        d["meta"]["verified"] = False
        d["meta"]["statusLabel"] = "演示快照 · 未核实"
        d["meta"]["dataSource"] = "用户提供的复盘材料（二手数据）"
        d["meta"]["note"] = "已回退为演示状态；数值未经数据源独立核实。"
        save_dashboard(d)
        print("已回退为演示快照状态。")
        return 0

    if not (a.check or a.live):
        ap.print_help()
        return 0

    try:
        pools = fetch_pools(a.date)
        m = compute(pools)
    except Exception as e:                            # noqa: BLE001
        print("\n" + "=" * 62)
        print("❌ 数据拉取失败，data.js 保持原样（未覆盖、未伪造）。")
        print("=" * 62)
        print(str(e))
        print("\n常见原因：")
        print("  · 沙箱/公司网络拦截 eastmoney.com 域名（SSL / 连接被拒）")
        print("  · 跌停池、炸板池仅支持近 30 个交易日，更早日期会报错")
        print("  · akshare 版本过旧导致接口改名：pip install -U akshare")
        print("  · 当日为非交易日或数据尚未收盘更新（建议 15:30 后运行）")
        print("\n可先跑 python refresh.py --check 单独测连通性。")
        return 1

    print(f"\n重算结果：涨停 {m['n_zt']} 只（原始 {m['raw_zt_rows']} 行）｜跌停 {m['n_dt']} ｜炸板 {m['n_zb']} "
          f"｜炸板率 {m['fail_rate']:.1%}" if m['fail_rate'] is not None else "")
    print(f"          晋级率 {m['promote_rate']:.2%}" if m['promote_rate'] is not None else "          晋级率 —")
    if m.get("focusOk") and m["themes"] and m["roles"]:
        t0, r0 = m["themes"][0], m["roles"][0]
        print(f"          题材/龙头：{len(m['themes'])} 个方向 / {len(m['roles'])} 只标的；"
              f"最热「{t0['name']}」{t0['zt']} 家 {t0['trend']}；"
              f"空间龙 {r0['name']} {r0['boards']}（{r0['verdict']}）")
    else:
        print(f"          [warn] 题材/龙头未生成：{m.get('focusReason') or '未知原因'}")

    if a.check:
        print("\n✅ 接口连通性正常。--check 模式不写文件。")
        report_not_implemented()
        return 0

    d = merge(load_dashboard(), m, a.date)
    save_dashboard(d)
    print("\n✅ data.js 已更新：仅覆盖能从池数据直接重算的字段。")
    report_not_implemented()
    print("刷新浏览器即可查看。若页面仍显示旧数据，请强制刷新（Ctrl/Cmd+Shift+R）。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
