#!/usr/bin/env python3.11
# -*- coding: utf-8 -*-
"""
server.py — 看板本地服务：后台定时刷新 + 前端自动更新

分层说明（不夸大）：
  · 能做到：页面打开自动取最新快照、盘中定时轮询（默认 60s）、失败自动降级
  · 做不到：逐笔/竞价/封单变化的真实时（需 L2 付费行情）
  · 也不重算：M1 情绪周期（本机 SQLite 上次结果）、A/B/C/R 回测
  · 本服务只在内存中维护快照，不写 data.js、不推 GitHub；
    远端日更由 GitHub Actions 每交易日 15:35 负责，两者互不覆盖。
  · 2026-12-02 实测：本机与 GitHub Actions 出口均可连通东财四池；
    旧说明「沙箱 SSL 拦截 eastmoney.com」已失效。--mock 仍可验证刷新链路。

用法：
  python server.py --mock --interval 3     # 模拟数据，验证自动刷新链路（本地实测可用）
  python server.py --interval 60           # 真实模式，本机需能访问东财，建议 15:30 后行情稳定
  python server.py --interval 60 --port 8765 --host 127.0.0.1
  python server.py --interval 60 --date 20261202

访问： http://127.0.0.1:8765

接口：
  GET /api/snapshot   当前快照 + 服务状态
  GET /api/health     健康检查
  GET /api/refresh    立即触发一次刷新（同步，可能耗时数秒）
"""
from __future__ import annotations

import argparse
import copy
import json
import sys
import threading
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))


def now_str() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


class Hub:
    """后台数据中枢：定时拉取、缓存、失败保留上次成功快照。"""

    def __init__(self, mode: str, interval: int, date: str):
        self.mode = mode
        self.interval = max(interval, 1)
        self.date = date
        self.lock = threading.Lock()
        self.template = self._load_template()
        self.data = copy.deepcopy(self.template)
        self.state = {
            "lastSuccess": None,
            "lastError": None,
            "stale": mode != "mock",   # live 模式启动后首次刷新成功才置 False
            "refreshCount": 0,
            "nextAt": time.time() + self.interval,
            "source": "MOCK 模拟数据" if mode == "mock" else "akshare 东财池",
            "mode": mode,
        }
        if mode == "mock":
            self._stamp_mock(self.data)

    @staticmethod
    def _load_template() -> dict:
        from refresh import load_dashboard
        return load_dashboard()

    # ---------------------------------------------------------- 刷新
    def refresh(self) -> None:
        with self.lock:
            try:
                d = self._mock_tick() if self.mode == "mock" else self._live_tick()
                self.data = d
                self.state["lastSuccess"] = now_str()
                self.state["lastError"] = None
                self.state["stale"] = False
                self.state["refreshCount"] += 1
                print(f"[{now_str()}] 刷新成功 count={self.state['refreshCount']} mode={self.mode}", flush=True)
            except Exception as e:                              # noqa: BLE001
                # 关键：失败时【保留上次成功的 data】，只标记 stale，绝不伪造
                self.state["stale"] = True
                self.state["lastError"] = f"{type(e).__name__}: {str(e)[:180]}"
                print(f"[{now_str()}] 刷新失败，保留上次快照：{self.state['lastError']}", flush=True)
            self.state["nextAt"] = time.time() + self.interval

    def _live_tick(self) -> dict:
        from refresh import fetch_pools, compute, merge
        pools = fetch_pools(self.date)
        m = compute(pools)
        if m["n_zt"] == 0 and m["n_zb"] == 0 and m["n_dt"] == 0:
            raise RuntimeError("接口返回空数据（非交易日 / 尚未收盘 / 池未更新），保留上次快照")
        d = copy.deepcopy(self.template)
        merge(d, m, self.date)
        d["meta"]["verified"] = True
        d["meta"]["live"] = True
        d["meta"]["mock"] = False
        d["meta"]["generatedAt"] = now_str()
        d["meta"]["note"] = (d["meta"].get("note") or "") + (
            f" 【本地实时】{self.date} 四池宽度与题材/龙头由本机盘中轮询重算；"
            "M1 情绪周期与 A/B/C/R 回测为本机 SQLite 上次量化结果，不随盘中刷新；"
            "本服务仅在内存维护快照，不写 data.js、不推 GitHub。"
        )
        return d

    def _stamp_mock(self, d: dict) -> None:
        d["meta"]["mock"] = True
        d["meta"]["live"] = False
        d["meta"]["verified"] = False
        d["meta"]["statusLabel"] = "MOCK 模拟数据 · 仅验证刷新链路"
        d["meta"]["dataSource"] = "MOCK（非行情数据）"
        d["meta"]["generatedAt"] = now_str()

    def _mock_tick(self) -> dict:
        """模拟一次行情变化，用于验证前端自动刷新是否真的生效。"""
        import random
        d = copy.deepcopy(self.data)
        self._stamp_mock(d)
        c = d["cycle"]
        c["score"] = max(5, min(95, c["score"] + random.choice([-4, -2, 0, 2, 3, 5])))
        for m in c["metrics"]:
            if m["k"] == "涨停家数（去重）":
                v = max(20, int(m["v"]) + random.choice([-3, -1, 1, 2, 4]))
                m["v"] = str(v)
                m["raw"] = f"MOCK 第 {self.state['refreshCount'] + 1} 次刷新，原始 {v + 15} 行"
            elif m["k"] == "炸板率":
                m["v"] = f"{max(10, min(70, float(m['v']) + random.choice([-2, -1, 1, 2]))):.1f}"
        return d

    # ---------------------------------------------------------- 对外
    def snapshot(self) -> dict:
        with self.lock:
            return {
                "ok": True,
                "serverTime": now_str(),
                "lastSuccess": self.state["lastSuccess"],
                "lastError": self.state["lastError"],
                "stale": self.state["stale"],
                "refreshCount": self.state["refreshCount"],
                "interval": self.interval,
                "nextAt": self.state["nextAt"],
                "source": self.state["source"],
                "mode": self.state["mode"],
                "data": copy.deepcopy(self.data),
            }

    def health(self) -> dict:
        with self.lock:
            return {"ok": True, "mode": self.mode, "stale": self.state["stale"],
                    "refreshCount": self.state["refreshCount"], "serverTime": now_str()}


class Handler(SimpleHTTPRequestHandler):
    hub: Hub = None  # type: ignore

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(HERE), **kwargs)

    def do_GET(self) -> None:                                # noqa: N802
        path = self.path.split("?", 1)[0]
        if path == "/api/snapshot":
            return self._json(self.hub.snapshot())
        if path == "/api/health":
            return self._json(self.hub.health())
        if path == "/api/refresh":
            self.hub.refresh()
            return self._json(self.hub.snapshot())
        if path == "/":
            self.path = "/index.html"
        return super().do_GET()

    def _json(self, obj: dict) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass  # 客户端提前关闭连接（如刷新页面），无需打堆栈

    def log_message(self, fmt: str, *args) -> None:           # noqa: D102
        pass  # 静音静态资源日志，只保留 Hub 的刷新日志


def main() -> int:
    ap = argparse.ArgumentParser(description="情绪看板本地服务")
    ap.add_argument("--mock", action="store_true", help="模拟数据模式，用于验证自动刷新链路")
    ap.add_argument("--interval", type=int, default=60, help="后台刷新间隔（秒），建议 >=60 避免被限流")
    ap.add_argument("--date", default=time.strftime("%Y%m%d"), help="交易日 YYYYMMDD")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--host", default="127.0.0.1")
    a = ap.parse_args()

    hub = Hub("mock" if a.mock else "live", a.interval, a.date)
    Handler.hub = hub

    print("=" * 66)
    print(f"  情绪看板本地服务  mode={hub.mode}  interval={hub.interval}s  date={a.date}")
    print(f"  打开  http://{a.host}:{a.port}")
    print("=" * 66)
    if hub.mode == "live":
        print("  提示：真实模式需要本机可访问 eastmoney.com。连接失败会标记 stale")
        print("        并保留上次快照，不会用估算值填充。")
        if a.interval < 30:
            print("  ⚠️  间隔 <30s 可能被数据源限流/封 IP，建议 60s 以上。")
    else:
        print("  ⚠️  MOCK 模式：数值是模拟的，仅用于验证「页面会自动更新」这件事。")

    # 首次刷新放到后台线程，避免真实模式重试拖慢「页面能打开」的时间
    def loop():
        hub.refresh()                    # live 失败会正确标记 stale，不阻塞服务
        while True:
            time.sleep(hub.interval)
            hub.refresh()

    threading.Thread(target=loop, daemon=True).start()
    srv = ThreadingHTTPServer((a.host, a.port), Handler)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止。")
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
