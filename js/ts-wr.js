/**
 * ts-wr.js — 仓单及交割子视图（完整版 · 双 SVG + 缩放导航 + 交割明细 + 全品种总览）
 *
 * 数据源：window.__TS_WR__ = { gen, last, first, dmSrc, p:{ symbol:{ ex, u, wu, du, k, m, d, w, c, px, dv, ef, dm, exk, exr, exs } } }
 */
(function (global) {
  'use strict';
  const APP = global.QuantApp || (global.QuantApp = {});
  const Core = APP.TermStructModule;

  /* ========== 工具 ========== */
  const SVG_MONO = '"JetBrains Mono","SF Mono","Consolas",monospace';
  function esc(s) { return String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }
  function fmtNum(v, dp) {
    if (v == null || isNaN(v)) return '--';
    if (dp == null) dp = Math.abs(v) >= 10000 ? 0 : (Math.abs(v) >= 1000 ? 1 : 2);
    const n = Number(v).toFixed(dp);
    if (dp === 0 || !n.includes('.')) return Number(n).toLocaleString('en-US');
    const [i, d] = n.split('.');
    return Number(i).toLocaleString('en-US') + '.' + d;
  }
  function fmtK(v) {
    if (v == null || isNaN(v)) return '--';
    const a = Math.abs(v);
    if (a >= 100000000) return (v / 100000000).toFixed(2) + '亿';
    if (a >= 10000) return (v / 10000).toFixed(a >= 100000 ? 0 : 1) + '万';
    return Number(v).toLocaleString('en-US');
  }
  function fmtDateMD(d) { return d ? d.slice(5).replace('-', '/') : '--'; }
  function fmtYm(d) { return d ? d.slice(0, 7) : '--'; }

  /* "漂亮刻度"（复用 core.js 逻辑） */
  function niceTicks(min, max, count) {
    if (!isFinite(min) || !isFinite(max) || min === max) {
      const c = min || max || 0; const h = c === 0 ? 1 : Math.abs(c) * 0.05;
      return { lo: c - h, hi: c + h, step: h, ticks: [c - h, c, c + h] };
    }
    // 步进算法统一委托 ChartKit，本模块仅保留 {lo,hi,step,ticks} 返回结构
    const t = APP.ChartKit.niceTicks(min, max, count || 4);
    return { lo: t[0], hi: t[t.length - 1], step: t.length > 1 ? t[1] - t[0] : (t[0] || 1), ticks: t };
  }

  /* ========== 模块状态 ========== */
  const state = {
    viewMode: 'c',         // sub-chart: c 增减 / dv 交割 / ef 期转现
    zoomLo: 0, zoomHi: 1,  // 缩放导航 [0..1]
    dayIdx: null,          // 仓单日游标（w.d 的全局索引）；null = 最新交易日
    selectedIdx: -1,       // 图表 hover 选中 index
    monthFilter: 'all',    // 交割 tab: all / ef / allm
    monthYm: null,         // 当前查看的月
    wr: null,              // wr.p[symbol] 引用缓存
    allSearch: '',         // 全品种搜索关键字
    allEx: '',             // 全品种交易所筛选
    allSort: 'kAll',       // 全品种排序 key: kAll (仓单量) / kCAbs (日增绝对值) / kC (日增)
    allSortDir: 1,         // 1=降序(b-a), -1=升序(a-b). 保持 kAll DESC 让 SC/AU 排在最上方
  };

  /* ========== DOM ========== */
  let mainSvg = null, subSvg = null, chartWrap = null, mainWrap = null, subWrap = null;
  let hud = null, empty = null;

  /* ========== 取当前品种 wr 数据（自动对齐 px 长度） ========== */
  function currentWr() {
    const sym = Core.state.symbol;
    const w = Core.state.data.wr?.p?.[sym];
    if (!w) return null;
    // px 长度对齐：wr.js 生成脚本可能让 px 比 d 短（后端历史K缓存未更新到最新）
    // 前端补齐 null 让 slice 索引不错位，渲染时自动跳过缺失值（虚线自然断裂）
    if (w.d && w.px && w.px.length !== w.d.length) {
      if (w.px.length > w.d.length) {
        w.px.length = w.d.length;
      } else {
        const padded = new Array(w.d.length);
        for (let i = 0; i < w.px.length; i++) padded[i] = w.px[i];
        // 剩余的保持 undefined → slice 出来是 undefined
        w.px = padded;
      }
    }
    return w;
  }

  /* ========== 仓单日游标 ========== */
  function getCursorGi(w) {
    const n = w && w.d ? w.d.length : 0;
    if (!n) return -1;
    if (state.dayIdx == null) return n - 1;          // 默认最新交易日
    return Math.max(0, Math.min(n - 1, state.dayIdx));
  }

  /* ========== 主图表 & 副图表渲染 ========== */
  function renderUnsafe() {
    const w = currentWr();
    if (!w || !w.d || !w.d.length) { showEmpty('当前品种无仓单/交割数据'); return; }
    empty.classList.add('hidden');
    const { mw, mh } = getSize('main');
    const { sw, sh } = getSize('sub');

    // 缩放
    const n = w.d.length;
    const lo = Math.floor(n * state.zoomLo);
    const hi = Math.ceil(n * state.zoomHi);
    const sliceN = Math.max(2, hi - lo);
    const gi = getCursorGi(w);                        // 游标全局索引
    const rel = Math.max(0, Math.min(hi - lo - 1, gi - lo));
    const slice = {
      d: w.d.slice(lo, hi),
      w: w.w.slice(lo, hi),
      c: w.c.slice(lo, hi),
      px: w.px ? w.px.slice(lo, hi) : null,
      dv: windowFill(w, lo, hi, 'dv'),
      ef: windowFill(w, lo, hi, 'ef'),
    };

    renderMain(slice, mw, mh, rel);
    renderSub(slice, sw, sh);
    updateNav(w, lo, hi, mw, mh);
    renderRightColumn(w);
    renderKpi(slice, w, rel);
    renderSummary(w);
    // 日期切换按钮状态（游标边界 disabled）
    updateDateBtnState(
      document.getElementById('tsWrDatePrev'),
      document.getElementById('tsWrDateNext'), w
    );
  }

  function render() {
    return window.QuantApp.safeMount('tsSubWrGrid', renderUnsafe, '期限结构 · 仓单');
  }

  function windowFill(w, lo, hi, kind) {
    // 把 dv/ef 数组投射到日期索引窗口内
    const arr = kind === 'dv' ? w.dv : w.ef;
    if (!arr || !arr.length) return null;
    const d0 = w.d[lo], d1 = w.d[Math.min(hi - 1, w.d.length - 1)];
    return arr.filter(r => {
      const d = r[0]; return d >= d0 && d <= d1;
    });
  }

  function getSize(which) {
    const rect = which === 'main' ? (mainWrap ? mainWrap.getBoundingClientRect() : { width: 400, height: 320 })
                                  : (subWrap ? subWrap.getBoundingClientRect() : { width: 400, height: 140 });
    return { mw: Math.max(100, Math.round(rect.width)), mh: Math.max(60, Math.round(rect.height)) };
  }

  function isDark() { return (document.documentElement.dataset.theme || 'dark') !== 'light'; }
  function colors() {
    const d = isDark();
    return {
      axis: d ? '#1E273B' : '#CBD5E1',
      grid: d ? 'rgba(51,65,85,0.45)' : 'rgba(148,163,184,0.35)',
      textSec: d ? '#64748B' : '#475569',
      textPri: d ? '#CBD5E1' : '#1E293B',
      areaFill: 'rgba(52,211,153,0.12)',
      wrLine: '#34D399',
      pxLine: '#F59E0B',
      upBar: '#34D399', downBar: '#F87171',
      barUp: '#34D399', barDown: '#F87171',
      exMark: '#FBBF24',
      wmCol: d ? 'rgba(203,213,225,0.04)' : 'rgba(30,41,59,0.04)',
    };
  }

  function renderMain(slice, W, H, cursorRel) {
    const pal = colors();
    const padL = 46, padT = 14, padB = 22, padR = 46;
    const plotW = W - padL - padR, plotH = H - padT - padB;
    if (plotH < 30 || plotW < 50) return;
    const n = slice.w.length;
    if (n < 1) return;

    // 价格轴（右）
    let pLo = Infinity, pHi = -Infinity;
    slice.px?.forEach(v => { if (v != null && isFinite(v)) { if (v < pLo) pLo = v; if (v > pHi) pHi = v; } });
    if (!isFinite(pLo) || pLo === pHi) { pLo = 0; pHi = 1; }
    const pTk = niceTicks(pLo, pHi, 4);
    // 仓单轴（左）
    const wLo = Math.min(0, Math.min(...slice.w)), wHi = Math.max(...slice.w);
    const wTk = niceTicks(wLo, wHi, 4);

    // 到期（交割）标注点
    const exIdx = findExpiryMarkers(slice);

    function xF(i) { return padL + (n === 1 ? plotW / 2 : plotW * i / (n - 1)); }
    function yFw(v) { return padT + plotH * (1 - (v - wTk.lo) / (wTk.hi - wTk.lo)); }
    function yFp(v) { return padT + plotH * (1 - (v - pTk.lo) / (pTk.hi - pTk.lo)); }

    let s = '<defs><clipPath id="wrMainClip"><rect x="' + padL + '" y="' + padT + '" width="' + plotW + '" height="' + plotH + '"/></clipPath></defs>';

    // 网格（按 wTicks）
    wTk.ticks.forEach(v => {
      const y = yFw(v);
      s += '<line x1="' + padL + '" y1="' + y.toFixed(1) + '" x2="' + (padL + plotW) + '" y2="' + y.toFixed(1) + '" stroke="' + pal.grid + '" stroke-width="0.5"/>';
      s += '<text x="' + (padL - 5) + '" y="' + y.toFixed(1) + '" text-anchor="end" dominant-baseline="central" font-size="9" fill="' + pal.textSec + '" font-family="' + SVG_MONO + '">' + fmtK(Math.round(v)) + '</text>';
    });
    pTk.ticks.forEach(v => {
      const y = yFp(v);
      s += '<text x="' + (padL + plotW + 5) + '" y="' + y.toFixed(1) + '" text-anchor="start" dominant-baseline="central" font-size="9" fill="' + pal.textSec + '" font-family="' + SVG_MONO + '">' + fmtNum(v, 0) + '</text>';
    });

    // 边框
    s += '<line x1="' + padL + '" y1="' + padT + '" x2="' + padL + '" y2="' + (padT + plotH) + '" stroke="' + pal.axis + '" stroke-width="0.8"/>';
    s += '<line x1="' + padL + '" y1="' + (padT + plotH) + '" x2="' + (padL + plotW) + '" y2="' + (padT + plotH) + '" stroke="' + pal.axis + '" stroke-width="0.8"/>';
    s += '<line x1="' + (padL + plotW) + '" y1="' + padT + '" x2="' + (padL + plotW) + '" y2="' + (padT + plotH) + '" stroke="' + pal.axis + '" stroke-width="0.8"/>';

    // 到期标注竖线
    exIdx.forEach(i => {
      const x = xF(i);
      s += '<line x1="' + x.toFixed(1) + '" y1="' + padT + '" x2="' + x.toFixed(1) + '" y2="' + (padT + plotH) + '" stroke="' + pal.exMark + '" stroke-opacity="0.6" stroke-width="1" stroke-dasharray="3 2"/>';
    });

    // 水印
    s += '<text x="' + (padL + plotW / 2).toFixed(1) + '" y="' + (padT + plotH / 2).toFixed(1) + '" text-anchor="middle" font-size="28" font-weight="700" fill="' + pal.wmCol + '" font-family="' + SVG_MONO + '">WAREHOUSE</text>';

    // 内联图例（左上角，区分左/右轴）
    const legX = padL + 6;
    const legY = padT + 6;
    // 仓单（左轴）蓝线色块
    s += '<rect x="' + legX + '" y="' + legY + '" width="10" height="3" rx="1.5" fill="' + pal.wrLine + '"/>';
    s += '<text x="' + (legX + 14) + '" y="' + (legY + 3) + '" font-size="8.5" fill="' + pal.textSec + '" font-family="' + SVG_MONO + '" dominant-baseline="central">仓单量(左轴)</text>';
    // 期货价（右轴）金虚线色块
    const leg2x = legX + 88;
    s += '<line x1="' + leg2x + '" y1="' + (legY + 1.5) + '" x2="' + (leg2x + 10) + '" y2="' + (legY + 1.5) + '" stroke="' + pal.pxLine + '" stroke-width="1.2" stroke-dasharray="3 2"/>';
    s += '<text x="' + (leg2x + 14) + '" y="' + (legY + 3) + '" font-size="8.5" fill="' + pal.textSec + '" font-family="' + SVG_MONO + '" dominant-baseline="central">期货价(右轴)</text>';
    // 到期标注
    const leg3x = leg2x + 108;
    s += '<line x1="' + leg3x + '" y1="' + (legY + 1.5) + '" x2="' + (leg3x + 8) + '" y2="' + (legY + 1.5) + '" stroke="' + pal.exMark + '" stroke-width="1" stroke-dasharray="2 2"/>';
    s += '<text x="' + (leg3x + 12) + '" y="' + (legY + 3) + '" font-size="8.5" fill="' + pal.textSec + '" font-family="' + SVG_MONO + '" dominant-baseline="central">集中注销日</text>';

    // 仓单 area + line
    let area = '', line = '', pen = false;
    for (let i = 0; i < n; i++) {
      const v = slice.w[i]; if (v == null || isNaN(v)) { pen = false; continue; }
      const x = xF(i).toFixed(1), y = yFw(v).toFixed(1);
      area += pen ? ' L' + x + ' ' + y : ' M' + x + ' ' + y;
      line += pen ? ' L' + x + ' ' + y : ' M' + x + ' ' + y;
      pen = true;
    }
    if (line) {
      const baseY = yFw(Math.max(0, wTk.lo)).toFixed(1);
      const firstX = xF(0).toFixed(1), lastX = xF(n - 1).toFixed(1);
      s += '<path d="' + area + ' L' + lastX + ' ' + baseY + ' L' + firstX + ' ' + baseY + ' Z" fill="' + pal.areaFill + '" clip-path="url(#wrMainClip)"/>';
      s += '<path d="' + line + '" fill="none" stroke="' + pal.wrLine + '" stroke-width="1.8" stroke-linejoin="round" stroke-linecap="round" clip-path="url(#wrMainClip)"/>';
    }

    // 期货收盘价（右轴）
    if (slice.px) {
      let pl = '', ppen = false;
      for (let i = 0; i < n; i++) {
        const v = slice.px[i]; if (v == null || isNaN(v)) { ppen = false; continue; }
        const x = xF(i).toFixed(1), y = yFp(v).toFixed(1);
        pl += ppen ? ' L' + x + ' ' + y : ' M' + x + ' ' + y; ppen = true;
      }
      if (pl) s += '<path d="' + pl + '" fill="none" stroke="' + pal.pxLine + '" stroke-width="1.4" stroke-linejoin="round" stroke-linecap="round" stroke-dasharray="4 2" opacity="0.85" clip-path="url(#wrMainClip)"/>';
    }

    // X 轴日期标签（抽样）
    const maxTick = 8;
    const step = Math.max(1, Math.floor(n / maxTick));
    for (let i = 0; i < n; i += step) {
      if (i >= n) break;
      const d = slice.d[i];
      const x = xF(i);
      s += '<text x="' + x.toFixed(1) + '" y="' + (padT + plotH + 13) + '" text-anchor="middle" font-size="8.5" fill="' + pal.textSec + '" font-family="' + SVG_MONO + '">' + fmtDateMD(d) + '</text>';
    }

    // 仓单日游标标记（选择历史日期时显示竖虚线 + 当前值圆点）
    if (state.dayIdx != null && cursorRel != null && cursorRel >= 0 && cursorRel < n) {
      const cx = xF(cursorRel);
      const cv = slice.w[cursorRel];
      s += '<line x1="' + cx.toFixed(1) + '" y1="' + padT + '" x2="' + cx.toFixed(1) + '" y2="' + (padT + plotH) + '" stroke="#60A5FA" stroke-width="1.2" stroke-dasharray="4 3" stroke-opacity="0.9"/>';
      if (cv != null && isFinite(cv)) {
        const cy = yFw(cv);
        s += '<circle cx="' + cx.toFixed(1) + '" cy="' + cy.toFixed(1) + '" r="3.2" fill="#60A5FA" stroke="' + (isDark() ? '#0B1220' : '#FFFFFF') + '" stroke-width="1.2"/>';
      }
      // 日期气泡
      const label = slice.d[cursorRel] || '';
      const bw = label.length * 5.6 + 10;
      let bx = cx - bw / 2;
      if (bx < padL) bx = padL;
      if (bx + bw > padL + plotW) bx = padL + plotW - bw;
      s += '<rect x="' + bx.toFixed(1) + '" y="' + (padT + 2) + '" width="' + bw.toFixed(1) + '" height="14" rx="3" fill="#2563EB" opacity="0.92"/>';
      s += '<text x="' + (bx + bw / 2).toFixed(1) + '" y="' + (padT + 11.5) + '" text-anchor="middle" font-size="9" font-weight="700" fill="#fff" font-family="' + SVG_MONO + '">' + label + '</text>';
    }

    mainSvg.setAttribute('viewBox', '0 0 ' + W + ' ' + H);
    mainSvg.innerHTML = s;

    // 坐标挂钩（供 HUD）
    mainSvg._xF = xF; mainSvg._yFw = yFw; mainSvg._yFp = yFp;
    mainSvg._slice = slice; mainSvg._padL = padL; mainSvg._padR = padR;
    mainSvg._plotW = plotW; mainSvg._plotH = plotH; mainSvg._padT = padT; mainSvg._padB = padB;
  }

  function findExpiryMarkers(slice) {
    // 简化：交割/期转现发生日即标注
    const s = new Set();
    (slice.dv || []).forEach(r => { const i = slice.d.indexOf(r[0]); if (i >= 0) s.add(i); });
    (slice.ef || []).forEach(r => { const i = slice.d.indexOf(r[0]); if (i >= 0) s.add(i); });
    return [...s].sort((a, b) => a - b);
  }

  function renderSub(slice, W, H) {
    const pal = colors();
    const padL = 46, padT = 8, padB = 16, padR = 12;
    const plotW = W - padL - padR, plotH = H - padT - padB;
    if (plotH < 15 || plotW < 30) return;
    const n = slice.d.length; if (n < 1) return;

    let vals = [], lo = 0, hi = 0, hasData = true;
    if (state.viewMode === 'c') {
      vals = slice.c;
      slice.c.forEach(v => { if (v != null) { if (v < lo) lo = v; if (v > hi) hi = v; } });
    } else if (state.viewMode === 'dv') {
      // 每日交割量
      const map = {}; (slice.dv || []).forEach(r => { map[r[0]] = (map[r[0]] || 0) + (r[2] || 0); });
      vals = slice.d.map(d => map[d] || 0);
      vals.forEach(v => { if (v > hi) hi = v; });
      if (hi === 0) hi = 1;
    } else if (state.viewMode === 'ef') {
      const map = {}; (slice.ef || []).forEach(r => { map[r[0]] = (map[r[0]] || 0) + (r[2] || 0); });
      vals = slice.d.map(d => map[d] || 0);
      vals.forEach(v => { if (v > hi) hi = v; });
      if (hi === 0) hi = 1;
    } else { hasData = false; }
    if (lo === 0 && hi === 0) hi = 1;

    const n_tk = niceTicks(Math.min(0, lo), hi, 3);
    const zeroY = padT + plotH * (1 - (0 - n_tk.lo) / (n_tk.hi - n_tk.lo));
    const barW = Math.max(1.5, Math.min(8, plotW / n * 0.7));

    function xF(i) { return padL + (n === 1 ? plotW / 2 : plotW * i / (n - 1)); }
    function yF(v) { return padT + plotH * (1 - (v - n_tk.lo) / (n_tk.hi - n_tk.lo)); }

    let s = '';
    // 零线
    s += '<line x1="' + padL + '" y1="' + zeroY.toFixed(1) + '" x2="' + (padL + plotW) + '" y2="' + zeroY.toFixed(1) + '" stroke="' + pal.axis + '" stroke-width="0.6"/>';
    // y ticks
    n_tk.ticks.forEach(v => {
      const y = yF(v);
      s += '<text x="' + (padL - 4) + '" y="' + y.toFixed(1) + '" text-anchor="end" dominant-baseline="central" font-size="8" fill="' + pal.textSec + '" font-family="' + SVG_MONO + '">' + fmtK(Math.round(v)) + '</text>';
    });
    s += '<line x1="' + padL + '" y1="' + padT + '" x2="' + padL + '" y2="' + (padT + plotH) + '" stroke="' + pal.axis + '" stroke-width="0.6"/>';

    // bars
    if (hasData) {
      for (let i = 0; i < n; i++) {
        const v = vals[i]; if (v == null || v === 0) continue;
        const x = xF(i);
        const col = state.viewMode === 'c' ? (v > 0 ? pal.upBar : pal.downBar) : pal.upBar;
        if (v >= 0) {
          const y = yF(v);
          s += '<rect x="' + (x - barW / 2).toFixed(1) + '" y="' + y.toFixed(1) + '" width="' + barW.toFixed(1) + '" height="' + (zeroY - y).toFixed(1) + '" rx="0.6" fill="' + col + '" opacity="0.85"/>';
        } else {
          const y = yF(v);
          s += '<rect x="' + (x - barW / 2).toFixed(1) + '" y="' + zeroY.toFixed(1) + '" width="' + barW.toFixed(1) + '" height="' + (y - zeroY).toFixed(1) + '" rx="0.6" fill="' + col + '" opacity="0.85"/>';
        }
      }
    }

    subSvg.setAttribute('viewBox', '0 0 ' + W + ' ' + H);
    subSvg.innerHTML = s;
    subSvg._xF = xF; subSvg._padL = padL; subSvg._padR = padR; subSvg._plotW = plotW;
    subSvg._vals = vals; subSvg._padT = padT; subSvg._plotH = plotH;
    subSvg._slice = slice;
  }

  function updateNav(w, lo, hi, W, H) {
    const n = w.d.length;
    const fracLo = lo / n, fracHi = hi / n;
    const bar = document.getElementById('tsWrZoomBar');
    const l = document.getElementById('tsWrZoomL');
    const r = document.getElementById('tsWrZoomR');
    if (bar) { bar.style.left = (fracLo * 100) + '%'; bar.style.width = ((fracHi - fracLo) * 100) + '%'; }
    if (l) l.style.left = (fracLo * 100) + '%';
    if (r) r.style.left = (fracHi * 100) + '%';

    const sumEl = document.getElementById('tsWrZoomSummary');
    if (sumEl) {
      const first = w.d[lo], last = w.d[Math.min(hi - 1, n - 1)];
      const vFirst = w.w[lo], vLast = w.w[Math.min(hi - 1, n - 1)];
      const chg = vLast - vFirst;
      const pct = vFirst ? chg / vFirst * 100 : 0;
      const dir = chg >= 0 ? '+' : '';
      sumEl.textContent = '区间仓单 ' + fmtNum(vFirst, 0) + ' → ' + fmtNum(vLast, 0) + ' (' + dir + fmtNum(pct, 1) + '%) · ' + first + ' ~ ' + last;
    }
  }

  /* ========== KPI ========== */
  function renderKpi(slice, w, relIdx) {
    if (!slice.d.length) return;
    const lastIdx = relIdx == null
      ? slice.d.length - 1
      : Math.max(0, Math.min(slice.d.length - 1, relIdx));
    const lastDate = slice.d[lastIdx];
    const lastW = slice.w[lastIdx];
    const lastC = slice.c[lastIdx];

    // total & contract hand
    const k = w.k || 1;
    const totHands = lastW != null ? lastW / k : null;
    const chgHands = lastC != null ? lastC / k : null;

    // last 5-day sum c
    let chg5 = 0, chg5n = 0;
    for (let i = Math.max(0, lastIdx - 4); i <= lastIdx; i++) {
      if (slice.c[i] != null) { chg5 += slice.c[i]; chg5n++; }
    }

    // 交割 / 期转现（w.dv / w.ef 投影到最新日）
    const dvAll = w.dv || [];
    const efAll = w.ef || [];
    const dvDay = dvAll.filter(r => r[0] === lastDate).reduce((s, r) => s + (r[2] || 0), 0);
    const dvAmt = dvAll.filter(r => r[0] === lastDate).reduce((s, r) => s + (r[3] || 0), 0);
    const efDay = efAll.filter(r => r[0] === lastDate).reduce((s, r) => s + (r[2] || 0), 0);
    let ef20 = 0; const start20 = lastDate;
    const allEf = efAll.filter(r => r[0] <= lastDate).slice(-20);
    allEf.forEach(r => ef20 += (r[2] || 0));

    const u = w.u || '';
    const kpiTotal = document.getElementById('tsWrKpiTotal');
    const kpiTotalH = document.getElementById('tsWrKpiTotalH');
    const kpiChg = document.getElementById('tsWrKpiChg');
    const kpiChg5 = document.getElementById('tsWrKpiChg5');
    const kpiDlv = document.getElementById('tsWrKpiDlv');
    const kpiDlvSub = document.getElementById('tsWrKpiDlvSub');

    if (kpiTotal) kpiTotal.textContent = lastW != null ? fmtNum(lastW, 0) : '--';
    if (kpiTotalH) kpiTotalH.textContent = totHands != null ? ('折盘面 ' + fmtNum(totHands, 0) + ' 手') : '';
    if (kpiChg) {
      if (lastC == null) { kpiChg.textContent = '--'; kpiChg.style.color = ''; }
      else {
        kpiChg.style.color = lastC > 0 ? 'var(--up)' : lastC < 0 ? 'var(--down)' : 'var(--text-secondary)';
        kpiChg.textContent = (lastC > 0 ? '+' : '') + fmtNum(lastC, 0);
      }
    }
    if (kpiChg5) kpiChg5.textContent = '近5日累计 ' + fmtNum(chg5, 0);
    if (kpiDlv) kpiDlv.textContent = dvDay > 0 ? fmtNum(dvDay, 0) : (dvAll.length === 0 ? '—' : '0');
    // 合并副标题：交割金额 + 期转现（期转现统一归并到交割数据区）
    const subParts = [];
    if (dvDay > 0 || dvAll.length > 0) subParts.push('金额 ' + fmtK(dvAmt));
    if (efDay > 0 || efAll.length > 0) subParts.push('期转现 ' + fmtNum(efDay, 0));
    if (subParts.length) subParts.push('近20日期转现 ' + fmtNum(ef20, 0));
    if (kpiDlvSub) kpiDlvSub.textContent = subParts.length ? subParts.join(' · ') : '';

    // 顶部日期标签（显示游标所在仓单日；历史日蓝色高亮，点击可回最新）
    const dateLbl = document.getElementById('tsWrDateLbl');
    if (dateLbl) {
      dateLbl.textContent = lastDate;
      const isHist = state.dayIdx != null;
      dateLbl.style.color = isHist ? '#60A5FA' : '';
      dateLbl.title = isHist ? '历史仓单日（点击回到最新）' : '最新交易日';
    }
  }

  /* ========== 顶部控制条徽章 ========== */
  function renderSummary(w) {
    if (!w) return;
    const ex = w.ex || '';
    const exMap = { SHFE: '上期所', DCE: '大商所', CZCE: '郑商所', GFEX: '广期所', INE: '能源所' };
    const exFull = exMap[ex] || ex;
    const exBadge = document.getElementById('tsWrExBadge');
    if (exBadge) {
      exBadge.dataset.ex = ex;
      exBadge.textContent = exFull + ' · ' + (w.m === 'wh' ? '标准仓单' : (w.m === 'wh,fk' ? '仓库+厂库' : '厂库'));
    }

    // 注销规则
    const cxl = document.getElementById('tsWrCancelBadge');
    if (cxl) cxl.textContent = w.exs || w.exr || '—';
  }

  /* ========== 右栏：交割明细 + 全品种 ========== */
  function renderRightColumn(w) {
    // --- 全品种仓单总览 ---
    const allBody = document.getElementById('tsWrAllBody');
    if (allBody) {
      allBody.innerHTML = '';
      const wrMap = Core.state.data.wr?.p || {};
      const list = Object.keys(wrMap).map(code => {
        const ww = wrMap[code];
        const lastIdx = (ww.d?.length || 0) - 1;
        const lastW = lastIdx >= 0 ? (ww.w?.[lastIdx] || 0) : 0;
        const lastC = lastIdx >= 0 ? (ww.c?.[lastIdx] || 0) : 0;
        // ⚠️ 不要除以 k —— bridge 生成 wr.js 时已经把 w[] 换成"标准展示单位"了
        // (SHFE 贵金属是手、SC 原油是吨、DCE/郑商所按 bridge 侧约定)，
        // 前端再 /k 就是双重换算！AG 沪银 k=0.066667 → 被放大 15x 显示 1800 万手的 bug 根因就在这里
        const kAll = lastW;
        const kC = lastC;
        const name = Core.state.data.snapshots?.products?.[code]?.name || code;
        return { code, name, ex: ww.ex || '', kAll, kC, cur: code === Core.state.symbol };
      }).filter(it => {
        if (state.allEx && it.ex !== state.allEx) return false;
        if (state.allSearch) {
          const hay = (it.code + ' ' + it.name + ' ' + it.ex).toLowerCase();
          if (!hay.includes(state.allSearch)) return false;
        }
        return true;
      });
      // 动态排序（支持表头点击）
      const skey = state.allSort;
      list.sort((a, b) => {
        let va = skey === 'kCAbs' ? Math.abs(a.kC) : a[skey] ?? a.kAll;
        let vb = skey === 'kCAbs' ? Math.abs(b.kC) : b[skey] ?? b.kAll;
        return (vb - va) * state.allSortDir;
      });
      const exShort = { SHFE: '上', DCE: '大', CZCE: '郑', GFEX: '广', INE: '能' };
      list.forEach(it => {
        const row = document.createElement('tr');
        row.dataset.code = it.code;
        row.className = 'cursor-pointer transition' + (it.cur ? ' active-symbol' : '');
        row.addEventListener('mouseenter', () => { if (!it.cur) row.style.background = 'var(--bg-soft)'; });
        row.addEventListener('mouseleave', () => { if (!it.cur) row.style.background = ''; });
        // 红涨绿跌：国内期货习惯（日增为正=红色=涨）
        // NOTE: 不用 CSS var 因 table 继承链优先级问题，硬编码深浅色通用语义色
        const isDark = document.documentElement.dataset.theme !== 'light';
        const chgPos = isDark ? '#F87171' : '#DC2626';  // 正=红
        const chgNeg = isDark ? '#34D399' : '#16A34A';  // 负=绿
        const chg0 = '#94A3B8';
        const chgColor = it.kC > 0 ? chgPos : it.kC < 0 ? chgNeg : chg0;
        const wayBadge = it.kAll >= 10000 ? '<span style="display:inline-block;padding:0 4px;border-radius:3px;font-size:9px;background:var(--bg-soft);border:1px solid var(--border-subtle);color:var(--text-muted);margin-left:2px;">wh+fk</span>' :
          it.kAll >= 5000 ? '<span style="display:inline-block;padding:0 4px;border-radius:3px;font-size:9px;background:var(--bg-accent-muted);border:1px solid var(--bg-accent);color:var(--accent);margin-left:2px;">wh</span>' : '—';
        row.innerHTML = '';
        // --- td1: 品种 ---
        const td1 = document.createElement('td');
        td1.className = 'px-1.5 py-1';
        td1.style.cssText = 'color:var(--text-primary);';
        td1.innerHTML = '<span style="font-family:' + SVG_MONO + ';font-weight:700;">' + esc(it.code) + '</span> <span style="color:var(--text-muted);font-size:9px;">' + esc(exShort[it.ex] || it.ex) + '</span> <span style="color:var(--text-secondary);font-size:10px;">' + esc(it.name) + '</span>';
        row.appendChild(td1);
        // --- td2: 方式 ---
        const td2 = document.createElement('td');
        td2.className = 'px-1.5 py-1';
        td2.innerHTML = wayBadge;
        row.appendChild(td2);
        // --- td3: 仓单(手) ---
        const td3 = document.createElement('td');
        td3.className = 'px-1.5 py-1 text-right';
        td3.style.cssText = 'font-family:' + SVG_MONO + ';font-variant-numeric:tabular-nums;color:var(--accent);';
        td3.textContent = fmtNum(it.kAll, 0);
        row.appendChild(td3);
        // --- td4: 日增(手) ---
        const td4 = document.createElement('td');
        td4.className = 'px-1.5 py-1 text-right';
        td4.style.cssText = 'font-family:' + SVG_MONO + ';font-variant-numeric:tabular-nums;color:' + chgColor + ';';
        td4.textContent = (it.kC > 0 ? '+' : '') + fmtNum(it.kC, 0);
        row.appendChild(td4);
        row.addEventListener('click', () => Core.switchSymbol(it.code));
        allBody.appendChild(row);
      });
    }

    // --- 交割明细（月切换）---
    // 期转现已合并到 renderDlvAll 里（表格里同日期 ef 列显示）
    if (state.monthFilter === 'all' || state.monthFilter === 'ef') {
      renderDlvAll(w);
    } else {
      renderDlvMonthly(w);
    }
  }

  function renderDlvAll(w) {
    const tbody = document.getElementById('tsWrDlvBody');
    const foot = document.getElementById('tsWrDlvFoot');
    const hint = document.getElementById('tsWrDlvHint');
    const footN = document.getElementById('tsWrDlvFootnote');
    if (!tbody) return;
    tbody.innerHTML = ''; foot.innerHTML = '';
    if (hint) hint.classList.add('hidden');

    const all = (w.dv || []).slice().reverse();
    let totQ = 0, totAmt = 0, totEfD = 0;
    (w.ef || []).forEach(r => { if (r[0] && r[1]) totEfD++; });

    if (!all.length) {
      tbody.innerHTML = '<tr><td colspan="5" class="px-2 py-2 text-center" style="color:var(--text-muted);">该品种无交割数据</td></tr>';
      return;
    }

    // 过滤到当前月（若设定）
    const ym = state.monthYm;
    let filtered = all;
    if (ym) filtered = all.filter(r => (r[0] || '').slice(0, 7) === ym);

    filtered.forEach(r => {
      const d = r[0], c = r[1], q = r[2], amt = r[3];
      totQ += q || 0; totAmt += amt || 0;
      // 同日期期转现
      const efSame = (w.ef || []).filter(e => e[0] === d);
      const efTxt = efSame.length ? efSame.map(e => e[2]).reduce((s, v) => s + v, 0) : null;
      const tr = document.createElement('tr');
      tr.innerHTML =
        '<td class="px-1.5 py-1" style="color:var(--text-secondary);">' + esc(d) + '</td>' +
        '<td class="px-1.5 py-1" style="font-family:' + SVG_MONO + ';color:var(--text-primary);">' + esc(c) + '</td>' +
        '<td class="px-1.5 py-1 text-right" style="font-family:' + SVG_MONO + ';font-variant-numeric:tabular-nums;color:var(--accent);">' + fmtNum(q, 0) + '</td>' +
        '<td class="px-1.5 py-1 text-right" style="font-family:' + SVG_MONO + ';font-variant-numeric:tabular-nums;color:var(--text-secondary);">' + fmtK(amt) + '</td>' +
        '<td class="px-1.5 py-1 text-right" style="font-family:' + SVG_MONO + ';font-variant-numeric:tabular-nums;color:var(--warn-text);">' + (efTxt != null ? fmtNum(efTxt, 0) : '—') + '</td>';
      tbody.appendChild(tr);
    });

    // 合计
    if (filtered.length) {
      foot.innerHTML = '<tr style="font-weight:600;font-size:10px;"><td class="px-1.5 py-1" style="color:var(--text-muted);">合计</td><td></td><td class="px-1.5 py-1 text-right" style="font-family:' + SVG_MONO + ';font-variant-numeric:tabular-nums;color:var(--text-primary);">' + fmtNum(totQ, 0) + '</td><td class="px-1.5 py-1 text-right" style="font-family:' + SVG_MONO + ';font-variant-numeric:tabular-nums;color:var(--text-primary);">' + fmtK(totAmt) + '</td><td></td></tr>';
    }

    if (footN) {
      const k = w.k || 1;
      footN.textContent = '交割规则：' + (w.exr || '—') + ' · 折盘面手数系数 k=' + k + '（单位 ' + (w.wu || w.u || '') + '）';
    }

    // 诚实口径黄条
    if (filtered.length === 1 && all.length <= 3) {
      if (hint) { hint.classList.remove('hidden'); hint.textContent = '本月交割仅 ' + filtered.length + ' 条记录，属正常情况（部分品种年度交割次数有限），非数据缺失。'; }
    }
  }

  function renderDlvEf(w) {
    const tbody = document.getElementById('tsWrDlvBody');
    const foot = document.getElementById('tsWrDlvFoot');
    const hint = document.getElementById('tsWrDlvHint');
    if (!tbody) return;
    tbody.innerHTML = ''; foot.innerHTML = '';
    if (hint) hint.classList.add('hidden');

    const ef = (w.ef || []).slice().reverse();
    if (!ef.length) { tbody.innerHTML = '<tr><td colspan="3" class="px-2 py-2 text-center" style="color:var(--text-muted);">无期转现数据</td></tr>'; return; }
    ef.forEach(r => {
      const tr = document.createElement('tr');
      tr.innerHTML =
        '<td class="px-1.5 py-1" style="color:var(--text-secondary);">' + esc(r[0]) + '</td>' +
        '<td class="px-1.5 py-1" style="font-family:' + SVG_MONO + ';color:var(--text-primary);">' + esc(r[1]) + '</td>' +
        '<td class="px-1.5 py-1 text-right" style="font-family:' + SVG_MONO + ';font-variant-numeric:tabular-nums;color:var(--warn-text);">' + fmtNum(r[2] || 0, 0) + '</td>' +
        '<td colspan="2"></td>';
      tbody.appendChild(tr);
    });
  }

  function renderDlvMonthly(w) {
    const tbody = document.getElementById('tsWrDlvBody');
    const foot = document.getElementById('tsWrDlvFoot');
    const hint = document.getElementById('tsWrDlvHint');
    if (!tbody) return;
    tbody.innerHTML = ''; foot.innerHTML = '';
    if (hint) hint.classList.add('hidden');

    const dm = (w.dm || []).slice().reverse();
    if (!dm.length) { tbody.innerHTML = '<tr><td colspan="4" class="px-2 py-2 text-center" style="color:var(--text-muted);">无月度品种级数据</td></tr>'; return; }
    dm.forEach(r => {
      const tr = document.createElement('tr');
      tr.innerHTML =
        '<td class="px-1.5 py-1" style="color:var(--text-secondary);">' + esc(r[0]) + '</td>' +
        '<td class="px-1.5 py-1" style="color:var(--text-muted);">截至 ' + esc(String(r[1])) + '</td>' +
        '<td class="px-1.5 py-1 text-right" style="font-family:' + SVG_MONO + ';font-variant-numeric:tabular-nums;color:var(--accent);">' + fmtNum(r[2] || 0, 0) + '</td>' +
        '<td class="px-1.5 py-1 text-right" style="font-family:' + SVG_MONO + ';font-variant-numeric:tabular-nums;color:var(--text-secondary);">' + fmtK(r[3] || 0) + '</td>' +
        '<td></td>';
      tbody.appendChild(tr);
    });
  }

  /* ========== HUD（鼠标跟随） ========== */
  function bindHud() {
    if (!mainSvg) return;
    mainSvg.addEventListener('mousemove', e => {
      const rect = mainSvg.getBoundingClientRect();
      const x = e.clientX - rect.left;
      const xF = mainSvg._xF; const F = mainSvg._slice; if (!F) return;
      const x0 = mainSvg._padL, x1 = x0 + mainSvg._plotW;
      if (x < x0 || x > x1) { hud.classList.add('hidden'); return; }
      // 找最近
      const n = F.d.length;
      let best = 0, bd = Infinity;
      for (let i = 0; i < n; i++) {
        const dd = Math.abs(xF(i) - x);
        if (dd < bd) { bd = dd; best = i; }
      }
      if (bd > 20) { hud.classList.add('hidden'); return; }
      const d = F.d[best], ww = F.w[best], cc = F.c[best], p = F.px ? F.px[best] : null;
      const ccColor = cc != null ? (cc > 0 ? 'var(--up)' : cc < 0 ? 'var(--down)' : 'var(--text-muted)') : '';
      let html = '<div style="color:var(--text-primary);font-weight:700;margin-bottom:2px;">' + esc(d) + '</div>' +
        '<div style="color:var(--text-secondary);">仓单 <span style="color:var(--up);font-weight:700;">' + fmtNum(ww, 0) + '</span></div>' +
        (cc != null ? '<div style="color:var(--text-secondary);">增减 <span style="color:' + ccColor + ';font-weight:700;">' + (cc > 0 ? '+' : '') + fmtNum(cc, 0) + '</span></div>' : '') +
        (p != null ? '<div style="color:var(--text-secondary);">期货价 <span style="color:var(--warn-text);font-weight:700;">' + fmtNum(p, 2) + '</span></div>' : '');
      hud.innerHTML = html;
      // 定位（防越界）
      const wrapRect = chartWrap.getBoundingClientRect();
      let hx = x + 12, hy = (e.clientY - rect.top) + 10;
      if (hx + 220 > wrapRect.width) hx = Math.max(0, x - 230);
      if (hy + 140 > wrapRect.height) hy = Math.max(0, hy - 150);
      hud.style.left = hx + 'px';
      hud.style.top = hy + 'px';
      hud.classList.remove('hidden');
    });
    mainSvg.addEventListener('mouseleave', () => hud.classList.add('hidden'));
  }

  /* ========== 缩放导航条（drag） ========== */
  function bindZoom() {
    const nav = document.getElementById('tsWrZoomNav');
    if (!nav) return;
    let mode = null, startX = 0, startLo = 0, startHi = 0;
    function pct(e) { const r = nav.getBoundingClientRect(); return Math.max(0, Math.min(1, (e.clientX - r.left) / r.width)); }
    function onDown(e, m) {
      mode = m; startX = e.clientX; startLo = state.zoomLo; startHi = state.zoomHi;
      document.addEventListener('mousemove', onMove); document.addEventListener('mouseup', onUp); e.preventDefault();
    }
    function onMove(e) {
      const p = pct(e); const dx = p - pctFromX(startX);
      if (mode === 'pan') {
        let lo = startLo + dx, hi = startHi + dx;
        if (lo < 0) { hi -= lo; lo = 0; }
        if (hi > 1) { lo -= (hi - 1); hi = 1; }
        if (lo < 0) lo = 0;
        state.zoomLo = lo; state.zoomHi = hi;
      } else if (mode === 'L') {
        state.zoomLo = Math.min(p, state.zoomHi - 0.02);
      } else if (mode === 'R') {
        state.zoomHi = Math.max(p, state.zoomLo + 0.02);
      }
      render();
    }
    function onUp() { mode = null; document.removeEventListener('mousemove', onMove); document.removeEventListener('mouseup', onUp); }
    function pctFromX(x) { const r = nav.getBoundingClientRect(); return Math.max(0, Math.min(1, (x - r.left) / r.width)); }
    nav.addEventListener('mousedown', (e) => { mode = 'pan'; startX = e.clientX; startLo = state.zoomLo; startHi = state.zoomHi; document.addEventListener('mousemove', onMove); document.addEventListener('mouseup', onUp); });
    const l = document.getElementById('tsWrZoomL'); const r = document.getElementById('tsWrZoomR');
    if (l) l.addEventListener('mousedown', (e) => { e.stopPropagation(); onDown(e, 'L'); });
    if (r) r.addEventListener('mousedown', (e) => { e.stopPropagation(); onDown(e, 'R'); });
    const allBtn = document.getElementById('tsWrZoomAll');
    if (allBtn) allBtn.addEventListener('click', () => { state.zoomLo = 0; state.zoomHi = 1; render(); });

    // 滚轮缩放（在 chartWrap）
    if (chartWrap) {
      chartWrap.addEventListener('wheel', (e) => {
        if (e.ctrlKey || e.metaKey || Math.abs(e.deltaY) < 10) return;
        e.preventDefault();
        const factor = e.deltaY > 0 ? 1.2 : 0.8;
        const center = (state.zoomLo + state.zoomHi) / 2;
        const half = (state.zoomHi - state.zoomLo) / 2 * factor;
        let lo = center - half, hi = center + half;
        if (lo < 0) { hi -= lo; lo = 0; }
        if (hi > 1) { lo -= (hi - 1); hi = 1; }
        state.zoomLo = Math.max(0, lo); state.zoomHi = Math.min(1, hi);
        render();
      }, { passive: false });
    }
  }

  /* ========== 月份切换 ========== */
  function nextMonthW(w, dir) {
    const months = new Set();
    (w.dv || []).forEach(r => months.add((r[0] || '').slice(0, 7)));
    (w.ef || []).forEach(r => months.add((r[0] || '').slice(0, 7)));
    const arr = [...months].sort();
    if (!arr.length) return null;
    if (!state.monthYm) state.monthYm = arr[arr.length - 1];
    const curIdx = arr.indexOf(state.monthYm);
    const nextIdx = dir > 0 ? Math.min(arr.length - 1, curIdx + 1) : Math.max(0, curIdx - 1);
    state.monthYm = arr[nextIdx];
    return state.monthYm;
  }

  /* ========== 仓单日切换（游标前后移 1 个交易日，与缩放解耦） ========== */
  function stepDay(prev, next, dir) {
    const w = currentWr();
    if (!w || !w.d || !w.d.length) return;
    const n = w.d.length;
    const cur = getCursorGi(w);
    const target = Math.max(0, Math.min(n - 1, cur + dir));
    if (target === cur) { updateDateBtnState(prev, next, w); return; }
    state.dayIdx = (target >= n - 1) ? null : target;   // 回到最新日 = 取消游标
    ensureCursorVisible(w, target);
    render();
    updateDateBtnState(prev, next, w);
  }

  // 游标超出当前缩放窗口时，平移窗口让它可见（窗口宽度不变）
  function ensureCursorVisible(w, gi) {
    const n = w.d.length;
    let lo = Math.floor(n * state.zoomLo);
    let hi = Math.ceil(n * state.zoomHi);
    if (gi >= lo && gi < hi) return;
    const winN = Math.max(2, hi - lo);
    let newLo = Math.max(0, Math.min(n - winN, gi - Math.floor(winN / 2)));
    state.zoomLo = newLo / n;
    state.zoomHi = Math.min(1, (newLo + winN) / n);
  }

  function updateDateBtnState(prev, next, w) {
    if (!prev || !next || !w) return;
    const cur = getCursorGi(w);
    const atFirst = cur <= 0;
    const atLast  = cur >= (w.d.length - 1);
    prev.disabled = atFirst;
    next.disabled = atLast;
    prev.style.opacity = atFirst ? '0.4' : '1';
    prev.style.cursor  = atFirst ? 'not-allowed' : 'pointer';
    next.style.opacity = atLast ? '0.4' : '1';
    next.style.cursor  = atLast ? 'not-allowed' : 'pointer';
    prev.title = atFirst ? '已是最早交易日' : '上一交易日';
    next.title = atLast ? '已是最新交易日' : '下一交易日';
  }

  /* ========== DOM 事件 ========== */
  function bindDom() {
    // 仓单日 ‹ › —— 游标前后移 1 个交易日（KPI/图表标记联动）
    const prev = document.getElementById('tsWrDatePrev');
    const next = document.getElementById('tsWrDateNext');
    if (prev) prev.addEventListener('click', () => stepDay(prev, next, -1));
    if (next) next.addEventListener('click', () => stepDay(prev, next, +1));
    // 点击日期标签 → 一键回到最新交易日
    const dateLblEl = document.getElementById('tsWrDateLbl');
    if (dateLblEl) {
      dateLblEl.style.cursor = 'pointer';
      dateLblEl.addEventListener('click', () => {
        const w = currentWr(); if (!w) return;
        if (state.dayIdx == null) return;
        state.dayIdx = null;
        render();
      });
    }
    // 键盘 ← → 也支持（仅在仓单视图激活时生效，避免与期限结构快捷键冲突）
    document.addEventListener('keydown', (e) => {
      if (!document.getElementById('tsWrChartWrap')?.isConnected) return;
      const st = Core && Core.state;
      if (!st || !st.active || st.view !== 'wr') return;
      if (e.target?.tagName === 'INPUT' || e.target?.tagName === 'TEXTAREA') return;
      if (e.code === 'ArrowLeft')  { stepDay(prev, next, -1); e.preventDefault(); }
      if (e.code === 'ArrowRight') { stepDay(prev, next, +1); e.preventDefault(); }
    });
    // 切换副图
    document.querySelectorAll('.ts-wr-sub-btn').forEach(b => {
      b.addEventListener('click', () => {
        state.viewMode = b.dataset.tsWrSub;
        document.querySelectorAll('.ts-wr-sub-btn').forEach(bb => { bb.dataset.active = '0'; bb.removeAttribute('style'); });
        b.dataset.active = '1';
        render();
      });
    });
    // 月过滤 tab
    document.querySelectorAll('.ts-wr-month-btn').forEach(b => {
      b.addEventListener('click', () => {
        state.monthFilter = b.dataset.tsWrMonth;
        state.monthYm = null;
        document.querySelectorAll('.ts-wr-month-btn').forEach(bb => { bb.dataset.active = '0'; bb.removeAttribute('style'); });
        b.dataset.active = '1';
        const w = currentWr(); if (w) renderRightColumn(w);
      });
    });
    // 月份 ‹ ›
    document.getElementById('tsWrMonthPrev')?.addEventListener('click', () => { const w = currentWr(); if (!w) return; nextMonthW(w, -1); renderRightColumn(w); updateMonthLabel(); });
    document.getElementById('tsWrMonthNext')?.addEventListener('click', () => { const w = currentWr(); if (!w) return; nextMonthW(w, +1); renderRightColumn(w); updateMonthLabel(); });
    // 全品种搜索 + 交易所筛选
    document.getElementById('tsWrAllSearch')?.addEventListener('input', (e) => {
      state.allSearch = (e.target.value || '').trim().toLowerCase();
      const w = currentWr(); if (w) renderRightColumn(w);
    });
    document.getElementById('tsWrAllExSel')?.addEventListener('change', (e) => {
      state.allEx = e.target.value || '';
      const w = currentWr(); if (w) renderRightColumn(w);
    });
    // 全品种表头点击排序（简化为直接 th[data-sort] 选择器）
    document.querySelectorAll('#tsSubWrGrid th[data-sort]').forEach(th => {
      th.addEventListener('click', () => {
        const key = th.dataset.sort;
        if (state.allSort === key) state.allSortDir *= -1;
        else { state.allSort = key; state.allSortDir = -1; }
        const w = currentWr(); if (w) renderRightColumn(w);
      });
    });
    // 全品种仓单行点击（事件委托）
    const allBody = document.getElementById('tsWrAllBody');
    if (allBody) allBody.addEventListener('click', (e) => {
      const row = e.target.closest('tr[data-code]');
      if (row && row.dataset.code) Core.switchSymbol(row.dataset.code);
    });
    bindZoom();
  }

  function updateMonthLabel() {
    const el = document.getElementById('tsWrMonthLbl');
    if (el) el.textContent = state.monthYm || '全部月份';
  }

  function showEmpty(msg) {
    if (empty) { empty.classList.remove('hidden'); empty.innerHTML = '<div class="font-mono text-center" style="font-size:10px;color:var(--text-muted);">' + esc(msg || '等待数据...') + '</div>'; }
  }

  /* ========== 生命周期 ========== */
  let resizeObs = null, prevSize = { mw: 0, mh: 0, sw: 0, sh: 0 };

  function doInit() {
    mainSvg = document.getElementById('tsWrMain');
    subSvg = document.getElementById('tsWrSub');
    mainWrap = document.getElementById('tsWrMainWrap');
    subWrap = document.getElementById('tsWrSubWrap');
    chartWrap = document.getElementById('tsWrChartWrap');
    hud = document.getElementById('tsWrHud');
    empty = document.getElementById('tsWrEmpty');
    if (mainSvg) bindHud();
    bindDom();
    // Resize
    if (mainWrap && 'ResizeObserver' in global) {
      resizeObs = new global.ResizeObserver(() => {
        const mw = mainWrap.getBoundingClientRect().width, mh = mainWrap.getBoundingClientRect().height;
        const sw = subWrap.getBoundingClientRect().width, sh = subWrap.getBoundingClientRect().height;
        if (Math.abs(mw - prevSize.mw) < 2 && Math.abs(mh - prevSize.mh) < 2 && Math.abs(sw - prevSize.sw) < 2 && Math.abs(sh - prevSize.sh) < 2) return;
        prevSize = { mw, mh, sw, sh };
        const w = currentWr(); if (w) render();
      });
      resizeObs.observe(mainWrap); resizeObs.observe(subWrap);
    }
  }

  function onSymbolChange(sym) {
    state.zoomLo = 0; state.zoomHi = 1; state.monthYm = null;
    state.dayIdx = null;   // 切品种回到最新交易日
    requestAnimationFrame(() => requestAnimationFrame(() => { render(); }));
  }

  function onViewSwitch(view) {
    if (view !== 'wr') return;
    requestAnimationFrame(() => requestAnimationFrame(() => { render(); }));
  }

  function onActive() {
    requestAnimationFrame(() => { render(); });
  }

  function init() {
    doInit();
    if (Core.state.loaded) onActive();
    else {
      const c = setInterval(() => { if (Core.state.loaded) { clearInterval(c); onActive(); } }, 200);
    }
  }

  APP.TSWRModule = { name: 'ts-wr', init, onSymbolChange, onViewSwitch, onActive };
})(window);
