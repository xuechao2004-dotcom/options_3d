# 商品量化工作台 (QUANT Pro v6) — AI Agent 项目同步手册

> 本文件供本地 AI 编程助手（Trae / Cursor / Windsurf / Cline 等）快速掌握项目全景、核心金融算法口径、接口契约与修改红线。**每次动手改代码前，必须先通读本手册。**

---

## 1. 项目定位与工程原则

* **用户画像**：个人专业商品期货与期权交易者 / 独立量化开发者。
* **核心原则**：**去企业级重运维包袱，严格保留机构级数据准确性、定价严谨度与图表专业度。**
* **技术栈边界（严禁擅自引入重型框架）**：
  * **后端**：双独立 Python FastAPI + Uvicorn 本地桥接服务，直连新浪免费期货/期权行情接口（不接 Wind/CTP 商业源）。
  * **前端**：轻量化原生 HTML + Tailwind CSS CDN + Three.js r128 CDN + Canvas 2D，由 `options_bridge.py` 同源托管（**严禁擅自引入 Vite、Webpack、TypeScript、React 或 Docker**，除非用户明确要求拆分静态 JS/CSS 模块）。
  * **编辑方式**：前端单文件体积较大，**严禁全量重写或无故删改无关代码**，只做精准局部增量修改（Diff），并确保不残留 Markdown 代码块围栏（` ``` `）。

---

## 2. 目录结构与服务端口

项目根目录下核心文件如下：

| 文件 / 目录 | 角色 | 端口 / 路径 | 说明 |
| :--- | :--- | :--- | :--- |
| `options_bridge.py` | 期权 3D 曲面后端 (v6.0) | `[http://127.0.0.1:8765](http://127.0.0.1:8765)` | 托管 `index.html`，提供 BAW/B76 定价、Bid/Ask IV、HV20/VRP 与开盘基准接口 |
| `flow_bridge.py` | 全市场资金流向后端 (v3.0) | `[http://127.0.0.1:8766](http://127.0.0.1:8766)` | 后台 5s 轮询全市场 63 品种全部挂牌合约，按持仓加权聚合分时资金流热力与板块轮动数据 |
| `index.html` | 量化工作台前端 (QUANT v6) | `[http://127.0.0.1:8765/](http://127.0.0.1:8765/)` | 双模块单页应用（3D 波动率曲面 + 全市场资金流向热力） |
| `start.bat` | 本地一键启动脚本 | 本地运行 | 纯本地秒开双服务，**严禁在启动脚本里加入 `git pull`** 防止盘前网络异常阻断启动 |
| `surface_snapshots/` | 历史收盘曲面归档目录 | `{SYM}_{YYYYMMDD}.json` | 由 `options_bridge.py` 自动原子写入，用于计算次日「归档收盘」基准与本地 IV 历史分位 |
| `flow_cache_{YYYYMMDD}.json` | 当日资金流分时缓存 | 根目录 | 由 `flow_bridge.py` 锁外每 25s 原子落盘，并在 `atexit`/`SIGINT` 时立即刷盘 |
| `margin_rates.json` | 合约细则兜底保证金率 | 根目录 | 按 SHFE/INE/DCE/CZCE/GFEX 合约细则整理，覆盖全部 63 品种；仅在逐合约当前费率缺失时兜底，基准日见文件内 `asOf` |
| `contract_margin_rates.json` | 逐合约当前交易所保证金率（权威口径） | 根目录 | 按交易所当前一般持仓保证金率逐合约整理，`rates` 键为 4 位年月合约代码，`productRates` 保存品种最小/最大/主力/持仓加权费率；由 `_refresh_contract_margins.py` 刷新 |
| `margin_overrides.json` | 保证金率覆盖配置（可选） | 根目录 | JSON 字典如 `{"LC": 0.16, "AG": 0.15}`，用于节前/异动提保时覆盖默认保证金率（范围 `0.03~0.50`），优先级高于 `contract_margin_rates.json` |

---

## 3. 后端服务详细规范

### 3.1 `options_bridge.py` (v6.0 · 端口 8765)

* **覆盖范围**：全市场 63 个商品期权品种（DCE 20 / CZCE 18 / SHFE 18 / INE 4 / GFEX 3），支持输入未收录品种代码自动探测。
* **网络与并发约束**：
  * 启动时默认屏蔽 Windows 注册表/环境变量系统代理（可通过 `KEEP_PROXY=1` 保留）。
  * 使用 `threading.local()` 维护线程隔离的 `requests.Session`，**严禁改为多线程共享全局 Session**。
  * 已配置 CORS 与 `Access-Control-Allow-Private-Network: true`。
* **核心量化定价规则（修改前务必核对）**：
  * **美/欧式自动路由**：DCE、CZCE、GFEX 及 INE 原油 (`SC`) 标记为 `AMERICAN`，采用 **Barone-Adesi-Whaley (BAW 1987)** 解析近似反推 IV；SHFE 及 INE 其余品种 (`BC`/`NR`/`LU`) 标记为 `EUROPEAN`，采用 **Black-76** 反推 IV。
  * **交易日历与精准到期日**：内置 2025–2027 年 `CN_HOLIDAYS`，按交易所交割前月规则推算到期日（DCE/GFEX 第 5 交易日、CZCE 第 3 交易日、SHFE 倒数第 5 交易日、INE 倒数第 13 交易日）。支持 `trading`（244 交易日年化）与 `calendar`（365 自然日年化），并自动修正周一/节后昨收基准的自然日跨度 `prevCalendarGap`。
  * **数据质检守卫**：反推 IV 严格限制在 `[0.02, 2.50]`，过滤倒挂盘口（`bid > ask`）与异常价，累计记入 `dirtyFilteredCount`。
  * **盘口与风险溢价**：为每个行权价透传 `bidIv`、`askIv`、`spreadIv`、`vega`；并发拉取新浪主力连续日 K 线计算 `hv10`/`hv20`/`hv60`（244 交易日年化）与 `vrp = frontAtmIv - hv20`，并扫描 `surface_snapshots/` 计算本地 `ivPercentile`。
  * **开盘基准置信度分级**：`archived_close`（本地归档） > `official_settle`（新浪官方昨结） > `derived_chg`（昨收反推） > `approx_fallback`（低置信兜底，前端须虚化标示）。
* **核心 API 契约**：
  * `GET /`：同源返回 `index.html`。
  * `GET /health`：返回服务状态、交易日、上一交易日及 `prevCalendarGap`。
  * `GET /api/symbols`：返回全市场 63 品种列表（含 `mult`、`style`）。
  * `GET /api/surface?symbol=P&nocache=false&timeMode=trading`：返回完整曲面 JSON（含 20 秒缓存控制）。

### 3.2 `flow_bridge.py` (v3.0 · 端口 8766)

* **覆盖范围**：全市场 63 个主力连续合约 (`nf_{SYM}0`)，固定按 7 大板块分组：`贵金属`、`有色金属`、`黑色系`、`能源化工`、`油脂油料`、`农副软商`、`新能源/建材`。
* **网络、并发与落盘约束**：
  * 同样屏蔽系统代理并使用线程隔离 `requests.Session`。
  * 状态读写由 `state_lock` 保护，**磁盘持久化必须先锁内拷贝快照、释放 `state_lock` 后再由 `io_lock` 执行原子写入**，严禁在锁内做文件 I/O。
  * 注册 `atexit` 与 `SIGINT`/`SIGTERM` 钩子，退出瞬间立刻落盘。
* **去伪信号与风控守卫（核心红线）**：
  * **双轨严格隔离**：迟启动触发 `backfill_from_sina_5m()` 拉取 5m K 线估算视觉热度，强制标记 `approx: true`、`nature: "量价热度"`、`dOi: 0`。当 `includeApprox=false`（默认）时，**严禁将回补热度累加进 KPI、7 大板块净流、累计折线及品种排行**，避免把“空平”误算成“多增”。一旦进入实时轮询，真实 ΔOI 桶立刻覆写同分钟估算桶。
  * **换月/脏帧守卫**：单 5 秒轮询帧内若 `|ΔOI| / prev_oi > 25%` 或 `|ΔP| / prev_px > 12%`，判定为换月或脏帧，仅同步最新价格与持仓基准，不计入净流，并递增 `rolloverFilteredCount`。
  * **收盘/节假日冻结**：结合 `CN_HOLIDAYS` 判定 `TRADING_DAY` / `TRADING_NIGHT` / `MID_BREAK` / `PRE_OPEN` / `CLOSED_FROZEN`，非交易时段冻结数据不误清空，开夜盘前 (`20:50~21:00`) 自动切新交易日。
* **核心 API 契约**：
  * `GET /health`：返回市场状态、冻结标志、追踪品种数、桶数与过滤统计。
  * `GET /api/flow/refresh`：手动触发一次快照抓取。
  * `GET /api/flow?granularity=5&metric=deposit2x&session=full&includeApprox=false`：支持 `granularity` (`1|3|5|15`)、`metric` (`deposit2x|deposit1x|nominal`)、`session` (`full|day`)、`includeApprox` (`false|true`)。

---

## 4. 前端架构详细规范 (`index.html` · QUANT v6)

### 4.1 视觉与交互基调
* **配色体系**：暗夜深空底色（`#0A0D14` / `#0E131F`），3D 主曲面采用丝绸粉彩色带（冰川蓝 `#4BC5F4` → 薄荷青 `#63E3C8` → 柠檬黄 `#E9DA78` → 珊瑚橙 `#EF876B` → 樱花玫粉 `#EA5AA8`）；ΔIV/残差/Vanna 着色采用发散双色带（冰蓝/玫红）。
* **顶栏防抖**：顶栏状态徽章与按钮均采用固定宽度与 `whitespace-nowrap`，修改顶栏元素时切勿破坏单行防抖动布局。
* **快捷键**：`1/2/3/4` 切换视角（3D默认 / 俯视热力 / 微笑剖面 / 期限剖面），`O` 切换透视/正交投影，`ESC` 关闭弹窗。

### 4.2 内部模块化 IIFE 结构（精准定位修改入口）

前端所有逻辑封装在一个 IIFE 内，划分为 8 个清晰命名空间，改功能时直接搜索对应模块名即可：

1. **`SymbolCatalog`**：63 品种元数据（含 `mult` 与 `style`）、自选股持久化（`opt3d_fav_symbols_v1`）、与后端 `/api/symbols` 动态合并。
2. **`QuantMath`**：
   * `greeksB76()`：计算 Call/Put Delta、Gamma、Vega、Theta、Vanna、Volga。
   * `fitSviSlice()`：流动性加权 SVI 拟合，权重综合盘口紧度 `1 / (spreadIv^2 + eps)`、Vega 与平值邻近度，并含轻度蝶式正则。
   * `sviButterflyG()` & `checkArbitrage()`：实装 Gatheral 蝶式风险中性密度校验 $g(k) \ge 0$ 与跨月日历总方差单调性校验 $w(k, T_{\text{far}}) \ge w(k, T_{\text{near}})$。
3. **`ColorScales`**：丝绸粉彩 (`sampleSilk`) 与发散热力 (`sampleDiverging`) 采样器。
4. **`DataEngine`**：自动判断 `127.0.0.1:8765` 同源直连或跨域桥接；接口超时/未启动时无缝切入 `buildSimFallback()` 仿真引擎。
5. **`Surface3D`**：Three.js r128 渲染与阻尼轨道相机引擎，包含 11 个独立 `THREE.Group` 图层：
   * `baseGroup`（四象限底座）、`baseSurfGroup`（基准虚线面，按置信度控制透明度）、`dropGroup`（四角垂落虚线）、`sliceGroup`（悬停动态切片）、`contourGroup`（Marching Squares 等高线）、`spineGroup`（25D/ATM 脊线）、`pointGroup`（实测点 + Bid/Ask 垂直误差棒）、`oiGroup`（3D OI/GEX 柱）、`cageGroup`（坐标墙）、`arbGroup`（无套利违背红色脉冲线）、`strategyGroup`（1–4 腿策略节点与连线）。
   * 2D 矢量 HTML 投影标牌层 `#labelOverlay`（含 Put/Call Wall 或 ±GEX 墙防重叠碰撞偏移）。
6. **`Charts2D`**：右侧 2D Canvas 绘图器，支持三视图：`smile`（加权 SVI + 基准虚线 + Bid/Ask 误差须 + 蝶式违背红段）、`term`（ATM 期限结构 + `HV20` 水平虚线）、`oi`（原始 OI 双柱 / 理论净 GEX 正负柱 + 标尺 F）。
7. **`FlowModule`**：资金流向热力模块，含 Canvas 分时热力图（`approx: true` 格强制叠加斜纹 Pattern 与低饱和着色）、7 板块全天同轴累计折线、7 板块双向柱（点击聚焦筛选）、净流/增仓异动榜（点击 `3D↗` 秒切曲面模块），并在 8766 离线时提供 `buildSimFlowData()` 预览。
8. **`AppController`**：全局状态机、三套基准管理（`open` / `manual` 存 `opt3d_manual_base_v3_{SYM}` / `session`）、精确 SVI 情景推演（按目标 ATM 反解 `a`，真实重算 ΔATM / Δ25RR / Δ25BF）、多腿策略 Greeks 汇总、桥接配置持久化（`opt3d_bridge_cfg_v2`）及定时盘中刷新。

---

## 5. Agent 修改与自检清单

每次完成代码改动后，请务必自行核查以下事项：

1. **禁止破坏金融口径**：
   * 改动 SVI 或 Greeks 计算时，统一通过 `Charts2D.getT(ex, state.timeMode)` 获取年化时间 $T$，勿硬编码 `/ 365`。
   * 改动资金流展示时，保持 `approx: true` 与真实 `ΔOI` 的视觉及统计隔离。
2. **DOM ID 严格对齐**：若增删 HTML 元素 ID，务必同步检查 JS 中所有 `document.getElementById(...)` 引用，防止空指针导致整页渲染中断。
3. **语法与零残留校验**：
   * 修改 Python 后可运行 `python -m py_compile options_bridge.py flow_bridge.py` 校验语法。
   * 修改 `index.html` 后检查 `<script>` 块括号配对与语法无误，且文件首尾无 ` ``` ` 残留。
4. **保持向后兼容与离线可用**：若新增后端字段，前端必须做好 `null / undefined` 兜底，并在 `buildSimFallback` / `buildSimFlowData` 中同步补充对应字段，确保未开后端时页面不报错。