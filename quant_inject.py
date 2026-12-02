#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
quant_inject.py — 把真实计算结果注入 data.js

原则：
  * 只改「已真实算出」的字段；演示结构一律打上来源标记，绝不混充
  * 每个数值带 source / asOf / coverage，便于随时核对
  * 新增 quant 区块（M1/M3/M5/A-B-C），index.html 用独立标签页展示
  * 若 metrics.json / backtest.json 不存在或标记 ok=False，则明确标注「未运行」

用法：python quant_inject.py
"""
from __future__ import annotations

import json
from pathlib import Path

import refresh as R

HERE = Path(__file__).resolve().parent
METRICS = HERE / "metrics.json"
BACKTEST = HERE / "backtest.json"


def _load(p: Path) -> dict:
    if not p.exists():
        return {"ok": False, "reason": f"{p.name} 不存在（未运行）"}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "reason": f"解析失败：{type(e).__name__}"}


def main() -> int:
    d = R.load_dashboard()
    m = _load(METRICS)
    bt = _load(BACKTEST)
    # 契约修正：quant_metrics.py 的 ok 标记在【各模块内部】，顶层并没有 ok 字段。
    # 早期版本按 m.get("ok") 取值，导致三个模块全被判成「未运行」、页面仍显示演示值，
    # 而 statusLabel 却写着「已接入」——属于冒充已完成。改为逐模块独立判断：
    # 任一模块失败都如实降级，既不连坐清空其他模块，也不把未算出的说成已算。
    m1 = m["m1"] if isinstance(m.get("m1"), dict) and m["m1"].get("ok") else {}
    m3 = m["m3"] if isinstance(m.get("m3"), dict) and m["m3"].get("ok") else {}
    m5 = m["m5"] if isinstance(m.get("m5"), dict) and m["m5"].get("ok") else {}

    cov = m.get("coverage", {})
    cov_txt = (f"{cov.get('nStocks', 0)} 只股票 / {cov.get('nDays', 0)} 个交易日"
               f"（{cov.get('from', '—')} ~ {cov.get('to', '—')}）")

    # ---- 1) M1 真值写入 cycle（明确标注来源，覆盖旧的演示 22 分） ----
    if m1.get("ok"):
        d["cycle"]["score"] = m1["cycle_score"]
        d["cycle"]["position"] = m1["positionCapPct"]
        d["cycle"]["action"] = m1["action"]
        d["cycle"]["state"] = "连续分位（无离散标签）"
        d["cycle"]["headline"] = (
            f"M1 实测：cycle_score = {m1['cycle_score']}（{m1['window']} 日滚动分位），"
            f"仓位上限 {m1['positionCapPct']}%，闸门"
            f"{'允许' if m1['gateAllowed'] else '禁止'}开新仓。{m1['declare']}。")
        d["cycle"]["note"] = ("cycle_score 由 quant_metrics.m1_cycle 从落库日线自算的宽度指标"
                              "（涨停家数/晋级率/溢价/红盘率/炸板率/跌停家数/梯队）"
                              "按 T 日及之前的滚动分位加权得到；数据源为本机 SQLite，非演示值。"
                              + m1["declare"])
        # 仓位映射表改为连续映射说明
        d["cycle"]["positionMap"] = [
            {"s": "score < 25", "p": "0%", "c": "退潮/冰点，硬闸门禁开（B 组核心）"},
            {"s": "25–40", "p": "20%", "c": "轻仓试探，须过 M5 四项准入"},
            {"s": "40–60", "p": "50%", "c": "可参与，仍须过 M5 与一票否决"},
            {"s": "60–78", "p": "80%", "c": "情绪偏强"},
            {"s": "≥ 78", "p": "100%", "c": "上限，仍受单笔风险预算约束"},
        ]
    else:
        d["cycle"]["note"] = (d["cycle"].get("note", "") +
                              " ｜ M1 未运行或样本不足，当前 score/仓位仍为演示值，不得当作结论。")

    # ---- 2) quant 区块 ----
    d["quant"] = {
        "generatedAt": m.get("generatedAt"),
        "coverage": cov,
        "coverageText": cov_txt,
        "dataSource": "本机 SQLite（akshare 腾讯 stock_zh_a_hist_tx 不复权日线；东财源受 push2 限流已弃用；自算涨停/一字/炸板/连板）",
        "survivorship": "股票池为当前在市列表，不含退市股，历史结果存在幸存者偏差。",
        "m1": m1 or {"ok": False, "reason": "未运行"},
        "m3": m3 or {"ok": False, "reason": "未运行"},
        "m5": m5 or {"ok": False, "reason": "未运行"},
        "backtest": bt or {"ok": False, "reason": "未运行"},
        "breadthTail": m.get("breadthTail", []),
        "notImplemented": [
            ("概念成分映射与题材热度 2σ 突增检测", "题材/龙头已由涨停池真实聚合（行业方向 + 日环比 + 连板数），但未做概念成分映射；行业短名会拆散「华为昇腾」等概念"),
            ("M4 中军独立识别管线", "themes[].middle 仅用成交额最大成分股作代理；缺 MA20/60、成交额分位、分歧日超额、破位判定"),
            ("L2 竞价 9:20 / 首板潮 / 封单变化 / 盘中急杀 / 回封耗时", "免费日线不可得，需分钟或 L2 行情"),
            ("M0 全市场覆盖", f"当前 {cov_txt}；250 日全市场分位需持续增量落库，尚未完成"),
        ],
        "redLine": "T 日可观测 → 准入；T+1 才知（竞价/修复/回封）→ 只做实盘出场，绝不进历史信号筛选。",
    }

    # ---- 3) meta：真实状态 ----
    mod_ok = sum(bool(x.get("ok")) for x in (m1, m3, m5))
    bt_ok = bool(bt.get("ok"))
    d["meta"]["statusLabel"] = (
        f"本机量化 {mod_ok}/3 模块 + {'A/B/C/R 回测已接入' if bt_ok else '回测未运行'}"
        + ("（真实算出）" if mod_ok == 3 and bt_ok else "（未算出的部分页面如实标注）"))
    d["meta"]["dataSource"] = "akshare 腾讯不复权日线 · 本机 SQLite 自算（东财 push2 限流已弃用）"
    d["meta"]["note"] = (
        f"M1/M3/M5 已真实算出 {mod_ok}/3 个模块，A/B/C/R 回测{'已跑' if bt_ok else '未跑'}，"
        f"数据源为 {cov_txt} 的真实日线，详见「量化与回测」标签页；"
        "题材/龙头/连板梯队由当日涨停池真实聚合（focus.py）；中军独立管线、L2 竞价与次日计划仍为演示结构。"
        "所有回测为样本内历史模拟，不构成收益预期或投资建议。")
    d["meta"]["generatedAt"] = m.get("generatedAt") or d["meta"].get("generatedAt")

    # ---- 4) modules 状态：改为「已算」并写明覆盖范围 ----
    def setmod(mid, status, desc):
        for x in d["modules"]:
            if x["id"] == mid:
                x["s"], x["d"] = status, desc
                return
        d["modules"].append({"id": mid, "n": mid, "s": status, "d": desc})

    setmod("M0", "已算", f"不复权日线落库 + 按板块判涨停 + OHLC 硬判一字 + 去重 + 交易日历对齐｜覆盖 {cov_txt}（非全市场，含幸存者偏差）")
    setmod("M1", "已算" if m1.get("ok") else "未实现",
           (f"cycle_score {m1.get('cycle_score')}｜{m1['declare']}｜退潮禁开闸门已装" if m1.get("ok") else "样本不足，未算"))
    setmod("M3", "已算" if m3.get("ok") else "未实现",
           "drive_score / consensus_gap 为日线同时性代理，非因果；无概念成分映射" if m3.get("ok") else "未算")
    setmod("M5", "已算" if m5.get("ok") else "未实现",
           f"T 日四项打分 + 一票否决｜候选 {m5.get('nCandidates', 0)}，规则通过 {m5.get('nAllowed', 0)}（阈值未标定）" if m5.get("ok") else "未算")
    setmod("M6", "已算" if bt.get("ok") else "未实现",
           "A/B/C 对照回测 + R 随机对照已跑，修一字买不进/T+1/板块涨跌停价/全持仓净值；结论仅样本内" if bt.get("ok") else "未跑")
    setmod("M2", "部分实现",
           "题材由涨停池「所属行业」真实聚合：涨停家数/最高板/合计封单/日环比趋势；未做概念成分映射与 2σ 突增检测")
    setmod("M4", "部分实现",
           "themes[].middle 用成交额最大成分股作中军代理；缺 MA20/60、成交额分位、分歧日超额、破位判定")

    # ---- 5) caveats 增补 ----
    d["caveats"] = [
        "本页市场宽度与 M1/M3/M5/回测数值来自本机落库的真实不复权日线；题材、龙头、连板梯队由当日东财涨停池按「所属行业 + 连板数」真实聚合（行业方向，非概念成分映射），随每次刷新与 CI 日更；"
        "次日计划观察池、分歧打分独立管线、中军独立识别、L2 竞价仍为演示结构，未从数据自动生成。",
        f"数据覆盖 {cov_txt}，**不是全市场、不是 250 日完整历史**；股票池为当前在市列表，存在幸存者偏差。",
        "M5 阈值 70/100、M1 闸门 25 分、C 组前 20% 均为未标定初值，零统计显著性检验。",
        "A/B/C 回测为样本内历史模拟，已计滑点/佣金/印花税，不含退市股；另设 R 等交易数随机对照组，用于区分「选股有效」与「只是少交易」。过往表现不预示未来收益。",
        "T+1 信息（竞价、修复、回封）只用于实盘出场，绝不进历史入场筛选——未来函数红线。",
        "免费源无 L2/分钟数据：9:20 竞价委托、首板潮速度、封单变化、盘中急杀、回封耗时均不可得。",
        "以上为工具与方法论交付，不构成投资建议。连板博弈属高风险策略，仓位与止损纪律优先于「认出龙头」。",
    ]

    R.save_dashboard(d)
    print("data.js 已注入真实量化结果")
    print(f"  M1 cycle_score={m1.get('cycle_score')} 仓位={m1.get('positionCapPct')}% 闸门={'允许' if m1.get('gateAllowed') else '禁止'}")
    print(f"  M3 角色 {len(m3.get('roles', []))} 个｜M5 候选 {m5.get('nCandidates', 0)} 通过 {m5.get('nAllowed', 0)}")
    print(f"  回测：{[(k, v.get('totalReturn'), v.get('maxDrawdown')) for k, v in (bt.get('results') or {}).items()]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
