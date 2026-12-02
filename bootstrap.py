#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
bootstrap.py — 本地电脑环境体检（跨平台，纯标准库 + 可选依赖）

用法：
  python bootstrap.py              # 体检：Python / 依赖 / 文件 / data.js / 东财接口
  python bootstrap.py --install    # 体检并自动 pip 安装缺失依赖
  python bootstrap.py --skip-net   # 跳过联网检查（离线时用）

它不会修改 data.js，不会抓全量数据，只回答一个问题：
「这台电脑能不能把这套系统跑起来。」
"""
from __future__ import annotations

import argparse
import importlib
import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent

try:
    from zoneinfo import ZoneInfo
    TZ_CN = ZoneInfo("Asia/Shanghai")
except Exception:                                     # noqa: BLE001
    TZ_CN = timezone(timedelta(hours=8))

REQUIRED_FILES = [
    "index.html", "data.js", "live.js", "refresh.py",
    "server.py", "fetch_daily.py", ".github/workflows/daily.yml",
    "HANDOFF.md", "CONVERSATION_SUMMARY.md",
]
NEED = {
    "akshare": "akshare",
    "pandas": "pandas",
    "requests": "requests",
}
OPTIONAL = {"playwright": "playwright（仅自动截图/页面验证需要）"}

OK, BAD, WARN = "  [OK]   ", "  [FAIL] ", "  [WARN] "
issues = []


def say(tag, msg):
    print(tag + msg)


def check_python():
    v = sys.version_info
    print("\n--- 1. Python ---")
    if v >= (3, 9):
        say(OK, f"Python {v.major}.{v.minor}.{v.micro}（≥3.9 通过）")
    else:
        say(BAD, f"Python {v.major}.{v.minor} 过旧，建议 3.11")
        issues.append("升级 Python 到 3.11")


def check_deps(do_install: bool):
    print("\n--- 2. 依赖 ---")
    missing = []
    for mod, pkg in NEED.items():
        try:
            m = importlib.import_module(mod)
            say(OK, f"{mod} {getattr(m, '__version__', '(版本未知)')}")
        except ImportError:
            say(BAD, f"{mod} 未安装")
            missing.append(pkg)
    for mod, label in OPTIONAL.items():
        try:
            importlib.import_module(mod)
            say(OK, f"{label} 已安装")
        except ImportError:
            say(WARN, f"{label} 未安装（可选）")

    if missing and do_install:
        print(f"\n  正在安装：pip install {' '.join(missing)}")
        try:
            subprocess.check_call([sys.executable, "-m", "pip", "install", "-q"] + missing)
            say(OK, "安装完成，请重新运行 python bootstrap.py 确认")
        except subprocess.CalledProcessError as e:
            say(BAD, f"安装失败：{e}")
            issues.append("手动执行 pip install " + " ".join(missing))
    elif missing:
        issues.append("安装依赖：pip install " + " ".join(missing))
    return missing


def check_files():
    print("\n--- 3. 文件完整性 ---")
    for f in REQUIRED_FILES:
        p = HERE / f
        say(OK if p.exists() else BAD, f"{f}" + ("" if p.exists() else "  ← 缺失"))
        if not p.exists():
            issues.append(f"缺少文件 {f}（请重新解压完整交接包）")


def check_data_js():
    print("\n--- 4. data.js ---")
    p = HERE / "data.js"
    if not p.exists():
        say(BAD, "data.js 不存在")
        return
    try:
        obj = p.read_text(encoding="utf-8").split("window.DASH_DATA =", 1)[1].strip().rstrip().rstrip(";")
        d = json.loads(obj)
        keys = ["meta", "cycle", "themes", "roles", "divergence", "checklist", "decisionPlan"]
        absent = [k for k in keys if k not in d]
        say(OK if not absent else BAD,
            f"JSON 可解析，字段 {len(d)} 个" + (f"，缺少 {absent}" if absent else ""))
        if absent:
            issues.append("data.js 字段不全")
        m = d.get("meta", {})
        say(WARN if not m.get("verified") else OK,
            f"数据状态：{m.get('statusLabel', '未知')}｜verified={m.get('verified')}｜asOf={m.get('asOf')}")
        if not m.get("verified"):
            print("         ↑ 当前是演示快照，数值未经数据源核实，不得用于实盘。")
        dp = d.get("decisionPlan", {})
        say(OK, f"次日计划：观察池 {len(dp.get('watchlist', []))} 只｜闸门允许={dp.get('gate', {}).get('allowed')}")
    except Exception as e:                            # noqa: BLE001
        say(BAD, f"data.js 解析失败：{type(e).__name__}: {e}")
        issues.append("data.js 格式损坏")


def recent_trading_day() -> str:
    d = datetime.now(TZ_CN)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d.strftime("%Y%m%d")


def check_network():
    print("\n--- 5. 东方财富接口连通性（关键） ---")
    try:
        import akshare as ak
    except ImportError:
        say(WARN, "akshare 未装，跳过网络检查")
        return
    date = recent_trading_day()
    print(f"  测试日期 {date}（最近工作日；节假日会返回空，属正常）")
    try:
        df = ak.stock_zt_pool_em(date=date)
        n = len(df) if df is not None else 0
        say(OK, f"涨停池可访问，返回 {n} 行")
        if n == 0:
            say(WARN, "返回 0 行：可能是节假日休市，或 15:35 前数据未更新；晚点再试")
        else:
            print("         下一步：python refresh.py --live --date " + date)
    except Exception as e:                            # noqa: BLE001
        msg = str(e)
        say(BAD, f"{type(e).__name__}: {msg[:180]}")
        print("\n  诊断：")
        print("    · SSL / Connection refused → 本机网络或公司防火墙拦截了 eastmoney.com")
        print("    · 403 / 验证码 / RemoteDisconnected → 东财反爬限流，隔几分钟再试、别高频请求")
        print("    · 若本机家宽也不通，考虑换网络或用 GitHub Actions（不同出口 IP）")
        issues.append("东财接口不通：整套系统的数据源命门，必须先解决")


def next_steps():
    print("\n" + "=" * 66)
    if issues:
        print("体检发现待处理项：")
        for i, x in enumerate(issues, 1):
            print(f"  {i}. {x}")
    else:
        print("✅ 体检全部通过，可以开始干活。")
    print("=" * 66)
    print("\n本机常用命令：")
    print("  python refresh.py --check                     # 只测接口")
    print("  python refresh.py --live --date YYYYMMDD     # 抓一天并重写 data.js")
    print("  python server.py --mock --interval 3         # 验证自动刷新链路（模拟数据）")
    print("  python server.py --interval 60               # 正式盘中轮询，开 http://127.0.0.1:8765")
    print("  python fetch_daily.py --check-only           # 模拟 CI 模式")
    print("\n部署到 GitHub Pages：见 HANDOFF.md 第 4 节（记得开 Read and write permissions）")
    print("给本地 AI 的上下文：CONVERSATION_SUMMARY.md\n")


def main():
    ap = argparse.ArgumentParser(description="本地环境体检")
    ap.add_argument("--install", action="store_true", help="自动安装缺失依赖")
    ap.add_argument("--skip-net", action="store_true", help="跳过联网检查")
    a = ap.parse_args()

    print("=" * 66)
    print(" A 股情绪看板 · 本地环境体检")
    print(f" 目录：{HERE}")
    print(f" 时间：{datetime.now(TZ_CN):%Y-%m-%d %H:%M:%S}（北京时间）")
    print("=" * 66)

    check_python()
    check_deps(a.install)
    check_files()
    check_data_js()
    if not a.skip_net:
        check_network()
    else:
        print("\n--- 5. 东方财富接口连通性 ---\n  [SKIP] 已按 --skip-net 跳过")
    next_steps()
    return 1 if issues else 0


if __name__ == "__main__":
    sys.exit(main())
