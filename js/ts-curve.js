/**
 * ts-curve.js — 期限结构子视图（完整版 · 多日 SVG + 播放引擎 + 日历弹窗）
 *
 * 依赖：window.QuantApp.TermStructModule.state / window.QuantApp.getThemePalette()
 */
(function (global) {
  'use strict';

  const APP = global.QuantApp || (global.QuantApp = {});
  const Core = APP.TermStructModule;

  /* ============ 工具函数 ============ */
  /* SVG 内字体必须写死字体栈（CSS var 不认 SVG presentation attribute）—— 与原版工作台对齐 */
  const SVG_MONO = '"Cascadia Mono","JetBrains Mono","SF Mono","ui-monospace",Menlo,Consolas,"DejaVu Sans Mono",monospace';
  const MAX_SERIES = 40;

  function esc(s) { return String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }
  function fmtNum(v, dp) {
    if (v == null || isNaN(v)) return '--';
    const d = dp == null ? (Math.abs(v) >= 100 ? 0 : 1) : dp;
    return Number(v).toFixed(d);
  }
  function fmtNumShort(v) {
    if (v == null || isNaN(v)) return '--';
    const a = Math.abs(v);
    if (a >= 10000) return (v / 10000).toFixed(a >= 100000 ? 0 : 1) + '万';
    if (a >= 1000) return (v / 1000).toFixed(1) + 'k';
    return String(Math.round(v));
  }
  function fmtDateMD(d) {
    if (!d || d.length < 10) return d;
    return d.slice(5).replace('-', '/');
  }
  function fmtExpFull(exp) {
    // exp like '2701' → '2027-01' display
    if (!exp || exp.length < 3) return exp || '';
    const y = '20' + exp.slice(0, 2);
    const m = exp.slice(2, 4);
    return y + '-' + m;
  }
  /* 合约月份 → 连续月序（用于横轴定位；跨年合约自动向右延伸，不依赖固定合约表） */
  function expMonthValue(exp) {
    const s = String(exp == null ? '' : exp);
    if (!/^\d{4}$/.test(s)) return NaN;
    const yy = parseInt(s.slice(0, 2), 10);
    const mm = parseInt(s.slice(2, 4), 10);
    if (!isFinite(yy) || !isFinite(mm) || mm < 1 || mm > 12) return NaN;
    return (2000 + yy) * 12 + (mm - 1);
  }

  /* "漂亮"刻度（与 core.js ChartKit.niceTicks 对齐） */
  function niceTicks(min, max, count) {
    if (!isFinite(min) || !isFinite(max) || min === max) {
      const c = min || max || 0;
      const half = c === 0 ? 1 : Math.abs(c) * 0.05;
      return { lo: c - half, hi: c + half, step: half, ticks: [c - half, c, c + half] };
    }
    // 步进算法统一委托 ChartKit，本模块仅保留 {lo,hi,step,ticks} 返回结构
    const t = APP.ChartKit.niceTicks(min, max, count || 5);
    return { lo: t[0], hi: t[t.length - 1], step: t.length > 1 ? t[1] - t[0] : (t[0] || 1), ticks: t };
  }

  /* 颜色：历史曲线用冷色顺序色带（降低噪音），最新曲线用紫色强调 */
  function colorFor(i, n) {
    if (n <= 1) return '#8B5CF6';
    if (i === n - 1) return '#8B5CF6';
    const stops = ['#A8C0D8', '#8FAECB', '#759CBE', '#5C8AB1', '#4478A4', '#2F6698', '#1F558C'];
    const t = Math.min(1, i / Math.max(1, n - 2));
    return stops[Math.round(t * (stops.length - 1))];
  }

  function getPal() { return APP.getThemePalette ? APP.getThemePalette() : null; }

  /* ============ 数据层：从 snapshots.js 取合约曲线 ============ */

  /** 构造指定日期的期限结构曲线
   *  @returns [{exp, dte, price, oi, forward, settle, open, high, low, vol}, ...]
   */
  function activeCurve(date, symbol) {
    // 统一快照优先（ts-core 按品种懒加载）；缺失日期回退旧 snapshots
    if (Core.getCurveRows) {
      const rows = Core.getCurveRows(date, symbol);
      if (rows && rows.length) return rows;
    }
    const data = Core.state.data.snapshots;
    if (!data || !data.snapshots || !data.snapshots[date]) return null;
    const arr = data.snapshots[date][symbol];
    if (!Array.isArray(arr) || arr.length === 0) return null;
    const out = [];
    arr.forEach(c => {
      if (!c || c.exp == null || c.dte == null || c.price == null) return;
      out.push({
        exp: c.exp,
        dte: c.dte,
        price: c.price,
        oi: c.oi || 0,
        prev: c.prev != null ? c.prev : null,
        oi_prev: c.oi_prev != null ? c.oi_prev : null,
        chg_pct: c.chg_pct,
        oi_chg: c.oi_chg,
      });
    });
    out.sort((a, b) => a.dte - b.dte);
    return out;
  }

  /* ============ 统一样本层：同期价格 / 流动性 / 月差 / 分位 ============
     口径（与 ts_pipeline.py 保持一致，全站唯一）：
       spread = near.price - far.price  （>0 = Back，<0 = Contango）
       annualized_roll_yield = spread / far.price * 365 / days_gap * 100 (%)
       basis  = spot - main.price
     所有价格均取同一来源的 price（最新价/收盘价），不混用 settle。 */

  const LIQ_OI_MIN = 1000;      // 低流动阈值上限（手）
  const curveCache = new Map();
  let seriesCache = { sym: null, byKey: {} };

  function curveFor(date, sym) {
    const key = String(sym) + '|' + String(date);
    if (curveCache.has(key)) return curveCache.get(key);
    if (curveCache.size > 600) curveCache.clear();
    const cv = activeCurve(date, sym);
    curveCache.set(key, cv);
    return cv;
  }
  function clearCurveCache() {
    curveCache.clear();
    seriesCache = { sym: null, byKey: {} };
  }

  function snapshotAt(sym, date) {
    const uni = Core.getUnified ? Core.getUnified(sym) : null;
    if (!uni || !uni.snapshots || !date) return null;
    return uni.snapshots[date] || null;
  }
  function snapshotDatesOf(sym) {
    if (Core.getSnapshotDates) return Core.getSnapshotDates(sym);
    return [...(Core.state.data.snapshots?.dates || [])].sort();
  }
  function latestSnapshotDate(sym) {
    const ds = snapshotDatesOf(sym);
    return ds.length ? ds[ds.length - 1] : null;
  }

  /** 低流动阈值：全曲线最大持仓的 2%，夹在 300~1000 手之间 */
  function liqThresholdOf(pts) {
    let maxOi = 0;
    (pts || []).forEach(p => { if ((p.oi || 0) > maxOi) maxOi = p.oi || 0; });
    if (maxOi <= 0) return 0;
    return Math.min(LIQ_OI_MIN, Math.max(300, maxOi * 0.02));
  }
  /** 单合约流动性：临交割（≤7天）/ 持仓低于阈值 / 后端 is_liquid=false 均视为弱流动 */
  function isContractLiquid(p, th) {
    if (!p || p.price == null) return false;
    if (p.dte != null && p.dte <= 7) return false;
    if (p.oi != null && th > 0 && p.oi < th) return false;
    if (p.is_liquid === false) return false;
    return true;
  }
  function liquidityMapOf(pts) {
    const th = liqThresholdOf(pts);
    const map = {};
    let any = false;
    (pts || []).forEach(p => {
      const ok = isContractLiquid(p, th);
      map[String(p.exp)] = ok;
      if (ok) any = true;
    });
    return { map, th, any };
  }

  function mainContractOf(sym, date) {
    const snap = snapshotAt(sym, date);
    if (snap && snap.main_contract && snap.main_contract.code) {
      const mc = snap.main_contract;
      const c = (snap.contracts || []).find(x => x.code === mc.code);
      return { exp: (c && c.expiry) || String(mc.code).slice(sym.length), price: mc.price, oi: mc.oi, chg_pct: c ? c.chg_pct : null };
    }
    const cv = curveFor(date, sym) || [];
    if (!cv.length) return null;
    const th = liqThresholdOf(cv);
    const liquid = cv.filter(p => isContractLiquid(p, th));
    const pool = liquid.length ? liquid : cv;
    let main = pool[0];
    pool.forEach(c => { if ((c.oi || 0) > (main.oi || 0)) main = c; });
    return { exp: main.exp, price: main.price, oi: main.oi, chg_pct: main.chg_pct };
  }

  /** 指定交易日的相邻月差（统一口径：近月 − 远月）
   *  isLiquid 同时叠加前端流动性规则（OI 阈值 + 临交割 ≤7 天），
   *  保证顶部最大月差与月差表弱化口径完全一致。 */
  function spreadsAt(sym, date) {
    const snap = snapshotAt(sym, date);
    if (snap && Array.isArray(snap.spreads) && snap.spreads.length) {
      const contracts = allContractsAt(sym, date);
      const byExp = {};
      contracts.forEach(c => { byExp[String(c.exp)] = c; });
      const th = liqThresholdOf(contracts);
      const out = [];
      snap.spreads.forEach(s => {
        if (!s || s.scope !== 'adjacent' || s.spread == null) return;
        const ea = String(s.near || '').slice(sym.length);
        const eb = String(s.far || '').slice(sym.length);
        const ca = byExp[ea], cb = byExp[eb];
        const extraLiquid = (ca && cb) ? (isContractLiquid(ca, th) && isContractLiquid(cb, th)) : true;
        out.push({
          ea: ea,
          eb: eb,
          sp: s.spread,
          isLiquid: s.is_liquid !== false && extraLiquid,
          daysGap: s.days_gap,
          ann: s.annualized_roll_yield,
        });
      });
      if (out.length) return out;
    }
    const cv = curveFor(date, sym);
    if (!cv || cv.length < 2) return [];
    const th = liqThresholdOf(cv);
    const out = [];
    for (let i = 0; i < cv.length - 1; i++) {
      const a = cv[i], b = cv[i + 1];
      if (a.price == null || b.price == null) continue;
      const gap = b.dte - a.dte;
      const sp = a.price - b.price;
      out.push({
        ea: a.exp, eb: b.exp,
        sp: +sp.toFixed(3),
        isLiquid: isContractLiquid(a, th) && isContractLiquid(b, th),
        daysGap: gap,
        ann: gap > 0 && b.price ? +(sp / b.price * 365 / gap * 100).toFixed(3) : null,
      });
    }
    return out;
  }

  /** 指定交易日全部有效报价合约（含缺少 DTE 的远月；用于主力跨期组合，避免 5-9/9-1 缺失） */
  function allContractsAt(sym, date) {
    const snap = snapshotAt(sym, date);
    if (snap && Array.isArray(snap.contracts)) {
      const out = [];
      snap.contracts.forEach(c => {
        if (!c || c.price == null) return;
        const exp = c.expiry || String(c.code || '').slice(sym.length);
        if (!exp) return;
        out.push({
          exp: String(exp),
          dte: c.days_to_expiry != null ? c.days_to_expiry : null,
          price: c.price,
          oi: c.oi || 0,
          volume: c.volume,
          is_liquid: c.is_liquid,
          chg_pct: c.chg_pct,
        });
      });
      out.sort((a, b) => String(a.exp) < String(b.exp) ? -1 : String(a.exp) > String(b.exp) ? 1 : 0);
      if (out.length) return out;
    }
    const cv = curveFor(date, sym) || [];
    return cv.map(p => Object.assign({}, p)).sort((a, b) => String(a.exp) < String(b.exp) ? -1 : 1);
  }

  /** 年化展期率（统一快照优先，否则按后端公式在前端同源计算）
   *  流动性过滤开启时：若后端锚定近月为临交割/低流动合约，则跳过它，改取首个流动近月（公式不变）。 */
  function annualizedRollOf(sym, date) {
    const snap = snapshotAt(sym, date);
    const ar = snap && snap.annualized_roll_yield;
    if (ar && ar.value != null) {
      let keep = true;
      if (viewState.liq) {
        const contracts = allContractsAt(sym, date);
        const th = liqThresholdOf(contracts);
        const nearExp = String(ar.near || '').slice(sym.length);
        const cNear = contracts.find(c => String(c.exp) === nearExp);
        if (cNear && !isContractLiquid(cNear, th)) keep = false;
      }
      if (keep) return { value: ar.value, near: ar.near, far: ar.far, days_gap: ar.days_gap, reanchored: false };
    }
    const cv = curveFor(date, sym);
    if (!cv || cv.length < 2) return null;
    const th = liqThresholdOf(cv);
    const liquid = cv.filter(p => isContractLiquid(p, th));
    const near = (liquid.length ? liquid : cv)[0];
    const main = mainContractOf(sym, date);
    let far = main ? cv.find(p => String(p.exp) === String(main.exp)) : null;
    if (!far || far === near || far.dte <= near.dte) far = cv[cv.indexOf(near) + 1] || null;
    if (!far || far.price == null || near.price == null) return null;
    const gap = far.dte - near.dte;
    if (!(gap > 0)) return null;
    const sp = near.price - far.price;
    return { value: +(sp / far.price * 365 / gap * 100).toFixed(3), near: near.exp, far: far.exp, days_gap: gap, reanchored: true };
  }

  /** 首尾价差（近 − 远）；流动性过滤开启时使用流动合约端点 */
  function curveWidthOf(sym, date) {
    const cv = curveFor(date, sym);
    if (!cv || cv.length < 2) return null;
    let pts = cv;
    if (viewState.liq) {
      const th = liqThresholdOf(cv);
      const liquid = cv.filter(p => isContractLiquid(p, th));
      if (liquid.length >= 2) pts = liquid;
    }
    return +(pts[0].price - pts[pts.length - 1].price).toFixed(3);
  }

  function spotInfoOf(sym) {
    const uni = Core.getUnified ? Core.getUnified(sym) : null;
    const b = uni && uni.latest && uni.latest.basis;
    if (b && b.spot != null) {
      return { spot: +b.spot, mainCode: b.main_code || '', asof: b.asof || '', stale: !!b.stale, source: b.source || '' };
    }
    const ob = Core.state.data.basis?.spot?.[sym];
    if (ob && typeof ob === 'object' && ob.spot != null) {
      const main = mainContractOf(sym, latestSnapshotDate(sym));
      return { spot: +ob.spot, mainCode: main ? main.exp : '', asof: Core.state.data.basis?.asof || '', stale: false, source: 'local_basis_js' };
    }
    return null;
  }

  function _emptySeries(ea, eb) {
    return { ea, eb, vals: [], dates: [], last: null, prev: null, d1d: null, d14: null, lo: null, hi: null, avg: null, n: 0 };
  }
  function _statsOf(ea, eb, vals, dates) {
    const n = vals.length;
    const last = n ? vals[n - 1] : null;
    const prev = n >= 2 ? vals[n - 2] : null;
    const avg = n ? vals.reduce((s, v) => s + v, 0) / n : null;
    return {
      ea, eb, vals, dates,
      last, prev,
      d1d: n >= 2 ? +(last - prev).toFixed(3) : null,
      d14: n >= 2 ? +(last - vals[Math.max(0, n - 15)]).toFixed(3) : null,
      lo: n ? Math.min(...vals) : null,
      hi: n ? Math.max(...vals) : null,
      avg: avg != null ? +avg.toFixed(3) : null,
      n,
    };
  }
  /** 组合全历史序列（按品种缓存，回放时仅切片，避免逐帧重算） */
  function pairSeriesAll(sym, ea, eb) {
    if (seriesCache.sym !== sym) seriesCache = { sym: sym, byKey: {} };
    const k = String(ea) + '|' + String(eb);
    if (seriesCache.byKey[k]) return seriesCache.byKey[k];
    const vals = [], dates = [];
    snapshotDatesOf(sym).forEach(d => {
      const cv = allContractsAt(sym, d);
      if (!cv || cv.length < 2) return;
      const a = cv.find(p => String(p.exp) === String(ea));
      const b = cv.find(p => String(p.exp) === String(eb));
      if (!a || !b || a.price == null || b.price == null) return;
      vals.push(+(a.price - b.price).toFixed(3)); // 统一口径：近 − 远
      dates.push(d);
    });
    const full = { ea, eb, vals, dates };
    seriesCache.byKey[k] = full;
    return full;
  }
  /** 截取截至 endDate 的最近 days 个样本 */
  function spreadSeries(sym, ea, eb, endDate, days) {
    const full = pairSeriesAll(sym, ea, eb);
    let endIdx = full.dates.length - 1;
    if (endDate) {
      endIdx = -1;
      for (let i = full.dates.length - 1; i >= 0; i--) {
        if (full.dates[i] <= endDate) { endIdx = i; break; }
      }
    }
    if (endIdx < 0) return _emptySeries(ea, eb);
    const start = Math.max(0, endIdx + 1 - (days && days > 0 ? days : endIdx + 1));
    return _statsOf(ea, eb, full.vals.slice(start, endIdx + 1), full.dates.slice(start, endIdx + 1));
  }
  function percentileRank(vals, cur) {
    if (!vals || !vals.length || cur == null) return null;
    let le = 0;
    vals.forEach(v => { if (v <= cur) le++; });
    return le / vals.length * 100;
  }
  function analysisHopOf(an, ea, eb) {
    const hops = (an && an.hops) || [];
    return hops.find(h => String(h.ea) === String(ea) && String(h.eb) === String(eb)) || null;
  }
  function shapeFromSpreads(spreads) {
    if (!spreads || !spreads.length) return '';
    const all = spreads.filter(s => s.sp != null);
    if (!all.length) return '';
    if (all.every(s => s.sp > 0)) return 'back';
    if (all.every(s => s.sp < 0)) return 'cont';
    return 'mixed';
  }

  /* ============ 日期选择状态 ============ */
  const sel = {
    hidden: {},           // hidden[date] = true
    dates: [],            // 排好序的有效日期（排除 hidden）
    dragging: false,
    dragStart: null,      // {y,m,d}
    hoverDate: null,
    oiVisible: true,       // 持仓量右轴可见
  };

  /* ============ 一屏驾驶舱：关键曲线 / 流动性过滤 / 月差联动状态 ============ */
  const KEY_OFFSETS = [0, -1, -5, -20];
  const KEY_STYLES = {
    '0':   { col: '#8B5CF6', width: 2.6, dash: '',        op: 1.0,  label: '今日' },
    '-1':  { col: '#38BDF8', width: 1.6, dash: '',        op: 0.95, label: 'T-1' },
    '-5':  { col: '#F59E0B', width: 1.5, dash: '6 4',     op: 0.95, label: 'T-5' },
    '-20': { col: '#94A3B8', width: 1.6, dash: '1.5 3.5', op: 0.9,  label: 'T-20' },
  };
  const viewState = { custom: false, liq: true, spreadMode: 'main' };
  let selectedHop = null;       // 持久联动：{ ea, eb, sp, label }
  let selectedPairKey = null;   // 持久选中月差（横截面/回放重建后恢复）
  let spreadRowIndex = {};      // exp → { row, hop }（主图 → 月差表反向联动）

  /** 取最近 4 个关键交易日：今日 / T-1 / T-5 / T-20 */
  function keyDatesOf(dsAll) {
    const out = [];
    KEY_OFFSETS.forEach(off => {
      const idx = dsAll.length - 1 + off;
      if (idx >= 0 && idx < dsAll.length) {
        const d = dsAll[idx];
        if (!out.some(x => x.date === d)) out.push({ date: d, off: off });
      }
    });
    out.sort((a, b) => a.date < b.date ? -1 : 1);
    return out;
  }

  function initSel() {
    const data = Core.state.data.snapshots;
    if (!data) return;
    sel.hidden = {};
    const all = snapshotDatesOf(Core.state.symbol);
    if (all.length > MAX_SERIES) {
      const keep = new Set(all.slice(-MAX_SERIES));
      all.forEach(d => { if (!keep.has(d)) sel.hidden[d] = true; });
    }
    selRecompute();
    updateCalCount();
  }

  function selRecompute() {
    const data = Core.state.data.snapshots;
    if (!data) return;
    const all = snapshotDatesOf(Core.state.symbol);
    sel.dates = all.filter(d => !sel.hidden[d] && curveFor(d, Core.state.symbol));
  }

  /* ============ SVG 主图渲染 ============ */
  let svgEl = null;
  let chartWrap = null;
  let chartHud = null;
  let chartEmpty = null;
  let curveSvgNS = false;
  let playState = { on: false, raf: 0, pos: 0, t0: 0, speed: 1, playing: false };
  let playData = null;
  let playLayout = null;
  let prevSize = { w: 0, h: 0 };
  let resizeObs = null;
  let isPlayMode = false;
  let lastFrameDate = null;      // 回放帧日期（只在变化时刷新右栏，避免逐动画帧重绘）

  const LAYOUT = {
    padL: 58, padT: 22, padB: 34, padR: 62,
  };

  function getSvgSize() {
    if (!chartWrap) return { w: 400, h: 200 };
    const rect = chartWrap.getBoundingClientRect();
    return { w: Math.max(200, Math.round(rect.width)), h: Math.max(120, Math.round(rect.height)) };
  }

  /* 核心：绘制多日对比静态图 */
  function renderStaticUnsafe(W, H) {
    if (!svgEl) return;
    const data = Core.state.data.snapshots;
    if (!data || !data.dates || Core.state.symbol) selRecompute();
    if (!sel.dates.length) { showEmpty('无可用曲线数据'); return; }

    const pal = getPal() || {};
    const showOI = sel.oiVisible;
    const showWatermark = false;
    const W2 = W, H2 = H;

    if (H2 < 100 || W2 < 200) return;
    const narrow = W2 < 430;
    // padR 预留右侧末端价格标签空间（不再让标签漂浮到图外/压住 OI 轴）
    const padR = showOI ? (narrow ? 56 : 66) : (narrow ? 48 : 56);
    const padL = narrow ? 50 : 58, padT = 18, padB = 32;
    const plotW = W2 - padL - padR, plotH = H2 - padT - padB;

    // 1. 曲线日期集合：默认仅 4 条关键曲线（今日/T-1/T-5/T-20）；
    //    用户在日历中显式选择日期时，才渲染自定义多日对比
    const dsAll = [...sel.dates].sort();
    let keyEntries = null;
    let dsPlot;
    if (viewState.custom) {
      dsPlot = dsAll.length > MAX_SERIES ? dsAll.slice(-MAX_SERIES) : dsAll;
    } else {
      keyEntries = keyDatesOf(dsAll);
      dsPlot = keyEntries.map(k => k.date);
    }

    const curves = [];
    dsPlot.forEach((d, idx) => {
      const cv = curveFor(d, Core.state.symbol);
      if (cv && cv.length > 1) {
        const entry = keyEntries ? keyEntries.find(k => k.date === d) : null;
        curves.push({ date: d, pts: cv, col: colorFor(idx, dsPlot.length), idxInAll: dsAll.indexOf(d), off: entry ? entry.off : null });
      }
    });
    if (curves.length < 1) { showEmpty('无可用曲线'); return; }

    // 2. 横轴 = 所选区间内「实际有交易数据」的全部合约月份（并集）
    //    不再固定使用最新一天的挂牌合约；跨年/换月时横轴随所选区间自动迭代。
    const latest = curves[curves.length - 1];
    const axisSet = new Set();
    curves.forEach(c => c.pts.forEach(p => {
      const ex = String(p.exp == null ? '' : p.exp);
      if (p.price != null && /^\d{4}$/.test(ex) && isFinite(expMonthValue(ex))) axisSet.add(ex);
    }));
    const axisExps = [...axisSet].sort((a, b) => expMonthValue(a) - expMonthValue(b));
    const grid = axisExps.map(expMonthValue);
    const n = grid.length;
    if (!n) { showEmpty('所选区间无有效合约'); return; }
    // 合成参考帧：保留 exp / dte(=月序) 接口，兼容悬停、月差高亮与末端标签
    const latestByExp = {};
    latest.pts.forEach(p => { if (p.exp != null) latestByExp[String(p.exp)] = p; });
    const refF = {
      pts: axisExps.map(ex => {
        const lp = latestByExp[ex];
        return { exp: ex, dte: expMonthValue(ex), realDte: lp && lp.dte != null ? lp.dte : null };
      })
    };

    // 3. 流动性：默认开启弱化模式（低持仓 / 临交割合约以灰虚线弱化，不参与 KPI 最大月差）
    const oiByExp = {};
    latest.pts.forEach(p => { oiByExp[String(p.exp)] = p.oi || 0; });
    const liqInfo = liquidityMapOf(latest.pts);
    const liqTh = liqInfo.th;
    const liqActive = !!viewState.liq && liqInfo.any;
    function isLiquidExp(exp) {
      if (!liqActive) return true;
      const v = liqInfo.map[String(exp)];
      return v == null ? true : v; // 已到期/历史合约不在最新帧中 → 不做弱化
    }

    // 4. 值域：X 轴覆盖所选区间实际交易过的全部合约月份；Y 轴只由流动合约决定
    let pLo = Infinity, pHi = -Infinity, oiMax = 0;
    curves.forEach(c => c.pts.forEach(p => {
      if ((p.oi || 0) > oiMax) oiMax = p.oi;
      if (liqActive && !isLiquidExp(p.exp)) return;
      if (p.price == null) return;
      if (p.price < pLo) pLo = p.price;
      if (p.price > pHi) pHi = p.price;
    }));
    if (!isFinite(pLo) || !isFinite(pHi)) { // 过滤后为空 → 退回完整值域，避免空图
      curves.forEach(c => c.pts.forEach(p => {
        if (p.price == null) return;
        if (p.price < pLo) pLo = p.price;
        if (p.price > pHi) pHi = p.price;
      }));
    }
    let tLo = grid[0], tHi = grid[n - 1];
    if (pLo === pHi) { const e = Math.abs(pLo) * 0.03 + 1; pLo -= e; pHi += e; }

    // 4.1 现货基准线：仅当现货与期货曲线处于同一量级时绘制，避免跨品种/跨单位口径污染坐标轴
    const spotInfo = spotInfoOf(Core.state.symbol);
    let spotDrawable = null;
    if (spotInfo && spotInfo.spot > 0 && isFinite(pLo) && isFinite(pHi)) {
      const span = (pHi - pLo) || Math.abs(pHi) * 0.02 || 1;
      const mid = (pHi + pLo) / 2;
      if (Math.abs(spotInfo.spot - mid) <= span * 0.75) {
        pLo = Math.min(pLo, spotInfo.spot);
        pHi = Math.max(pHi, spotInfo.spot);
        spotDrawable = spotInfo;
      }
    }

    const tk = niceTicks(pLo, pHi, 5);
    const oiTk = niceTicks(0, Math.max(oiMax, 1), 4);
    const tPad = Math.max(0.15, (tHi - tLo) * 0.02);
    tLo -= tPad; tHi += tPad;

    // 4. 坐标变换
    function xF(t) { return padL + plotW * (t - tLo) / (tHi - tLo); }
    function yF(v) { return padT + plotH * (1 - (v - tk.lo) / (tk.hi - tk.lo)); }
    const oiTop = oiTk.hi || 1;

    // 5. 构造 SVG
    let s = '';
    // defs
    s += '<defs><filter id="tsGlow" x="-40%" y="-40%" width="180%" height="180%"><feGaussianBlur stdDeviation="3"/></filter></defs>';

    // Y 网格（价格轴）
    pal.grid = pal.grid || 'rgba(100,116,139,0.42)';
    pal.tick = pal.tick || '#475569';
    pal.primary = pal.primary || '#0F172A';
    pal.secondary = pal.secondary || '#475569';
    const isDark = (document.documentElement.dataset.theme || 'dark') !== 'light';
    const gridCol = isDark ? 'rgba(51,65,85,0.45)' : 'rgba(148,163,184,0.35)';
    const axisCol = isDark ? '#334155' : '#CBD5E1';
    const textSec = isDark ? '#64748B' : '#475569';
    const textPri = isDark ? '#CBD5E1' : '#1E293B';
    const axisBorder = isDark ? '#1E273B' : '#CBD5E1';
    const wmCol = isDark ? 'rgba(203,213,225,0.04)' : 'rgba(30,41,59,0.04)';

    tk.ticks.forEach(v => {
      const y = yF(v);
      s += '<line x1="' + padL + '" y1="' + y.toFixed(1) + '" x2="' + (padL + plotW) + '" y2="' + y.toFixed(1) + '" stroke="' + gridCol + '" stroke-width="0.5"/>';
      s += '<text x="' + (padL - 6) + '" y="' + y.toFixed(1) + '" text-anchor="end" dominant-baseline="central" font-size="10.5" fill="' + textSec + '" font-family="' + SVG_MONO + '">' + fmtNum(v, 0) + '</text>';
    });

    // 边框
    s += '<line x1="' + padL + '" y1="' + padT + '" x2="' + padL + '" y2="' + (padT + plotH) + '" stroke="' + axisBorder + '" stroke-width="0.8"/>';
    s += '<line x1="' + padL + '" y1="' + (padT + plotH) + '" x2="' + (padL + plotW) + '" y2="' + (padT + plotH) + '" stroke="' + axisBorder + '" stroke-width="0.8"/>';
    if (showOI) s += '<line x1="' + (padL + plotW) + '" y1="' + padT + '" x2="' + (padL + plotW) + '" y2="' + (padT + plotH) + '" stroke="' + axisBorder + '" stroke-width="0.8"/>';

    // 轴标签
    s += '<text x="' + padL + '" y="' + (padT - 6) + '" text-anchor="start" font-size="10" fill="' + textSec + '">期货价格</text>';
    if (showOI) s += '<text x="' + (padL + plotW) + '" y="' + (padT - 6) + '" text-anchor="end" font-size="10" fill="' + textSec + '">持仓量</text>';

    // X 网格（按合约月份；合约较多时隔一个画一条，避免糊在一起）
    const xEvery = n > 18 ? 2 : 1;
    axisExps.forEach((ex, i) => {
      if (i % xEvery !== 0) return;
      const x = xF(grid[i]);
      s += '<line x1="' + x.toFixed(1) + '" y1="' + padT + '" x2="' + x.toFixed(1) + '" y2="' + (padT + plotH) + '" stroke="' + gridCol + '" stroke-width="0.35" stroke-dasharray="2 2"/>';
    });

    // 历史 10–90% 区间 + 中位线（机构期限结构扇形）
    // 口径：全部历史快照（不含最新日），按参考帧合约对齐；开启流动性过滤时剔除僵尸合约列
    const histDates = snapshotDatesOf(Core.state.symbol);
    const bandPts = [];
    for (let r = 0; r < n; r++) {
      const exp = String(refF.pts[r].exp);
      if (!isLiquidExp(exp)) continue;
      const vals = [];
      histDates.forEach(d => {
        if (d >= latest.date) return; // 仅历史，不含今日
        const cv = curveFor(d, Core.state.symbol);
        if (!cv) return;
        const p = cv.find(x => String(x.exp) === exp);
        if (p && p.price != null) vals.push(p.price);
      });
      if (vals.length >= 5) {
        vals.sort((a, b) => a - b);
        const q = f => vals[Math.min(vals.length - 1, Math.max(0, Math.floor((vals.length - 1) * f)))];
        bandPts.push({ r: r, p10: q(0.1), p50: q(0.5), p90: q(0.9) });
      }
    }
    if (bandPts.length >= 2) {
      let up = '', down = '', med = '';
      bandPts.forEach((b, i) => {
        const x = xF(grid[b.r]).toFixed(1);
        up += (i ? ' L' : 'M') + x + ' ' + yF(b.p90).toFixed(1);
        med += (i ? ' L' : 'M') + x + ' ' + yF(b.p50).toFixed(1);
      });
      for (let i = bandPts.length - 1; i >= 0; i--) {
        const x = xF(grid[bandPts[i].r]).toFixed(1);
        down += ' L' + x + ' ' + yF(bandPts[i].p10).toFixed(1);
      }
      const bandFill = isDark ? 'rgba(139,92,246,0.10)' : 'rgba(59,130,246,0.08)';
      s += '<path d="' + up + down + ' Z" fill="' + bandFill + '" stroke="none"/>';
      s += '<path d="' + med + '" fill="none" stroke="' + (isDark ? '#94A3B8' : '#64748B') + '" stroke-width="1" stroke-dasharray="4 3" opacity="0.6"/>';
    }

    // 水印
    if (showWatermark) {
      const symName = Core.state.symbol || '';
      const nm = (Core.state.data.snapshots?.products?.[symName]?.name) || symName;
      s += '<text x="' + (padL + plotW / 2).toFixed(1) + '" y="' + (padT + plotH / 2).toFixed(1) + '" text-anchor="middle" font-size="30" font-weight="700" fill="' + wmCol + '" font-family="' + SVG_MONO + '">' + esc(nm) + '  ' + esc(symName) + '</text>';
    }

    // OI 右轴刻度 + 柱
    if (showOI && oiMax > 0) {
      oiTk.ticks.forEach(v => {
        const oy = padT + plotH - plotH * (v / oiTop);
        s += '<text x="' + (padL + plotW + 6) + '" y="' + oy.toFixed(1) + '" text-anchor="start" dominant-baseline="central" font-size="10" fill="' + textSec + '" font-family="' + SVG_MONO + '">' + fmtNumShort(Math.round(v)) + '</text>';
      });
      // 仅最新帧 OI 柱（流动性过滤开启时剔除僵尸合约）
      const latestCV = curves[curves.length - 1];
      const oiFill = isDark ? 'rgba(148,163,184,0.24)' : 'rgba(100,116,139,0.18)';
      const barW = Math.max(4, Math.min(14, (plotW / Math.max(1, n)) * 0.32));
      latestCV.pts.forEach(p => {
        if (!isLiquidExp(p.exp)) return;
        // 按合约月份找横轴位置（同一合约跨日期月份不变）
        const gridIdx = axisExps.indexOf(String(p.exp));
        if (gridIdx < 0) return;
        const bx = xF(grid[gridIdx]);
        const hh = Math.max(0, plotH * (p.oi || 0) / oiTop);
        if (hh > 0) {
          s += '<rect x="' + (bx - barW / 2).toFixed(1) + '" y="' + (padT + plotH - hh).toFixed(1) + '" width="' + barW.toFixed(1) + '" height="' + hh.toFixed(1) + '" rx="1.5" fill="' + oiFill + '" />';
        }
      });
    }

    // X 轴合约标签：使用所选区间实际交易过的合约名（最新帧有该合约时才附到期天数）
    const avgGap = n > 1 ? plotW / (n - 1) : plotW;
    const showDte = avgGap >= 26;
    const expEvery = avgGap < 30 ? 2 : 1;
    for (let r = 0; r < n; r++) {
      const rc = refF.pts[r];
      if (rc.exp == null) continue;
      const tx = xF(grid[r]);
      if (r % expEvery === 0) {
        const lab = fmtExpFull(rc.exp);
        s += '<text x="' + tx.toFixed(1) + '" y="' + (padT + plotH + 12) + '" text-anchor="middle" font-size="10" fill="' + textSec + '" font-family="' + SVG_MONO + '">' + esc(lab) + '</text>';
      }
      if (showDte && rc.realDte != null) {
        const dte = Math.round(rc.realDte);
        s += '<text x="' + tx.toFixed(1) + '" y="' + (padT + plotH + 23) + '" text-anchor="middle" font-size="9" fill="' + (isDark ? '#64748B' : '#94A3B8') + '" font-family="' + SVG_MONO + '">' + dte + '天</text>';
      }
    }

    // 关键曲线（从老到新，今日最上）—— 默认 4 条：今日粗实线 / T-1 细实线 / T-5 虚线 / T-20 点线
    // 流动性过滤开启时：流动合约走实线，低流动/临交割合约走灰色虚线弱化（不隐藏，保持诚实展示）
    const totalCurves = curves.length;
    const weakCol = isDark ? '#64748B' : '#94A3B8';
    curves.forEach((c, idx) => {
      // 采样到参考帧网格（对齐 x）
      const fmap = {};
      c.pts.forEach(p => { if (p.exp != null) fmap[String(p.exp)] = p; });
      let dMain = '', penMain = false, dWeak = '', penWeak = false;
      for (let r = 0; r < n; r++) {
        const rc = refF.pts[r];
        const pc = rc.exp != null ? fmap[String(rc.exp)] : null;
        if (!pc || pc.price == null || pc.price < tk.lo || pc.price > tk.hi) { penMain = false; penWeak = false; continue; }
        const weak = liqActive && !isLiquidExp(rc.exp);
        const x = xF(grid[r]).toFixed(1), y = yF(pc.price).toFixed(1);
        if (weak) {
          dWeak += penWeak ? ' L' + x + ' ' + y : ' M' + x + ' ' + y;
          penWeak = true; penMain = false;
        } else {
          dMain += penMain ? ' L' + x + ' ' + y : ' M' + x + ' ' + y;
          penMain = true; penWeak = false;
        }
      }
      if (dMain) {
        let col = c.col, sw, opacity, dash = '';
        if (keyEntries) {
          const st = KEY_STYLES[String(c.off)] || KEY_STYLES['-20'];
          col = st.col; sw = st.width; opacity = st.op; dash = st.dash;
        } else {
          // 自定义多日对比：沿用冷色带 + 年龄衰减
          const isLatest = idx === totalCurves - 1;
          opacity = 0.85;
          if (totalCurves === 1) opacity = 1.0;
          else if (isLatest) opacity = 1.0;
          else {
            const age = totalCurves - 1 - idx;
            if (age <= 1) opacity = 0.82;
            else if (age <= 3) opacity = 0.60;
            else if (age <= 7) opacity = 0.35;
            else opacity = 0.18;
          }
          sw = isLatest ? 2.5 : 1.2;
        }
        const dashAttr = dash ? ' stroke-dasharray="' + dash + '"' : '';
        s += '<path d="' + dMain + '" fill="none" stroke="' + col + '" stroke-width="' + sw + '" stroke-linejoin="round" stroke-linecap="round" opacity="' + opacity + '" class="tsCurveLine" data-date="' + esc(c.date) + '"' + dashAttr + '/>';
      }
      if (dWeak) {
        s += '<path d="' + dWeak + '" fill="none" stroke="' + weakCol + '" stroke-width="1.1" stroke-dasharray="3 3" stroke-linejoin="round" stroke-linecap="round" opacity="0.55" class="tsCurveWeak" data-date="' + esc(c.date) + '"/>';
      }
    });

    // 最新帧点：流动=实心；低流动=空心灰点弱化
    latest.pts.forEach(p => {
      if (p.price == null || p.price < tk.lo || p.price > tk.hi) return;
      const r = refF.pts.findIndex(rp => String(rp.exp) === String(p.exp));
      if (r < 0) return;
      const cx = xF(grid[r]).toFixed(1), cy = yF(p.price).toFixed(1);
      if (liqActive && !isLiquidExp(p.exp)) {
        s += '<circle cx="' + cx + '" cy="' + cy + '" r="2.2" fill="none" stroke="' + weakCol + '" stroke-width="1" opacity="0.65" class="tsCurveDot is-weak" data-exp="' + esc(p.exp) + '" data-weak="1"/>';
      } else {
        s += '<circle cx="' + cx + '" cy="' + cy + '" r="2.5" fill="' + (keyEntries ? KEY_STYLES['0'].col : latest.col) + '" stroke="' + (isDark ? '#0A0D14' : '#FFFFFF') + '" stroke-width="1" class="tsCurveDot" data-exp="' + esc(p.exp) + '"/>';
      }
    });

    // 末端最新价格标签：紧贴最后一个有效（流动且在可视区间内）数据点右侧
    let lastValid = null, lastValidR = -1;
    for (let r = n - 1; r >= 0; r--) {
      const rc = refF.pts[r];
      if (rc.exp == null) continue;
      const pc = latest.pts.find(x => String(x.exp) === String(rc.exp));
      if (!pc || pc.price == null || pc.price < tk.lo || pc.price > tk.hi) continue;
      if (liqActive && !isLiquidExp(rc.exp)) continue;
      lastValid = pc; lastValidR = r; break;
    }
    if (lastValid && lastValidR >= 0) {
      const lx0 = xF(grid[lastValidR]), ly0 = yF(lastValid.price);
      const tag = fmtNum(lastValid.price, 0);
      const tagW = tag.length * 5.8 + 4;
      let tx = lx0 + 8, anchor = 'start';
      // 右侧空间不足（或会压住 OI 轴刻度）时翻到点左侧，仍紧贴数据点
      if (tx + tagW > padL + plotW - 2) { tx = lx0 - 8; anchor = 'end'; }
      const endCol = keyEntries ? KEY_STYLES['0'].col : latest.col;
      s += '<text x="' + tx.toFixed(1) + '" y="' + (ly0 + 3.4).toFixed(1) + '" text-anchor="' + anchor + '" font-size="9.5" font-weight="700" fill="' + endCol + '" font-family="' + SVG_MONO + '" paint-order="stroke" stroke="' + (isDark ? '#0A0D14' : '#FFFFFF') + '" stroke-width="2.4">' + tag + '</text>';
    }

    // 现货基准线（在曲线之上绘制，保证标签与虚线可见；量级差异过大时已在值域阶段隐藏）
    if (spotDrawable) {
      const sy = yF(spotDrawable.spot);
      const spotCol = isDark ? '#2DD4BF' : '#0D9488';
      const spotBg = isDark ? '#0A0D14' : '#FFFFFF';
      const spotLbl = '现货 ' + fmtNum(spotDrawable.spot, 0);
      s += '<g><line x1="' + padL + '" y1="' + sy.toFixed(1) + '" x2="' + (padL + plotW) + '" y2="' + sy.toFixed(1) + '" stroke="' + spotCol + '" stroke-width="1" stroke-dasharray="5 4" opacity="0.9"/>';
      s += '<text x="' + (padL + plotW - 4) + '" y="' + (sy - 4).toFixed(1) + '" text-anchor="end" font-size="9.5" font-weight="700" fill="' + spotCol + '" font-family="' + SVG_MONO + '" paint-order="stroke" stroke="' + spotBg + '" stroke-width="2.6">' + esc(spotLbl) + '</text>';
      s += '<title>现货基准线：' + esc(spotLbl) + (spotDrawable.asof ? '（现货 ' + esc(spotDrawable.asof) + '）' : '') + '；基差 = 现货 − 主力</title></g>';
    }

    /* ============ 月差联动高亮层（点击/悬停月差表 → 主图两个合约节点 + 价差标注） ============ */
    s += '<g id="tsSpreadG"></g>';

    /* ============ Hover 交互层（与原版工作台对齐） ============ */
    const hCol = isDark ? '#64748B' : '#94A3B8';
    s += '<line id="hxcursor" x1="0" y1="' + padT + '" x2="0" y2="' + (padT + plotH) + '" stroke="' + hCol + '" stroke-width="0.8" stroke-dasharray="3 3" opacity="0"/>';
    s += '<line id="hycursor" x1="' + padL + '" y1="0" x2="' + (padL + plotW) + '" y2="0" stroke="' + hCol + '" stroke-width="0.6" stroke-dasharray="3 3" opacity="0"/>';
    s += '<g id="hGroup"></g>';
    s += '<rect id="hcatch" x="' + padL + '" y="' + padT + '" width="' + plotW + '" height="' + plotH + '" fill="transparent" style="cursor:crosshair"/>';

    svgEl.setAttribute('viewBox', '0 0 ' + W2 + ' ' + H2);
    svgEl.innerHTML = s;

    // 暴露坐标函数供 HUD / 悬停 / 月差联动用
    svgEl._xF = xF;
    svgEl._yF = yF;
    svgEl._grid = grid;
    svgEl._curves = curves;
    svgEl._refF = refF;
    svgEl._latestCV = latest;
    svgEl._oiByExp = oiByExp;
    svgEl._liqTh = liqTh;
    svgEl._liqActive = liqActive;
    svgEl._liqMap = liqInfo.map;
    svgEl._spot = spotDrawable;
    svgEl._tk = tk;
    svgEl._oiTk = oiTk;
    svgEl._isDark = isDark;
    svgEl._plotBox = { padL, padT, plotW, plotH };
    svgEl._selDates = curves.map(c => c.date).sort();

    /* ============ 绑定 Hover / 点击 事件（原版工作台对齐） ============ */
    const hcatch = svgEl.querySelector('#hcatch');
    if (hcatch) {
      // 移除旧绑定（防止 renderStatic 被多次调用时事件叠加）
      hcatch.removeEventListener('pointermove', onMainHover);
      hcatch.removeEventListener('pointerdown', onMainHover);
      hcatch.removeEventListener('pointerleave', clearMainHover);
      hcatch.removeEventListener('pointercancel', clearMainHover);
      hcatch.removeEventListener('click', onMainClick);
      hcatch.addEventListener('pointermove', onMainHover);
      hcatch.addEventListener('pointerdown', onMainHover);
      hcatch.addEventListener('pointerleave', clearMainHover);
      hcatch.addEventListener('pointercancel', clearMainHover);
      hcatch.addEventListener('click', onMainClick);
    }

    // 重绘后恢复持久化的月差联动高亮（播放态除外）
    if (!isPlayMode) drawSpreadHighlight(selectedHop);

    // 隐藏 empty，显示 chart
    if (chartEmpty) chartEmpty.classList.add('hidden');
  }

  /* ============ 主图十字光标 + 富 Tooltip ============ */
  function renderStatic(W, H) {
    return window.QuantApp.safeMount('tsSubCurve', function () { return renderStaticUnsafe(W, H); }, '期限结构 · 曲线');
  }

  function onMainHover(e) {
    const svgEl = e.currentTarget.parentElement;
    const pd = svgEl._plotBox;
    if (!pd) return;
    const rect = svgEl.getBoundingClientRect();
    const xScale = parseFloat(svgEl.getAttribute('viewBox').split(' ')[2]) / rect.width;
    const yScale = parseFloat(svgEl.getAttribute('viewBox').split(' ')[3]) / rect.height;
    const px = (e.clientX - rect.left) * xScale;
    const py = (e.clientY - rect.top) * yScale;
    if (px < pd.padL || px > pd.padL + pd.plotW || py < pd.padT || py > pd.padT + pd.plotH) return;

    const grid = svgEl._grid;
    const curves = svgEl._curves;
    const refF = svgEl._refF;
    if (!grid || !curves || !refF) return;

    // 用 xF 反算：哪个 grid 元素最接近 px
    const xF = svgEl._xF, yF = svgEl._yF;
    let bestIdx = 0, bestD = Infinity;
    for (let i = 0; i < grid.length; i++) {
      const d = Math.abs(xF(grid[i]) - px);
      if (d < bestD) { bestD = d; bestIdx = i; }
    }
    if (bestIdx < 0 || bestIdx >= grid.length) return;

    const expAt = refF.pts[bestIdx]?.exp;
    if (expAt == null) return;
    const colX = xF(grid[bestIdx]);
    // 主图 → 月差表反向联动：高亮包含该合约的月差行
    syncSpreadRowHot(expAt);

    // 贯穿竖线 + 横线
    const hx = svgEl.querySelector('#hxcursor');
    const hy = svgEl.querySelector('#hycursor');
    if (hx) { hx.setAttribute('x1', colX); hx.setAttribute('x2', colX); hx.setAttribute('opacity', '1'); }
    if (hy) { hy.setAttribute('y1', py); hy.setAttribute('y2', py); hy.setAttribute('opacity', '1'); }

    // 高亮环组（每条曲线在当前 exp 处的点 + 数字标签）
    const g = svgEl.querySelector('#hGroup');
    if (g) {
      let inner = '';
      curves.forEach((c) => {
        const fmap = {};
        c.pts.forEach(p => { if (p.exp != null) fmap[String(p.exp)] = p; });
        const pc = fmap[String(expAt)];
        if (!pc || pc.price == null) return;
        const cy = yF(pc.price);
        inner += '<circle cx="' + colX.toFixed(1) + '" cy="' + cy.toFixed(1) + '" r="6" fill="none" stroke="' + c.col + '" stroke-width="1.6" opacity="0.85"/>';
      });
      g.innerHTML = inner;
    }

    // 富 Tooltip (tsChartHud) — 贴合图表边界的碰撞检测：靠近右缘向左翻、靠近底部向上翻，
    // 始终为 X 轴标签与底部图例预留安全区，绝不遮挡。
    const hud = document.getElementById('tsChartHud');
    if (hud) {
      const wrapRect = (chartWrap || svgEl.parentElement).getBoundingClientRect();
      // 构建 HUD 内容：合约名 + 每条曲线的价格（收紧行距）
      let rows = curves.map((c) => {
        const fmap = {};
        c.pts.forEach(p => { if (p.exp != null) fmap[String(p.exp)] = p; });
        const pc = fmap[String(expAt)];
        if (!pc || pc.price == null) return null;
        const dot = '<span style="display:inline-block;width:7px;height:7px;border-radius:50%;background:' + c.col + ';vertical-align:middle;margin-right:4px;"></span>';
        const val = fmtNum(pc.price, 0);
        const dte = c.date ? c.date.slice(5).replace('-', '/') : '';
        return '<div style="display:flex;justify-content:space-between;gap:10px;line-height:1.28;padding:0.5px 0;">' + dot + '<span style="color:var(--text-muted);">' + esc(dte) + '</span>' + '<span style="color:var(--text-primary);font-weight:600;">' + val + '</span></div>';
      }).filter(Boolean);
      const expLbl = fmtExpFull(expAt);
      hud.innerHTML = '<div style="font-weight:700;margin-bottom:3px;color:var(--accent);">▸ ' + expLbl + '</div>' + rows.join('');
      hud.classList.remove('hidden');
      const hudW = Math.min(240, Math.max(150, hud.offsetWidth || 180));
      const bottomSafe = 62; // 为 X 轴两行日期标签 + 图例留白
      const maxH = Math.max(48, Math.min(240, wrapRect.height - 16 - bottomSafe));
      hud.style.maxHeight = maxH + 'px';
      hud.style.overflowY = 'auto';
      const anchorX = colX / xScale;
      let leftPx = anchorX + 14;
      if (leftPx + hudW > wrapRect.width - 8) leftPx = anchorX - hudW - 14; // 右侧放不下 → 翻到左侧
      leftPx = Math.max(8, Math.min(leftPx, Math.max(8, wrapRect.width - hudW - 8)));
      hud.style.left = leftPx + 'px';
      hud.style.top = '10px';
      hud.classList.remove('hidden');
    }
  }
  function clearMainHover() {
    const svgEl = document.getElementById('tsChart');
    if (!svgEl) return;
    const hx = svgEl.querySelector('#hxcursor');
    const hy = svgEl.querySelector('#hycursor');
    const g = svgEl.querySelector('#hGroup');
    if (hx) hx.setAttribute('opacity', '0');
    if (hy) hy.setAttribute('opacity', '0');
    if (g) g.innerHTML = '';
    const hud = document.getElementById('tsChartHud');
    if (hud) hud.classList.add('hidden');
    syncSpreadRowHot(null);
  }

  /* ============ 主图 → 月差表：点击合约节点选中相邻月差段 ============ */
  function onMainClick(e) {
    const svg = e.currentTarget.parentElement;
    const pd = svg && svg._plotBox;
    if (!pd) return;
    const rect = svg.getBoundingClientRect();
    const vb = (svg.getAttribute('viewBox') || '0 0 1 1').split(' ');
    const xScale = parseFloat(vb[2]) / rect.width;
    const px = (e.clientX - rect.left) * xScale;
    if (px < pd.padL || px > pd.padL + pd.plotW) return;
    const grid = svg._grid, xF = svg._xF, refF = svg._refF;
    if (!grid || !xF || !refF) return;
    let best = 0, bd = Infinity;
    for (let i = 0; i < grid.length; i++) {
      const d = Math.abs(xF(grid[i]) - px);
      if (d < bd) { bd = d; best = i; }
    }
    const expAt = refF.pts[best] ? refF.pts[best].exp : null;
    if (expAt == null) return;
    const hit = spreadRowIndex[String(expAt)];
    if (hit && hit.row && hit.row.isConnected) hit.row.click();
  }

  /* 主图 ↔ 月差表：行高亮同步（hot） */
  function syncSpreadRowHot(expAt) {
    const tbody = document.getElementById('tsSpreadTbody');
    if (!tbody) return;
    const key = expAt == null ? '' : String(expAt);
    Array.prototype.forEach.call(tbody.querySelectorAll('tr[data-ea]'), tr => {
      tr.classList.toggle('hot', !!key && (tr.dataset.ea === key || tr.dataset.eb === key));
    });
  }

  /* ============ 月差联动高亮：两个合约节点 + 价差标注 ============ */
  function drawSpreadHighlight(hop) {
    if (!svgEl) return;
    const g = svgEl.querySelector('#tsSpreadG');
    if (!g) return;
    g.innerHTML = '';
    if (!hop || isPlayMode) return;
    const cv = svgEl._latestCV, refF = svgEl._refF, xF = svgEl._xF, yF = svgEl._yF, pb = svgEl._plotBox;
    if (!cv || !refF || !xF || !yF || !pb) return;
    // 流动性过滤开启时，被弱化的合约节点不再标注（口径与顶部最大月差一致）
    if (viewState.liq && svgEl._liqActive && svgEl._liqMap) {
      const oa = svgEl._liqMap[String(hop.ea)];
      const ob = svgEl._liqMap[String(hop.eb)];
      if (oa === false || ob === false) return;
    }
    const fm = {};
    cv.pts.forEach(p => { fm[String(p.exp)] = p; });
    const a = fm[String(hop.ea)], b = fm[String(hop.eb)];
    if (!a || !b || a.price == null || b.price == null) return;
    const rA = refF.pts.findIndex(rp => String(rp.exp) === String(hop.ea));
    const rB = refF.pts.findIndex(rp => String(rp.exp) === String(hop.eb));
    if (rA < 0 || rB < 0) return;
    const x1 = xF(refF.pts[rA].dte), y1 = yF(a.price);
    const x2 = xF(refF.pts[rB].dte), y2 = yF(b.price);
    // 全站统一口径：月差 = 近月价格 − 远月价格（Back 为正，Contango 为负）
    const sp = a.price - b.price;
    const txt = hop.ea + '–' + hop.eb + '  ' + (sp >= 0 ? '+' : '') + fmtNum(sp, 0) + ' (近-远)';
    const fontSize = 9.5;
    const tw = Math.min(230, Math.max(96, txt.length * fontSize * 0.62 + 14));
    const midX = (x1 + x2) / 2;
    const lx = Math.max(pb.padL + 2, Math.min(pb.padL + pb.plotW - tw - 2, midX - tw / 2));
    const ly = Math.max(pb.padT + 2, Math.min(y1, y2) - 30);
    const bg = svgEl._isDark ? '#0E131F' : '#FFFFFF';
    let s2 = '';
    s2 += '<line x1="' + x1.toFixed(1) + '" y1="' + y1.toFixed(1) + '" x2="' + x2.toFixed(1) + '" y2="' + y2.toFixed(1) + '" stroke="#FBBF24" stroke-width="1.3" stroke-dasharray="4 3" opacity="0.9"/>';
    [[x1, y1], [x2, y2]].forEach(pos => {
      s2 += '<circle cx="' + pos[0].toFixed(1) + '" cy="' + pos[1].toFixed(1) + '" r="7.5" fill="rgba(251,191,36,0.16)" stroke="#FBBF24" stroke-width="1.6"/>';
      s2 += '<circle cx="' + pos[0].toFixed(1) + '" cy="' + pos[1].toFixed(1) + '" r="2.6" fill="#FBBF24"/>';
    });
    s2 += '<g><rect x="' + lx.toFixed(1) + '" y="' + ly.toFixed(1) + '" width="' + tw.toFixed(1) + '" height="15" rx="4" fill="' + bg + '" stroke="#FBBF24" stroke-opacity="0.55" stroke-width="0.8"/>';
    s2 += '<text x="' + (lx + tw / 2).toFixed(1) + '" y="' + (ly + 10.5).toFixed(1) + '" text-anchor="middle" font-size="' + fontSize + '" fill="#F59E0B" font-family="' + SVG_MONO + '" font-weight="700">' + esc(txt) + '</text></g>';
    g.innerHTML = s2;
  }

  function clearSpreadHighlight() {
    const g = svgEl && svgEl.querySelector('#tsSpreadG');
    if (g) g.innerHTML = '';
  }

  function showEmpty(msg) {
    if (!chartEmpty) return;
    chartEmpty.classList.remove('hidden');
    const txt = chartEmpty.querySelector('div > div:last-child');
    if (txt) txt.textContent = msg || '等待数据...';
  }

  /* ============ 播放引擎 ============ */

  /* 构建播放数据（重采样到参考帧网格 → 帧间可插值） */
  function buildPlayData() {
    const data = Core.state.data.snapshots;
    if (!data) return null;
    selRecompute();
    const ds = [...sel.dates].sort();
    if (ds.length < 2) return null;

    // 回放不限制 40 条：用户选中的整段交易日都应逐日迭代（仅静态多日对比才限流）
    const dsAll = ds;
    const frames = [];
    dsAll.forEach(date => {
      const cv = curveFor(date, Core.state.symbol);
      if (!cv || cv.length < 2) return;
      cv.sort((a, b) => a.dte - b.dte);
      frames.push({ date: date, pts: cv });
    });
    if (frames.length < 2) return null;

    // 横轴 = 播放区间内实际交易过的全部合约月份（并集）
    // 每帧只在自己的合约月份落点，避免固定参考帧导致某些日期只剩 1~2 个点。
    const axisSet = new Set();
    frames.forEach(f => f.pts.forEach(p => {
      const ex = String(p.exp == null ? '' : p.exp);
      if (p.price != null && /^\d{4}$/.test(ex)) axisSet.add(ex);
    }));
    const axisExps = [...axisSet].sort((a, b) => expMonthValue(a) - expMonthValue(b));
    const grid = axisExps.map(expMonthValue);
    const n = grid.length;
    const refF = { pts: axisExps.map(ex => ({ exp: ex, dte: expMonthValue(ex) })) };

    // 采样到横轴合约月份（缺失合约 = NaN，不画点）
    function sample(pts, key) {
      const fm = {};
      pts.forEach(c => { if (c.exp != null) fm[String(c.exp)] = c; });
      return axisExps.map(ex => {
        const c = fm[ex];
        if (!c) return NaN;
        const v = c[key];
        return (v == null) ? NaN : v;
      });
    }
    frames.forEach(f => {
      f.pg = sample(f.pts, 'price');
      f.og = sample(f.pts, 'oi');
      let tot = 0; f.pts.forEach(p => tot += (p.oi || 0));
      f.tot = tot;
    });

    // 值域
    let pLo = Infinity, pHi = -Infinity, oiMax = 0;
    frames.forEach(f => f.pts.forEach(p => {
      if (p.price != null) {
        if (p.price < pLo) pLo = p.price;
        if (p.price > pHi) pHi = p.price;
      }
      if ((p.oi || 0) > oiMax) oiMax = p.oi;
    }));
    if (!isFinite(pLo) || !isFinite(pHi)) { pLo = 0; pHi = 1; }
    if (pLo === pHi) { const e = Math.abs(pLo) * 0.03 + 1; pLo -= e; pHi += e; }
    const tk = niceTicks(pLo, pHi, 5);
    const oiTk = niceTicks(0, Math.max(oiMax, 1), 4);
    const tLo = grid[0], tHi = grid[n - 1];

    // 每帧颜色
    const cols = frames.map((f, i) => colorFor(i, frames.length));
    // 总持仓范围
    let totLo = Infinity, totHi = -Infinity;
    frames.forEach(f => { if (f.tot < totLo) totLo = f.tot; if (f.tot > totHi) totHi = f.tot; });
    if (totHi - totLo < 1) { const m = (totHi + totLo) / 2; totLo = m - 1; totHi = m + 1; }

    return { frames, grid, axisExps, refF, tk, oiTk, tLo, tHi, n, cols, oiMax, totLo, totHi };
  }

  function playLayoutOf(W, H) {
    const narrow = W < 430;
    const padL = narrow ? 50 : 58, padT = 22, padB = 32, padR = narrow ? 52 : 62;
    const plotH = H - padT - padB, plotW = W - padL - padR;
    return { padL, padT, padB, padR, plotH, plotW };
  }

  /* 播放渲染（逐帧路径构建 + SVG 输出） */
  function playRender(PD, W, H) {
    const L = playLayoutOf(W, H);
    playLayout = L;
    const pal = getPal() || {};
    const isDark = (document.documentElement.dataset.theme || 'dark') !== 'light';
    const gridCol = isDark ? 'rgba(51,65,85,0.45)' : 'rgba(148,163,184,0.35)';
    const axisCol = isDark ? '#1E273B' : '#CBD5E1';
    const textSec = isDark ? '#64748B' : '#475569';
    const wmCol = isDark ? 'rgba(203,213,225,0.04)' : 'rgba(30,41,59,0.04)';

    function xF(t) { return L.padL + L.plotW * (t - PD.tLo) / (PD.tHi - PD.tLo); }
    function yF(v) { return L.padT + L.plotH * (1 - (v - PD.tk.lo) / (PD.tk.hi - PD.tk.lo)); }
    const oiTop = PD.oiTk.hi || 1;

    let s = '';
    s += '<defs><filter id="tsGlow" x="-40%" y="-40%" width="180%" height="180%"><feGaussianBlur stdDeviation="3"/></filter></defs>';
    // 网格
    PD.tk.ticks.forEach(v => {
      const y = yF(v);
      s += '<line x1="' + L.padL + '" y1="' + y.toFixed(1) + '" x2="' + (L.padL + L.plotW) + '" y2="' + y.toFixed(1) + '" stroke="' + gridCol + '" stroke-width="0.5"/>';
      s += '<text x="' + (L.padL - 6) + '" y="' + y.toFixed(1) + '" text-anchor="end" dominant-baseline="central" font-size="10.5" fill="' + textSec + '" font-family="' + SVG_MONO + '">' + fmtNum(v, 0) + '</text>';
    });
    // 边框
    s += '<line x1="' + L.padL + '" y1="' + L.padT + '" x2="' + L.padL + '" y2="' + (L.padT + L.plotH) + '" stroke="' + axisCol + '" stroke-width="0.8"/>';
    s += '<line x1="' + L.padL + '" y1="' + (L.padT + L.plotH) + '" x2="' + (L.padL + L.plotW) + '" y2="' + (L.padT + L.plotH) + '" stroke="' + axisCol + '" stroke-width="0.8"/>';
    s += '<line x1="' + (L.padL + L.plotW) + '" y1="' + L.padT + '" x2="' + (L.padL + L.plotW) + '" y2="' + (L.padT + L.plotH) + '" stroke="' + axisCol + '" stroke-width="0.8"/>';
    // 水印
    const symName = Core.state.symbol || '';
    const nm = (Core.state.data.snapshots?.products?.[symName]?.name) || symName;
    s += '<text x="' + (L.padL + L.plotW / 2).toFixed(1) + '" y="' + (L.padT + L.plotH / 2).toFixed(1) + '" text-anchor="middle" font-size="30" font-weight="700" fill="' + wmCol + '" font-family="' + SVG_MONO + '">' + esc(nm) + '  ' + esc(symName) + '</text>';

    // 持仓柱预渲染（PD.grid.length 个 rect，高度由 drawAt 逐帧更新）
    for (let i = 0; i < PD.grid.length; i++) {
      const bx = xF(PD.grid[i]);
      s += '<rect class="ppBar" x="' + (bx - 1.5).toFixed(1) + '" y="' + (L.padT + L.plotH) + '" width="3" height="0" rx="1" fill="#34D399" fill-opacity="0.3"/>';
    }
    // X 轴合约月份：使用播放区间内实际交易过的合约名（随区间自动迭代）
    const xEvery = PD.n > 18 ? 2 : 1;
    PD.axisExps.forEach((ex, i) => {
      if (i % xEvery !== 0) return;
      const x = xF(PD.grid[i]);
      s += '<line x1="' + x.toFixed(1) + '" y1="' + L.padT + '" x2="' + x.toFixed(1) + '" y2="' + (L.padT + L.plotH) + '" stroke="' + gridCol + '" stroke-width="0.35" stroke-dasharray="2 2" opacity="0.7"/>';
      s += '<text x="' + x.toFixed(1) + '" y="' + (L.padT + L.plotH + 13) + '" text-anchor="middle" font-size="9.5" fill="' + textSec + '" font-family="' + SVG_MONO + '">' + esc(fmtExpFull(ex)) + '</text>';
    });
    // 静态日期角标（由 drawAt 改 opacity + 文本）
    s += '<text id="ppDate" x="' + (L.padL + L.plotW - 4).toFixed(1) + '" y="' + (L.padT + 14).toFixed(1) + '" text-anchor="end" font-size="17" font-weight="700" paint-order="stroke" stroke-width="3" opacity="0.8" font-family="' + SVG_MONO + '">--</text>';
    s += '<text id="ppAnn" x="' + (L.padL + L.plotW - 4).toFixed(1) + '" y="' + (L.padT + 30).toFixed(1) + '" text-anchor="end" font-size="11" font-weight="600" opacity="0" font-family="' + SVG_MONO + '">--</text>';
    // 辉光 → 残影 → 主路径 → 圆点 → 数值标签（都由 drawAt 改 d/cx/cy/opacity 等）
    s += '<path id="ppGlow" d="" fill="none" stroke="#4D9FFF" stroke-width="7" stroke-opacity="0.18" stroke-linejoin="round" stroke-linecap="round" filter="url(#tsGlow)"/>';
    s += '<path id="ppGhost" d="" fill="none" stroke="#4D9FFF" stroke-width="1.6" stroke-opacity="0.14" stroke-linejoin="round" stroke-linecap="round"/>';
    s += '<path id="ppPath" d="" fill="none" stroke="#4D9FFF" stroke-width="2.2" stroke-linejoin="round" stroke-linecap="round"/>';
    // 圆点 + 数值标签（预渲染 N 个）
    for (let i = 0; i < PD.grid.length; i++) {
      s += '<circle class="ppDot" cx="0" cy="0" r="3.2" fill="white" stroke="#4D9FFF" stroke-width="1.6" opacity="0"/>';
    }
    for (let i = 0; i < PD.grid.length; i++) {
      s += '<text class="ppPval" x="0" y="0" font-size="10" fill="white" text-anchor="middle" font-family="' + SVG_MONO + '" opacity="0">--</text>';
    }
    // 月差联动标注层（回放时随当前帧刷新）
    s += '<g id="ppSpreadG"></g>';

    svgEl.setAttribute('viewBox', '0 0 ' + W + ' ' + H);
    svgEl.innerHTML = s;
    svgEl._xF = xF; svgEl._yF = yF; svgEl._pd = PD; svgEl._layout = L;
  }

  /* 回放帧月差联动标注：两个合约节点 + 近−远价差（与右栏表格同口径） */
  function drawPlaySpread(PD, di) {
    const g = document.getElementById('ppSpreadG');
    if (!g) return;
    g.innerHTML = '';
    if (!selectedHop || !svgEl || !svgEl._xF || !svgEl._yF || !playLayout) return;
    const frame = PD.frames[di];
    if (!frame) return;
    const a = frame.pts.find(p => String(p.exp) === String(selectedHop.ea));
    const b = frame.pts.find(p => String(p.exp) === String(selectedHop.eb));
    if (!a || !b || a.price == null || b.price == null) return;
    const xF = svgEl._xF, yF = svgEl._yF, L = playLayout;
    const x1 = xF(expMonthValue(a.exp)), y1 = yF(a.price), x2 = xF(expMonthValue(b.exp)), y2 = yF(b.price);
    const sp = a.price - b.price; // 近月 − 远月
    const txt = selectedHop.ea + '–' + selectedHop.eb + '  ' + (sp >= 0 ? '+' : '') + fmtNum(sp, 0) + ' (近-远)';
    const fontSize = 9.5;
    const tw = Math.min(240, Math.max(96, txt.length * fontSize * 0.62 + 14));
    const midX = (x1 + x2) / 2;
    const lx = Math.max(L.padL + 2, Math.min(L.padL + L.plotW - tw - 2, midX - tw / 2));
    const ly = Math.max(L.padT + 2, Math.min(y1, y2) - 30);
    const isDark = svgEl._isDark != null ? svgEl._isDark : document.documentElement.dataset.theme !== 'light';
    const bg = isDark ? '#0E131F' : '#FFFFFF';
    let s2 = '';
    s2 += '<line x1="' + x1.toFixed(1) + '" y1="' + y1.toFixed(1) + '" x2="' + x2.toFixed(1) + '" y2="' + y2.toFixed(1) + '" stroke="#FBBF24" stroke-width="1.3" stroke-dasharray="4 3" opacity="0.9"/>';
    [[x1, y1], [x2, y2]].forEach(pos => {
      s2 += '<circle cx="' + pos[0].toFixed(1) + '" cy="' + pos[1].toFixed(1) + '" r="7.5" fill="rgba(251,191,36,0.16)" stroke="#FBBF24" stroke-width="1.6"/>';
      s2 += '<circle cx="' + pos[0].toFixed(1) + '" cy="' + pos[1].toFixed(1) + '" r="2.6" fill="#FBBF24"/>';
    });
    s2 += '<g><rect x="' + lx.toFixed(1) + '" y="' + ly.toFixed(1) + '" width="' + tw.toFixed(1) + '" height="15" rx="4" fill="' + bg + '" stroke="#FBBF24" stroke-opacity="0.55" stroke-width="0.8"/>';
    s2 += '<text x="' + (lx + tw / 2).toFixed(1) + '" y="' + (ly + 10.5).toFixed(1) + '" text-anchor="middle" font-size="' + fontSize + '" fill="#F59E0B" font-family="' + SVG_MONO + '" font-weight="700">' + esc(txt) + '</text></g>';
    g.innerHTML = s2;
  }

  /* drawAt：按浮点帧位插值绘制 */
  function drawAt(pos) {
    if (!playData || !svgEl) return;
    const PD = playData, L = playLayout;
    const n = PD.frames.length;
    let p = pos;
    if (p >= n - 1) p = n - 1;
    if (p < 0) p = 0;
    const i = Math.min(Math.floor(p), n - 2);
    const e = p - i;
    const A = PD.frames[i], B = PD.frames[i + 1];
    const di = e >= 0.5 ? i + 1 : i;
    const col = PD.cols[di] || '#4D9FFF';

    const xF = svgEl._xF, yF = svgEl._yF;

    /* 路径插值 */
    function pathOf(F, G, ex) {
      let d = '', pen = false;
      for (let k = 0; k < PD.grid.length; k++) {
        const v = F.pg[k] + (G.pg[k] - F.pg[k]) * ex;
        if (isNaN(v)) { pen = false; continue; }
        const x = xF(PD.grid[k]).toFixed(1), y = yF(v).toFixed(1);
        d += pen ? ' L' + x + ' ' + y : ' M' + x + ' ' + y;
        pen = true;
      }
      return d;
    }
    const d = pathOf(A, B, e);
    setSvgAttr('ppGlow', 'd', d); setSvgAttr('ppGlow', 'stroke', col);
    setSvgAttr('ppPath', 'd', d); setSvgAttr('ppPath', 'stroke', col);
    setSvgAttr('ppGhost', 'd', pathOf(A, A, 0));
    setSvgAttr('ppGhost', 'stroke', PD.cols[i] || col);

    /* 柱/圆点 */
    const bars = svgEl.querySelectorAll('.ppBar');
    const dots = svgEl.querySelectorAll('.ppDot');
    const pvals = svgEl.querySelectorAll('.ppPval');
    const oiTop = PD.oiTk.hi || 1;
    for (let k = 0; k < PD.grid.length; k++) {
      const ov = A.og[k] + (B.og[k] - A.og[k]) * e;
      const hh = isNaN(ov) ? 0 : Math.max(0, L.plotH * (ov / oiTop));
      if (bars[k]) {
        bars[k].setAttribute('y', (L.padT + L.plotH - hh).toFixed(1));
        bars[k].setAttribute('height', hh.toFixed(1));
        bars[k].setAttribute('fill', col);
      }
      const pv = A.pg[k] + (B.pg[k] - A.pg[k]) * e;
      if (dots[k]) {
        if (isNaN(pv)) { dots[k].setAttribute('opacity', '0'); pvals[k].setAttribute('opacity', '0'); continue; }
        dots[k].setAttribute('opacity', '1');
        dots[k].setAttribute('cx', xF(PD.grid[k]).toFixed(1));
        dots[k].setAttribute('cy', yF(pv).toFixed(1));
        dots[k].setAttribute('stroke', col);
        pvals[k].setAttribute('opacity', '1');
        pvals[k].setAttribute('x', xF(PD.grid[k]).toFixed(1));
        pvals[k].setAttribute('y', (yF(pv) - 6).toFixed(1));
        pvals[k].setAttribute('fill', col);
        pvals[k].textContent = Math.round(pv);
      }
    }

    /* 日期角标 + 年化 */
    const curDate = PD.frames[di].date;
    const dateEl = document.getElementById('ppDate');
    const annEl = document.getElementById('ppAnn');
    if (dateEl) dateEl.textContent = fmtDateMD(curDate);
    const sumEl = document.getElementById('tsPlaySum');
    if (sumEl) sumEl.textContent = '回放 ' + fmtDateMD(curDate) + ' · ' + (di + 1) + '/' + n;
    if (annEl) {
      // 统一口径：年化展期率 = (近月 − 远月) / 远月 × 365 / 间隔天数 × 100%
      const fA = PD.frames[di];
      const a = fA.pts[0], b = fA.pts[fA.pts.length - 1];
      const dd = b.dte - a.dte;
      let txt = '', annCol = '#94A3B8';
      if (dd > 0 && b.price) {
        const ann = (a.price - b.price) / b.price * 365 / dd * 100;
        if (ann > 1) { txt = 'Back +' + ann.toFixed(1) + '%'; annCol = '#F59E0B'; }
        else if (ann < -1) { txt = 'Cont. ' + ann.toFixed(1) + '%'; annCol = '#3B82F6'; }
        else txt = 'Flat ' + (ann > 0 ? '+' : '') + ann.toFixed(1) + '%';
      }
      annEl.textContent = txt;
      annEl.setAttribute('fill', annCol);
      annEl.setAttribute('opacity', '0.8');
    }

    /* 回放帧 → KPI / 合约条 / 月差表 / 走势图 全量同步（全部同源价格） */
    if (curDate !== lastFrameDate) {
      lastFrameDate = curDate;
      refreshSummary(curDate);
      if (Core.state.loaded) renderRightColumn(Core.state.symbol, curDate);
    }
    // 主图黄色价差标注随当前帧刷新（与右栏同口径）
    drawPlaySpread(PD, di);

    /* 总持仓横柱 */
    const oiTot = document.getElementById('tsOiTot');
    if (oiTot) {
      const curTot = A.tot + (B.tot - A.tot) * e;
      const bar = document.getElementById('tsOiTotBar');
      const lbl = document.getElementById('tsOiTotVal');
      if (bar && PD.totLo != null && PD.totHi != null) {
        const w = Math.max(0, Math.min(1, (curTot - PD.totLo) / (PD.totHi - PD.totLo)));
        bar.style.width = (w * 100).toFixed(0) + '%';
        // 增减方向
        const delta = PD.frames[di].tot - PD.frames[0].tot;
        bar.className = 'h-full rounded ' + (delta >= 0 ? 'bg-[#34D399]' : 'bg-[#F87171]');
        if (lbl) lbl.textContent = fmtNumShort(curTot) + ' (' + (delta >= 0 ? '+' : '') + fmtNumShort(delta) + ')';
      }
    }

    /* 播放进度条（只改 fill 宽度 —— 对齐源代码） */
    const fill = document.getElementById('tsPlayProgFill');
    if (fill) fill.style.width = (p / (n - 1) * 100).toFixed(1) + '%';
  }

  function setSvgAttr(id, k, v) {
    const el = document.getElementById(id);
    if (el) el.setAttribute(k, v);
  }

  function playTick(ts) {
    if (!playState.playing || !playData) return;
    if (!playState.t0) playState.t0 = ts;
    const dt = ts - playState.t0;
    playState.t0 = ts;
    // 播放速度：每帧推进 speed * dt / 950（原版 PLAY_FRAME = 950ms 每交易日）
    playState.pos += playState.speed * dt / 950;
    const n = playData.frames.length;
    if (playState.pos >= n - 1) {
      playState.pos = 0; // 循环
    }
    drawAt(playState.pos);
    playState.raf = requestAnimationFrame(playTick);
  }

  function startPlay() {
    if (isPlayMode) return;
    playData = buildPlayData();
    if (!playData) {
      console.warn('[TS-Curve] buildPlayData skipped: sel.dates.length=' + (sel.dates?.length || 0) + ' (需要 ≥2 个有该品种快照的交易日)');
      // 强制刷新 sel 再试一次
      selRecompute();
      playData = buildPlayData();
      if (!playData) {
        alert('播放至少需要 2 个有效交易日（当前 ' + (sel.dates?.length || 0) + '）');
        return;
      }
    }
    isPlayMode = true;
    lastFrameDate = null;
    const { w, h } = getSvgSize();
    playRender(playData, w, h);
    document.getElementById('tsOiTot').classList.remove('hidden');
    playState.pos = 0; playState.t0 = 0; playState.playing = true;
    playState.raf = requestAnimationFrame(playTick);
    if (playData.frames[0]) refreshSummary(playData.frames[0].date);
    drawAt(0); // 立即画第一帧
    playUI();  // 更新按钮 UI（播放中 → 橘色 + 暂停图标）
  }

  function pausePlay() {
    playState.playing = false;
    if (playState.raf) cancelAnimationFrame(playState.raf);
    playUI();
  }

  function resumePlay() {
    if (!isPlayMode) return startPlay();
    playState.playing = true; playState.t0 = 0;
    playState.raf = requestAnimationFrame(playTick);
    playUI();
  }

  function stopPlay() {
    playState.playing = false;
    if (playState.raf) cancelAnimationFrame(playState.raf);
    isPlayMode = false; playData = null;
    lastFrameDate = null;
    document.getElementById('tsOiTot').classList.add('hidden');
    const { w, h } = getSvgSize();
    renderStatic(w, h);
    refreshSummary();
    if (Core.state.loaded) renderRightColumn(Core.state.symbol);
    playUI();  // 退出后恢复默认 UI
  }

  /* ============ playUI：播放状态 → 按钮 UI 同步（完全对齐源代码 playUI） ============ */
  function playUI() {
    const btn = document.getElementById('tsPlayBtn');
    const icoPlay = document.getElementById('tsPlayIcoPlay');
    const icoPause = document.getElementById('tsPlayIcoPause');
    const txt = document.getElementById('tsPlayTxt');
    const body = document.body;

    if (!isPlayMode) {
      // 未进入播放
      btn?.classList.remove('playing');
      if (icoPlay) icoPlay.style.display = '';
      if (icoPause) icoPause.style.display = 'none';
      if (txt) txt.textContent = '播放';
      body.classList.remove('play-on');
      return;
    }
    // 播放中（无论暂停/继续/结束）
    btn?.classList.add('playing');
    body.classList.add('play-on');  // 让退出按钮显示
    if (playState.playing) {
      if (icoPlay) icoPlay.style.display = 'none';
      if (icoPause) icoPause.style.display = '';
      if (txt) txt.textContent = '暂停';
    } else {
      // 暂停态
      if (icoPlay) icoPlay.style.display = '';
      if (icoPause) icoPause.style.display = 'none';
      if (txt) txt.textContent = '继续';
    }
  }

  /* ============ 日历弹窗（完全对齐原版 source） ============ */
  let calState = { y: 0, m: 0, dragFrom: null, dragTo: null, dragging: false, _ds: [] };
  let calAuto = null;
  const CAL_AUTO_STEP_MS = 520;

  function calMonthIdx(d) { return +d.slice(0, 4) * 12 + (+d.slice(5, 7)) - 1; }

  function calResetToLast() {
    const ds = allCurveDates(); if (!ds.length) return;
    const last = ds[ds.length - 1];
    calState.y = +last.slice(0, 4);
    calState.m = +last.slice(5, 7);
  }

  function allCurveDates() {
    const sym = Core.state.symbol;
    if (Core.getSnapshotDates) {
      const ds = Core.getSnapshotDates(sym);
      if (ds && ds.length) return ds;
    }
    const data = Core.state.data.snapshots;
    if (!data || !data.dates) return [];
    return [...data.dates].sort();
  }

  function openCal() {
    renderCalendar();
    renderCalChips();
    updateCalCount();
    const m = document.getElementById('tsModalCal');
    if (m) { m.classList.remove('hidden'); m.classList.add('show'); }
  }

  function closeCal() {
    calAutoStop();
    calState.dragging = false; calState.dragFrom = calState.dragTo = null;
    const m = document.getElementById('tsModalCal');
    if (m) { m.classList.remove('show'); setTimeout(() => m.classList.add('hidden'), 160); }
    // 重绘图表/芯片（让最新选择生效）
    const { w, h } = getSvgSize();
    if (isPlayMode) stopPlay();
    renderStatic(w, h);
    // 图表/合约条/KPI 同源：跟随所选区间的最新一个交易日
    refreshSummary();
  }

  function calStep(dm) {
    calState.m += dm;
    if (calState.m > 12) { calState.m = 1; calState.y++; }
    if (calState.m < 1) { calState.m = 12; calState.y--; }
    renderCalendar();
  }

  function renderCalendar() {
    const grid = document.getElementById('tsCalGrid');
    const title = document.getElementById('tsCalTitle');
    const prev = document.getElementById('tsCalPrev');
    const next = document.getElementById('tsCalNext');
    if (!grid) return;
    const ds = allCurveDates();
    if (!ds.length) { grid.innerHTML = ''; if (title) title.textContent = '暂无数据'; return; }
    if (!calState.y) calResetToLast();
    const firstM = calMonthIdx(ds[0]), lastM = calMonthIdx(ds[ds.length - 1]);
    const curM = calState.y * 12 + calState.m - 1;
    if (prev) prev.disabled = curM <= firstM;
    if (next) next.disabled = curM >= lastM;
    if (title) title.textContent = calState.y + ' 年 ' + String(calState.m).padStart(2, '0') + ' 月';

    const daySet = {}; ds.forEach(d => { daySet[d] = 1; });
    // sel.hidden[date] 存在 = 该日未选中；不存在 = 选中
    const off = (new Date(calState.y, calState.m - 1, 1).getDay() + 6) % 7;
    const dim2 = new Date(calState.y, calState.m, 0).getDate();

    let html = '';
    ['一', '二', '三', '四', '五', '六', '日'].forEach(w => { html += '<div class="cal-wd">' + w + '</div>'; });
    for (let i = 0; i < off; i++) html += '<div></div>';

    for (let d2 = 1; d2 <= dim2; d2++) {
      const key2 = calState.y + '-' + String(calState.m).padStart(2, '0') + '-' + String(d2).padStart(2, '0');
      const ok = !!daySet[key2];
      const selOn = ok && !sel.hidden[key2];
      const cls2 = 'cal-d ' + (ok ? 'ok' : 'no') + (selOn ? ' on' : '');
      html += '<div class="' + cls2 + '"' + (ok ? ' data-d="' + key2 + '" data-base="' + cls2 + '"' : '') + '>'
        + d2 + '<span class="cd-mark"></span></div>';
    }
    grid.innerHTML = html;
    calState._ds = ds;
    updateCalPreview();
  }

  function updateCalPreview() {
    const grid = document.getElementById('tsCalGrid'); if (!grid) return;
    const dragging = !!(calState.dragging && calState.dragFrom && calState.dragTo);
    grid.classList.toggle('dragging', !!calState.dragging);
    let lo = null, hi = null;
    if (dragging) { lo = calState.dragFrom < calState.dragTo ? calState.dragFrom : calState.dragTo; hi = calState.dragFrom < calState.dragTo ? calState.dragTo : calState.dragFrom; }
    Array.prototype.forEach.call(grid.querySelectorAll('[data-base]'), function (c) {
      let cls2 = c.getAttribute('data-base');
      const d = c.getAttribute('data-d');
      if (d && dragging) {
        if (d >= lo && d <= hi) cls2 += ' mark';
        if (d === calState.dragFrom || d === calState.dragTo) cls2 += ' end';
      }
      if (c.className !== cls2) c.className = cls2;
    });
  }

  function calAutoStop() { if (calAuto) { clearInterval(calAuto.t); calAuto = null; } }
  function calAutoStart(dir) {
    if (calAuto && calAuto.dir === dir) return;
    calAutoStop();
    const step = function () {
      if (!calState.dragging) { calAutoStop(); return; }
      const ds = calState._ds || []; if (!ds.length) { calAutoStop(); return; }
      const curM = calState.y * 12 + calState.m - 1;
      if (dir < 0 && curM <= calMonthIdx(ds[0])) { calAutoStop(); return; }
      if (dir > 0 && curM >= calMonthIdx(ds[ds.length - 1])) { calAutoStop(); return; }
      calStep(dir);
    };
    step();
    calAuto = { dir: dir, t: setInterval(step, CAL_AUTO_STEP_MS) };
  }

  function calCommit() {
    calAutoStop();
    const a = calState.dragFrom, b = calState.dragTo;
    calState.dragging = false; calState.dragFrom = calState.dragTo = null;
    if (!a || !b) { updateCalPreview(); return; }
    if (a === b) {
      // 单点：切换
      if (sel.hidden[a]) delete sel.hidden[a]; else sel.hidden[a] = true;
    } else {
      // 区间：全部选中（不管之前状态）
      let lo = a, hi = b;
      if (a > b) { lo = b; hi = a; }
      const ds = allCurveDates();
      ds.forEach(d => { if (d >= lo && d <= hi) delete sel.hidden[d]; });
    }
    viewState.custom = true;   // 用户显式选日 → 切到自定义多日对比
    renderCalendar();
    renderCalChips();
    updateCalCount();
  }

  /* —— 日历 Pointer Events —— */
  function bindCalGridEvents() {
    const grid = document.getElementById('tsCalGrid');
    if (!grid) return;
    // 清理旧绑定
    grid.removeEventListener('pointerdown', _calPon);
    grid.removeEventListener('pointermove', _calPmove);
    grid.removeEventListener('pointerup', _calPup);
    grid.removeEventListener('pointercancel', _calPcancel);
    grid.addEventListener('pointerdown', _calPon);
    grid.addEventListener('pointermove', _calPmove);
    grid.addEventListener('pointerup', _calPup);
    grid.addEventListener('pointercancel', _calPcancel);
    grid.addEventListener('contextmenu', (e) => { if (calState.dragging) e.preventDefault(); });
  }
  function _calPon(e) {
    const cell = e.target.closest ? e.target.closest('.cal-d.ok') : null;
    if (!cell) return;
    calState.dragging = true;
    calState.dragFrom = calState.dragTo = cell.getAttribute('data-d');
    calAutoStop();
    try { e.currentTarget.setPointerCapture(e.pointerId); } catch (err) {}
    e.preventDefault();
    updateCalPreview();
  }
  function _calPmove(e) {
    if (!calState.dragging) return;
    const grid = document.getElementById('tsCalGrid'); if (!grid) return;
    const r = grid.getBoundingClientRect();
    const inX = e.clientX >= r.left - 4 && e.clientX <= r.right + 4;
    const dir = inX ? (e.clientY < r.top - 6 ? -1 : (e.clientY > r.bottom + 6 ? 1 : 0)) : 0;
    if (dir) { calAutoStart(dir); return; }
    calAutoStop();
    const el = document.elementFromPoint(e.clientX, e.clientY);
    const cell = el && el.closest ? el.closest('.cal-d.ok') : null;
    if (!cell) return;
    const d = cell.getAttribute('data-d');
    if (d && d !== calState.dragTo) { calState.dragTo = d; updateCalPreview(); }
  }
  function _calPup() { calCommit(); }
  function _calPcancel() {
    calAutoStop();
    calState.dragging = false; calState.dragFrom = calState.dragTo = null;
    updateCalPreview();
  }

  function renderCalChips() {
    const list = document.getElementById('tsCalChips');
    if (!list) return;
    list.innerHTML = '';
    const ds = allCurveDates();
    const vis = ds.filter(d => !sel.hidden[d]);
    vis.forEach(d => {
      const el = document.createElement('div');
      el.className = 'dselchip';
      el.innerHTML = '<span class="sdot"></span>' + esc(fmtDateMD(d)) + '<span class="rm" title="取消选择">×</span>';
      el.addEventListener('click', () => { if (sel.hidden[d]) delete sel.hidden[d]; else sel.hidden[d] = true; viewState.custom = true; renderCalendar(); renderCalChips(); updateCalCount(); });
      list.appendChild(el);
    });
  }

  function updateCalCount() {
    const ds = allCurveDates();
    const vis = ds.filter(d => !sel.hidden[d]);
    // modal header count
    const hc = document.getElementById('tsCalHeaderCount');
    if (hc) hc.textContent = '(' + vis.length + '/' + ds.length + ')';
    // 底部 popupBtn text
    const popupBtn = document.getElementById('tsCalPopupBtn');
    if (popupBtn) {
      // 找 .tsCalBtnN span 更新数字，保留 SVG 图标
      const n = popupBtn.querySelector('.tsCalBtnN');
      if (n) n.textContent = vis.length + '/' + ds.length;
      else popupBtn.textContent = '交易日 ' + vis.length + '/' + ds.length;
    }
    // 折叠态摘要
    const sum = document.getElementById('tsPlaySum');
    if (sum && !isPlayMode) sum.textContent = '回放 · 已选 ' + vis.length + '/' + ds.length + ' 日';
    // 已选日期摘要
    const dsel = document.getElementById('tsDselbar');
    if (dsel) {
      dsel.textContent = vis.length
        ? '已选 ' + fmtDateMD(vis[0]) + ' – ' + fmtDateMD(vis[vis.length - 1]) + ' · ' + vis.length + '日'
        : '已选 —';
      dsel.title = dsel.textContent;
    }
  }

  function calQuick(type) {
    const ds = allCurveDates(); if (!ds.length) return;
    const MAX_SERIES = 40;
    if (type === 'clear') {
      ds.forEach(d => sel.hidden[d] = true);
    } else if (type === 'all') {
      ds.forEach(d => { if (sel.hidden[d]) delete sel.hidden[d]; });
    } else {
      let takeN = MAX_SERIES;
      if (type === 'last') takeN = 1;
      else if (type === 'n5') takeN = 5;
      else if (type === 'n10') takeN = 10;
      else if (type === 'n30') takeN = 30;
      else if (type === 'n60') takeN = 60;
      takeN = Math.min(takeN, MAX_SERIES);
      ds.forEach(d => sel.hidden[d] = true);
      ds.slice(-takeN).forEach(d => delete sel.hidden[d]);
    }
    viewState.custom = true;   // 快捷选择 → 自定义多日对比
    renderCalendar();
    renderCalChips();
    updateCalCount();
  }

  /* ============ 品种摘要 + 合约条 ============ */

  /* KPI 指标带：年化展期率 / Backw 宽度 / 最大月差 / 数据窗口 */
  /** KPI 指标带：年化展期率 / 曲线宽度（Back/Contango 动态） / 最大月差 / 数据窗口
   *  dateOverride：回放时传当前帧日期，保证与主图/月差表/走势图同源同步。 */
  function refreshKpi(sym, dateOverride) {
    const targetDate = dateOverride || latestSnapshotDate(sym);
    const annEl = document.getElementById('tsKpiAnn');
    const bwEl = document.getElementById('tsKpiBw');
    const bwLabelEl = document.getElementById('tsKpiBwLabel');
    const hopEl = document.getElementById('tsKpiHop');
    const dateEl = document.getElementById('tsKpiDate');
    const daysEl = document.getElementById('tsKpiDays');

    // --- 年化展期率（正值=Back 结构，多头移仓获得正展期收益；负值=Contango，多头承担展期成本）---
    const roll = annualizedRollOf(sym, targetDate);
    if (annEl) {
      if (roll && roll.value != null && !isNaN(roll.value)) {
        annEl.textContent = (roll.value >= 0 ? '+' : '') + Number(roll.value).toFixed(2) + '%';
        annEl.style.color = roll.value >= 0 ? 'var(--up)' : 'var(--down)';
        annEl.title = '年化展期率 = 月差 ÷ 远月价 × 365 ÷ 间隔天数 × 100%\n'
          + '月差 = 近月 − 远月（当前 ' + (roll.near || '--') + ' − ' + (roll.far || '--') + '，间隔 ' + (roll.days_gap != null ? roll.days_gap : '--') + ' 天）\n'
          + (roll.reanchored ? '已跳过临交割/低流动近月，改取首个流动近月（公式不变）\n' : '')
          + '正值 = Back 结构：多头移仓换月获得正展期收益；负值 = Contango：多头承担负展期成本。';
      } else {
        annEl.textContent = '--';
        annEl.style.color = 'var(--text-primary)';
        annEl.title = '';
      }
    }

    // --- 曲线宽度（首尾价差，近 − 远）：Back/Contango 动态命名，不再固定 Backw. ---
    const width = curveWidthOf(sym, targetDate);
    if (bwLabelEl) {
      bwLabelEl.textContent = width == null ? '曲线斜率（近-远）'
        : width > 0 ? 'Back 宽度（近-远）'
        : width < 0 ? 'Contango 宽度（近-远）'
        : '曲线斜率（近-远）';
    }
    if (bwEl) {
      if (width != null) {
        bwEl.textContent = (width >= 0 ? '+' : '') + fmtNum(width, 0);
        bwEl.style.color = width > 0 ? 'var(--up)' : width < 0 ? 'var(--down)' : 'var(--text-primary)';
        bwEl.title = '曲线宽度 = 首端合约价格 − 末端合约价格（近月 − 远月）\n'
          + '正值 = Back（近高远低）；负值 = Contango（近低远高）。流动性过滤开启时使用流动合约端点。';
      } else {
        bwEl.textContent = '--';
        bwEl.style.color = 'var(--text-primary)';
        bwEl.title = '';
      }
    }

    // --- 最大月差：统一口径，过滤低流动段（不参与默认高亮）---
    if (hopEl) {
      const spreads = spreadsAt(sym, targetDate);
      let pool = spreads;
      if (viewState.liq) {
        const liquid = spreads.filter(s => s.isLiquid);
        if (liquid.length) pool = liquid;
      }
      let best = null;
      pool.forEach(s => {
        if (s.sp == null) return;
        if (!best || Math.abs(s.sp) > Math.abs(best.sp)) best = s;
      });
      if (best) {
        hopEl.textContent = best.ea + '–' + best.eb + ' ' + (best.sp >= 0 ? '+' : '') + fmtNum(best.sp, 0);
        hopEl.style.color = best.sp >= 0 ? 'var(--up)' : 'var(--down)';
        hopEl.title = '最大相邻月差（近月 − 远月）：' + best.ea + ' − ' + best.eb + ' = ' + fmtNum(best.sp, 0)
          + '\n正值 = Back（近高远低）；负值 = Contango（近低远高）'
          + (viewState.liq ? '\n已剔除低流动/临交割月差段（L 切换）' : '');
      } else {
        hopEl.textContent = '--';
        hopEl.style.color = 'var(--text-primary)';
        hopEl.title = '';
      }
    }

    const ds = snapshotDatesOf(sym);
    if (dateEl) {
      dateEl.textContent = targetDate ? fmtDateMD(targetDate) : '--';
      dateEl.title = isPlayMode ? '时间轴回放当前帧（与主图/月差表/走势图同步）' : '最新快照交易日';
    }
    if (daysEl) daysEl.textContent = ds.length ? ds.length + '日' : '--日';
  }

  /* ============ 流动性过滤（L 键 / 图例按钮切换） ============ */
  function toggleLiqFilter() {
    viewState.liq = !viewState.liq;
    const toggle = document.getElementById('tsLiqToggle');
    const badge = document.getElementById('tsLiqBadge');
    if (toggle) toggle.classList.toggle('on', viewState.liq);
    if (badge) badge.classList.toggle('hidden', !viewState.liq);
    if (!isPlayMode) {
      const { w, h } = getSvgSize();
      prevSize = { w, h };
      renderStatic(w, h);
      refreshSummary();
    }
    refreshLegend();
    if (Core.state.loaded) renderRightColumn(Core.state.symbol, isPlayMode ? lastFrameDate : null);
  }

  function refreshSummary(dateOverride) {
    const data = Core.state.data.snapshots;
    if (!data) return;
    const sym = Core.state.symbol;
    const datesForSym = Core.getSnapshotDates ? Core.getSnapshotDates(sym) : [...(data.dates || [])].sort();
    // 优先取播放当前日期；静态多日对比时取所选区间的最新交易日；否则取全局最新
    let targetDate = dateOverride;
    if (!targetDate) {
      const picked = (sel.dates && sel.dates.length) ? [...sel.dates].sort() : null;
      targetDate = picked ? picked[picked.length - 1] : datesForSym[datesForSym.length - 1];
    }
    const cv = curveFor(targetDate, sym);
    if (!cv || !cv.length) return;

    // 主力：当前回放日快照优先（main_contract），否则按流动合约 OI 最大兜底
    const snap = snapshotAt(sym, targetDate);
    const main = mainContractOf(sym, targetDate) || cv[0];

    // 七态标签：当前日快照优先；无快照时按当日相邻月差同口径实时判定
    const an = Core.state.data.analysis?.products?.[sym];
    const snapShapeRaw = snap && snap.structure ? String(snap.structure.shape || '') : '';
    const shape = snapShapeRaw === 'contango' ? 'cont'
      : snapShapeRaw === 'back' ? 'back'
      : snapShapeRaw === 'flat' ? 'flat'
      : snapShapeRaw === 'mixed' ? 'mixed'
      : (snap ? '' : (shapeFromSpreads(spreadsAt(sym, targetDate)) || an?.shape || ''));
    const shapeMap = {
      cont: { t: 'Contango', c: 'bg-[#34D399]/15 border border-[#34D399]/40 text-[#34D399]' },
      back: { t: 'Backwardation', c: 'bg-[#F59E0B]/15 border border-[#F59E0B]/40 text-[#F59E0B]' },
      flat: { t: 'Flat', c: 'bg-slate-500/15 border border-slate-400/40 text-slate-300' },
      'cont-hops': { t: 'Cont+hops', c: 'bg-[#34D399]/15 border border-[#34D399]/50 text-[#6EE7B7]' },
      'back-hops': { t: 'Back+hops', c: 'bg-[#F59E0B]/15 border border-[#F59E0B]/50 text-[#FCA5A5]' },
      mixed: { t: 'Mixed', c: 'bg-amber-500/15 border border-amber-500/40 text-amber-300' },
    };
    const sm = shapeMap[shape] || { t: shape || '—', c: 'bg-slate-600/20 border border-slate-500/30 text-slate-300' };

    // 显示
    const codeEl = document.getElementById('tsSumCode');
    const nameEl = document.getElementById('tsSumName');
    const shapeEl = document.getElementById('tsSumShape');
    const fwdEl = document.getElementById('tsSumFwd');
    const chgEl = document.getElementById('tsSumChg');
    const oiEl = document.getElementById('tsSumOi');
    const mainExpEl = document.getElementById('tsSumMainExp');

    if (codeEl) codeEl.textContent = sym;
    if (nameEl) nameEl.textContent = (data.products?.[sym]?.name) || (Core.state.data.analysis?.products?.[sym]?.name) || sym;
    if (shapeEl) { shapeEl.textContent = sm.t; shapeEl.className = 'px-1 py-0.5 rounded text-[9px] font-bold shrink-0 ' + sm.c; }
    if (mainExpEl) mainExpEl.textContent = main.exp ? fmtExpFull(main.exp) : '--';
    if (fwdEl) fwdEl.textContent = fmtNum(main.price, 2);
    if (chgEl) {
      const cp = main.chg_pct;
      if (cp != null && !isNaN(cp)) {
        chgEl.textContent = (cp >= 0 ? '+' : '') + Number(cp).toFixed(2) + '%';
        chgEl.style.color = cp >= 0 ? 'var(--up)' : 'var(--down)';
      } else {
        chgEl.textContent = '--';
        chgEl.style.color = 'var(--text-muted)';
      }
    }
    if (oiEl) oiEl.textContent = fmtNumShort(main.oi || 0);
    // KPI 指标带：年化展期率 / 曲线宽度 / 最大月差 / 数据窗口（随回放帧同步）
    refreshKpi(sym, targetDate);

    // 横向合约条（单行滚动 + 低流动弱化标记）
    const cs = document.getElementById('tsCstrip');
    if (cs) {
      cs.innerHTML = '';
      const liqInfo = liquidityMapOf(cv);
      cv.forEach(c => {
        const cell = document.createElement('span');
        cell.dataset.exp = c.exp;
        const weak = viewState.liq && liqInfo.any && liqInfo.map[String(c.exp)] === false;
        cell.className = 'tsCstripCell inline-flex flex-col items-center px-1.5 py-0.5 rounded border border-transparent hover:border-[#24324B] hover:bg-[#131B2E]/50 transition cursor-pointer shrink-0' + (weak ? ' lowliq' : '');
        cell.title = (weak ? '低流动/临交割合约（OI ' + fmtNumShort(c.oi || 0) + '），已弱化且不参与最大月差\n' : '')
          + '到期天数 ' + Math.round(c.dte) + ' 天 · 持仓 ' + fmtNumShort(c.oi || 0);
        cell.innerHTML =
          '<span class="text-slate-400">' + esc(c.exp || '') + '</span>' +
          '<span class="text-white font-bold tabular-nums">' + fmtNum(c.price, 2) + '</span>' +
          '<span class="text-slate-500">' + fmtNumShort(c.oi || 0) + (weak ? ' ·弱' : '') + '</span>';
        // 悬停联动：高亮对应曲线点 + 主图十字光标跳到该合约 exp
        cell.addEventListener('mouseenter', () => {
          if (!svgEl || !svgEl._curves || !svgEl._grid || !svgEl._xF || !svgEl._yF) return;
          const xF = svgEl._xF, yF = svgEl._yF;
          const grid = svgEl._grid, refF = svgEl._refF;
          // 找 exp 在 grid 上的 index
          let idx = -1;
          for (let i = 0; i < refF.pts.length; i++) { if (String(refF.pts[i]?.exp) === String(c.exp)) { idx = i; break; } }
          if (idx < 0) {
            // fallback：按 exp 字符串匹配 curve.pts
            svgEl.querySelectorAll('.tsCurveDot').forEach(d => {
              if (d.dataset.weak === '1') return;
              if (d.dataset.exp === c.exp) { d.setAttribute('r', '4.5'); d.setAttribute('stroke', '#FBBF24'); d.setAttribute('stroke-width', '2'); }
              else { d.setAttribute('r', '2.5'); d.setAttribute('stroke', svgEl._isDark ? '#0A0D14' : '#FFFFFF'); d.setAttribute('stroke-width', '1'); }
            });
            return;
          }
          const colX = xF(grid[idx]);
          // 更新贯穿竖线
          const hx = svgEl.querySelector('#hxcursor');
          if (hx) { hx.setAttribute('x1', colX); hx.setAttribute('x2', colX); hx.setAttribute('opacity', '1'); }
          // 更新高亮环组
          const g = svgEl.querySelector('#hGroup');
          if (g) {
            let inner = '';
            svgEl._curves.forEach((cv) => {
              const fmap = {};
              cv.pts.forEach(p => { if (p.exp != null) fmap[String(p.exp)] = p; });
              const pc = fmap[String(c.exp)];
              if (!pc || pc.price == null) return;
              const cy = yF(pc.price);
              inner += '<circle cx="' + colX.toFixed(1) + '" cy="' + cy.toFixed(1) + '" r="6" fill="none" stroke="' + cv.col + '" stroke-width="1.6" opacity="0.85"/>';
            });
            g.innerHTML = inner;
          }
          // 曲线点高亮（黄描边 + 加粗；低流动空心点保持弱化样式）
          svgEl.querySelectorAll('.tsCurveDot').forEach(d => {
            if (d.dataset.weak === '1') return;
            if (d.dataset.exp === c.exp) { d.setAttribute('r', '4.5'); d.setAttribute('stroke', '#FBBF24'); d.setAttribute('stroke-width', '2'); }
            else { d.setAttribute('r', '2.5'); d.setAttribute('stroke', svgEl._isDark ? '#0A0D14' : '#FFFFFF'); d.setAttribute('stroke-width', '1'); }
          });
          // 浮动 HUD（合约所有日期曲线价格）
          const hud = document.getElementById('tsChartHud');
          if (hud) {
            const rect2 = svgEl.getBoundingClientRect();
            const wrapRect = (chartWrap || svgEl.parentElement).getBoundingClientRect();
            const xScale = parseFloat(svgEl.getAttribute('viewBox').split(' ')[2]) / rect2.width;
            let rows = svgEl._curves.map((cv) => {
              const fmap = {};
              cv.pts.forEach(p => { if (p.exp != null) fmap[String(p.exp)] = p; });
              const pc = fmap[String(c.exp)];
              if (!pc || pc.price == null) return null;
              const dot = '<span style="display:inline-block;width:7px;height:7px;border-radius:50%;background:' + cv.col + ';vertical-align:middle;margin-right:4px;"></span>';
              const val = fmtNum(pc.price, 0);
              const dte = cv.date ? cv.date.slice(5).replace('-', '/') : '';
              return '<div style="display:flex;justify-content:space-between;gap:10px;line-height:1.28;padding:0.5px 0;">' + dot + '<span style="color:var(--text-muted);">' + esc(dte) + '</span>' + '<span style="color:var(--text-primary);font-weight:600;">' + val + '</span></div>';
            }).filter(Boolean);
            hud.innerHTML = '<div style="font-weight:700;margin-bottom:3px;color:var(--accent);">▸ ' + fmtExpFull(c.exp) + '</div>' + rows.join('');
            hud.classList.remove('hidden');
            const hudW = Math.min(240, Math.max(150, hud.offsetWidth || 180));
            const maxH = Math.max(48, Math.min(240, wrapRect.height - 16 - 62));
            hud.style.maxHeight = maxH + 'px';
            hud.style.overflowY = 'auto';
            const anchorX = colX / xScale;
            let leftPx = anchorX + 14;
            if (leftPx + hudW > wrapRect.width - 8) leftPx = anchorX - hudW - 14;
            leftPx = Math.max(8, Math.min(leftPx, Math.max(8, wrapRect.width - hudW - 8)));
            hud.style.left = leftPx + 'px';
            hud.style.top = '10px';
            hud.classList.remove('hidden');
          }
        });
        cell.addEventListener('mouseleave', () => {
          // 清除十字光标和高亮环
          const hx = svgEl?.querySelector('#hxcursor');
          const hy = svgEl?.querySelector('#hycursor');
          const g = svgEl?.querySelector('#hGroup');
          if (hx) hx.setAttribute('opacity', '0');
          if (hy) hy.setAttribute('opacity', '0');
          if (g) g.innerHTML = '';
          svgEl?.querySelectorAll('.tsCurveDot').forEach(d => {
            if (d.dataset.weak === '1') return;
            d.setAttribute('r', '2.5');
            d.setAttribute('stroke', svgEl._isDark ? '#0A0D14' : '#FFFFFF');
            d.setAttribute('stroke-width', '1');
          });
          document.getElementById('tsChartHud')?.classList.add('hidden');
        });
        cs.appendChild(cell);
      });
    }
  }

  /* ============ HUD（机构级精简 Tooltip：6 条关键对比） ============ */

  function bindHud() {
    if (!svgEl) return;
    svgEl.addEventListener('mousemove', (e) => {
      if (!svgEl._curves || !svgEl._grid) return;
      const rect = svgEl.getBoundingClientRect();
      const px = e.clientX - rect.left;
      const xF = svgEl._xF;
      let best = 0, bestDist = Infinity;
      svgEl._grid.forEach((t, i) => {
        const d = Math.abs(xF(t) - px);
        if (d < bestDist) { bestDist = d; best = i; }
      });
      if (bestDist > 20) { chartHud.classList.add('hidden'); return; }
      const exp = svgEl._refF.pts[best]?.exp || '';
      const dteRaw = svgEl._refF.pts[best]?.realDte;
      const dte = dteRaw != null ? Math.round(dteRaw) : null;

      // 构建曲线映射 { date: { exp: { price, oi } } }
      const byDate = {};
      svgEl._curves.forEach(c => {
        const fmap = {};
        c.pts.forEach(p => { if (p.exp != null) fmap[p.exp] = p; });
        byDate[c.date] = fmap;
      });

      // 选关键日期：最新 / T-1 / T-5 / T-10 / T-20
      const allDates = [...(svgEl._selDates || [])].sort();
      const latest = allDates[allDates.length - 1];
      const keyOffsets = [0, -1, -5, -10, -20];
      const keyDates = [];
      keyOffsets.forEach(off => {
        const idx = allDates.length - 1 + off;
        if (idx >= 0 && idx < allDates.length) {
          const d = allDates[idx];
          if (!keyDates.find(k => k.date === d)) keyDates.push({ date: d, label: off === 0 ? '最新' : 'T' + off });
        }
      });

      // 区间高低点（基于全部曲线）
      let hi = -Infinity, lo = Infinity;
      svgEl._curves.forEach(c => {
        const p = byDate[c.date]?.[exp];
        if (p && p.price != null) { hi = Math.max(hi, p.price); lo = Math.min(lo, p.price); }
      });

      const MONO = '"JetBrains Mono",ui-monospace,monospace';
      let rows = '';
      keyDates.forEach(kd => {
        const p = byDate[kd.date]?.[exp];
        if (!p || p.price == null) return;
        const isLatest = kd.label === '最新';
        const priceHtml = isLatest
          ? '<span style="font-family:' + MONO + ';font-weight:700;color:var(--accent);">' + fmtNum(p.price, 2) + '</span>'
          : '<span style="font-family:' + MONO + ';color:var(--text-primary);">' + fmtNum(p.price, 2) + '</span>';
        const oiHtml = p.oi ? '<span style="color:var(--text-muted);font-family:' + MONO + ';">OI ' + fmtNumShort(p.oi) + '</span>' : '';
        rows += '<div style="display:flex;justify-content:space-between;gap:8px;padding:1px 0;font-size:10px;">'
          + '<span style="font-family:' + MONO + ';color:var(--text-muted);">' + esc(kd.label) + ' ' + esc(fmtDateMD(kd.date)) + '</span>'
          + priceHtml + oiHtml + '</div>';
      });
      if (hi > lo) {
        rows += '<div style="margin-top:3px;border-top:1px solid var(--border-subtle);padding-top:3px;font-size:10px;display:flex;gap:4px;">'
          + '<span style="color:var(--text-muted);">区间高</span><span style="font-family:' + MONO + ';color:var(--up);">' + fmtNum(hi, 2) + '</span>'
          + '<span style="color:var(--text-muted);margin-left:auto;">低</span><span style="font-family:' + MONO + ';color:var(--down);">' + fmtNum(lo, 2) + '</span>'
          + '</div>';
      }

      let html = '<div style="font-family:' + MONO + ';font-weight:700;color:var(--text-primary);font-size:11px;margin-bottom:4px;">'
        + esc(exp) + (dte != null ? ' <span style="color:var(--text-muted);font-weight:400;">' + dte + ' 天</span>' : '') + '</div>'
        + rows;

      chartHud.innerHTML = html;
      const wrapRect = chartWrap.getBoundingClientRect();
      let hx = px + 12, hy = (e.clientY - rect.top) + 10;
      if (hx + 220 > wrapRect.width) hx = px - 230;
      if (hy + 200 > wrapRect.height) hy = Math.max(0, hy - 210);
      chartHud.style.left = hx + 'px';
      chartHud.style.top = hy + 'px';
      chartHud.classList.remove('hidden');
    });
    svgEl.addEventListener('mouseleave', () => chartHud.classList.add('hidden'));
  }

  /* ============ 关键曲线图例（去噪版） ============ */
  function refreshLegend() {
    const data = Core.state.data.snapshots;
    if (!data) return;
    const row = document.getElementById('tsLegendRow');
    if (!row) return;
    row.innerHTML = '';
    selRecompute();
    const dsAll = [...sel.dates].sort();

    // 静态图例：4 条关键曲线（线型 + 实际日期）+ 历史分位带
    const makeItem = (swatch, label, dateTxt) => {
      const el = document.createElement('span');
      el.className = 'ts-keylegend-item';
      el.innerHTML = swatch + '<span class="ts-keylegend-lab">' + esc(label) + '</span>' + (dateTxt ? '<span class="ts-keylegend-date">' + esc(dateTxt) + '</span>' : '');
      return el;
    };
    keyDatesOf(dsAll).forEach(k => {
      const st = KEY_STYLES[String(k.off)] || KEY_STYLES['-20'];
      const dash = st.dash ? ' stroke-dasharray="' + st.dash + '"' : '';
      const swatch = '<svg width="24" height="8" viewBox="0 0 24 8"><line x1="1" y1="4" x2="23" y2="4" stroke="' + st.col + '" stroke-width="' + (k.off === 0 ? 2.4 : 1.6) + '"' + dash + ' stroke-linecap="round"/></svg>';
      row.appendChild(makeItem(swatch, st.label, fmtDateMD(k.date)));
    });
    row.appendChild(makeItem(
      '<svg width="24" height="8" viewBox="0 0 24 8"><rect x="1" y="1" width="22" height="6" rx="2" fill="rgba(139,92,246,0.16)"/><line x1="1" y1="4" x2="23" y2="4" stroke="#94A3B8" stroke-width="1" stroke-dasharray="3 2"/></svg>',
      '历史10–90%', ''
    ));
    // 低流动弱化图例（默认开启，且当前曲线确有弱化点时显示）
    const symNow = Core.state.symbol;
    const cvNow = curveFor(latestSnapshotDate(symNow), symNow) || [];
    if (viewState.liq && cvNow.length) {
      const li = liquidityMapOf(cvNow);
      const hasWeak = li.any && cvNow.some(p => li.map[String(p.exp)] === false);
      if (hasWeak) {
        row.appendChild(makeItem(
          '<svg width="24" height="8" viewBox="0 0 24 8"><line x1="1" y1="4" x2="23" y2="4" stroke="#64748B" stroke-width="1.1" stroke-dasharray="3 3" opacity="0.7" stroke-linecap="round"/><circle cx="12" cy="4" r="1.6" fill="none" stroke="#64748B" stroke-width="0.9"/></svg>',
          '低流动（弱化）', ''
        ));
      }
    }
    // 现货基准线图例（仅在可绘制量级时提示）
    const spInfo = spotInfoOf(symNow);
    if (spInfo && cvNow.length) {
      let lo = Infinity, hi = -Infinity;
      cvNow.forEach(p => { if (p.price != null) { lo = Math.min(lo, p.price); hi = Math.max(hi, p.price); } });
      const mid = (lo + hi) / 2, span = (hi - lo) || Math.abs(hi) * 0.02 || 1;
      if (isFinite(mid) && Math.abs(spInfo.spot - mid) <= span * 0.75) {
        row.appendChild(makeItem(
          '<svg width="24" height="8" viewBox="0 0 24 8"><line x1="1" y1="4" x2="23" y2="4" stroke="#14B8A6" stroke-width="1.2" stroke-dasharray="5 3" stroke-linecap="round"/></svg>',
          '现货 ' + fmtNum(spInfo.spot, 0), ''
        ));
      }
    }

    // 日历自定义多日选择时，提供一键恢复关键曲线
    if (viewState.custom) {
      const reset = document.createElement('button');
      reset.type = 'button';
      reset.className = 'ts-keylegend-reset';
      reset.textContent = '自定义 ' + dsAll.length + ' 日 · 恢复关键曲线';
      reset.addEventListener('click', () => {
        viewState.custom = false;
        const { w, h } = getSvgSize();
        if (!isPlayMode) renderStatic(w, h);
        refreshLegend();
      });
      row.appendChild(reset);
    }
    // 更新日历按钮计数 + 折叠状态摘要
    updateCalCount();
  }

  /* ============ 对外入口 ============ */

  function onSymbolChange(sym) {
    if (isPlayMode) stopPlay();
    clearCurveCache();
    viewState.custom = false;
    selectedHop = null;
    selectedPairKey = null;
    spreadRowIndex = {};
    initSel();
    refreshLegend();
    refreshSummary();
    // double-rAF 确保 flex 布局完全稳定
    requestAnimationFrame(() => requestAnimationFrame(() => {
      const { w, h } = getSvgSize();
      prevSize = { w, h };
      renderStatic(w, h);
    }));
  }

  function onViewSwitch(view) {
    const oiBtn = document.getElementById('tsOiToggleBtn');
    if (view !== 'curve') {
      if (oiBtn) oiBtn.classList.add('hidden');
      if (isPlayMode) stopPlay(); return;
    }
    if (oiBtn) oiBtn.classList.remove('hidden');
    if (!svgEl) return;
    requestAnimationFrame(() => requestAnimationFrame(() => {
      const { w, h } = getSvgSize();
      prevSize = { w, h };
      if (isPlayMode) {
        playData = buildPlayData();
        if (playData) { playRender(playData, w, h); playState.pos = 0; drawAt(0); }
      } else {
        renderStatic(w, h);
      }
    }));
  }

  function onActive() {
    if (!svgEl) { initDom(); }
    if (!Core.state.loaded) return;
    clearCurveCache();
    initSel();
    refreshLegend();
    refreshSummary();
    requestAnimationFrame(() => requestAnimationFrame(() => {
      const { w, h } = getSvgSize();
      prevSize = { w, h };
      renderStatic(w, h);
    }));
  }

  function bindDom() {
    // OI 持仓量右轴开关
    const oiBtn = document.getElementById('tsOiToggleBtn');
    if (oiBtn) {
      oiBtn.addEventListener('click', () => {
        sel.oiVisible = !sel.oiVisible;
        oiBtn.textContent = sel.oiVisible ? '持仓/隐藏' : '持仓/显示';
        oiBtn.style.background = sel.oiVisible ? 'var(--bg-soft)' : 'var(--bg-accent-muted)';
        oiBtn.style.borderColor = sel.oiVisible ? 'var(--border-subtle)' : 'var(--bg-accent)';
        oiBtn.style.color = sel.oiVisible ? 'var(--text-secondary)' : 'var(--accent)';
        const { w, h } = getSvgSize();
        prevSize = { w, h };
        renderStatic(w, h);
      });
      // 初始状态
      oiBtn.textContent = sel.oiVisible ? '持仓/隐藏' : '持仓/显示';
    }
    // ======== 播放栏绑定（完全对齐源代码） ========
    const PLAY_SPEEDS = [1, 0.5, 2, 4];
    // 播放按钮：单一入口（startPlay / resumePlay / pausePlay）
    const playBtn = document.getElementById('tsPlayBtn');
    if (playBtn) playBtn.addEventListener('click', () => {
      if (playState.playing) pausePlay();
      else if (isPlayMode) resumePlay();
      else startPlay();
      playBtn.blur();
    });
    // 退出按钮（红色 × + 退出文字，播放中才显示）
    const exitBtn = document.getElementById('tsPlayExit');
    if (exitBtn) exitBtn.addEventListener('click', () => {
      if (!isPlayMode) return;
      stopPlay();
      exitBtn.blur();
    });
    // 速度按钮：循环切换（1× → 0.5× → 2× → 4× → 1×）
    const spdBtn = document.getElementById('tsPlaySpd');
    if (spdBtn) {
      spdBtn.addEventListener('click', () => {
        const i = PLAY_SPEEDS.indexOf(playState.speed);
        playState.speed = PLAY_SPEEDS[(i + 1 + PLAY_SPEEDS.length) % PLAY_SPEEDS.length];
        spdBtn.textContent = playState.speed + '×';
        if (isPlayMode && playState.playing) {
          playState.t0 = 0;  // 变速后从当前进度继续，避免位置跳变
        }
        spdBtn.blur();
      });
      // 初始化显示
      spdBtn.textContent = playState.speed + '×';
    }
    // 进度条点击跳转
    const prog = document.getElementById('tsPlayProgress');
    if (prog) prog.addEventListener('click', (e) => {
      if (!playData) return;
      const rect = prog.getBoundingClientRect();
      const frac = Math.max(0, Math.min(1, (e.clientX - rect.left) / rect.width));
      playState.pos = frac * (playData.frames.length - 1);
      drawAt(playState.pos);
      // 如果之前没在播放，点击后继续保持暂停（让用户看清楚）
    });
    // 回放条折叠（localStorage 记忆）
    const foldBtn = document.getElementById('tsPlayFold');
    const playBar = document.getElementById('tsPlayBar');
    if (foldBtn && playBar) {
      try {
        if (localStorage.getItem('tsPlayBarCollapsed') === '1') playBar.classList.add('collapsed');
      } catch (err) {}
      foldBtn.addEventListener('click', () => {
        playBar.classList.toggle('collapsed');
        try { localStorage.setItem('tsPlayBarCollapsed', playBar.classList.contains('collapsed') ? '1' : '0'); } catch (err) {}
        foldBtn.blur();
      });
    }
    // 流动性过滤（按钮 + L 键）
    const liqBtn = document.getElementById('tsLiqToggle');
    if (liqBtn) {
      liqBtn.classList.toggle('on', viewState.liq);
      liqBtn.addEventListener('click', () => { toggleLiqFilter(); liqBtn.blur(); });
    }
    const liqBadge = document.getElementById('tsLiqBadge');
    if (liqBadge) liqBadge.classList.toggle('hidden', !viewState.liq);
    // ======== 日历弹窗绑定（完全对齐原版 source） ========
    // 1. 底部交易日按钮 → 打开 modal（唯一入口）
    const popupBtn = document.getElementById('tsCalPopupBtn');
    if (popupBtn) popupBtn.addEventListener('click', (e) => { e.stopPropagation(); openCal(); });
    // 2. 关闭按钮（×）+ Esc key
    const calCloseBtn = document.getElementById('tsModalCalClose');
    if (calCloseBtn) calCloseBtn.addEventListener('click', closeCal);
    // 3. modal 背景点击 → 关闭
    const modal = document.getElementById('tsModalCal');
    if (modal) modal.addEventListener('click', (e) => { if (e.target === modal) closeCal(); });
    // 4. 上一月 / 下一月
    const calPrev = document.getElementById('tsCalPrev');
    const calNext = document.getElementById('tsCalNext');
    if (calPrev) calPrev.addEventListener('click', () => calStep(-1));
    if (calNext) calNext.addEventListener('click', () => calStep(1));
    // 5. 快捷 chips（原版 data-q 命名）
    document.querySelectorAll('#tsCalQuick .chip').forEach(btn => {
      btn.addEventListener('click', () => calQuick(btn.dataset.q));
    });
    // 6. 日历 grid pointer 事件（拖选区间 + 自动翻月）
    bindCalGridEvents();
    // 7. keyboard：Esc 关弹窗/退出播放；←/→ 切品种；Space 播放/暂停；L 流动性过滤
    document.addEventListener('keydown', (e) => {
      if (Core.state.view !== 'curve' || !Core.state.active) return;
      const tag = (e.target && e.target.tagName ? e.target.tagName : '').toLowerCase();
      if (tag === 'input' || tag === 'textarea' || tag === 'select' || (e.target && e.target.isContentEditable)) return;
      if (e.code === 'Escape') {
        if (calState.dragging) {
          calAutoStop(); calState.dragging = false; calState.dragFrom = calState.dragTo = null;
          updateCalPreview(); e.preventDefault(); return;
        }
        // 播放中 → 优先退出播放（对齐源代码 Esc 语义）
        if (isPlayMode) { stopPlay(); e.preventDefault(); return; }
        // modal 开着 → 先关
        const mm = document.getElementById('tsModalCal');
        if (mm && !mm.classList.contains('hidden')) { closeCal(); return; }
      }
      // 日历弹窗 / 拖选进行中：屏蔽其余快捷键，仅保留 Esc
      const calM = document.getElementById('tsModalCal');
      const calOpen = !!(calM && !calM.classList.contains('hidden'));
      if (calOpen || calState.dragging) { if (e.code === 'Space') e.preventDefault(); return; }
      if (e.code === 'ArrowLeft') { e.preventDefault(); Core.prevSymbol(); return; }
      if (e.code === 'ArrowRight') { e.preventDefault(); Core.nextSymbol(); return; }
      if (e.code === 'KeyL') { e.preventDefault(); toggleLiqFilter(); return; }
      if (e.code === 'Space') {
        if (tag === 'button') return; // 焦点按钮的原生 Space 点击优先，避免双重触发
        e.preventDefault();
        if (playState.playing) pausePlay();
        else if (isPlayMode) resumePlay();
        else startPlay();
        return;
      }
    });
    // ResizeObserver
    if (chartWrap && 'ResizeObserver' in global) {
      resizeObs = new global.ResizeObserver(() => {
        const { w, h } = getSvgSize();
        if (w === prevSize.w && h === prevSize.h) return;
        prevSize = { w, h };
        if (isPlayMode && playData) {
          playRender(playData, w, h); drawAt(playState.pos);
        } else if (!isPlayMode) {
          renderStatic(w, h);
        }
      });
      resizeObs.observe(chartWrap);
    }
  }

  function initDom() {
    svgEl = document.getElementById('tsChart');
    chartWrap = document.getElementById('tsChartWrap');
    chartHud = document.getElementById('tsChartHud');
    chartEmpty = document.getElementById('tsChartEmpty');
    if (svgEl) { curveSvgNS = true; /* 不再调用旧 bindHud —— 新十字光标 + onMainHover 已在 renderStatic 内绑 hcatch pointer 事件 */ }
  }

  function init() {
    initDom();
    bindDom();
    // 数据就绪后渲染（若已 loaded）
    if (Core.state.loaded) onActive();
    // 订阅 ts-core 的 loaded 事件（轮询）
    const checkLoaded = setInterval(() => {
      if (Core.state.loaded) { clearInterval(checkLoaded); onActive(); }
    }, 200);
  }

  /* ================================================================
     右栏 42%：结构解读 + 七态 + 基差 + 月差走势表 + 信号 + 状态总览抽屉
  ================================================================== */

  // 窗口天数（localStorage 持久化）
  function getWinDays() {
    const v = parseInt(localStorage.getItem('tsWinDays') || '15', 10);
    return isNaN(v) ? 15 : Math.max(5, Math.min(60, v));
  }
  function setWinDays(n) {
    n = Math.max(5, Math.min(60, n));
    localStorage.setItem('tsWinDays', String(n));
    winState.days = n;
  }
  const winState = { days: getWinDays() };

  // 七态颜色映射
  const SHAPE_TAGS = {
    cont:        { label: 'Contango',  short: '牛',   bg: 'bg-[#34D399]/15',   border: 'border-[#34D399]/40', text: 'text-[#34D399]' },
    'cont-hops': { label: 'Contango+Hops', short: '牛跳', bg: 'bg-[#34D399]/15', border: 'border-[#6EE7B7]/50', text: 'text-[#6EE7B7]' },
    back:        { label: 'Backwardation', short: '熊', bg: 'bg-[#F59E0B]/15',   border: 'border-[#F59E0B]/40', text: 'text-[#F59E0B]' },
    'back-hops': { label: 'Backwardation+Hops', short: '熊跳', bg: 'bg-[#F59E0B]/15', border: 'border-[#FCA5A5]/50', text: 'text-[#FCA5A5]' },
    flat:        { label: 'Flat',      short: '平',   bg: 'bg-slate-500/15',   border: 'border-slate-400/40', text: 'text-slate-300' },
    mixed:       { label: 'Mixed',     short: '混',   bg: 'bg-amber-500/15',   border: 'border-amber-500/40', text: 'text-amber-300' },
  };
  function shapeTag(shape) { return SHAPE_TAGS[shape] || { label: shape || '—', short: shape || '—', bg: 'bg-slate-600/20', border: 'border-slate-500/30', text: 'text-slate-300' }; }

  // ===== 月差组合：主力-次主力 / 核心跨期（1-5 · 5-9 · 9-1） =====
  /** 由全部挂牌合约取主力与次主力（流动优先、OI 最大），按到期月份排序 */
  function mainSecondaryPair(sym, date) {
    const all = allContractsAt(sym, date);
    if (all.length < 2) return null;
    const th = liqThresholdOf(all);
    const liquid = all.filter(p => isContractLiquid(p, th));
    const pool = liquid.length >= 2 ? liquid : all;
    const ranked = [...pool].sort((a, b) => (b.oi || 0) - (a.oi || 0));
    const top = ranked.slice(0, 2).sort((a, b) => String(a.exp) < String(b.exp) ? -1 : 1);
    return top.length === 2 ? top : null;
  }

  function makeAdjacentRow(sym, date, s, an) {
    const spark = spreadSeries(sym, s.ea, s.eb, date, winState.days);
    const oldHop = analysisHopOf(an, s.ea, s.eb);
    const pct = oldHop && oldHop.pct != null ? oldHop.pct : null;
    return {
      key: s.ea + '-' + s.eb,
      ea: s.ea, eb: s.eb,
      sp: s.sp,
      isLiquid: s.isLiquid,
      daysGap: s.daysGap,
      spark: spark,
      d1d: spark.d1d,
      pct: pct,
      pctSrc: 'analysis',
      pctN: oldHop && oldHop.n != null ? oldHop.n : spark.n,
      tag: '',
    };
  }

  function makeMainRow(sym, date, a, b, tag) {
    // 同月分位：该组合自身全部历史快照样本（截至当前回放日）
    const full = spreadSeries(sym, a.exp, b.exp, date, 0);
    const spark = spreadSeries(sym, a.exp, b.exp, date, winState.days);
    const cur = +(a.price - b.price).toFixed(3);
    const th = liqThresholdOf(allContractsAt(sym, date));
    let pct = null;
    if (full.n >= 5) pct = percentileRank(full.vals, cur);
    return {
      key: a.exp + '-' + b.exp,
      ea: a.exp, eb: b.exp,
      sp: cur,
      isLiquid: isContractLiquid(a, th) && isContractLiquid(b, th),
      daysGap: (a.dte != null && b.dte != null) ? b.dte - a.dte : null,
      spark: spark,
      d1d: spark.d1d,
      pct: pct,
      pctSrc: 'self',
      pctN: full.n,
      tag: tag || '',
    };
  }

  /** 主力跨期：主力-次主力 + 1-5 / 5-9 / 9-1 核心组合 */
  function buildMainSpreadRows(sym, date) {
    const cv = allContractsAt(sym, date);
    if (cv.length < 2) return [];
    const rows = [];
    const top = mainSecondaryPair(sym, date);
    if (top) rows.push(makeMainRow(sym, date, top[0], top[1], '主/次'));

    const core = cv.filter(p => {
      const m = +String(p.exp).slice(2, 4);
      return m === 1 || m === 5 || m === 9;
    }).sort((a, b) => String(a.exp) < String(b.exp) ? -1 : 1);
    for (let i = 0; i < core.length - 1; i++) {
      const a = core[i], b = core[i + 1];
      const gap = (+String(b.exp).slice(2, 4) - +String(a.exp).slice(2, 4) + 12) % 12;
      if (gap !== 4) continue; // 1→5 / 5→9 / 9→1
      const key = a.exp + '-' + b.exp;
      if (rows.some(r => r.key === key)) continue;
      rows.push(makeMainRow(sym, date, a, b, ''));
      if (rows.length >= 5) break;
    }
    return rows;
  }

  function buildAdjacentRows(sym, date) {
    const an = Core.state.data.analysis?.products?.[sym];
    return spreadsAt(sym, date).map(s => makeAdjacentRow(sym, date, s, an));
  }

  function renderSparkline(spark, w, h) {
    if (!spark || !spark.vals || spark.vals.length < 2) return '<svg viewBox="0 0 ' + w + ' ' + h + '" class="inline-block" width="' + w + '" height="' + h + '"></svg>';
    const vals = spark.vals;
    const lo = Math.min(...vals), hi = Math.max(...vals);
    const span = hi - lo || Math.abs(hi) * 0.02 + 1;
    const pad = 1;
    let d = '', pen = false;
    const xs = vals.length > 1 ? w / (vals.length - 1) : 0;
    vals.forEach((v, i) => {
      const x = (i * xs).toFixed(1);
      const y = (h - pad - (v - lo) / span * (h - pad * 2)).toFixed(1);
      d += pen ? ' L' + x + ' ' + y : ' M' + x + ' ' + y;
      pen = true;
    });
    const isUp = vals[vals.length - 1] >= vals[0];
    const col = isUp ? '#34D399' : '#F87171';
    const endX = ((vals.length - 1) * xs).toFixed(1);
    const endY = (h - pad - (vals[vals.length - 1] - lo) / span * (h - pad * 2)).toFixed(1);
    // 极值虚线（window hi / lo）
    const hiY = (pad).toFixed(1);
    const loY = (h - pad).toFixed(1);
    return '<svg viewBox="0 0 ' + w + ' ' + h + '" class="inline-block" width="' + w + '" height="' + h + '">'
      + '<line x1="0" y1="' + hiY + '" x2="' + w + '" y2="' + hiY + '" stroke="#475569" stroke-dasharray="2 2" stroke-width="0.5"/>'
      + '<line x1="0" y1="' + loY + '" x2="' + w + '" y2="' + loY + '" stroke="#475569" stroke-dasharray="2 2" stroke-width="0.5"/>'
      + '<path d="' + d + '" fill="none" stroke="' + col + '" stroke-width="1.2" stroke-linejoin="round" stroke-linecap="round"/>'
      + '<circle cx="' + endX + '" cy="' + endY + '" r="1.8" fill="' + col + '"/>'
      + '</svg>';
  }

  // ===== 右栏主渲染入口（dateOverride：回放当前帧，保证全站同源同步） =====
  function renderRightColumnUnsafe(sym, dateOverride) {
    const data = Core.state.data.snapshots;
    const an = Core.state.data.analysis?.products?.[sym];
    const targetDate = dateOverride || latestSnapshotDate(sym);
    const lastDate = latestSnapshotDate(sym);
    const snap = snapshotAt(sym, targetDate);
    if (!an && !snap) { console.warn('[TS-Right] no analysis/unified for', sym); clearRightColumn(); return; }

    // --- 1) 结构解读头 + 七态徽章（当前回放日快照优先）---
    const rawShape = snap && snap.structure ? String(snap.structure.shape || '') : '';
    const mappedShape = rawShape === 'contango' ? 'cont'
      : rawShape === 'back' ? 'back'
      : rawShape === 'flat' ? 'flat'
      : rawShape === 'mixed' ? 'mixed' : '';
    const shapeKey = mappedShape || (!snap ? (shapeFromSpreads(spreadsAt(sym, targetDate)) || (an && an.shape) || '') : '');
    const badge = shapeTag(shapeKey);
    const badgeEl = document.getElementById('tsStBadge');
    if (badgeEl) { badgeEl.textContent = badge.short; badgeEl.className = 'px-1.5 py-0.5 rounded text-[9px] font-bold shrink-0 ' + badge.bg + ' ' + badge.border + ' ' + badge.text; }

    // 七态卡片
    const st7State = document.getElementById('tsSt7State');
    const st7Text  = document.getElementById('tsSt7Text');
    const st7Detail = document.getElementById('tsSt7Detail');
    if (st7State) { st7State.textContent = badge.label; st7State.className = 'px-1.5 py-0.5 rounded text-[9.5px] font-bold ' + badge.bg + ' ' + badge.border + ' ' + badge.text; }
    if (st7Text) {
      if (snap && snap.structure && snap.structure.signal) {
        st7Text.textContent = snap.structure.signal;
      } else {
        let txt = '';
        switch (shapeKey) {
          case 'cont':    txt = '远月升水（近月贴水），曲线整体向上倾斜'; break;
          case 'back':    txt = '近月升水（远月贴水），曲线整体向下倾斜'; break;
          case 'flat':    txt = '曲线近远月价差极小，处于震荡整理'; break;
          case 'cont-hops': txt = '整体正斜率但存在局部回撤'; break;
          case 'back-hops': txt = '整体负斜率但存在局部修复'; break;
          case 'mixed':   txt = '相邻月差方向不一致，结构混合'; break;
          default: txt = '';
        }
        st7Text.textContent = txt;
      }
      st7Text.title = st7Text.textContent;
    }
    if (st7Detail) {
      const roll = annualizedRollOf(sym, targetDate);
      const width = curveWidthOf(sym, targetDate);
      if (roll && roll.value != null) {
        st7Detail.innerHTML = '年化展期率 <span class="' + (roll.value >= 0 ? 'text-[#34D399]' : 'text-[#F87171]') + '"> '
          + (roll.value >= 0 ? '+' : '') + Number(roll.value).toFixed(2) + '%</span>'
          + ' · ' + (width == null ? '曲线宽度 --' : (width > 0 ? 'Back' : width < 0 ? 'Contango' : '曲线') + '宽度 ' + (width >= 0 ? '+' : '') + fmtNum(width, 0))
          + ' · 口径 近−远';
      } else {
        st7Detail.textContent = '暂无展期率数据';
      }
      st7Detail.title = '基差 = 现货 − 主力；月差 = 近月 − 远月；年化展期率 = 月差/远月×365/间隔天数×100%';
    }

    // 窗口控件
    updateWinRange();

    // --- 2) 现货基差条（当前快照优先，显式标注锚定合约）---
    let basis = null;
    const sb = snap && snap.basis ? snap.basis : null;
    if (sb && sb.spot != null && sb.value != null) {
      basis = { spot: sb.spot, db: sb.value, rate: sb.rate, stale: !!sb.stale, asof: sb.asof, mainCode: sb.main_code || '', source: sb.source || '' };
    } else {
      const ob = Core.state.data.basis?.spot?.[sym];
      if (ob && typeof ob === 'object' && ob.spot != null && ob.db != null) {
        basis = { spot: ob.spot, db: ob.db, rate: ob.rate, stale: false, asof: Core.state.data.basis?.asof, mainCode: '', source: 'local_basis_js' };
      }
    }
    const basisStrip = document.getElementById('tsBasisStrip');
    if (basisStrip) {
      if (basis) {
        basisStrip.classList.remove('hidden'); basisStrip.classList.add('flex');
        const anchorExp = basis.mainCode ? String(basis.mainCode).slice(sym.length) : '';
        const anchorLbl = anchorExp || '主力';
        document.getElementById('tsBasisSpot').textContent = fmtNum(basis.spot, 2);
        document.getElementById('tsBasisDb').textContent = '基差 (现货-' + anchorLbl + ') ' + fmtNum(basis.db, 2);
        document.getElementById('tsBasisRate').textContent = '率 '
          + (basis.rate != null ? (basis.rate * 100).toFixed(2) + '%' : '--')
          + (basis.stale ? ' ·滞后' : '');
        basisStrip.title = '基差 = 现货 − 主力(' + anchorLbl + ') = ' + fmtNum(basis.spot, 2) + ' − 主力价 = ' + fmtNum(basis.db, 2)
          + '\n现货日期 ' + (basis.asof || '--') + (basis.stale ? '（滞后）' : '')
          + (basis.source ? ' · ' + basis.source : '')
          + (dateOverride ? '\n注：回放中现货基准仍为最新现货快照' : '');
      } else {
        basisStrip.classList.add('hidden'); basisStrip.classList.remove('flex');
      }
    }

    // --- 3) 月差表：主力跨期 / 相邻自然月 Tab ---
    const tbody = document.getElementById('tsSpreadTbody');
    const signalsBox = document.getElementById('tsSignalsBox');
    if (!tbody) return;
    tbody.innerHTML = '';
    spreadRowIndex = {};

    const rowMode = viewState.spreadMode === 'adjacent' ? 'adjacent' : 'main';
    const hops = rowMode === 'main' ? buildMainSpreadRows(sym, targetDate) : buildAdjacentRows(sym, targetDate);

    // Tab 激活态 / 口径提示 / 表头 tooltip
    document.querySelectorAll('#tsSpreadTabs [data-ts-spread-mode]').forEach(btn => {
      btn.classList.toggle('active', btn.dataset.tsSpreadMode === rowMode);
    });
    const modeHint = document.getElementById('tsSpreadModeHint');
    if (modeHint) modeHint.textContent = rowMode === 'main' ? '主力-次主 · 1-5 · 5-9 · 9-1' : '逐月相邻 · 近−远';
    const pctHead = document.getElementById('tsSpreadPctHead');
    if (pctHead) {
      pctHead.title = rowMode === 'main'
        ? '同月分位：该月差组合自身全部历史快照样本（n≥20）中的百分位'
        : '同月分位：后端 analysis 同月龄样本（样本日期见单元格悬浮提示）';
    }

    let weakN = 0;
    hops.forEach(hop => {
      const label = hop.ea + '-' + hop.eb;
      // 低流动月差段：不再隐藏，灰显弱化，且不参与顶部最大月差
      const lowLiq = rowMode === 'adjacent' && viewState.liq && hop.isLiquid === false;
      if (lowLiq) weakN++;
      const pctVal = hop.pct;
      const pctN = hop.pctN || 0;
      const pctTxt = pctVal == null ? '--'
        : (pctN > 0 && pctN < 20 ? '~' + pctVal.toFixed(0) + '%' : pctVal.toFixed(1) + '%');
      const pctHex = pctVal == null ? 'var(--text-muted)'
        : pctVal < 15 ? '#F87171' : pctVal > 85 ? '#34D399' : 'var(--text-secondary)';
      const d1d = hop.d1d;
      const d1dTxt = d1d == null ? '--' : (d1d >= 0 ? '+' : '') + fmtNum(d1d, 0);
      const d1dHex = d1d == null ? 'var(--text-muted)' : d1d > 0 ? '#16a34a' : d1d < 0 ? '#dc2626' : 'var(--text-secondary)';
      const spTxt = (hop.sp >= 0 ? '+' : '') + fmtNum(hop.sp, 0);
      const spHex = hop.sp > 0 ? 'var(--up)' : hop.sp < 0 ? 'var(--down)' : 'var(--text-primary)';
      const pctTitle = pctVal == null
        ? '样本不足，暂不计算分位'
        : rowMode === 'main'
          ? '同月分位：该组合自身历史快照样本 n=' + pctN + '（截至 ' + targetDate + '）'
          : '同月分位：后端同月龄样本 n=' + pctN + (Core.state.data.analysis?.date ? '（analysis ' + Core.state.data.analysis.date + '）' : '');

      const tr = document.createElement('tr');
      tr.className = 'ts-spread-row' + (lowLiq ? ' lowliq' : '');
      tr.dataset.ea = hop.ea;
      tr.dataset.eb = hop.eb;
      tr.dataset.key = hop.key;
      tr.title = label + ' 月差 = ' + hop.ea + ' − ' + hop.eb + ' = ' + spTxt
        + (lowLiq ? '\n低流动/临交割段：已弱化，不参与最大月差' : '');
      tr.innerHTML =
        '<td class="px-1.5 py-1 whitespace-nowrap" style="font-weight:600;">' + esc(label)
          + (hop.tag ? '<span class="ts-hop-tag">' + esc(hop.tag) + '</span>' : '') + '</td>' +
        '<td class="px-1.5 py-1 text-right tabular-nums whitespace-nowrap" style="color:' + spHex + ';font-weight:600;">' + spTxt + '</td>' +
        '<td class="px-1.5 py-1 text-right tabular-nums whitespace-nowrap" style="color:' + d1dHex + ';">' + d1dTxt + '</td>' +
        '<td class="px-1.5 py-1 text-right tabular-nums whitespace-nowrap" style="color:' + pctHex + ';" title="' + esc(pctTitle) + '">' + esc(pctTxt) + '</td>' +
        '<td class="px-1.5 py-1 align-middle">' + renderSparkline(hop.spark, 72, 16) + '</td>';
      // 双向联动：悬停 → 主图高亮两个合约节点；离开 → 恢复持久选中
      tr.addEventListener('mouseenter', () => { if (!isPlayMode) drawSpreadHighlight(hop); });
      tr.addEventListener('mouseleave', () => {
        if (isPlayMode) return;
        if (selectedHop) drawSpreadHighlight(selectedHop); else clearSpreadHighlight();
      });
      tr.addEventListener('click', () => selectSpreadRow(tr, hop, label));
      // 主图 → 月差表：合约 → 行映射
      if (!spreadRowIndex[String(hop.ea)]) spreadRowIndex[String(hop.ea)] = { row: tr, hop: hop };
      if (!spreadRowIndex[String(hop.eb)]) spreadRowIndex[String(hop.eb)] = { row: tr, hop: hop };
      tbody.appendChild(tr);
    });

    // 弱化提示（诚实标注：低流动段仍展示，但灰显且不参与最大月差）
    if (rowMode === 'adjacent' && viewState.liq && weakN > 0) {
      const tr = document.createElement('tr');
      tr.innerHTML = '<td colspan="5" class="px-1.5 py-1 text-center" style="font-size:9px;color:var(--text-muted);">已弱化 ' + weakN + ' 个低流动/临交割月差段（灰显，不参与最大月差；L 切换）</td>';
      tbody.appendChild(tr);
    }

    // --- 4) 结构信号卡片（当前日快照优先；历史回放日不挪用最新信号）---
    if (signalsBox) {
      signalsBox.innerHTML = '';
      const sigText = snap && snap.structure && snap.structure.signal ? snap.structure.signal : '';
      if (sigText) {
        const card = document.createElement('div');
        card.className = 'px-2 py-1.5 rounded border text-[10px] leading-relaxed bg-slate-600/10 border-slate-500/30 text-slate-300';
        card.innerHTML =
          '<div class="font-semibold">' + esc(sigText) + '</div>' +
          '<div class="text-[9px] opacity-75 mt-0.5">统一快照 · ' + esc(snap.session || '') + ' · ' + esc(snap.asof || '') + '</div>';
        signalsBox.appendChild(card);
        const reasons = (snap.health && snap.health.reasons) || [];
        reasons.slice(0, 3).forEach(r => {
          const note = document.createElement('div');
          note.className = 'px-2 py-0.5 text-[9px]';
          note.style.color = 'var(--text-muted)';
          note.textContent = '· ' + r;
          signalsBox.appendChild(note);
        });
      } else if (!dateOverride || targetDate === lastDate) {
        const signals = (an && an.signals) || [];
        signals.forEach(sig => {
          const sev = sig.sev === 'high' ? 'bg-[#EF4444]/15 border-[#EF4444]/40 text-[#FCA5A5]'
                      : sig.sev === 'low'  ? 'bg-slate-600/15 border-slate-500/40 text-slate-300'
                      : 'bg-amber-500/10 border-amber-500/30 text-amber-300';
          const stateTxt = sig.state === 'active' ? '持续 · 自' : '已结束 · 自';
          const card = document.createElement('div');
          card.className = 'px-2 py-1.5 rounded border text-[10px] leading-relaxed ' + sev;
          card.innerHTML =
            '<div class="font-semibold">' + esc(sig.t || sig.short || '') + '</div>' +
            '<div class="text-[9px] opacity-75 mt-0.5">' + stateTxt + ' ' + esc(sig.since || '') + ' 起' + (sig.type ? ' · ' + esc(sig.type) : '') + '</div>';
          signalsBox.appendChild(card);
        });
        if (!signals.length) {
          signalsBox.innerHTML = '<div class="text-[10px] px-2 py-1" style="color: var(--text-muted);">暂无异常信号</div>';
        }
      } else {
        signalsBox.innerHTML = '<div class="text-[10px] px-2 py-1" style="color: var(--text-muted);">回放历史日：异动信号仅对最新交易日生成</div>';
      }
    }
    // --- 5) 联动详情：优先恢复用户已选组合；主模式默认主力-次主力 ---
    const detail = document.getElementById('tsSpreadDetail');
    const fallbackBox = document.getElementById('tsSignalsFallback');
    let targetRow = null;
    if (selectedPairKey) targetRow = tbody.querySelector('tr[data-key="' + selectedPairKey + '"]');
    // 默认锚定：优先流动月差段（避免临交割/僵尸月占据右下角走势图）
    if (!targetRow) targetRow = tbody.querySelector('tr[data-ea]:not(.lowliq)') || tbody.querySelector('tr[data-ea]');
    if (targetRow && detail) {
      detail.classList.remove('hidden');
      fallbackBox?.classList.add('hidden');
      const tHop = hops.find(h => String(h.key) === String(targetRow.dataset.key));
      if (tHop) selectSpreadRow(targetRow, tHop, tHop.ea + '-' + tHop.eb);
    } else if (detail) {
      detail.classList.add('hidden');
      if (fallbackBox) {
        fallbackBox.classList.remove('hidden');
        fallbackBox.innerHTML = '<div class="text-[10px]" style="color:var(--text-muted);">当前无可用月差数据</div>';
      }
      selectedHop = null;
      selectedPairKey = null;
      clearSpreadHighlight();
    }
  }

  function renderRightColumn(sym, dateOverride) {
    return window.QuantApp.safeMount('tsSpreadTableWrap', function () { return renderRightColumnUnsafe(sym, dateOverride); }, '期限结构 · 月差详情');
  }

  function selectSpreadRow(rowEl, hop, label) {
    // 行高亮（纯背景色，不改字号/字重，避免行内列位移）
    const tbody = document.getElementById('tsSpreadTbody');
    if (tbody) tbody.querySelectorAll('tr').forEach(tr => tr.classList.remove('sel'));
    if (rowEl) rowEl.classList.add('sel');

    // 记录持久联动状态 → 主图高亮两个合约节点 + 价差标注
    selectedHop = hop ? { ea: hop.ea, eb: hop.eb, sp: hop.sp, label: label } : null;
    selectedPairKey = hop && hop.key ? hop.key : null;
    if (!isPlayMode) drawSpreadHighlight(selectedHop);
    if (rowEl && rowEl.scrollIntoView) {
      try { rowEl.scrollIntoView({ block: 'nearest' }); } catch (err) {}
    }

    const title = document.getElementById('tsSpreadDetailTitle');
    const tagEl = document.getElementById('tsSpreadDetailTag');
    const stat = document.getElementById('tsSpreadDetailStat');
    const svgEl = document.getElementById('tsSpreadDetailSvg');
    if (title) {
      title.textContent = (label || '') + ' 月差走势';
      title.title = '月差 = ' + (hop ? hop.ea : '') + ' − ' + (hop ? hop.eb : '') + '（近月 − 远月）';
    }
    const spark = hop?.spark;
    const hist = spark?.vals || [];
    const lastVal = hist.length ? hist[hist.length - 1] : (hop?.sp != null ? hop.sp : 0);
    // 统计行：现值 / 较昨 / 14日Δ / 均值 / 区间（全部来自同一「近−远」序列）
    if (stat) {
      const d14 = spark && spark.d14 != null ? spark.d14 : null;
      const avg = spark && spark.avg != null ? spark.avg : null;
      const lo = spark && spark.lo != null ? spark.lo : null;
      const hi = spark && spark.hi != null ? spark.hi : null;
      const fmtSigned = v => v == null ? '--' : (v >= 0 ? '+' : '') + fmtNum(v, 0);
      stat.textContent = '现值 ' + fmtSigned(lastVal)
        + ' · 14日 ' + fmtSigned(d14)
        + ' · 均值 ' + (avg == null ? '--' : fmtNum(avg, 0))
        + (lo != null && hi != null ? ' · 区间 ' + fmtNum(lo, 0) + '~' + fmtNum(hi, 0) : '');
      stat.title = stat.textContent
        + '\n现值/14日/均值/区间均按「近月 − 远月」同源价格计算';
    }
    if (tagEl) {
      const low = hop && hop.isLiquid === false && viewState.liq;
      tagEl.textContent = low ? '近−远 · 低流动' : '近−远';
      tagEl.style.color = low ? '#F59E0B' : 'var(--text-muted)';
      tagEl.title = low ? '该组合含低流动/临交割合约，走势仅供参考' : '月差 = 近月价格 − 远月价格（Back 为正，Contango 为负）';
    }

    // 渲染 N 日走势图 + 分位带（机构终端风格）
    if (svgEl) {
      const rect = svgEl.getBoundingClientRect();
      const W = Math.max(100, Math.round(rect.width));
      const H = Math.max(60, Math.round(rect.height));
      svgEl.setAttribute('viewBox', '0 0 ' + W + ' ' + H);
      // padR 预留右侧现值标签空间，标签紧贴数据点右侧，不再漂浮
      const padL = 50, padR = 46, padT = 14, padB = 18;
      const plotW = W - padL - padR, plotH = H - padT - padB;
      const isDark = document.documentElement.dataset.theme !== 'light';
      const gridCol = isDark ? '#1E273B' : '#E2E8F0';
      const axisCol = isDark ? '#334155' : '#CBD5E1';
      const textCol = isDark ? '#64748B' : '#94A3B8';
      const hist2 = hist.length ? hist : (spark?.vals || []);
      let s = '';
      if (hist2.length >= 2) {
        const lo = Math.min(...hist2), hi = Math.max(...hist2);
        const pad2 = (hi - lo) * 0.15 || 1;
        const vLo = lo - pad2, vHi = hi + pad2;
        const xF = i => padL + (plotW * i / (hist2.length - 1));
        const yF = v => padT + plotH * (1 - (v - vLo) / (vHi - vLo));

        s += '<defs><linearGradient id="tsSpreadFill" x1="0" y1="0" x2="0" y2="1">' +
          '<stop offset="0" stop-color="#3B82F6" stop-opacity="' + (isDark ? '0.22' : '0.16') + '"/>' +
          '<stop offset="1" stop-color="#3B82F6" stop-opacity="0"/></linearGradient></defs>';

        // 10–90% 分位带 + 50% 中位线
        const sorted = [...hist2].sort((a, b) => a - b);
        const q = f => sorted[Math.min(sorted.length - 1, Math.max(0, Math.floor((sorted.length - 1) * f)))];
        const p10 = q(0.1), p50 = q(0.5), p90 = q(0.9);
        const y10 = yF(p10), y50 = yF(p50), y90 = yF(p90);
        s += '<rect x="' + padL + '" y="' + y90.toFixed(1) + '" width="' + plotW + '" height="' + Math.max(0, y10 - y90).toFixed(1) +
          '" fill="' + (isDark ? 'rgba(139,92,246,0.10)' : 'rgba(59,130,246,0.08)') + '"/>';
        [['10%', p10, y10], ['50%', p50, y50], ['90%', p90, y90]].forEach(([lbl, val, yy]) => {
          s += '<line x1="' + padL + '" y1="' + yy.toFixed(1) + '" x2="' + (padL + plotW) + '" y2="' + yy.toFixed(1) +
            '" stroke="' + gridCol + '" stroke-width="0.6" stroke-dasharray="' + (lbl === '50%' ? '4 3' : '2 3') + '"/>';
          s += '<text x="' + (padL - 4) + '" y="' + (yy + 2.5).toFixed(1) + '" text-anchor="end" font-size="7.5" fill="' + textCol + '" font-family="' + SVG_MONO + '">' +
            lbl + ' ' + fmtNum(val, 0) + '</text>';
        });

        // 零轴（若区间跨越 0）
        if (vLo < 0 && vHi > 0) {
          const zy = yF(0);
          s += '<line x1="' + padL + '" y1="' + zy.toFixed(1) + '" x2="' + (padL + plotW) + '" y2="' + zy.toFixed(1) + '" stroke="' + axisCol + '" stroke-width="0.8" stroke-dasharray="3 3"/>';
        }

        // 面积渐变 + 主曲线
        let d = '';
        hist2.forEach((v, i) => {
          const x = xF(i).toFixed(1), y = yF(v).toFixed(1);
          d += (i ? ' L' : 'M') + x + ' ' + y;
        });
        const area = d + ' L' + xF(hist2.length - 1).toFixed(1) + ' ' + (padT + plotH) + ' L' + xF(0).toFixed(1) + ' ' + (padT + plotH) + ' Z';
        s += '<path d="' + area + '" fill="url(#tsSpreadFill)" stroke="none"/>';
        s += '<path d="' + d + '" fill="none" stroke="#3B82F6" stroke-width="1.6" stroke-linejoin="round" stroke-linecap="round"/>';

        // 现值红点 + 紧贴右侧真值标签
        const lx = xF(hist2.length - 1), ly = yF(lastVal);
        s += '<circle cx="' + lx.toFixed(1) + '" cy="' + ly.toFixed(1) + '" r="3" fill="#DC2626" stroke="' + (isDark ? '#0A0D14' : '#FFFFFF') + '" stroke-width="1"/>';
        const tagTxt = (lastVal >= 0 ? '+' : '') + fmtNum(lastVal, 0);
        const tagW = tagTxt.length * 5.6 + 2;
        let tx = lx + 7, anchor = 'start';
        if (tx + tagW > W - 2) { tx = lx - 7; anchor = 'end'; }
        s += '<text x="' + tx.toFixed(1) + '" y="' + (ly + 3.2).toFixed(1) + '" text-anchor="' + anchor + '" font-size="9" font-weight="700" fill="#DC2626" font-family="' + SVG_MONO + '" paint-order="stroke" stroke="' + (isDark ? '#0A0D14' : '#FFFFFF') + '" stroke-width="2.2">' +
          tagTxt + '</text>';

        // X 轴起止/中位日期
        const dts = spark?.dates || [];
        if (dts.length) {
          const idxs = [0, Math.floor((dts.length - 1) / 2), dts.length - 1];
          idxs.forEach((di, k) => {
            const x = xF(di);
            const anchor = k === 0 ? 'start' : (k === 2 ? 'end' : 'middle');
            s += '<text x="' + Math.max(padL, Math.min(padL + plotW, x)).toFixed(1) + '" y="' + (H - 4) + '" text-anchor="' + anchor +
              '" font-size="7.5" fill="' + textCol + '" font-family="' + SVG_MONO + '">' + esc(String(dts[di]).slice(5)) + '</text>';
          });
        }
      } else {
        s += '<text x="' + (W / 2) + '" y="' + (H / 2) + '" text-anchor="middle" font-size="10" fill="' + textCol + '">该月差区间数据不足</text>';
      }
      // 轴线
      s += '<line x1="' + padL + '" y1="' + padT + '" x2="' + padL + '" y2="' + (padT + plotH) + '" stroke="' + axisCol + '" stroke-width="0.5"/>';
      s += '<line x1="' + padL + '" y1="' + (padT + plotH) + '" x2="' + (padL + plotW) + '" y2="' + (padT + plotH) + '" stroke="' + axisCol + '" stroke-width="0.5"/>';
      svgEl.innerHTML = s;
    }
  }

  function clearRightColumn() {
    const tbody = document.getElementById('tsSpreadTbody');
    if (tbody) tbody.innerHTML = '';
    const sb = document.getElementById('tsSignalsBox');
    if (sb) sb.innerHTML = '';
    spreadRowIndex = {};
    selectedHop = null;
    selectedPairKey = null;
    clearSpreadHighlight();
  }

  function updateWinRange() {
    const all = snapshotDatesOf(Core.state.symbol);
    if (!all.length) return;
    const recent = all.slice(-winState.days);
    const from = recent[0]?.slice(5).replace('-', '/') || '--';
    const to = recent[recent.length - 1]?.slice(5).replace('-', '/') || '--';
    const rangeEl = document.getElementById('tsWinRange');
    const daysEl = document.getElementById('tsWinDays');
    if (rangeEl) rangeEl.textContent = from + ' – ' + to;
    if (daysEl) daysEl.textContent = winState.days + '日';
  }

  // ===== 状态总览抽屉 =====
  function openStPanel() {
    const data = Core.state.data.snapshots;
    const an   = Core.state.data.analysis;
    const anProducts = an?.products || {};
    if (!data || !Object.keys(anProducts).length) { console.warn('[TS-StPanel] no analysis'); return; }

    // 按七态分组
    const groups = {};
    Object.keys(anProducts).forEach(code => {
      const p = anProducts[code];
      const g = p.shape || 'flat';
      if (!groups[g]) groups[g] = [];
      groups[g].push({ code: code, name: data.products?.[code]?.name || code, shape: g });
    });

    const stGroups = document.getElementById('tsStGroups');
    const stChgBox = document.getElementById('tsStChgBox');
    const stChgList = document.getElementById('tsStChgList');
    if (stGroups) {
      stGroups.innerHTML = '';
      // 组顺序：cont → back → flat → hops
      const order = ['cont', 'cont-hops', 'back', 'back-hops', 'flat'];
      order.forEach(g => {
        if (!groups[g]) return;
        const badge = shapeTag(g);
        const box = document.createElement('div');
        box.innerHTML =
          '<div class="flex items-center gap-1.5 mb-1">' +
            '<span class="px-1.5 py-0.5 rounded text-[9px] font-bold ' + badge.bg + ' ' + badge.border + ' ' + badge.text + '">' + badge.label + '</span>' +
            '<span class="text-[9px] text-slate-500">' + groups[g].length + ' 品种</span>' +
          '</div>' +
          '<div class="flex flex-wrap gap-1"></div>';
        const chips = box.querySelector('div.flex.flex-wrap');
        groups[g].forEach(item => {
          const chip = document.createElement('button');
          chip.type = 'button';
          chip.className = 'tsStChip inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[9.5px] font-mono bg-[#0A0D14] border border-[#24324B]/60 hover:border-[#24324B] hover:bg-[#131B2E] cursor-pointer transition whitespace-nowrap';
          if (item.code === Core.state.symbol) chip.classList.add('bg-[#2563EB]/20', 'border-[#2563EB]/50', 'text-[#4BC5F4]');
          chip.innerHTML = '<span class="font-bold text-white">' + esc(item.code) + '</span><span class="text-slate-500">' + esc(item.name) + '</span>';
          chip.dataset.code = item.code;
          chip.addEventListener('click', () => { Core.switchSymbol(item.code); closeStPanel(); });
          chips.appendChild(chip);
        });
        stGroups.appendChild(box);
      });
    }

    // 状态切换清单（当前日 alerts）
    const chgs = an.alerts || [];
    const chgList = chgs.filter(a => a.state === 'active' || a.state === 'finished').slice(0, 10);
    if (stChgBox && stChgList) {
      if (chgList.length) {
        stChgBox.classList.remove('hidden'); stChgBox.classList.add('block');
        stChgList.innerHTML = '';
        chgList.forEach(a => {
          const sev = a.sev === 'high' ? 'text-[#FCA5A5]' : 'text-amber-300';
          const row = document.createElement('div');
          row.className = 'px-1.5 py-0.5 rounded bg-[#0A0D14] border border-[#24324B]/40 flex items-center gap-2 text-[9.5px]';
          row.innerHTML =
            '<span class="font-mono font-bold ' + sev + ' cursor-pointer hover:text-white" data-code="' + esc(a.code) + '">' + esc(a.code) + '</span>' +
            '<span class="text-slate-400 truncate">' + esc(a.short || a.t || '') + '</span>' +
            '<span class="ml-auto text-[9px] text-slate-500">' + esc(a.since || '') + '</span>';
          row.querySelector('[data-code]').addEventListener('click', () => { Core.switchSymbol(a.code); closeStPanel(); });
          stChgList.appendChild(row);
        });
      } else {
        stChgBox.classList.add('hidden'); stChgBox.classList.remove('block');
      }
    }

    // 总数
    const totalCount = Object.keys(anProducts).length;
    const countEl = document.getElementById('tsStCount');
    if (countEl) countEl.textContent = totalCount;

    const panel = document.getElementById('tsPanelSt');
    if (panel) panel.classList.remove('hidden');
  }
  function closeStPanel() {
    const panel = document.getElementById('tsPanelSt');
    if (panel) panel.classList.add('hidden');
  }

  // ===== 帮助弹窗 =====
  function openPctHelp(btn) {
    const el = document.getElementById('tsModalPctHelp');
    if (!el) return;
    // 定位（btn 下方）
    const rect = btn.getBoundingClientRect();
    el.style.top = (rect.bottom + 4) + 'px';
    el.style.left = Math.max(8, Math.min(rect.left - 400 + rect.width, window.innerWidth - 400 - 8)) + 'px';
    el.classList.remove('hidden');
    // 点击外部关闭
    setTimeout(() => {
      setTimeoutClosePctHelp();
    }, 50);
  }
  function setTimeoutClosePctHelp() {
    function outside(e) {
      const el = document.getElementById('tsModalPctHelp');
      const btn = document.getElementById('tsPctHelpBtn');
      if (!el) return;
      if (!el.contains(e.target) && !btn?.contains(e.target)) {
        el.classList.add('hidden');
        document.removeEventListener('click', outside, true);
      }
    }
    document.addEventListener('click', outside, true);
  }

  // ===== 右栏 DOM 事件绑定 =====
  function bindRightDom() {
    // 月差表 Tab：主力跨期 / 相邻自然月
    document.querySelectorAll('#tsSpreadTabs [data-ts-spread-mode]').forEach(btn => {
      btn.addEventListener('click', () => {
        const mode = btn.dataset.tsSpreadMode === 'adjacent' ? 'adjacent' : 'main';
        if (viewState.spreadMode === mode) return;
        viewState.spreadMode = mode;
        selectedPairKey = null;
        selectedHop = null;
        clearSpreadHighlight();
        renderRightColumn(Core.state.symbol, isPlayMode ? lastFrameDate : null);
        btn.blur();
      });
    });
    // 窗口 ± 按钮
    const winDec = document.getElementById('tsWinDec');
    const winInc = document.getElementById('tsWinInc');
    if (winDec) winDec.addEventListener('click', () => { setWinDays(winState.days - 5); renderRightColumn(Core.state.symbol, isPlayMode ? lastFrameDate : null); });
    if (winInc) winInc.addEventListener('click', () => { setWinDays(winState.days + 5); renderRightColumn(Core.state.symbol, isPlayMode ? lastFrameDate : null); });
    // 状态总览
    const btnOpen = document.getElementById('tsBtnStPanel');
    const btnClose = document.getElementById('tsStClose');
    if (btnOpen) btnOpen.addEventListener('click', openStPanel);
    if (btnClose) btnClose.addEventListener('click', closeStPanel);
    const panel = document.getElementById('tsPanelSt');
    if (panel) panel.addEventListener('click', (e) => { if (e.target === panel) closeStPanel(); });
    // 帮助
    const helpBtn = document.getElementById('tsPctHelpBtn');
    const helpClose = document.getElementById('tsPctHelpClose');
    if (helpBtn) helpBtn.addEventListener('click', (e) => { e.stopPropagation(); openPctHelp(helpBtn); });
    if (helpClose) helpClose.addEventListener('click', () => { const el = document.getElementById('tsModalPctHelp'); if (el) el.classList.add('hidden'); });
  }

  // ===== 注入右栏 hook 到生命周期 =====
  // 在 onSymbolChange / onViewSwitch / onActive 里都调 renderRightColumn
  const _origOnSym = onSymbolChange;
  onSymbolChange = function(sym) {
    _origOnSym(sym);
    requestAnimationFrame(() => requestAnimationFrame(() => { renderRightColumn(sym); }));
  };
  const _origOnView = onViewSwitch;
  onViewSwitch = function(view) {
    _origOnView(view);
    if (view === 'curve' && Core.state.symbol) {
      requestAnimationFrame(() => requestAnimationFrame(() => { renderRightColumn(Core.state.symbol); }));
    }
  };
  const _origOnActive = onActive;
  onActive = function() {
    _origOnActive();
    if (Core.state.symbol) {
      requestAnimationFrame(() => renderRightColumn(Core.state.symbol));
    }
  };

  // bindRightDom 在 bindDom 之后调用（init 流程）
  const _origInit = init;
  init = function() {
    _origInit();
    bindRightDom();
  };

  APP.TSCurveModule = { name: 'ts-curve', init, onSymbolChange, onViewSwitch, onActive };
})(window);
