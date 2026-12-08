# 商品量化工作台 · 系统架构与维护说明书

> 适用版本：QUANT Pro v6（零构建单页 + 三端口本地 FastAPI）
> 维护对象：六大业务模块、三套后端服务、本地缓存与收盘归档链路。
> 本文档只描述现状与修改红线，不改变任何金融计算口径。

---

## 1. 总览

### 1.1 服务与端口

| 服务 | 文件 | 端口 | 角色 |
| :--- | :--- | :--- | :--- |
| 期权曲面桥接 | `options_bridge.py` | `127.0.0.1:8765` | 同源托管前端；曲面/VIX/期限结构/仓单/交割配对/快照归档/投顾/飞书 |
| 资金流桥接 | `flow_bridge.py` | `127.0.0.1:8766` | 全市场 63 品种主力连续资金流、情绪指数、日度汇总 |
| 宏观桥接 | `macro_bridge.py` | `127.0.0.1:8767` | 美债利率、信用利差、美联储、美元、库存周期 |
| 启动脚本 | `start.bat` | — | 清理 8765/8766/8767 后依次启动；8765 前台运行 |
| 停止脚本 | `stop.bat` | — | 停止三个桥接服务 |

补充约束：

- 所有服务只监听 `127.0.0.1`，不对外暴露。
- `options_bridge.py` 挂载 `/css`、`/js`、`/data` 静态目录，并通过中间件强制 `Cache-Control: no-cache`，避免 `wr.js` / `snapshots.js` 被浏览器旧缓存锁死。
- 新增接口必须复用现有 8765/8766/8767 端口，禁止新增端口。
- 所有接口遵循“数据诚实原则”：无数据返回空值/状态说明，不得伪造仿真数据。

### 1.2 前端结构

- 入口：`index.html`
- 样式：`css/theme.css`（深浅色主题变量）
- 脚本加载顺序（`index.html` 底部）：

```text
js/core.js            → SymbolCatalog / QuantMath / ColorScales / ChartKit / 主题调色 / toast
js/surface3d.js       → Three.js 曲面与 DataEngine
js/module-flow.js     → 资金流向热力
js/module-macro.js    → 情绪 × 商品 VIX
js/module-global-macro.js → 全球宏观 × 库存
js/ts-core.js         → 期限结构数据层与编排
js/ts-curve.js        → 期限结构曲线
js/ts-wr.js           → 仓单与交割
js/ts-match.js         → 交割配对
js/module-maintenance.js → 右上角一键巡检 / 巡检日志面板
js/module-advisor.js  → 投顾机会扫描
js/app.js             → AppController 全局状态机与模块切换
```

- 所有模块挂载在 `window.QuantApp` 命名空间下，避免跨闭包引用。
- 模块切换唯一入口：`js/app.js` 的 `switchModule(mod)`，对应六个 `<main>` 容器：

| 模块 | 视图容器 | 顶部控制条 |
| :--- | :--- | :--- |
| 3D 波动率曲面 | `viewSurface` | `headerSurfaceControls` |
| 资金流向热力 | `viewFlow` | `headerFlowControls` |
| 情绪 × 商品 VIX | `viewMacro` | `headerMacroControls` |
| 全球宏观 × 库存 | `viewGlobalMacro` | `headerGlobalMacroControls` |
| 期限结构 × 仓单 | `viewTermStruct` | `headerTermStructControls` |
| 投顾机会扫描 | `viewAdvisor` | `headerAdvisorControls` |

---

## 2. 六大模块

### 2.1 3D 波动率曲面

**前端入口**

- `js/surface3d.js`：`DataEngine.sync()`、`Surface3D`（Three.js 场景、图层、相机、悬浮拾取）
- `js/app.js`：`AppController.syncSurface()`、`rebuildAllViews()`、`processExpiries()`
- `js/core.js`：`QuantMath.greeksB76()`、`fitSviSlice()`、`sviIv()`、`checkArbitrage()`；`Charts2D`

**后端路由（8765）**

| 方法 | 路径 | 用途 |
| :--- | :--- | :--- |
| GET | `/` | 同源返回 `index.html` |
| GET | `/health` | 服务状态、交易日、上一交易日、`prevCalendarGap` |
| GET | `/api/symbols` | 63 品种列表（`symbol/name/exchange/mult/style`） |
| GET | `/api/surface` | 完整曲面 JSON；支持 `symbol/nocache/timeMode/date` |
| GET | `/api/snapshots/list` | 曲面归档文件列表 |
| GET | `/api/snapshot/batch` | 手动触发全品种归档（后台） |
| GET | `/api/snapshot/batch/status` | 归档进度 |

**采集与调度**

- `options_bridge.py` 直连新浪期权/期货行情。
- `discover_sina_contracts()` 发现合约；`fetch_futures_maps_sina()` 拉期货价/持仓；`fetch_historical_vol()` 计算 HV10/HV20/HV60。
- `compute_local_iv_percentile()` 优先读 `data/ts/option_hist.sqlite3#iv_daily`，再合并 `surface_snapshots/` 收盘归档计算本地 IV 分位（同一交易日去重，最多 252 个样本）。
- `save_daily_surface_snapshot()` 原子写入收盘快照。
- `run_snapshot_batch()` 在交易日 16:30–20:49 由 `_eod_scheduler_loop()` 自动补档。
- `macro_cache/ctp_expiry_map_YYYYMMDD.json`：官方到期日映射缓存。
- 历史期权：`maintenance/opt_hist_download.py`（五所 2024-12-02 起 EOD）→ `data/opt_hist/`；`maintenance/build_opt_surfaces.py` → `surface_hist/` + `option_hist.sqlite3`；`maintenance/verify_opt_hist.py` 验收。

**本地缓存**

- `surface_snapshots/{SYM}_{YYYYMMDD}.json`（实盘收盘/盘中归档，优先）
- `surface_hist/{YYYYMMDD}/{SYM}.json`（两年历史 EOD 曲面，`kind="eod_hist"`）
- `data/opt_hist/{YYYYMMDD}/{EXCHANGE}.json.gz`（五所原始期权日行情）
- `data/ts/option_hist.sqlite3`（contract_meta / iv_daily / build_status）
- `macro_cache/ctp_expiry_map_YYYYMMDD.json`

**核心字段**

| 层级 | 字段 |
| :--- | :--- |
| 顶层 | `symbol/name/exchange/optionStyle/contractMultiplier/timeMode/tradingDay/prevTradingDay/timestamp/quoteDate/quoteTime/fetchTime/simulated/cached` |
| 到期月 `expiries[]` | `contract/expiryDate/dte/tradingDte/timeYears/forward/forwardSource/optionStyle/is_main/strikes` |
| 行权价 `strikes[]` | `strike/cp/callOI/putOI/vol/iv/bidIv/askIv/spreadIv/bidPx/askPx/lastPx/vega` |
| 风险指标 | `hv.hv10/hv20/hv60`、`frontAtmIv`、`vrp`、`riskFreeRate`、`annualBasis`、`dirtyFilteredCount` |

**口径红线**

- 美式（DCE/CZCE/GFEX/INE SC）使用 BAW，欧式（SHFE/INE BC/NR/LU）使用 Black-76，不得混用。
- 行权价轴必须使用交易所真实挂牌价，不得用远期价格合成连续行权价。
- 主力合约必须读取后端 `is_main`，不得用数组下标硬编码。
- `30D VIX` 是 30 个日历天的恒定期限，与 delta 0.3 无关。
- `archive_kind()` 区分 `eod` / `intraday`，历史分位只使用收盘样本。

---

### 2.2 资金流向热力

**前端入口**

- `js/module-flow.js`
- 容器：`viewFlow`
- 主要渲染：`renderHeatmap()`、`renderSectorBars()`、`renderSectorTrend()`、`renderDailyTrend()`、`renderRankTable()`

**后端路由（8766）**

| 方法 | 路径 | 用途 |
| :--- | :--- | :--- |
| GET | `/health` | 市场状态、冻结标志、追踪品种数、桶数、过滤统计 |
| GET | `/api/flow/refresh` | 手动触发一次快照抓取 |
| GET | `/api/flow` | 分时资金流；`granularity/metric/session/includeApprox` |
| GET | `/api/flow/daily` | 日度净流与累计曲线 |

**采集与落盘**

- `background_poller()` 每 5 秒轮询全市场 `nf_{SYM}0`。
- `backfill_from_sina_5m()` 迟启动时回补 5m K 线，强制 `approx=true`、`dOi=0`，不得计入真实 KPI。
- `write_snapshot_to_disk()` 每 25 秒原子落盘；`atexit`/`SIGINT` 立即刷盘。
- `write_daily_summary()` 收盘生成日度汇总。

**本地缓存**

- `flow_cache_YYYYMMDD.json`
- `flow_daily_YYYYMMDD.json`
- 两者 `schemaVersion = 2`，全合约加权口径；旧口径记录不得混入。

**核心字段**

| 层级 | 字段 |
| :--- | :--- |
| 顶层 | `tradingDay/savedAt/backfilled/backfilledCount/rolloverFilteredCount/schemaVersion/basis/timestamps/symbols` |
| 品种 | `price/prevSettle/openOi/lastOi/lastPrice/lastVol/contractCount/buckets` |
| KPI | `totalDepositYi/netFlowYi/topInSector/topOutSector/topBurstSymbol/upOiRatioPct/trackedCount` |

**口径红线**

- `state_lock` 内只拷贝快照，文件 I/O 必须在释放后由 `io_lock` 执行。
- 单帧 `|ΔOI|/prev_oi > 25%` 或 `|ΔP|/prev_px > 12%` 判为换月/脏帧，不计入净流。
- `approx: true` 与真实 `ΔOI` 必须在视觉和统计上严格隔离。
- 资金流加权价格：`Σ(持仓 × 价格) / Σ持仓`；沉淀资金：逐合约 `Σ(持仓 × 价格 × 乘数 × 该合约当前交易所保证金率)`，资金流：逐合约 `Σ(Δ持仓 × 价格 × 乘数 × 该合约当前交易所保证金率)`。

---

### 2.3 情绪 × 商品 VIX

**前端入口**

- `js/module-macro.js`
- 容器：`viewMacro`
- 数据源：8766 `/api/sentiment` + 8765 `/api/vix`

**后端路由**

| 服务 | 方法 | 路径 | 用途 |
| :--- | :--- | :--- | :--- |
| 8766 | GET | `/api/sentiment` | 全市场情绪指数（资金加权涨跌 40% + 四象限 35% + 广度 25%） |
| 8765 | GET | `/api/vix` | 商品 VIX 最新快照（内存读） |
| 8765 | POST | `/api/vix/scan` | 异步触发后台全量扫描 |

**采集与调度**

- `sentiment_engine.py`：`MarketSentimentEngine.compute(flow_payload)`
- `flow_bridge.py`：`SentimentSnapshotStore` 持久化情绪序列，`sentiment_sampling_loop()` 盘中采样。
- `commodity_vix.py`：`CommodityVixScheduler` 后台全量扫描，`compute_symbol_vix30()` 计算 30D VIX。
- VIX 计算：夹逼 30 天两侧到期月，总方差线性插值；`cboe_raw` / `cboe_synth` / `atm_fallback` 方法标记。

**本地缓存**

- `sentiment_snapshots/sentiment_YYYYMMDD.jsonl`
- `vix_snapshots/YYYY-MM-DD.jsonl`
- `vix_snapshots/latest_payload.json`

**核心字段**

| 对象 | 字段 |
| :--- | :--- |
| 情绪 | `ready/score/regime/weightedChgPct/upCount/downCount/quadrants/sectors/intradaySeries/snapshotDate/fallback` |
| VIX | `ready/cvix/equalVix/deltaCvix/regime/coverage/methodStats/sectors/components/intradaySeries/tradingDay` |

**口径红线**

- 30D 指 30 个日历天恒定期限。
- 后台全量扫描必须为交互请求让路（`begin_interactive()` / `end_interactive()`）。
- 情绪与 VIX 均未就绪时，前端只能显示仿真/占位，不得冒充实时。

---

### 2.4 全球宏观 × 库存

**前端入口**

- `js/module-global-macro.js`
- 容器：`viewGlobalMacro`
- 额外联动：8766 `/api/flow`、8765 `/api/vix`

**后端路由（8767）**

| 方法 | 路径 | 用途 |
| :--- | :--- | :--- |
| GET | `/health` | 服务状态、缓存目录、刷新状态 |
| GET | `/api/macro/overview` | 6 格宏观 KPI + 利率四态 + 信用 + DXY + FOMC |
| GET | `/api/macro/rates` | 美债期限结构、Δbp、利差历史 |
| GET | `/api/macro/credit` | 信用 OAS 阶梯与分位 |
| GET | `/api/macro/fed` | DXY、2Y 美欧利差、FOMC 路径、经济日历 |
| GET | `/api/macro/inventory` | 库存周期四象限（统计局分行业） |
| POST | `/api/macro/refresh` | 异步刷新缓存 |

**采集与缓存**

- `macro_bridge.py` + `real_data.py`
- `macro_cache/fred_*.json`：FRED 系列（OAS、TIPS、DXY 等）
- `macro_cache/akshare_*.json`：AKShare 中美宏观、PMI、CPI、信用、美联储、库存
- `macro_cache/ctp_expiry_map_YYYYMMDD.json`：期权到期日映射（与曲面共享）
- `macro_bridge.py` 内部 `json_dump_atomic()` 原子写缓存

**核心字段**

| 接口 | 字段 |
| :--- | :--- |
| overview | `source/asOf/kpis/signals/phaseDistribution/rateDetails/note` |
| rates | `tenors/current/baseline/deltaBp/spread10y2y/spread10y3m/real10y/breakeven10y/history` |
| credit | `source/creditState/buckets[]/issuers[]/note` |
| fed | `dxyCurrent/dxyChange1W/dxySeries/eur2ySpreadSeries/fomcMeetings/econReleases` |
| inventory | `source/mode/chartType/industries[]/chinaCycle/demandYoY/ppiYoY` |

**口径红线**

- `real_data` 优先；不可用时必须返回 `source: "unavailable"`，不得用仿真冒充真实。
- FRED 广义美元指数不是 ICE DXY，前端必须明确标注。
- 信用 OAS 无同口径国内替代时保持空值/说明。

---

### 2.5 期限结构 × 仓单

**前端入口**

- `js/ts-core.js`：数据懒加载、品种切换、异动雷达、双子视图切换
- `js/ts-curve.js`：期限结构曲线、播放栏、月差联动详情
- `js/ts-wr.js`：仓单主图/副图、交割明细、全品种仓单总览
- `js/ts-match.js`：GFEX / CZCE 交割配对
- 容器：`viewTermStruct`；子视图：`tsSubCurve`、`tsSubWrGrid`、`tsSubMatch`

**后端路由（8765）**

| 方法 | 路径 | 用途 |
| :--- | :--- | :--- |
| GET | `/api/term-struct` | 挂牌合约价格/持仓、月差矩阵、年化展期率、主力历史曲线、结构判定 |
| GET | `/api/warehouse` | 仓单历史、当日仓单、交割、期转现、结构信号 |
| GET | `/api/delivery-match` | GFEX / CZCE 官方交割配对数据 |

**数据构建链**

```text
data/ts/wr/receipt.jsonl   ─┐
data/ts/wr/delivery.jsonl  ─┼─→ _build_wr_js.py ─→ data/ts/wr.js
data/ts/wr/efp.jsonl       ─┘

surface_snapshots/{SYM}_{DATE}.json ─→ _build_ts_snapshots.py ─→ data/ts/snapshots.js
```

- `_refresh_wr_receipts.py`：东方财富仓单 → 追加 `receipt.jsonl` → 调用 `_build_wr_js.py`
- `_build_wr_js.py`：jsonl + AKShare 期货价 → `wr.js`
- `_build_ts_snapshots.py`：曲面快照 + 新浪期货行情 → 补齐 `snapshots.js`
- `options_bridge.py` 的 16:30 收盘调度会依次执行上述脚本。

**本地缓存**

| 文件 | 内容 |
| :--- | :--- |
| `data/ts/snapshots.js` | `window.__TS_DATA__ = {dates, products, snapshots, meta}`；`snapshots[date][sym]` 为合约数组 |
| `data/ts/wr.js` | `window.__TS_WR__ = {gen,last,first,dmSrc,p}`；品种字段 `ex/u/wu/du/k/m/d/w/c/dv/ef/px/px0/dm/exd/exk/exr/exs` |
| `data/ts/analysis.js` | `window.__TS_ANALYSIS__ = {date,gen,alertStat,products,alerts}` |
| `data/ts/basis.js` | `window.__TS_BASIS__ = {asof,src,spot,rcpt}` |
| `data/ts/delivery_match.js` | `window.__TS_DELIVERY_MATCH__ = {gen,months}` |
| `data/ts/wr/*.jsonl` | `receipt / delivery / efp` 原始逐行缓存 |
| `data/ts/meta.json` | 快照覆盖日期、行数、品种数、缺口 |
| `data/ts/health.json` | 最近一次构建自检结果 |

**核心字段**

| 对象 | 字段 |
| :--- | :--- |
| 合约快照 | `exp/dte/price/prev/oi/oi_prev/chg_pct/oi_chg/price_src/oi_src` |
| 期限结构 | `contract/forward/dte/tradingDte/is_main/totalOI/callOI/putOI/vol` |
| 仓单 | `d/w/c/dv/ef/px/px0/k/exr/exs` |
| 交割配对 | `symbol/name/contract/monthMatched/warehouse/delivery/efp` |

**口径红线**

- 仓单/交割/期转现/主力历史曲线优先使用本地缓存，不依赖不稳定上游。
- 前端不得对已完成单位换算的字段二次换算。
- 月差联动详情必须对齐 `snapshots.js` 字段，不得伪造数据。
- `analysis.js` 的 `hops[].sp/pct/z` 统一使用「近月−远月」；同时提供 `p5/p10/p25/p50/p75/p90/p95` 供投顾交易计划使用。
- 选中行高亮只允许纯背景色，不得加导致布局偏移的样式。

---

### 2.6 投顾机会扫描

**前端入口**

- `js/module-advisor.js`
- 容器：`viewAdvisor`
- 扫描数据源：8765 `/api/advisor/scan`（聚合曲面/资金/VIX/期限结构/仓单/宏观）

**后端路由（8765，由 `advisor_bridge.py` 注册）**

| 方法 | 路径 | 用途 |
| :--- | :--- | :--- |
| GET | `/api/advisor/scan` | 全市场机会扫描（默认 90 秒缓存） |
| GET | `/api/advisor/review` | 盘后复盘载荷 |
| GET | `/api/advisor/review/status` | 复盘调度状态 |
| POST | `/api/advisor/review/run` | 执行收盘验证 |
| POST | `/api/advisor/review/push` | 推送复盘 |
| POST | `/api/advisor/archive/snapshot` | 手动留档当前扫描 |
| GET/POST | `/api/advisor/params` | 交易计划参数读取 / 保存（保存后失效扫描缓存） |
| GET/POST | `/api/feishu/config` | 飞书配置 |
| GET | `/api/feishu/status` | 飞书状态 |
| POST | `/api/feishu/push` | 手动推送 |
| POST | `/api/feishu/test` | 测试推送 |

**采集与存储**

- `advisor_bridge.py`：`AdvisorEngine`、策略打分、飞书推送
- `review_engine.py`：`ArchiveStore` + `ReviewEngine`，盘后复盘与留档
- `data/advisor_archive.db`：SQLite 留档库
- `data/advisor_params.json`：交易计划参数（页面可调、原子写入）
- `feishu_config.json`：飞书配置（已在 `.gitignore`）

**核心字段**

| 层级 | 字段 |
| :--- | :--- |
| 扫描顶层 | `ok/generatedAt/elapsedMs/cached/paramsVersion/planParams/macro/sentiment/vix/flowMeta/dataFreshness/stats/opportunities` |
| 数据新鲜度 | `surfaceLatest/flow/vix/macro/termStruct/warehouse` |
| 统计 | `scanned/qualified/withSurface/withFlow/surfaceCoverage/byStrategy/byFamily/errors/hvError` |
| 机会交易计划 | `family/familyLabel/legs/tradePlan/planOk/scanSpread/scanPct/scanZ` |
| 套利计划 | `entry.ref/zone/target.value/stop.value/rr/status/levels/liquidity/warnings` |
| 单边计划 | `underlying/entry.zone/inZone/stop/target/rr/gex/warnings/optionExpression` |

**口径红线**

- 扫描必须复用现有曲面 SVI、Greeks、GEX、资金流加权口径，不得另建一套。
- 扫描缓存 90 秒；`force=true` 才能跳过；参数保存后必须主动失效缓存。
- 月差统一定义为「近月 − 远月」；`analysis.js`、复盘、推送文案不得再出现符号相反的口径。
- 期货跨期套利必须展示两条期货腿（如 `AL2705 / AL2706`），不得用主力月份 `AL2701` 代替；期权策略必须使用完整期权代码（如 `AL2701C19000`）。
- 交易计划参数全部来自 `data/advisor_params.json`，默认值与页面字段保持一一对应；不得在代码中另写一套硬编码阈值。
- 飞书配置与推送失败必须显式记录，不得静默。

---

## 3. 收盘归档与调度链路

交易日 16:30 后由 `options_bridge.py` 的 `_eod_scheduler_loop()` 触发：

```text
16:30 run_snapshot_batch()
        ├─ 遍历 SYMBOL_META，复用实时 get_iv_surface() 计算
        ├─ 写 surface_snapshots/{SYM}_{YYYYMMDD}.json
        └─ 写 .eod_{YYYYMMDD}.done 标记
      ↓
_refresh_wr_receipts.py
        ├─ 东方财富仓单 → data/ts/wr/receipt.jsonl
        └─ _build_wr_js.py → data/ts/wr.js
      ↓
_build_ts_snapshots.py
        └─ 用曲面快照 + 新浪期货行情补齐 data/ts/snapshots.js
      ↓
maintenance/safe_io.py archive --date YYYY-MM-DD
        └─ 归档当日核心数据到 data/archive/YYYY-MM/YYYY-MM-DD/
      ↓
maintenance/doctor.py --log-out logs/doctor_*.log --json-out ...
        └─ 自动巡检一次，结果写入 logs/ 与工作台右上角巡检日志面板
```

窗口持续到 20:50；当天已完成则跳过，晚间启动也会自动补档。归档仅在 `manifest.ok != false` 且 `fileCount > 0` 时视为完成，失败会在下一轮 60 秒后自动重试；巡检在归档完成后执行一次。

---

## 4. 高危核心区（不可随意重构）

### 4.1 后端

| 文件 | 高危对象 | 原因 |
| :--- | :--- | :--- |
| `options_bridge.py` | `black76_price()` / `baw_futures_price()` / `implied_vol()` / `compute_vega_b76()` | 定价与反推 IV 的唯一口径 |
| `options_bridge.py` | `is_trading_day()` / `prev_trading_day()` / `get_trading_day_pair()` / `CN_HOLIDAYS` | 交易日历与年化时间基准 |
| `options_bridge.py` | `resolve_expiry_info()` / `estimate_expiry_info()` / `get_official_expiry_map()` | 各交易所到期日规则 |
| `options_bridge.py` | `SYMBOL_META` | 品种元数据、乘数、行权方式、交易所映射 |
| `options_bridge.py` | `get_iv_surface()` / `SURFACE_CACHE` / `CACHE_TTL` | 曲面缓存、脏点过滤、开盘基准、HV/VRP |
| `options_bridge.py` | `save_daily_surface_snapshot()` / `run_snapshot_batch()` | 收盘归档与次日开盘基准 |
| `options_bridge.py` | `preload_ts_cache()` / `_TS_CACHE` / `_TS_LOCK` | 期限结构与仓单的唯一内存数据源 |
| `flow_bridge.py` | `state_lock` / `io_lock` 顺序 | 锁内文件 I/O 会阻塞采集并可能死锁 |
| `flow_bridge.py` | `poll_once()` 换月/脏帧守卫 | 防止换月被误算成资金流 |
| `flow_bridge.py` | `backfill_from_sina_5m()` / `approx` 隔离 | 防止回补热度混入真实 KPI |
| `flow_bridge.py` | `CACHE_SCHEMA_VERSION = 2` | 旧口径缓存不得混算 |
| `commodity_vix.py` | `compute_symbol_vix30()` / `CommodityVixScheduler` | 30D 恒定期限 VIX 口径 |
| `sentiment_engine.py` | `MarketSentimentEngine.compute()` | 情绪指数权重与四象限 |
| `macro_bridge.py` | `_get_real_bundle()` / `build_real_overview()` | 真实数据优先与 `unavailable` 语义 |
| `advisor_bridge.py` | `scan_market_opportunities()` / `_scan_cache` | 机会扫描复用口径与缓存 |
| `review_engine.py` | `ArchiveStore` / `ReviewEngine` | 留档 DB 结构与复盘调度 |

### 4.2 前端

| 文件 | 高危对象 | 原因 |
| :--- | :--- | :--- |
| `js/core.js` | `QuantMath.greeksB76()` / `fitSviSlice()` / `sviIv()` / `checkArbitrage()` / `solveStrikeForCallDelta()` | Greeks、SVI、无套利校验 |
| `js/core.js` | `THEME_PALETTES` / `getThemePalette()` | 全站图表配色 |
| `js/app.js` | `state`（`symbol/raw/processedExpiries/baselines/surfaceDate/timeMode/oiMode/zMetric`） | 全局状态机 |
| `js/app.js` | `getEffectiveExpiries()` / `processExpiries()` / `rebuildAllViews()` | 曲面数据装配 |
| `js/surface3d.js` | `DataEngine.sync()` / `Surface3D` 图层与相机 | 3D 渲染核心 |
| `js/app.js` | `Charts2D.getT()` | 年化时间口径，禁止硬编码 `/365` |
| `js/ts-core.js` | `loadAllData()` / `state.data` | 期限结构唯一数据引用 |
| `js/ts-curve.js` | 时间轴播放、月差详情、HUD | 期限结构交互 |
| `js/ts-wr.js` | `renderMain()` / `renderSub()` / `renderKpi()` | 仓单双轴与副图 |
| `js/ts-match.js` | 交割配对表与统计 | 官方配对口径 |

### 4.3 全局命名空间

以下全局对象不得随意改名或覆盖：

```text
window.QuantApp
window.__TS_DATA__
window.__TS_WR__
window.__TS_ANALYSIS__
window.__TS_BASIS__
window.__TS_DELIVERY_MATCH__
```

---

## 5. 维护工具与规范

### 5.1 原子写入

`maintenance/safe_io.py`：

```python
atomic_save_json(filepath, data, validator=None)
```

- 先写 `.tmp`，校验通过后 `os.replace`。
- 校验失败保留旧文件，并写 `logs/data_error.log`。

### 5.2 每日归档

```bash
python maintenance/safe_io.py archive
```

- 输出：`data/archive/YYYY-MM/YYYY-MM-DD/`
- 已接入 16:30 收盘链路，在曲面/仓单/期限结构完成后自动执行；失败会在窗口内每 60 秒重试。
- 默认归档“最近已完成收盘归档”的交易日（依据 `.eod_YYYYMMDD.done`），避免凌晨把未完成的夜盘数据归档。
- 归档内容：当日曲面快照、资金分时/日度、VIX、情绪、期限结构 JS 资产、仓单 JSONL 原始缓存。
- 保留：默认 90 天；生成 `manifest.json`，记录文件清单、大小、SHA256 与 `ok` 状态。

### 5.3 一键巡检

手动执行：

```bash
python maintenance/doctor.py
```

已接入工作台与收盘链路：

| 能力 | 入口 |
| :--- | :--- |
| 手动巡检 | 工作台右上角“一键巡检”，或 `POST /api/maintenance/doctor/run` |
| 查看结果 | 工作台右上角“巡检日志”，或 `GET /api/maintenance/doctor/status` |
| 收盘自动巡检 | 16:30 链路的每日归档完成后自动执行一次 |
| 日志文件 | `logs/doctor_YYYYMMDD_HHMMSS.log` |
| 最新结果 | `logs/doctor_latest.json` |

检查项：

1. 各交易所曲面快照与仓单缓存的最新日期。
2. JSON / JSONL / JS 载荷完整性与品种数量缩水。
3. 8765 / 8766 / 8767 核心接口冒烟测试。
4. 最近应归档日的归档是否存在且非空。

### 5.4 前端渲染防崩

`js/core.js` 提供：

```js
window.QuantApp.safeMount(containerId, renderFn, moduleName)
```

- 仅捕获指定模块容器内的渲染异常。
- 失败时在容器内显示错误摘要与“重试”按钮，不影响其他 Tab。
- 已包裹：曲面 `rebuildAllViews`、资金/情绪/宏观/投顾 `renderAll`、期限结构曲线/月差详情/仓单/交割配对/异动雷达。

### 5.5 工作台巡检面板

- 前端模块：`js/module-maintenance.js`（`window.QuantApp.MaintenanceModule`）。
- 右上角常驻“一键巡检”和“巡检日志”按钮。
- 面板展示：汇总计数、逐项检查结果、原始日志、日志文件路径。
- 状态角标：绿色=全部通过，黄色=告警，红色=存在 ❌ 或接口不可达，黄色闪烁=巡检中。
- EOD 自动巡检完成后，面板与角标会通过 60 秒轮询自动更新。

### 5.6 变更自检清单

1. 修改 Python 后执行 `python -m py_compile options_bridge.py flow_bridge.py macro_bridge.py advisor_bridge.py`。
2. 修改前端后确认 `<script>` 块语法完整、无 Markdown 围栏残留。
3. 不改金融计算口径；若必须改，先写清口径变更说明与回滚方案。
4. 不引入构建工具、不新增端口、不重写单文件结构。
5. 新接口必须返回真实抓取时间与数据来源；无数据明确返回空值。
6. 所有新增 UI 必须同时适配深色/浅色主题。
7. 修改静态资源后更新 `index.html` 中的版本号并硬刷新浏览器。
