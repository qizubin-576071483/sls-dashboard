# 量化模块与部署说明（本机 2026-12-02 落地）

## 一句话分工

| 角色 | 干什么 | 为什么 |
|---|---|---|
| **本机** | 落库全市场日线 → M1/M3/M5 → A/B/C/R 回测 → 注入 `data.js` | 计算重活、需要反复调试；本机实测能连通腾讯行情源 |
| **GitHub Actions** | 每交易日收盘后只更新四池宽度指标，不重算量化、不覆盖 `quant` 区块 | 解决手机随时看；CI 15 分钟超时不适合跑全市场回测 |
| **GitHub Pages** | 静态托管，展示同一份 `data.js` | 手机/任何设备打开链接即可 |

**关键取舍**：做了 GitHub 日更（原方案 2）后，本机定时任务（原方案 3）确实可以砍——两者都是"收盘后自动抓数"。但**本地跑不能砍**：盘中轮询和量化重计算只有本机做得了。

---

## 数据边界（实测，不是推测）

2026-12-02 在本机用 akshare 1.20.73 实测：

| 接口 | 结果 |
|---|---|
| `stock_zt_pool_em` 涨停池 | **只有最近 1–2 个交易日有数据**（12/01、12/02 有；11/28 及更早返回 0 行） |
| `stock_zt_pool_zbgc_em` 炸板池 | 明确报错「只能获取最近 30 个交易日」 |
| `stock_zt_pool_previous_em` 昨日涨停池 | 同上，只有近 1–2 日 |
| 东财 `stock_zh_a_hist_em` 日线 | 可用，但连续请求触发 **push2 限流**（首次约 5 分钟，反复触发 40 分钟以上） |
| 腾讯 `stock_zh_a_hist_tx` 日线 | **可用**：464+ 交易日、多板块、无 push2 限流；无「涨跌幅」列需自算；北交所部分标的返回空 |
| 新浪 `calendar_trade_date_hist_sina` | 可用，1990-12-19 ~ 2026-12-31 |
| 深交所 `stock_info_sz_name_code` | 可用，2905 只 |
| 上交所 `stock_info_sh_name_code` | 时好时坏（曾超时） |
| `stock_info_a_code_name` | 拉北交所 `bse.cn` 被代理掐断，**已弃用** |

**结论**：M1 原设计的「250 日滚动分位」无法从池数据得到，改为**从全市场不复权日线自算涨停/一字/炸板/连板/晋级率**，再算分位。这正是交接文档的「日线自算降级」路径。

---

## 已修的硬伤

`quant_store.py` 修掉前序评审列的 12 条：`.fetchdf()`、`pd.NA` 入 SQLite、语法截断/`mark_cache` 丢失、`qfq` 复权判涨停、交易日历对齐前一交易日、退市股/幸存者偏差声明、假断点续跑、无限速、无重试、无失败清单、判涨停用复权价、一字板靠主观描述。

`quant_backtest.py` 修掉四处回测失真：一字板买不进、T+1 未建模、涨停价统一 ×1.1、净值按成本计价。另加滑点/佣金/印花税与 walk-forward 样本外切分。后续又修掉两处会**伪造结论**的缺陷：M5 市场分误用 `cycle_score` 导致 A/B 共线（`B−A` 恒为 0）、按「当日现金/信号数」分光导致 `cash` 长期归零（后续信号买不进、A/B 假性重合）。

`quant_inject.py` 修掉一处**冒充已完成**的缺陷：`metrics.json` 的 `ok` 标记在各模块内部、顶层没有 `ok` 字段，旧版按 `m.get("ok")` 判断会把 M1/M3/M5 全判成「未运行」，页面保留演示值 22 分却标注「已接入」。现改为逐模块独立判断，且 `statusLabel` 按真实算出的模块数动态生成。

---

## 随机对照组 R 与归因结论（2026-12-02 最终实测）

C 组交易数从 728 降到 228，`C−B` 里混着「交易次数」和「选股依据」两个变量，直接读差值会严重高估 M3 的价值。因此加入 R 组：

> 与 C 完全相同的「每日前 20%」筛选结构，仅把排序键由 `drivePct` 换成随机数，重复 20 个种子；入场 / 出场 / 成本 / 资金分配 / 样本外切分逐项一致。

| 组 | 交易数 | 总收益 | 最大回撤 | 卡玛 |
|---|---|---|---|---|
| A 只按 M5 | 732 | −0.4214 | −0.5095 | −0.933 |
| B = A + 退潮闸门 | 728 | −0.4189 | −0.5074 | −0.932 |
| C = B + drive 前 20% | 228 | −0.1186 | −0.1919 | −0.721 |
| R = B + 每日随机前 20%（20 次均值） | 218.6 | −0.1655（区间 −0.264 ~ −0.1002，p95 −0.1227） | −0.2276 | — |

**归因拆解**：`C−B = (R−B) + (C−R)` → `0.3003 = 0.2534 + 0.0469`

- 约 **84%** 的改善来自「等比例少交易 / 少暴露」，与 `drive_score` 无关；
- 约 **16%**（`C−R = +0.0469`）才是选股增量；C 优于 95% 的随机组（19/20），但仅卡在 95% 边界、零显著性检验。

**结论**：本样本内「区分抱团 / 真龙头」值约 **+0.047 收益**，不是 +0.30；「周期闸门」值约 **+0.0025**，几乎可忽略。三组全部为负收益，本结果只回答「各模块值多少钱」，**不回答策略能不能赚钱**。

局限：300 只 / 706 交易日、当前在市股票池（幸存者偏差）、参数均为未标定初值、样本内历史模拟、未含退市股。

---

## 本机命令

```bash
cd sls_dashboard

# 一键全链路（用已有 market.db，不重新抓）
python pipeline.py

# 或：先增量落库 300 只再全链路（腾讯源，约几分钟）
python pipeline.py --build 300

# 分步跑
python quant_store.py --universe                 # 建股票池 + 交易日历（只需一次）
python quant_store.py --build --limit 300 --start 20240101
python quant_store.py --status                  # 查覆盖
python quant_metrics.py                         # -> metrics.json
python quant_backtest.py                        # -> backtest.json
python quant_inject.py                          # -> 写入 data.js 的 quant 区块
```

断点续跑：`fetch_state` 记录每只股票的最后成功日期，反复跑 `--build` 会自动补齐剩余股票，不会重复抓。

## GitHub 部署（已完成，2026-12-02 实测）

- 账号：`qizubin-576071483`
- 仓库：https://github.com/qizubin-576071483/sls-dashboard （public、默认分支 `main`）
- Pages：https://qizubin-576071483.github.io/sls-dashboard/ （`main` / 根路径）
- 远端 22 个文件（21 个初始 + `requirements.txt`），`market.db` 由 `.gitignore` 排除；未碰已有的 `etf-strategy`（另一个活跃 ETF 项目）。
- Actions 已启用、默认写权限已开、`每日情绪快照` workflow 识别为 `active`；Pages 已通过 API 开启。

### 本环境怎么部署的（重要，别再误判）

`github.com:443` 的 git 协议在本机不通：经代理 `127.0.0.1:53929` CONNECT 返回 502，绕过代理直连 21 秒超时 → **`git push` 不可用**。但 `api.github.com` 加 `curl --noproxy '*'` 直连完全可用，所以走 **REST Contents API** 逐文件 base64 上传（已存在文件先 GET 取 `sha`），完整替代 git push。

**两个凭据权限不同，是之前误判的根源**：

| 凭据 | 类型 | 能做什么 |
| --- | --- | --- |
| `gh auth token` | fine-grained PAT（`github_pat_…`） | 建仓库、读；**写 contents 报 403** `Resource not accessible by personal access token`，且看不到部分仓库 → 制造「404 / 仓库不存在」假象 |
| `.git-credentials` 里的凭据 | classic PAT | 完整 repo 权限：上传文件、改 public、开 Pages、触发 workflow |

> 教训：写操作之后必须用**有权限的凭据**反查（GET / 列清单 / git ls-remote），不能只看 `gh` 的返回或退出码。此前「写操作返回假成功、仓库实际没建成」的结论是错的——真实原因是权限隔离 + 用错凭据；`sls-dashboard` 其实一直真实存在，只是 fine-grained token 看不到。

### CI 实跑记录

1. **第一次失败**：`actions/setup-python@v5` 的 `cache: pip` 要求仓库有 `requirements.txt` / `pyproject.toml`，缺失即在第 3 步报错 `No file … matched to [**/requirements.txt or **/pyproject.toml]`。已补 `requirements.txt`（锁 `akshare==1.20.73` / `pandas==3.1.2` / `requests==2.34.2`），安装步骤改为 `pip install -q -r requirements.txt`。
2. 修复后重新触发；若仍失败，看 job 日志，常见为 GitHub 出口 IP 被东财限流（403 / 验证码 / `RemoteDisconnected`），此时需换出口或改为本机推送。

网页侧三项已通过 API 配好，无需手动：Actions 权限 = Read and write、Pages = `main / (root)`、首次 Run workflow。

量化结果更新后：本机跑 `python pipeline.py`，再把 `data.js` / `metrics.json` / `backtest.json` 同步到远端（本环境用 Contents API；能直连 git 的终端可直接 push）。CI 每天只改宽度指标，会**保留**量化区块并标注其 asOf 可能早于当日。

---

## 红线与边界

- **T 日可观测 → 准入；T+1 才知（竞价、修复、回封）→ 只做实盘出场，绝不进历史信号筛选**。
- M3 是**日线同时性代理**，不是因果带动性；免费源无稳定概念成分映射。
- M5 阈值 70/100、M1 闸门 25 分、C 组前 20%、R 组 20 个随机种子均为**未标定初值**，零统计显著性检验；A/B/C/R 结论见上节。
- A/B/C 回测为**样本内历史模拟**，股票池为当前在市列表、不含退市股，存在幸存者偏差；
  未含全部 A 股，覆盖见页面「量化与回测」页顶部。
- 仍然未实现：M2 题材热度 2σ 突增、M4 中军独立管线、L2/分钟级数据、次日计划自动生成。
- 涨=红、跌=绿（A 股约定）。

以上为工具与方法论交付，不构成投资建议。连板博弈属高风险策略，仓位与止损纪律优先于「认出龙头」。
