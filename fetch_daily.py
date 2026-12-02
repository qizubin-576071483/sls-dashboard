#!/usr/bin/env python3.11
# -*- coding: utf-8 -*-
"""
fetch_daily.py — GitHub Actions 每日抓取入口（CI 专用，本地也能跑）

与 refresh.py 的区别：
  1. 自动判断周末/非交易日，跳过时 exit 0（不让 workflow 变红）
  2. 对结果做合理性校验，脏数据一律拒绝写入（exit 1）
  3. 写入 meta.updateMode='github-daily'，前端据此显示「每日更新」而不是「离线」
  4. 重算池数据能直接给出的字段 + 题材/龙头/连板梯队（focus.py 真实聚合）；
     分歧打分、中军独立管线、L2、次日计划、回测仍标注未实现

用法：
  python fetch_daily.py                 # 抓今天（北京时间）
  python fetch_daily.py --date 20261202
  python fetch_daily.py --force         # 周末也跑（调试用）
  python fetch_daily.py --check-only    # 只测接口连通性，不写文件

退出码：0 = 成功或按规则跳过；1 = 真失败（不应提交）
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import refresh as R  # noqa: E402

try:
    from zoneinfo import ZoneInfo
    TZ_CN = ZoneInfo("Asia/Shanghai")
except Exception:                                     # noqa: BLE001
    TZ_CN = timezone(timedelta(hours=8))


# ---------------------------------------------------------------- 日期
def now_cn() -> datetime:
    return datetime.now(TZ_CN)


def is_weekend(date_str: str) -> bool:
    return datetime.strptime(date_str, "%Y%m%d").weekday() >= 5


# ---------------------------------------------------------------- 校验
# 这些阈值的用途是「拦住脏数据」，不是判断行情好坏。
SANITY = {
    "n_zt_min": 1, "n_zt_max": 600,
    "n_dt_max": 600,
    "max_board_min": 1, "max_board_max": 30,
}


def sanity_check(m: dict) -> list[str]:
    """返回问题列表；空列表表示通过。"""
    errs = []
    n_zt = m.get("n_zt") or 0
    n_dt = m.get("n_dt") or 0

    if not (SANITY["n_zt_min"] <= n_zt <= SANITY["n_zt_max"]):
        errs.append(f"涨停家数 {n_zt} 超出合理区间 [{SANITY['n_zt_min']}, {SANITY['n_zt_max']}]")
    if n_dt > SANITY["n_dt_max"]:
        errs.append(f"跌停家数 {n_dt} 超出合理区间（疑似脏数据）")

    fr = m.get("fail_rate")
    if fr is not None and not (0.0 <= fr <= 1.0):
        errs.append(f"炸板率 {fr} 不在 [0,1]（疑似分母口径错误）")

    pr = m.get("promote_rate")
    if pr is not None and not (0.0 <= pr <= 1.0):
        errs.append(f"晋级率 {pr} 不在 [0,1]（疑似集合口径错误）")

    mb = m.get("max_board") or 0
    if not (SANITY["max_board_min"] <= mb <= SANITY["max_board_max"]):
        errs.append(f"最高连板 {mb} 超出合理区间")

    # 结构性校验：涨停数应 ≤ 原始行数（去重只能变少）
    if m.get("raw_zt_rows") and n_zt > m["raw_zt_rows"]:
        errs.append(f"去重后 {n_zt} > 去重前 {m['raw_zt_rows']}，去重逻辑有误")

    return errs


# ---------------------------------------------------------------- 主流程
def main() -> int:
    ap = argparse.ArgumentParser(description="每日情绪快照抓取（CI）")
    ap.add_argument("--date", default=None, help="交易日 YYYYMMDD，默认北京时间今天")
    ap.add_argument("--force", action="store_true", help="周末也执行")
    ap.add_argument("--check-only", action="store_true", help="只测连通性，不写文件")
    a = ap.parse_args()

    date = a.date or now_cn().strftime("%Y%m%d")
    print(f"[i] 目标交易日 {date}｜北京时间 {now_cn():%Y-%m-%d %H:%M:%S}")

    if is_weekend(date) and not a.force:
        print(f"[skip] {date} 是周末，A 股休市。不抓取、不写文件。")
        return 0

    # 兜底轮次保护：今天已经成功更新过就不再重复抓（避免第二次 cron 白跑、徒增被封风险）
    # 显式指定 --date 时不跳过，方便补历史数据
    if a.date is None and not a.check_only:
        try:
            cur = R.load_dashboard()["meta"]
            if cur.get("asOf", "").replace("-", "") == date and cur.get("updateMode") == "github-daily":
                print(f"[skip] data.js 已是 {date} 的 GitHub Actions 快照，本轮不重复抓取。")
                return 0
        except Exception as e:                        # noqa: BLE001
            print(f"[warn] 读取现有快照失败（继续抓取）：{type(e).__name__}: {str(e)[:120]}")

    # 1) 抓取
    try:
        pools = R.fetch_pools(date)
    except Exception as e:                            # noqa: BLE001
        print("\n" + "=" * 64)
        print("[FAIL] 数据拉取失败，data.js 保持原样（未覆盖、未伪造）")
        print("=" * 64)
        print(f"{type(e).__name__}: {str(e)[:300]}")
        print("\n诊断要点：")
        print("  · GitHub Actions 的出口 IP 可能被东财限流/封禁（2025 年起反爬加强）")
        print("  · 也可能是当天数据尚未更新（15:35 前）或非交易日")
        print("  · 本地网络正常而 CI 失败 → 优先考虑「本地跑 + 推送」或换出口 IP")
        print("  · 若报 403 / 验证码 / RemoteDisconnected → 基本可判定为 IP 被拦")
        return 1

    # 2) 重算 + 校验
    m = R.compute(pools)

    if (m.get("n_zt") or 0) == 0:
        print(f"[skip] {date} 涨停池为空：极可能是节假日休市，或数据尚未更新。")
        print("       按约定不写入，避免把空数据覆盖成「今天 0 家涨停」。")
        return 0

    errs = sanity_check(m)
    if errs:
        print("\n" + "=" * 64)
        print("[FAIL] 数据合理性校验未通过，拒绝写入（防止脏数据上线）")
        print("=" * 64)
        for e in errs:
            print("  · " + e)
        print(f"\n原始指标：{json.dumps({k: v for k, v in m.items() if k != 'ladder'}, ensure_ascii=False)}")
        return 1

    fr_txt = "—" if m["fail_rate"] is None else f"{m['fail_rate']:.1%}"
    pr_txt = "—" if m["promote_rate"] is None else f"{m['promote_rate']:.2%}"
    print(f"\n[OK] 涨停 {m['n_zt']}（原始 {m['raw_zt_rows']} 行）｜跌停 {m['n_dt']}｜炸板 {m['n_zb']}"
          f"｜炸板率 {fr_txt}｜晋级率 {pr_txt}｜最高板 {m['max_board']}")
    if m.get("focusOk") and m["themes"] and m["roles"]:
        t0, r0 = m["themes"][0], m["roles"][0]
        print(f"[OK] 题材 {len(m['themes'])} 个方向｜最热「{t0['name']}」{t0['zt']} 家 {t0['trend']}"
              f"｜龙头 {len(m['roles'])} 只｜空间龙 {r0['name']} {r0['boards']}（{r0['verdict']}）")
    else:
        print(f"[warn] 题材/龙头未生成：{m.get('focusReason') or '未知原因'}")

    if a.check_only:
        print("\n[OK] --check-only：接口连通，未写文件。")
        return 0

    # 3) 合并写入
    d = R.load_dashboard()
    d = R.merge(d, m, date)

    # CI 特有条目
    # 关键：本机算好的 quant 区块（M1/M3/M5/A-B-C-R）随 data.js 一起提交，
    # CI 只更新「当日四池宽度指标 + 题材/龙头」，绝不覆盖或否认量化结果。
    has_quant = isinstance(d.get("quant"), dict) and d["quant"].get("m1", {}).get("ok")
    quant_asof = (d.get("quant", {}).get("generatedAt") or "未知") if has_quant else None

    d["meta"]["updateMode"] = "github-daily"
    d["meta"]["verified"] = True
    d["meta"]["asOf"] = f"{date[:4]}-{date[4:6]}-{date[6:]}"
    d["meta"]["generatedAt"] = now_cn().strftime("%Y-%m-%d %H:%M")
    focus_ok = bool(m.get("focusOk"))
    if has_quant:
        d["meta"]["statusLabel"] = "GitHub 日更 + 题材/龙头 + 本机量化已接入"
        d["meta"]["dataSource"] = "四池/题材/龙头：GitHub Actions 东财涨停池 / 情绪周期：本机 SQLite 日线 M1"
        d["meta"]["note"] = (
            f"{date} 的涨停/跌停/炸板/晋级率由 GitHub Actions 收盘后重算；"
            + ("题材、龙头、连板梯队已由涨停池按所属行业与连板数真实聚合，每日随 CI 更新；"
               if focus_ok else "题材/龙头本轮未生成，保留上一次结果；")
            + f"M1/M3/M5 与 A/B/C/R 回测来自本机 {quant_asof} 的量化计算（见「量化与回测」页），"
            "CI 不重算也不覆盖，其 asOf 可能早于当日。"
            "口径边界：题材是行业方向、非概念成分映射；L2 竞价、中军独立管线、分歧打分与次日计划仍未实现，保留演示标注。"
        )
    else:
        d["meta"]["statusLabel"] = "GitHub Actions · 每日重算（含题材/龙头）"
        d["meta"]["dataSource"] = "akshare 东财池 · GitHub Actions 每日抓取"
        d["meta"]["note"] = (
            f"{date} 的涨停/跌停/炸板/昨日涨停池由 GitHub Actions 每日收盘后重算；"
            + ("题材、龙头、连板梯队已由涨停池真实聚合；" if focus_ok else "题材/龙头本轮未生成；")
            + "分歧打分、中军独立管线、L2、次日计划、回测仍为演示结构。"
        )

    # 来源统一由 meta.dataSource / meta.note 标注；不再逐条改写 metrics[].note，
    # 避免每日刷新叠加前缀（refresh.merge 已做清重）。

    # 次日计划：明确标注未自动生成（不伪造）
    if isinstance(d.get("decisionPlan"), dict):
        d["decisionPlan"]["autoGenerated"] = False
        d["decisionPlan"]["staleHint"] = (
            "观察池与条件表尚未自动生成，内容为人工编写样板；"
            "闸门与市场指标已由本次抓取重算。"
        )

    R.save_dashboard(d)
    print(f"\n[OK] data.js 已更新（{d['meta']['generatedAt']}）")
    R.report_not_implemented()
    return 0


if __name__ == "__main__":
    sys.exit(main())
