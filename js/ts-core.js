/**
 * ts-core.js — 期限结构 × 仓单 模块 · 核心数据层 + 编排层
 *
 * 职责：
 *   1. 原版数据懒加载（点击第 5 模块才拉 snapshots.js / wr.js / analysis.js / basis.js）
 *   2. 品种列表管理 + 上下切 + 选择器弹窗
 *   3. 异动雷达条（折叠/展开/点击切品种）
 *   4. 双子视图切换（tsSubCurve ↔ tsSubWr）
 *   5. 与宿主 app.js 对接的入口（setActive / syncSymbol / switchView）
 *
 * 依赖：window.QuantApp.SymbolCatalog / window.QuantApp.AppController
 * 下游：ts-curve.js / ts-wr.js（消费本模块 state 中的数据引用）
 */
(function (global) {
  'use strict';

  const APP = global.QuantApp || (global.QuantApp = {});

  // ====== 私有常量 ======
  const DATA_FILES = [
    { url: '/data/ts/snapshots.js', globals: ['__TS_DATA__'] },
    { url: '/data/ts/wr.js',        globals: ['__TS_WR__'] },
    { url: '/data/ts/analysis.js',  globals: ['__TS_ANALYSIS__'] },
    { url: '/data/ts/basis.js',     globals: ['__TS_BASIS__'] },
  ];

  // 统一快照只读接口（ts_pipeline.py 产物）；失败自动回退旧静态文件
  const UNIFIED_API = '/api/term-structure/history';
  const unifiedState = {
    bySymbol: {},   // symbol -> {dates, snapshots, latest, coverage}
    loading: {},    // symbol -> Promise
  };

  // 交易所全合约日行情（按品种懒加载；工作台快照行格式）
  // Phase 1 起改为 GET /api/ts/hist/{sym} 纯 JSON（Gzip + ETag），
  // 旧 /data/ts/hist/*.js 仅作为接口不可用时的兜底。
  const HISTORY_API = '/api/ts/hist/';
  const HISTORY_LEGACY_BASE = '/data/ts/hist/';
  const HISTORY_LRU_MAX = 10;
  const historyState = {
    bySymbol: {},   // symbol -> {dates, rows, first_trade_date, last_trade_date, source}
    loading: {},    // symbol -> Promise
    order: [],      // LRU：最近使用的在末尾
  };

  // ====== 模块状态 ======
  const state = {
    active: false,          // 模块是否激活（第 5 模块正在显示）
    loaded: false,          // 原版数据是否已加载
    loading: false,         // 是否正在加载中
    symbol: 'P',            // 当前品种
    view: 'curve',          // 当前子视图 'curve' | 'wr' | 'match'
    products: [],           // 原版 67 品种列表（从 snapshots.js 来）
    activeAlerts: [],       // 原版 analysis.js → alerts 数组
    alertExpanded: false,   // 异动雷达展开状态
    data: {                 // 原版数据引用
      snapshots: null,
      wr: null,
      analysis: null,
      basis: null,
    },
  };

  // ====== 动态 script 加载（原版 .js 挂 window 的模式）======
  function loadScript(url) {
    return new Promise((resolve, reject) => {
      // 已加载直接 resolve
      if (document.querySelector(`script[data-ts-url="${url}"]`)) {
        resolve();
        return;
      }
      const s = document.createElement('script');
      // 强制绕过浏览器缓存 —— 动态注入的 <script> 也会被 Chrome disk cache 缓存
      // 用日戳 + 毫秒版本号，保证每次 fresh 拉取（bridge 端已加 Cache-Control: no-cache）
      const _ts_ver = new Date().toISOString().slice(0, 10) + '_' + Date.now().toString().slice(-4);
      s.src = url + '?v=' + _ts_ver;
      s.async = false; // 顺序执行（原版依赖全局变量）
      s.setAttribute('data-ts-url', url);
      s.onload = resolve;
      s.onerror = () => reject(new Error('Failed to load ' + url));
      document.head.appendChild(s);
    });
  }

  async function loadAllData() {
    if (state.loaded || state.loading) return;
    state.loading = true;

    const bar = document.getElementById('tsLazyBar');
    const btn = document.getElementById('tsLazyState');
    if (bar) bar.classList.remove('hidden');
    if (btn) btn.classList.remove('hidden');

    const text = document.getElementById('tsLazyText');
    function p(msg) { if (text) text.textContent = msg; }

    try {
      for (const f of DATA_FILES) {
        p('加载 ' + f.url.split('/').pop() + ' ...');
        await loadScript(f.url);
      }
      // 采集全局变量引用
      state.data.snapshots = global.__TS_DATA__ || null;
      state.data.wr        = global.__TS_WR__ || null;
      state.data.analysis  = global.__TS_ANALYSIS__ || null;
      state.data.basis     = global.__TS_BASIS__ || null;

      p('数据就绪 ✓');
      state.loaded = true;

      // 提取品种列表（从 snapshots.products 或 analysis.products）
      if (state.data.snapshots && state.data.snapshots.products) {
        state.products = Object.keys(state.data.snapshots.products);
      } else if (state.data.analysis && state.data.analysis.products) {
        state.products = Object.keys(state.data.analysis.products);
      }

      // 提取异动列表
      if (state.data.analysis && Array.isArray(state.data.analysis.alerts)) {
        state.activeAlerts = state.data.analysis.alerts;
      }

      // 统一快照优先：仅替换存在的日期，旧静态历史保留兼容
      p('加载统一快照 ...');
      await Promise.all([prefetchUnified(state.symbol), prefetchHistory(state.symbol)]);

      // 完成后隐藏状态条、刷新所有 UI
      setTimeout(() => {
        if (bar) bar.classList.add('hidden');
        if (btn) btn.classList.add('hidden');
      }, 800);

      refreshAll();
    } catch (err) {
      console.error('[TS-Core] loadAllData failed:', err);
      if (text) text.textContent = '加载失败：' + err.message;
    } finally {
      state.loading = false;
    }
  }

  // ====== 统一快照：按品种懒加载 + 旧数据回退 ======
  function prefetchUnified(sym, days) {
    sym = String(sym || '').toUpperCase();
    if (!sym) return Promise.resolve(null);
    if (unifiedState.bySymbol[sym]) return Promise.resolve(unifiedState.bySymbol[sym]);
    if (unifiedState.loading[sym]) return unifiedState.loading[sym];
    const url = UNIFIED_API + '?symbol=' + encodeURIComponent(sym)
      + '&days=' + (days || 60) + '&_=' + Date.now();
    const req = fetch(url, { cache: 'no-store' })
      .then(r => (r.ok ? r.json() : null))
      .then(d => {
        if (d && d.ok && d.latest) {
          unifiedState.bySymbol[sym] = d;
          mergeUnifiedDates();
          return d;
        }
        return null;
      })
      .catch(err => {
        console.warn('[TS-Core] 统一快照不可用，回退旧静态数据:', sym, err && err.message);
        return null;
      })
      .finally(() => { delete unifiedState.loading[sym]; });
    unifiedState.loading[sym] = req;
    return req;
  }

  function mergeUnifiedDates() {
    if (!state.data.snapshots) return;
    const set = new Set([...(state.data.snapshots.dates || [])]);
    Object.values(unifiedState.bySymbol).forEach(d => {
      (d.dates || []).forEach(x => set.add(x));
    });
    state.data.snapshots.dates = [...set].sort();
  }

  // ====== 交易所全合约日行情：按品种懒加载（JSON API + LRU 10 + 旧 .js 兜底）======
  function historyLruTouch(sym) {
    const i = historyState.order.indexOf(sym);
    if (i >= 0) historyState.order.splice(i, 1);
    historyState.order.push(sym);
    while (historyState.order.length > HISTORY_LRU_MAX) {
      const old = historyState.order.shift();
      delete historyState.bySymbol[old];
      // 同步清理旧 .js 兜底写入的全局引用，避免隐式常驻内存
      if (global.__TS_HISTORY__ && global.__TS_HISTORY__[old]) {
        try { delete global.__TS_HISTORY__[old]; } catch (e) {}
      }
    }
  }

  function normalizeHistoryPayload(sym, data, source) {
    if (!data || !Array.isArray(data.dates) || !data.rows) return null;
    const dates = data.dates.filter(d => typeof d === 'string');
    if (!dates.length) return null;
    const first = data.first_trade_date || dates[0];
    const last = data.last_trade_date || dates[dates.length - 1];
    return {
      symbol: sym,
      dates,
      rows: data.rows,
      first_trade_date: first,
      last_trade_date: last,
      exchange: data.exchange || '',
      source: source || data.source || 'sqlite_exchange_eod',
    };
  }

  function loadLegacyHistory(sym) {
    return new Promise(resolve => {
      if (!global) { resolve(null); return; }
      const s = document.createElement('script');
      s.src = HISTORY_LEGACY_BASE + encodeURIComponent(sym) + '.js?v=' + Date.now();
      s.async = true;
      s.onload = () => {
        const h = (global.__TS_HISTORY__ || {})[sym] || null;
        if (h && Array.isArray(h.dates) && h.rows) {
          const norm = normalizeHistoryPayload(sym, h, 'legacy_js_fallback');
          if (norm) norm.legacy = true;
          resolve(norm);
        } else {
          resolve(null);
        }
      };
      s.onerror = () => resolve(null);
      document.head.appendChild(s);
    });
  }

  function prefetchHistory(sym) {
    sym = String(sym || '').toUpperCase();
    if (!sym) return Promise.resolve(null);
    if (historyState.bySymbol[sym]) {
      historyLruTouch(sym);
      return Promise.resolve(historyState.bySymbol[sym]);
    }
    if (historyState.loading[sym]) return historyState.loading[sym];
    const req = fetch(HISTORY_API + encodeURIComponent(sym), {
      cache: 'no-store',
      headers: { Accept: 'application/json' },
    })
      .then(r => (r.ok ? r.json() : null))
      .then(data => {
        const norm = normalizeHistoryPayload(sym, data, data && data.source);
        if (!norm) throw new Error('empty_history_payload');
        historyState.bySymbol[sym] = norm;
        historyLruTouch(sym);
        return norm;
      })
      .catch(err => {
        console.warn('[TS-Core] /api/ts/hist 不可用，回退旧 .js:', sym, err && err.message);
        return loadLegacyHistory(sym).then(norm => {
          if (norm) {
            historyState.bySymbol[sym] = norm;
            historyLruTouch(sym);
          }
          return norm;
        });
      })
      .finally(() => { delete historyState.loading[sym]; });
    historyState.loading[sym] = req;
    return req;
  }

  function getHistory(sym) {
    return historyState.bySymbol[String(sym || '').toUpperCase()] || null;
  }

  function getUnified(sym) {
    return unifiedState.bySymbol[String(sym || '').toUpperCase()] || null;
  }

  function isDceUnified(sym) {
    const u = getUnified(sym);
    return !!(u && u.latest && String(u.latest.exchange || '').toUpperCase() === 'DCE');
  }

  function getSnapshotDates(sym) {
    const u = getUnified(sym);
    const h = getHistory(sym);
    // DCE 旧快照的 oi 字段存在历史口径问题（成交量当持仓量）。
    // 现已用交易所官方全合约历史覆盖：日期轴 = 统一快照 + 官方历史，不再使用旧快照日期。
    if (isDceUnified(sym)) {
      const set = new Set();
      (u?.dates || []).forEach(d => set.add(d));
      (h?.dates || []).forEach(d => set.add(d));
      return [...set].sort();
    }
    const set = new Set([...(state.data.snapshots?.dates || [])]);
    (u?.dates || []).forEach(d => set.add(d));
    // 交易所全合约日行情：把日历/回放日期轴扩到该品种真实有交易的日期
    (h?.dates || []).forEach(d => set.add(d));
    return [...set].sort();
  }

  /** 把交易所全合约行并入基础快照：只补缺失合约，不覆盖已有实时行 */
  function mergeHistoryRows(rows, sym, date) {
    const h = getHistory(sym);
    const arr = h && h.rows ? h.rows[date] : null;
    if (!Array.isArray(arr) || !arr.length) return rows;
    const map = new Map();
    (rows || []).forEach(r => { if (r && r.exp != null) map.set(String(r.exp), r); });
    arr.forEach(hr => {
      if (!hr || hr.exp == null || hr.price == null) return;
      const key = String(hr.exp);
      const base = map.get(key);
      if (!base) {
        map.set(key, Object.assign({}, hr));
      } else if (base.price == null) {
        map.set(key, Object.assign({}, base, {
          price: hr.price, dte: hr.dte, oi: hr.oi, volume: hr.volume,
          settle: hr.settle, prev: hr.prev, chg_pct: hr.chg_pct, oi_chg: hr.oi_chg,
        }));
      } else if (base.dte == null && hr.dte != null) {
        base.dte = hr.dte;
      }
    });
    return [...map.values()]
      .filter(r => r && r.exp != null && r.price != null && r.dte != null)
      .sort((a, b) => a.dte - b.dte);
  }

  /** 曲线行：统一快照 → 交易所官方全合约历史 → 旧 snapshots 回退 */
  function getCurveRows(date, sym) {
    const s = String(sym || '').toUpperCase();
    const u = getUnified(s);
    const snap = u && u.snapshots ? u.snapshots[date] : null;
    let rows = null;
    if (snap && Array.isArray(snap.contracts)) {
      rows = [];
      snap.contracts.forEach(c => {
        if (!c || c.price == null || c.days_to_expiry == null) return;
        rows.push({
          exp: c.expiry || String(c.code || '').slice(s.length),
          dte: c.days_to_expiry,
          price: c.price,
          oi: c.oi || 0,
          prev: c.prev_settle != null ? c.prev_settle : null,
          oi_prev: null,
          chg_pct: c.chg_pct,
          oi_chg: c.oi_chg,
          settle: c.settle,
          volume: c.volume,
          is_liquid: c.is_liquid,
        });
      });
      rows.sort((a, b) => a.dte - b.dte);
      if (!rows.length) rows = null;
    }

    // 交易所官方全合约历史：作为历史日期的权威基础行（修复旧快照 OI=成交量 的口径问题）
    const h = getHistory(s);
    const hArr = h && h.rows ? h.rows[date] : null;
    const hasHist = Array.isArray(hArr) && hArr.length > 0;

    if (rows) {
      // 统一快照日：保留实时价，缺失合约用官方历史补齐
      const merged = mergeHistoryRows(rows, s, date);
      return merged && merged.length ? merged : rows;
    }
    if (hasHist) {
      return hArr
        .filter(r => r && r.exp != null && r.price != null && r.dte != null)
        .map(r => Object.assign({}, r))
        .sort((a, b) => a.dte - b.dte);
    }
    // DCE 有统一快照后，不得回退到旧 OI 口径的 snapshots 行
    if (isDceUnified(s)) return null;

    const arr = state.data.snapshots?.snapshots?.[date]?.[s];
    if (Array.isArray(arr)) {
      rows = arr.filter(c => c && c.exp != null && c.dte != null && c.price != null)
        .map(c => Object.assign({}, c))
        .sort((a, b) => a.dte - b.dte);
      if (!rows.length) rows = null;
    }
    const merged = mergeHistoryRows(rows, s, date);
    return merged && merged.length ? merged : rows;
  }

  // ====== Header：品种切换组 ======
  function refreshHeader() {
    const codeEl = document.getElementById('tsSymCode');
    const nameEl = document.getElementById('tsSymName');
    const exEl   = document.getElementById('tsSymEx');
    const dateEl = document.getElementById('tsDataDate');
    const rangeEl = document.getElementById('tsDataRange');
    const srcEl  = document.getElementById('tsSourceBadge');
    const oiBtn  = document.getElementById('tsOiToggleBtn');

    const sym = state.symbol;
    const uni = getUnified(sym);
    const uniLatest = uni && uni.latest ? uni.latest : null;
    const symInfo = APP.SymbolCatalog && APP.SymbolCatalog.get ? APP.SymbolCatalog.get(sym) : null;
    // 钯/铂等不在 SymbolCatalog 的品种：回退到 snapshots / wr 中的真实名称与交易所
    const snapInfo = state.data.snapshots?.products?.[sym];
    const wrInfo = state.data.wr?.p?.[sym];
    const isFallback = !symInfo || symInfo.exchange === 'AUTO';

    if (codeEl) codeEl.textContent = sym;
    if (nameEl) nameEl.textContent = isFallback
      ? ((snapInfo && snapInfo.name) || (symInfo && symInfo.name) || '')
      : symInfo.name;
    if (exEl) exEl.textContent = isFallback
      ? ((snapInfo && snapInfo.exchange) || (wrInfo && wrInfo.ex) || '')
      : symInfo.exchange;

    // 数据日期胶囊：曲线视图以统一快照/旧快照最新日为准，仓单视图以 wr.last 为准
    const matchAsOf = (state.view === 'match' && APP.TSMatchModule && typeof APP.TSMatchModule.getAsOfDate === 'function')
      ? APP.TSMatchModule.getAsOfDate() : '';
    if (state.loaded || matchAsOf) {
      const datesForSym = getSnapshotDates(sym);
      const snapLast = (uniLatest && uniLatest.asof) || datesForSym.slice(-1)[0] || '';
      const wrLast = state.data.wr?.last || '';
      const dateVal = state.view === 'match'
        ? (matchAsOf || wrLast || snapLast)
        : (state.view === 'wr' ? (wrLast || snapLast) : (snapLast || wrLast)) || '';
      if (dateEl) {
        dateEl.textContent = dateVal ? dateVal.slice(5).replace('-', '/') : '--';
        dateEl.title = state.view === 'match'
          ? '交割配对数据日期'
          : (state.view === 'wr'
              ? '仓单/交割数据日期'
              : (uniLatest
                  ? '统一快照数据日期 · ' + (uniLatest.session || '') + ' · ' + ((uniLatest.health?.sources?.contracts?.provider) || '')
                  : '期限结构曲线快照日期'));
      }
      // 历史天数 = 当前品种可用日期数；交割配对视图显示当前月份
      const n = datesForSym.length;
      if (rangeEl) {
        if (state.view === 'match') {
          const ml = APP.TSMatchModule && typeof APP.TSMatchModule.getMonthLabel === 'function'
            ? APP.TSMatchModule.getMonthLabel() : '';
          rangeEl.textContent = ml ? ml.slice(5) + '月' : '--月';
        } else {
          const h = getHistory(sym);
          const first = (h && h.first_trade_date) || datesForSym[0] || '';
          const last = (h && h.last_trade_date) || datesForSym.slice(-1)[0] || '';
          if (n) {
            const fmt = d => (d ? d.slice(2, 7).replace('-', '/') : '--');
            rangeEl.textContent = n + '日 · ' + fmt(first) + '~' + fmt(last);
            rangeEl.title = '覆盖区间 ' + (first || '--') + ' → ' + (last || '--')
              + '（' + n + ' 个交易日，来源 ' + (h ? h.source : 'snapshot') + '）';
          } else {
            rangeEl.textContent = '--日';
            rangeEl.title = '';
          }
        }
      }
    } else {
      if (dateEl) dateEl.textContent = '懒加载';
      if (rangeEl) rangeEl.textContent = '—';
    }

    // 数据源徽章：仅曲线视图显示统一快照来源
    if (srcEl) {
      if (state.view === 'curve' && uniLatest) {
        const sessTxt = ({ night: '夜盘', eod: '收盘', day: '日盘', preopen: '盘前' })[uniLatest.session] || uniLatest.session || '';
        const prov = uniLatest.health?.sources?.contracts?.provider || '';
        const srcTxt = prov.indexOf('dce_api') === 0 ? 'DCE官方'
          : prov === 'sina_nf' ? '新浪'
          : prov === 'surface_forward' ? '曲面降级' : '统一快照';
        const cls = prov.indexOf('dce_api') === 0
          ? 'bg-emerald-500/15 text-emerald-300 border-emerald-500/30'
          : prov === 'surface_forward'
            ? 'bg-rose-500/15 text-rose-300 border-rose-500/30'
            : 'bg-amber-500/15 text-amber-300 border-amber-500/30';
        srcEl.textContent = (sessTxt ? sessTxt + '·' : '') + srcTxt;
        srcEl.className = 'px-1 py-0.5 rounded text-[9px] font-mono border shrink-0 ' + cls;
        srcEl.title = '最新曲线：' + srcTxt + ' · ' + (uniLatest.asof || '')
          + (uniLatest.stale ? ' · 缓存兜底' : '')
          + '；历史曲线：旧快照兼容';
        srcEl.classList.remove('hidden');
      } else {
        srcEl.classList.add('hidden');
      }
    }

    // 持仓/隐藏按钮仅曲线视图显示
    if (oiBtn) {
      if (state.view === 'curve') oiBtn.classList.remove('hidden');
      else oiBtn.classList.add('hidden');
    }
  }

  // ====== 异动雷达条 ======
  function renderAlertRadarUnsafe() {
    const topEl    = document.getElementById('tsRadarTop');
    const statEl   = document.getElementById('tsRadarStat');
    const expandEl = document.getElementById('tsRadarExpanded');
    const chipsEl  = document.getElementById('tsRadarChips');
    const chevEl   = document.getElementById('tsRadarChev');

    if (!topEl || !state.activeAlerts.length) {
      if (topEl) topEl.textContent = state.loaded ? '无异动' : '加载中...';
      if (statEl) statEl.textContent = '';
      return;
    }

    const alerts = state.activeAlerts;
    const active = alerts.filter(a => a.state === 'active').length;
    const finished = alerts.filter(a => a.state === 'finished').length;
    const top = alerts.find(a => a.state === 'active') || alerts[0];

    if (topEl) topEl.textContent = (top.sev === 'high' ? '🔥 ' : '') + top.code + ' · ' + (top.name || '') + ' · ' + (top.short || top.t || '');
    if (statEl) statEl.textContent = active + ' 条持续 · 最近 ' + finished + ' 条已结束 (共 ' + alerts.length + ') ▸';

    // 展开态
    if (expandEl) {
      if (state.alertExpanded) {
        expandEl.classList.remove('hidden');
        if (chevEl) chevEl.style.transform = 'rotate(180deg)';
        // 渲染 chips
        if (chipsEl) {
          chipsEl.innerHTML = '';
          const isLight = document.documentElement.classList.contains('light') || document.documentElement.dataset.theme === 'light';
          // 主题化颜色矩阵：四种 chip type × 深/浅两主题
          const PAL = isLight ? {
            // --- 浅色 ---
            flipNegActive:   { bg: '#FEF2F2', border: '#FECACA', fg: '#B91C1C' },   // 翻负/翻正 活跃
            flipNegFinished: { bg: '#FEE2E2', border: '#FECACA', fg: '#991B1B', op: 0.75 }, // 翻负/翻正 已结束
            pctActive:       { bg: '#FFFBEB', border: '#FDE68A', fg: '#B45309' },   // 高分/低分 活跃
            pctFinished:     { bg: '#F1F5F9', border: '#CBD5E1', fg: '#475569', op: 0.85 } // 高分/低分 已结束
          } : {
            // --- 深色 ---
            flipNegActive:   { bg: 'rgba(239,68,68,0.15)', border: 'rgba(239,68,68,0.40)', fg: '#FCA5A5' },
            flipNegFinished: { bg: 'rgba(239,68,68,0.08)', border: 'rgba(239,68,68,0.25)', fg: '#F87171' },
            pctActive:       { bg: 'rgba(245,158,11,0.12)', border: 'rgba(245,158,11,0.32)', fg: '#FCD34D' },
            pctFinished:     { bg: 'rgba(100,116,139,0.18)', border: 'rgba(100,116,139,0.30)', fg: '#94A3B8' }
          };
          const pick = (sev, st) => {
            const h = sev === 'high';
            if (h && st === 'active') return PAL.flipNegActive;
            if (h && st === 'finished') return PAL.flipNegFinished;
            if (!h && st === 'active') return PAL.pctActive;
            return PAL.pctFinished;
          };
          // 容器也主题化
          if (topEl) { /* fold 按钮样式由 theme.css 驱动 */ }
          const bar = document.getElementById('tsRadarBar');
          const exp = document.getElementById('tsRadarExpanded');
          if (bar) bar.style.background = isLight ? '#FFFFFF' : '';
          if (exp) {
            exp.style.background = isLight ? '#F8FAFC' : '';
            exp.style.borderTopColor = isLight ? '#E2E8F0' : '';
          }

          // 先 active，后 finished
          const sorted = [...alerts].sort((a, b) => (a.state === 'active' ? 0 : 1) - (b.state === 'active' ? 0 : 1) || (b.sev === 'high' ? 1 : 0) - (a.sev === 'high' ? 1 : 0));
          sorted.forEach(a => {
            const chip = document.createElement('button');
            const c = pick(a.sev === 'high', a.state);
            chip.className = 'ts-alert-chip';
            chip.style.cssText = 'padding:2px 6px;border-radius:4px;font-size:9.5px;font-family:"JetBrains Mono",ui-monospace,monospace;border:1px solid ' + c.border + ';cursor:pointer;background:' + c.bg + ';color:' + c.fg + (c.op != null ? ';opacity:' + c.op : '') + ';white-space:nowrap;line-height:1.4;transition:filter 0.15s, transform 0.1s;';
            chip.dataset.code = a.code;
            chip.textContent = (a.sev === 'high' && a.state === 'active' ? '🔥' : '') + a.code + ' ' + (a.short || '');
            chip.title = (a.name || '') + ' · ' + (a.t || '');
            chip.addEventListener('click', () => switchSymbol(a.code));
            chipsEl.appendChild(chip);
          });
        }
      } else {
        expandEl.classList.add('hidden');
        if (chevEl) chevEl.style.transform = '';
      }
    }
  }

  function renderAlertRadar() {
    return window.QuantApp.safeMount('tsRadarBar', renderAlertRadarUnsafe, '期限结构 · 异动雷达');
  }

  // ====== 子视图切换 ======
  function switchView(view) {
    if (view !== 'curve' && view !== 'wr' && view !== 'match') return;
    state.view = view;
    const curve = document.getElementById('tsSubCurve');
    const wr    = document.getElementById('tsSubWrGrid');
    const match = document.getElementById('tsSubMatch');
    if (curve) curve.classList.toggle('hidden', view !== 'curve');
    if (wr)    wr.classList.toggle('hidden',    view !== 'wr');
    if (match) {
      match.classList.toggle('hidden', view !== 'match');
      match.classList.toggle('flex', view === 'match');
    }
    // 胶囊按钮高亮
    document.querySelectorAll('.ts-sub-btn').forEach(btn => {
      const v = btn.dataset.tsSub;
      if (v === view) {
        btn.classList.add('bg-[#2563EB]', 'text-white');
        btn.classList.remove('text-slate-400');
      } else {
        btn.classList.remove('bg-[#2563EB]', 'text-white');
        btn.classList.add('text-slate-400');
      }
    });
    refreshHeader();
    // 通知子模块（若已加载）
    if (APP.TSCurveModule && typeof APP.TSCurveModule.onViewSwitch === 'function') APP.TSCurveModule.onViewSwitch(view);
    if (APP.TSWRModule    && typeof APP.TSWRModule.onViewSwitch    === 'function') APP.TSWRModule.onViewSwitch(view);
    if (APP.TSMatchModule && typeof APP.TSMatchModule.onViewSwitch === 'function') APP.TSMatchModule.onViewSwitch(view);
  }

  // ====== 品种切换 ======
  function switchSymbol(sym) {
    if (!sym) return;
    state.symbol = sym;
    refreshHeader();
    // 通知宿主（同步 3D 曲面模块）
    if (APP.AppController && typeof APP.AppController.switchModule === 'function') {
      // 不改主模块，只同步 symbol
      APP.AppController.state.symbol = sym;
    }
    if (APP.AppController && typeof APP.AppController.syncSurface === 'function') {
      try { APP.AppController.syncSurface(sym); } catch (e) {}
    }
    // 通知子模块
    if (APP.TSCurveModule && typeof APP.TSCurveModule.onSymbolChange === 'function') APP.TSCurveModule.onSymbolChange(sym);
    if (APP.TSWRModule    && typeof APP.TSWRModule.onSymbolChange    === 'function') APP.TSWRModule.onSymbolChange(sym);
    if (APP.TSMatchModule && typeof APP.TSMatchModule.onSymbolChange === 'function') APP.TSMatchModule.onSymbolChange(sym);

    // 统一快照 + 全合约历史懒加载：先显示旧缓存，新数据就绪后重绘
    Promise.all([prefetchUnified(sym), prefetchHistory(sym)]).then(() => {
      refreshHeader();
      renderCurvePlaceholder();
      if (APP.TSCurveModule && typeof APP.TSCurveModule.onSymbolChange === 'function') APP.TSCurveModule.onSymbolChange(sym);
    });
  }

  function nextSymbol() {
    if (!state.products.length) return;
    const idx = state.products.indexOf(state.symbol);
    const next = state.products[(idx + 1) % state.products.length];
    switchSymbol(next);
  }

  function prevSymbol() {
    if (!state.products.length) return;
    const idx = state.products.indexOf(state.symbol);
    const prev = state.products[(idx - 1 + state.products.length) % state.products.length];
    switchSymbol(prev);
  }

  // ====== 曲线视图的真实数据统计占位 ======
  function renderCurvePlaceholder() {
    const statsEl = document.getElementById('tsCurveStats');
    const structContent = document.getElementById('tsCurveStructureContent');
    const spreadsBody = document.getElementById('tsCurveSpreadsBody');

    if (!state.loaded) {
      if (statsEl) statsEl.textContent = '等待原版数据懒加载...';
      if (structContent) structContent.textContent = '加载中...';
      return;
    }

    const sym = state.symbol;
    const snap = state.data.snapshots;
    const an   = state.data.analysis;

    // 真实数据统计
    const dates = snap?.dates?.length || 0;
    const productsN = Object.keys(snap?.products || {}).length || 0;
    const wrN = Object.keys(state.data.wr?.p || {}).length || 0;

    if (statsEl) {
      statsEl.innerHTML =
        '<span class="text-slate-500">快照</span> <span class="text-[#34D399]">' + dates + '</span>' +
        ' <span class="text-slate-600">·</span> ' +
        '<span class="text-slate-500">品种</span> <span class="text-[#4BC5F4]">' + productsN + '</span>' +
        ' <span class="text-slate-600">·</span> ' +
        '<span class="text-slate-500">仓单品种</span> <span class="text-amber-300">' + wrN + '</span>' +
        ' <span class="text-slate-600">·</span> ' +
        '<span class="text-slate-500">当前</span> <span class="text-white font-bold">' + sym + '</span>';
    }

    // 结构解读（来自 analysis.products[sym]）
    const pAn = an?.products?.[sym];
    if (structContent && pAn) {
      const shapeTag = pAn.shape || '—';
      const ann = pAn.ann != null ? (pAn.ann >= 0 ? '+' : '') + pAn.ann.toFixed(2) + '%' : '—';
      const bw = pAn.bw != null ? pAn.bw : '—';
      const bd = pAn.bd || '—';
      structContent.innerHTML =
        '<div class="flex items-center gap-2 mb-1.5">' +
          '<span class="px-1.5 py-0.5 rounded text-[10px] font-bold ' + shapeColor(shapeTag) + '">' + shapeTag + '</span>' +
          '<span class="text-slate-500">七态结构</span>' +
        '</div>' +
        '<div class="grid grid-cols-2 gap-x-3 gap-y-0.5 font-mono text-[10px]">' +
          '<div class="text-slate-500">年化展期率</div><div class="text-slate-300">' + ann + '</div>' +
          '<div class="text-slate-500">Backw.宽度</div><div class="text-slate-300">' + bw + '</div>' +
          '<div class="text-slate-500">Backw.起点</div><div class="text-slate-300">' + bd + '</div>' +
        '</div>';
    } else if (structContent) {
      structContent.textContent = sym + ' 暂无七态分类数据';
    }

    // 月差表（用 snapshots.snapshots[latestDate][sym] 的 contracts 算相邻差）
    if (spreadsBody && snap) {
      const allDates = snap.dates || [];
      const latest = allDates[allDates.length - 1];
      const curve = snap.snapshots?.[latest]?.[sym];
      spreadsBody.innerHTML = '';
      if (curve && curve.contracts && curve.contracts.length) {
        const ctrs = curve.contracts;
        for (let i = 0; i < ctrs.length - 1; i++) {
          const a = ctrs[i], b = ctrs[i + 1];
          const diff = (b.forward || b.price || 0) - (a.forward || a.price || 0);
          const pct  = a.forward ? (diff / a.forward * 100) : 0;
          const sign = diff > 0 ? 'text-[#34D399]' : diff < 0 ? 'text-[#F87171]' : 'text-slate-400';
          const tr = document.createElement('tr');
          tr.innerHTML =
            '<td class="px-2 py-0.5">' + (a.code || a.symbol || '--') + ' → ' + (b.code || b.symbol || '--') + '</td>' +
            '<td class="px-2 py-0.5 text-right ' + sign + ' tabular-nums">' + fmtNum(diff, 2) + '</td>' +
            '<td class="px-2 py-0.5 text-right ' + sign + ' tabular-nums">' + pct.toFixed(2) + '%</td>' +
            '<td class="px-2 py-0.5 text-right text-slate-500 tabular-nums">--</td>';
          spreadsBody.appendChild(tr);
        }
        if (!ctrs.length) noRow();
      } else {
        noRow();
      }
      function noRow() {
        const tr = document.createElement('tr');
        tr.innerHTML = '<td colspan="4" class="px-2 py-2 text-center text-slate-500">无曲线数据</td>';
        spreadsBody.appendChild(tr);
      }
    }
  }

  // ====== 仓单视图的真实数据统计占位 ======
  function renderWrPlaceholder() {
    const kpiTotal = document.getElementById('tsWrKpiTotal');
    const kpiChg   = document.getElementById('tsWrKpiChg');
    const kpiZ     = document.getElementById('tsWrKpiZ');
    const kpiTrend = document.getElementById('tsWrKpiTrend');
    const allBody  = document.getElementById('tsWrAllBody');

    if (!state.loaded) return;

    const sym = state.symbol;
    const wr  = state.data.wr?.p?.[sym];

    if (wr && wr.rcpts && wr.rcpts.length) {
      const last = wr.rcpts[wr.rcpts.length - 1];
      const prev = wr.rcpts.length > 1 ? wr.rcpts[wr.rcpts.length - 2] : null;
      const total = last.total != null ? last.total : last.receipts != null ? last.receipts : 0;
      const chg   = prev ? total - (prev.total || prev.receipts || 0) : 0;
      const chgColor = chg > 0 ? 'text-[#34D399]' : chg < 0 ? 'text-[#F87171]' : 'text-slate-400';

      if (kpiTotal) kpiTotal.textContent = fmtNum(total, 0);
      if (kpiChg)   { kpiChg.textContent = (chg >= 0 ? '+' : '') + fmtNum(chg, 0); kpiChg.className = 'text-sm font-bold font-mono tabular-nums mt-0.5 ' + chgColor; }
      if (kpiZ)     kpiZ.textContent = '--';
      if (kpiTrend) kpiTrend.textContent = chg > 0 ? '累积' : chg < 0 ? '注销' : '持平';

      // 简化的全品种列表（各品种最新仓单一行）
      if (allBody) {
        allBody.innerHTML = '';
        const p = state.data.wr?.p || {};
        Object.keys(p).sort().forEach(code => {
          const w = p[code];
          const rcpt = w.rcpts && w.rcpts.length ? w.rcpts[w.rcpts.length - 1] : null;
          if (!rcpt) return;
          const t = rcpt.total != null ? rcpt.total : rcpt.receipts || 0;
          const row = document.createElement('tr');
          row.className = 'cursor-pointer hover:bg-[#1E273B]/50 transition';
          row.innerHTML =
            '<td class="px-2 py-0.5 text-slate-400">' + (rcpt.date || '') + '</td>' +
            '<td class="px-2 py-0.5 font-mono text-white">' + code + '</td>' +
            '<td class="px-2 py-0.5 text-right font-mono text-slate-300 tabular-nums">' + fmtNum(t, 0) + '</td>' +
            '<td class="px-2 py-0.5 text-right text-slate-500">--</td>';
          row.addEventListener('click', () => switchSymbol(code));
          allBody.appendChild(row);
        });
      }
    } else {
      if (kpiTotal) kpiTotal.textContent = '—';
      if (kpiChg)   kpiChg.textContent   = '—';
      if (kpiZ)     kpiZ.textContent     = '—';
      if (kpiTrend) kpiTrend.textContent = '无数据';
      if (allBody)  allBody.innerHTML    = '<tr><td colspan="4" class="px-2 py-2 text-center text-slate-500">' + sym + ' 无仓单/交割数据</td></tr>';
    }
  }

  function shapeColor(tag) {
    switch (tag) {
      case 'cont':    return 'bg-[#34D399]/15 border border-[#34D399]/40 text-[#34D399]';
      case 'back':    return 'bg-[#F87171]/15 border border-[#F87171]/40 text-[#F87171]';
      case 'flat':    return 'bg-slate-500/15 border border-slate-400/40 text-slate-300';
      case 'cont-hops': return 'bg-[#34D399]/15 border border-[#34D399]/50 text-[#6EE7B7]';
      case 'back-hops': return 'bg-[#F87171]/15 border border-[#F87171]/50 text-[#FCA5A5]';
      default: return 'bg-slate-600/20 border border-slate-500/30 text-slate-300';
    }
  }

  function fmtNum(v, dp) {
    if (v == null || isNaN(v)) return '--';
    return Number(v).toFixed(dp == null ? 2 : dp);
  }

  // ====== 刷新所有 UI ======
  function refreshAll() {
    refreshHeader();
    renderAlertRadar();
    renderCurvePlaceholder();
    renderWrPlaceholder();
    // 触发子模块（若已加载）
    if (APP.TSCurveModule && typeof APP.TSCurveModule.onSymbolChange === 'function') APP.TSCurveModule.onSymbolChange(state.symbol);
    if (APP.TSWRModule    && typeof APP.TSWRModule.onSymbolChange    === 'function') APP.TSWRModule.onSymbolChange(state.symbol);
    if (APP.TSMatchModule && typeof APP.TSMatchModule.onSymbolChange === 'function') APP.TSMatchModule.onSymbolChange(state.symbol);
  }

  // ====== DOM 事件绑定 ======
  function bindDom() {
    // 子视图胶囊
    document.querySelectorAll('.ts-sub-btn').forEach(btn => {
      btn.addEventListener('click', () => switchView(btn.dataset.tsSub));
    });
    // 品种 ‹ ›
    const prev = document.getElementById('tsSymPrevBtn');
    const next = document.getElementById('tsSymNextBtn');
    if (prev) prev.addEventListener('click', prevSymbol);
    if (next) next.addEventListener('click', nextSymbol);
    // 品种选择器按钮（复用宿主弹窗）
    const picker = document.getElementById('tsSymPickerBtn');
    if (picker) picker.addEventListener('click', () => {
      const m = document.getElementById('symbolPickerModal');
      if (m) m.classList.remove('hidden');
    });
    // 异动雷达折叠
    const fold = document.getElementById('tsRadarFold');
    if (fold) fold.addEventListener('click', () => {
      state.alertExpanded = !state.alertExpanded;
      renderAlertRadar();
    });
    // 3D 曲面 ↗ 跳转（统一走宿主 jumpToSurfaceSymbol：切模块 + 同步当前品种曲面）
    const jump = document.getElementById('tsJumpSurfaceBtn');
    if (jump) jump.addEventListener('click', () => {
      if (APP.AppController && typeof APP.AppController.jumpToSurfaceSymbol === 'function') {
        APP.AppController.jumpToSurfaceSymbol(state.symbol);
      }
    });
    // 持仓/隐藏
    const oi = document.getElementById('tsOiToggleBtn');
    if (oi) oi.addEventListener('click', () => {
      oi.classList.toggle('text-[#34D399]');
    });
    // 全品种仓单表 → 点行切品种（事件委托）
    const allBody = document.getElementById('tsWrAllBody');
    if (allBody) allBody.addEventListener('click', (e) => {
      const row = e.target.closest('tr[data-sym]');
      if (row && row.dataset.sym) switchSymbol(row.dataset.sym);
    });
  }

  // ====== 对外入口（宿主 app.js 调用）======
  const TermStructModule = {
    name: 'termStruct',
    state: state,

    // 宿主切换到第 5 模块时调用
    setActive(isActive) {
      state.active = !!isActive;
      if (isActive && !state.loaded) {
        // 首次激活 → 懒加载原版数据
        loadAllData();
      } else if (isActive) {
        refreshAll();
        Promise.all([prefetchUnified(state.symbol), prefetchHistory(state.symbol)]).then(() => refreshAll());
        if (state.view === 'match' && APP.TSMatchModule && typeof APP.TSMatchModule.onViewSwitch === 'function') {
          APP.TSMatchModule.onViewSwitch('match');
        }
      }
    },

    // 宿主切换主题时调用：用缓存数据重绘，不重新拉取
    refreshTheme() {
      if (!state.loaded || !state.active) return;
      [APP.TSCurveModule, APP.TSWRModule, APP.TSMatchModule].forEach(m => {
        if (m && typeof m.onViewSwitch === 'function') {
          try { m.onViewSwitch(state.view); } catch (e) { console.warn('[TS] 主题刷新失败', e); }
        }
      });
    },

    // 宿主同步品种（surface3d 模块改了 symbol 时）
    syncSymbol(sym) {
      if (!sym) return;
      // 不触发 AppController.syncSurface（避免循环），只改自己
      state.symbol = sym;
      refreshHeader();
      renderCurvePlaceholder();
      renderWrPlaceholder();
      if (APP.TSCurveModule && typeof APP.TSCurveModule.onSymbolChange === 'function') APP.TSCurveModule.onSymbolChange(sym);
      if (APP.TSWRModule    && typeof APP.TSWRModule.onSymbolChange    === 'function') APP.TSWRModule.onSymbolChange(sym);
      Promise.all([prefetchUnified(sym), prefetchHistory(sym)]).then(() => {
        refreshHeader();
        renderCurvePlaceholder();
        if (APP.TSCurveModule && typeof APP.TSCurveModule.onSymbolChange === 'function') APP.TSCurveModule.onSymbolChange(sym);
      });
    },

    // 宿主 init() 调用
    init() {
      bindDom();
      refreshHeader();
      switchView('curve');
      // 委派给子模块（曲线/仓单）
      if (APP.TSCurveModule && typeof APP.TSCurveModule.init === 'function') {
        try { APP.TSCurveModule.init(); } catch (e) { console.error('[TS-Core] TSCurveModule.init failed:', e); }
      }
      if (APP.TSWRModule && typeof APP.TSWRModule.init === 'function') {
        try { APP.TSWRModule.init(); } catch (e) { console.error('[TS-Core] TSWRModule.init failed:', e); }
      }
      if (APP.TSMatchModule && typeof APP.TSMatchModule.init === 'function') {
        try { APP.TSMatchModule.init(); } catch (e) { console.error('[TS-Core] TSMatchModule.init failed:', e); }
      }
      console.log('[TS-Core] init 完成 · 等待首次激活时懒加载原版数据');
    },

    // 宿主切到 termStruct 后可直接调用
    switchView,
    switchSymbol,
    nextSymbol,
    prevSymbol,
    refreshHeader,

    // 统一快照数据入口（ts-curve 消费）
    prefetchUnified,
    getUnified,
    getSnapshotDates,
    getCurveRows,
  };

  APP.TermStructModule = TermStructModule;
})(window);
