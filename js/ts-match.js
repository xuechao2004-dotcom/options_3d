/**
 * ts-match.js — 交割配对 · 存量与流量（广期所 + 郑商所）
 *
 * 功能：
 *   1. 广期所滚动交割配对（月累计配对 / 月累计已交割 / 今日配对 / 交割结算价）
 *   2. 郑商所滚动交割配对（月累计配对 / 今日配对 / 成交笔数 / 主要买卖席位）
 *   3. 两所仓单关联（当前仓单 / 今日仓单增减）
 *   4. 行点击联动切换到「仓单及交割」并同步品种
 *
 * 数据源：/api/delivery-match（options_bridge.py 聚合 GFEX / CZCE 官方数据）
 * 降级：广期所可用内置示例数据并明确标注；郑商所不可用只做诚实空状态，不伪造
 *
 * 依赖：window.QuantApp.TermStructModule
 */
(function (global) {
  'use strict';

  const APP = global.QuantApp || (global.QuantApp = {});
  const Core = APP.TermStructModule;

  /* ========== API 替换入口（后端就绪后无需改渲染层） ========== */
  const API_BASE = '/api/delivery-match';

  const EX_BADGE = { GFEX: 'GFEX', CZCE: 'CZCE' };
  const EX_NAME = { GFEX: '广期所', CZCE: '郑商所', ALL: '全部' };

  /* ========== 示例数据（仅广期所接口不可用时使用，明确标注预览） ========== */
  const MOCK_ITEMS = [
    {
      symbol: 'LC', name: '碳酸锂', contract: 'lc2612',
      monthMatched: 5675, monthDelivered: 2006, todayMatched: 1182,
      warehouseQty: 11518, warehouseUnit: '吨', warehouseChg: 2335, warehouseAsOf: '2026-12-07',
      dailyPrices: [
        { date: '12/01', fullDate: '2026-12-01', price: 84320, volume: 664 },
        { date: '12/02', fullDate: '2026-12-02', price: 87020, volume: 874 },
        { date: '12/03', fullDate: '2026-12-03', price: 87580, volume: 468 },
        { date: '12/04', fullDate: '2026-12-04', price: 85760, volume: 2487 },
        { date: '12/07', fullDate: '2026-12-07', price: 85720, volume: 1182 }
      ]
    },
    {
      symbol: 'SI', name: '工业硅', contract: 'si2612',
      monthMatched: 2258, monthDelivered: 1551, todayMatched: 0,
      warehouseQty: 3175, warehouseUnit: '吨', warehouseChg: 0, warehouseAsOf: '2026-12-07',
      dailyPrices: [
        { date: '12/01', fullDate: '2026-12-01', price: 8510, volume: 880 },
        { date: '12/02', fullDate: '2026-12-02', price: 8530, volume: 242 },
        { date: '12/03', fullDate: '2026-12-03', price: 8540, volume: 429 },
        { date: '12/04', fullDate: '2026-12-04', price: 8540, volume: 707 }
      ]
    },
    {
      symbol: 'PS', name: '多晶硅', contract: 'ps2612',
      monthMatched: 3020, monthDelivered: 2640, todayMatched: 0,
      warehouseQty: 10050, warehouseUnit: '吨', warehouseChg: 90, warehouseAsOf: '2026-12-07',
      dailyPrices: [
        { date: '12/01', fullDate: '2026-12-01', price: 33900, volume: 1450 },
        { date: '12/02', fullDate: '2026-12-02', price: 33365, volume: 1040 },
        { date: '12/03', fullDate: '2026-12-03', price: 33000, volume: 150 },
        { date: '12/04', fullDate: '2026-12-04', price: 33000, volume: 380 }
      ]
    },
    {
      symbol: 'PT', name: '铂', contract: 'pt2612',
      monthMatched: 744, monthDelivered: 729, todayMatched: 10,
      warehouseQty: 2358, warehouseUnit: '克', warehouseChg: -118, warehouseAsOf: '2026-12-07',
      dailyPrices: [
        { date: '12/01', fullDate: '2026-12-01', price: 317.9, volume: 205 },
        { date: '12/02', fullDate: '2026-12-02', price: 316.2, volume: 249 },
        { date: '12/03', fullDate: '2026-12-03', price: 326.45, volume: 275 },
        { date: '12/04', fullDate: '2026-12-04', price: 334.9, volume: 5 },
        { date: '12/07', fullDate: '2026-12-07', price: 342.5, volume: 10 }
      ]
    },
    {
      symbol: 'PD', name: '钯', contract: 'pd2612',
      monthMatched: 984, monthDelivered: 984, todayMatched: 0,
      warehouseQty: 4687, warehouseUnit: '克', warehouseChg: 46, warehouseAsOf: '2026-12-07',
      dailyPrices: [
        { date: '12/01', fullDate: '2026-12-01', price: 208.7, volume: 951 },
        { date: '12/02', fullDate: '2026-12-02', price: 210.05, volume: 33 }
      ]
    }
  ];

  /* ========== 模块状态 ========== */
  const state = {
    loaded: false,
    loading: false,
    month: currentMonth(),
    exchange: 'ALL',        // ALL | GFEX | CZCE
    hideZero: true,         // 默认隐藏本月累计配对为 0 的品种
    asOf: '',
    tradeDayOrdinal: null,
    items: [],
    isMock: false,
    mode: 'live',           // live | snapshot | mock | error
    source: '',
    warnings: [],
    partial: false,
    loadError: ''
  };

  let abortCtrl = null;
  let snapshotPromise = null;
  let fetchSeq = 0;

  /* ========== 工具 ========== */
  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, c => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
    }[c]));
  }

  function fmtInt(v) {
    if (v == null || v === '' || !isFinite(Number(v))) return '--';
    return Number(v).toLocaleString('en-US', { maximumFractionDigits: 0 });
  }

  function fmtPrice(v) {
    if (v == null || v === '' || !isFinite(Number(v))) return '--';
    const n = Number(v);
    const dp = Number.isInteger(n) ? 0 : 2;
    return n.toLocaleString('en-US', { minimumFractionDigits: dp, maximumFractionDigits: 2 });
  }

  function fmtPct(v) {
    if (v == null || !isFinite(Number(v))) return '--';
    return (Number(v) * 100).toFixed(0) + '%';
  }

  function currentMonth() {
    const d = new Date();
    return d.getFullYear() + '-' + String(d.getMonth() + 1).padStart(2, '0');
  }

  function monthOptions() {
    const out = [];
    const d = new Date();
    for (let i = 0; i < 12; i++) {
      const dt = new Date(d.getFullYear(), d.getMonth() - i, 1);
      out.push(dt.getFullYear() + '-' + String(dt.getMonth() + 1).padStart(2, '0'));
    }
    return out;
  }

  function trendInfo(prices) {
    if (!prices || !prices.length) return { cls: 'flat', text: '→ 接货价持平', pure: '接货价持平' };
    const first = prices[0];
    const last = prices[prices.length - 1];
    if (last.price > first.price) return { cls: 'pos', text: '↗ 接货价走高', pure: '接货价走高' };
    if (last.price < first.price) return { cls: 'neg', text: '↘ 接货价走低', pure: '接货价走低' };
    return { cls: 'flat', text: '→ 接货价持平', pure: '接货价持平' };
  }

  function seatNames(list, max) {
    if (!list || !list.length) return '-';
    return list.slice(0, max).map(s => s.name).join('/');
  }

  /* ========== 示例数据降级（仅广期所） ========== */
  function buildMockItems() {
    const wrMap = (Core && Core.state && Core.state.data && Core.state.data.wr && Core.state.data.wr.p) || {};
    return MOCK_ITEMS.map(src => {
      const it = JSON.parse(JSON.stringify(src));
      it.exchange = 'GFEX';
      const w = wrMap[it.symbol];
      // 仓单优先用本地 wr.js 的真实值（若有），否则保留示例值
      if (w && Array.isArray(w.w) && w.w.length) {
        it.warehouseQty = w.w[w.w.length - 1];
        it.warehouseChg = Array.isArray(w.c) ? (w.c[w.c.length - 1] || 0) : 0;
        it.warehouseAsOf = (w.d && w.d.length) ? w.d[w.d.length - 1] : null;
      }
      const prices = it.dailyPrices || [];
      prices.forEach((p, idx) => { p.isToday = idx === prices.length - 1; });
      return it;
    });
  }

  /* ========== 静态快照降级（bridge 未重启时仍展示官方接口快照） ========== */
  function loadStaticSnapshot() {
    if (global.__TS_DELIVERY_MATCH__) return Promise.resolve(global.__TS_DELIVERY_MATCH__);
    if (snapshotPromise) return snapshotPromise;
    snapshotPromise = new Promise((resolve, reject) => {
      const s = document.createElement('script');
      s.src = '/data/ts/delivery_match.js?v=' + Date.now();
      s.async = true;
      s.onload = () => resolve(global.__TS_DELIVERY_MATCH__ || null);
      s.onerror = () => reject(new Error('static snapshot not found'));
      document.head.appendChild(s);
    });
    return snapshotPromise;
  }

  function applyPayload(json, mode) {
    state.items = (json.items || []).map(it => Object.assign({}, it, {
      exchange: it.exchange || 'GFEX'
    }));
    state.asOf = json.asOfDate || '';
    state.tradeDayOrdinal = json.tradeDayOrdinal != null ? json.tradeDayOrdinal : null;
    state.mode = mode;
    state.isMock = mode === 'mock';
    state.source = json.source || '';
    state.warnings = (json.errors || []).slice();
    state.partial = !!json.partial;
    state.loadError = '';
    state.loaded = true;
    if (json.month && json.month !== state.month) {
      state.month = json.month;
      const sel = document.getElementById('tsMatchMonthSel');
      if (sel) sel.value = state.month;
    }
  }

  /* ========== 数据加载（竞态保护） ========== */
  async function loadData() {
    if (abortCtrl) abortCtrl.abort();
    abortCtrl = new AbortController();
    const seq = ++fetchSeq;
    state.loading = true;
    state.loadError = '';
    render();

    const url = API_BASE + '?month=' + encodeURIComponent(state.month) +
      '&exchange=' + encodeURIComponent(state.exchange);
    let timedOut = false;
    const timer = setTimeout(() => {
      timedOut = true;
      if (abortCtrl) abortCtrl.abort();
    }, 30000);
    try {
      const res = await fetch(url, { cache: 'no-store', signal: abortCtrl.signal });
      if (!res.ok) throw new Error('HTTP ' + res.status);
      const json = await res.json();
      if (seq !== fetchSeq) return;
      if (!json || !Array.isArray(json.items)) {
        throw new Error('交割配对接口返回格式异常');
      }
      // 兼容旧版后端 ok=false + 空 items + 无 errors 的「该月无配对」语义
      const validEmpty = json.ok === false && json.items.length === 0 &&
        (!json.errors || json.errors.length === 0);
      if (json.ok === false && !validEmpty) {
        throw new Error((json.errors && json.errors[0]) || '交割配对接口不可用');
      }
      applyPayload(json, 'live');
    } catch (err) {
      if (err && err.name === 'AbortError' && !timedOut) return;
      if (seq !== fetchSeq) return;
      const msg = err && err.message ? err.message : String(err);

      // 郑商所：不使用内置示例数据伪造，只保留诚实空状态
      if (state.exchange === 'CZCE') {
        state.items = [];
        state.asOf = '';
        state.mode = 'error';
        state.isMock = false;
        state.partial = false;
        state.source = '郑州商品交易所 · 期货交割配对表（单边口径）';
        state.warnings = [msg, '郑商所数据未接入静态快照，重启 options_bridge 后自动恢复'];
        state.loadError = msg;
        state.loaded = true;
      } else {
        // 优先使用广期所官方接口静态快照（真实数据，明确标注快照时间）
        let snapshotUsed = false;
        try {
          const snap = await loadStaticSnapshot();
          const bag = snap && snap.months ? snap.months[state.month] : null;
          if (bag && Array.isArray(bag.items) && bag.items.length) {
            applyPayload(bag, 'snapshot');
            snapshotUsed = true;
            state.partial = state.exchange === 'ALL';
            state.warnings = (bag.errors || []).concat([
              '静态快照 ' + (snap.gen || '') + '：重启 options_bridge 后自动切换实时接口'
            ]);
            if (state.partial) state.warnings.push('郑商所数据未接入静态快照');
          }
        } catch (e) { /* 无静态快照，继续降级 */ }

        if (!snapshotUsed) {
          // 最后兜底：内置广期所示例数据
          state.items = buildMockItems();
          state.asOf = '2026-12-07';
          state.tradeDayOrdinal = 5;
          state.mode = 'mock';
          state.isMock = true;
          state.partial = state.exchange === 'ALL';
          state.source = '内置示例数据（后端 /api/delivery-match 未连接）';
          state.warnings = [msg];
          if (state.partial) state.warnings.push('郑商所数据不可用：未使用示例数据伪造');
          state.loadError = msg;
          state.loaded = true;
        }
      }
    } finally {
      clearTimeout(timer);
      if (seq !== fetchSeq) return;
      state.loading = false;
      render();
      if (Core && typeof Core.refreshHeader === 'function') Core.refreshHeader();
    }
  }

  /* ========== 动态列定义 ========== */
  function columnsFor(ex) {
    if (ex === 'CZCE') {
      return [
        { key: 'name', label: '品种', cls: 'left' },
        { key: 'contract', label: '交割合约', cls: 'left' },
        { key: 'monthMatched', label: '月累计配对(手)', cls: 'num' },
        { key: 'todayMatched', label: '今日配对(手)', cls: 'num' },
        { key: 'warehouseQty', label: '当前仓单', cls: 'num' },
        { key: 'warehouseChg', label: '今日仓单增减', cls: 'num' },
        { key: 'dealCount', label: '成交笔数', cls: 'num' },
        { key: 'topSellers', label: '主要卖方', cls: 'text' },
        { key: 'topBuyers', label: '主要买方', cls: 'text' }
      ];
    }
    if (ex === 'ALL') {
      return [
        { key: 'name', label: '品种', cls: 'left' },
        { key: 'contract', label: '交割合约', cls: 'left' },
        { key: 'monthMatched', label: '月累计配对(手)', cls: 'num' },
        { key: 'todayMatched', label: '今日配对(手)', cls: 'num' },
        { key: 'warehouseQty', label: '当前仓单', cls: 'num' },
        { key: 'warehouseChg', label: '今日仓单增减', cls: 'num' },
        { key: 'feature', label: '交割特征 / 席位摘要', cls: 'text' }
      ];
    }
    // GFEX：保持原有列结构
    return [
      { key: 'name', label: '品种', cls: 'left' },
      { key: 'contract', label: '交割合约', cls: 'left' },
      { key: 'monthMatched', label: '月累计配对(手)', cls: 'num' },
      { key: 'monthDelivered', label: '月累计已交割(手)', cls: 'num' },
      { key: 'todayMatched', label: '今日配对(手)', cls: 'num' },
      { key: 'warehouseQty', label: '当前仓单', cls: 'num' },
      { key: 'warehouseChg', label: '今日仓单增减', cls: 'num' },
      { key: 'price', label: '交割结算价（按配对日）', cls: 'num' }
    ];
  }

  function buildHead(cols) {
    const thead = document.getElementById('tsMatchThead');
    if (!thead) return;
    thead.innerHTML = '';
    const tr = document.createElement('tr');
    cols.forEach(c => {
      const th = document.createElement('th');
      th.className = c.cls === 'left' ? 'ts-match-th-left'
        : c.cls === 'num' ? 'ts-match-th-num' : 'ts-match-th-text';
      if (c.key === 'price') th.classList.add('ts-match-th-price');
      if (c.key === 'feature') th.classList.add('ts-match-th-feature');
      th.textContent = c.label;
      tr.appendChild(th);
    });
    thead.appendChild(tr);
  }

  /* ========== 表格渲染 ========== */
  function renderUnsafe() {
    const tbody = document.getElementById('tsMatchTbody');
    if (!tbody) return;
    const table = tbody.closest('table');
    if (table) table.setAttribute('data-ex', state.exchange);
    const cols = columnsFor(state.exchange);
    buildHead(cols);
    tbody.innerHTML = '';
    renderMeta();
    renderCaliber();

    if (state.loading && !state.items.length) {
      tbody.appendChild(msgRow('正在拉取交割配对数据…', cols.length));
      renderSummary([]);
      renderSignals([]);
      return;
    }
    if (!state.items.length) {
      tbody.appendChild(msgRow(emptyText(), cols.length));
      renderSummary([]);
      renderSignals([]);
      return;
    }

    const visible = visibleItems().sort((a, b) =>
      (Number(b.monthMatched) || 0) - (Number(a.monthMatched) || 0) ||
      String(a.exchange || '').localeCompare(String(b.exchange || '')) ||
      String(a.contract || '').localeCompare(String(b.contract || ''))
    );
    if (!visible.length) {
      tbody.appendChild(msgRow(
        state.hideZero ? '本月暂无配对品种（无配对品种已隐藏，可在右上角关闭该开关）' : '本月暂无交割配对数据',
        cols.length
      ));
    } else {
      visible.forEach(it => tbody.appendChild(renderRow(it, state.exchange)));
    }
    renderSummary(state.items);
    renderSignals(state.items);
  }

  function render() {
    return window.QuantApp.safeMount('tsSubMatch', renderUnsafe, '期限结构 · 交割配对');
  }

  function visibleItems() {
    const list = (state.items || []).slice();
    return state.hideZero ? list.filter(it => Number(it.monthMatched) > 0) : list;
  }

  function emptyText() {
    if (state.loadError) return '交割配对数据暂不可用：' + state.loadError;
    if (state.exchange === 'CZCE') return '本月暂无郑商所交割配对数据';
    if (state.exchange === 'GFEX') return '本月暂无广期所交割配对数据';
    return '本月暂无交割配对数据';
  }

  function msgRow(text, colSpan) {
    const tr = document.createElement('tr');
    const td = document.createElement('td');
    td.colSpan = colSpan || 8;
    td.className = 'ts-match-empty';
    td.textContent = text;
    tr.appendChild(td);
    return tr;
  }

  function renderRow(it, view) {
    const tr = document.createElement('tr');
    const active = String(it.symbol) === String(Core && Core.state ? Core.state.symbol : '');
    tr.className = 'ts-match-row' + (active ? ' is-active' : '');
    tr.dataset.symbol = it.symbol;
    tr.dataset.exchange = it.exchange || 'GFEX';
    tr.title = '点击切换到「仓单及交割」并查看 ' + it.symbol;
    tr.addEventListener('click', () => {
      if (!Core) return;
      Core.switchSymbol(it.symbol);
      Core.switchView('wr');
    });

    if (view === 'CZCE') {
      tr.appendChild(nameTd(it, false));
      tr.appendChild(contractTd(it));
      tr.appendChild(numTd(fmtInt(it.monthMatched)));
      tr.appendChild(todayTd(it.todayMatched));
      tr.appendChild(warehouseTd(it));
      tr.appendChild(warehouseChgTd(it));
      tr.appendChild(dealCountTd(it.dealCount));
      tr.appendChild(seatsTd(it.topSellers, it.sellerSeatCount, it.seatBasis));
      tr.appendChild(seatsTd(it.topBuyers, it.buyerSeatCount, it.seatBasis));
      return tr;
    }

    if (view === 'ALL') {
      tr.appendChild(nameTd(it, true));
      tr.appendChild(contractTd(it));
      tr.appendChild(numTd(fmtInt(it.monthMatched)));
      tr.appendChild(todayTd(it.todayMatched));
      tr.appendChild(warehouseTd(it));
      tr.appendChild(warehouseChgTd(it));
      tr.appendChild(featureTd(it));
      return tr;
    }

    // GFEX：保持原有列结构
    tr.appendChild(nameTd(it, false));
    tr.appendChild(contractTd(it));
    tr.appendChild(numTd(fmtInt(it.monthMatched)));
    tr.appendChild(numTd(fmtInt(it.monthDelivered)));
    tr.appendChild(todayTd(it.todayMatched));
    tr.appendChild(warehouseTd(it));
    tr.appendChild(warehouseChgTd(it));
    tr.appendChild(priceTd(it));
    return tr;
  }

  function nameTd(it, showBadge) {
    const td = document.createElement('td');
    td.className = 'ts-match-td-name';
    const nameEl = document.createElement('span');
    nameEl.className = 'ts-match-name';
    nameEl.textContent = it.name || it.symbol;
    const codeEl = document.createElement('span');
    codeEl.className = 'ts-match-code';
    codeEl.textContent = it.symbol;
    td.appendChild(nameEl);
    td.appendChild(codeEl);
    if (showBadge) {
      const ex = it.exchange || 'GFEX';
      const badge = document.createElement('span');
      badge.className = 'ts-match-badge ' + (ex === 'CZCE' ? 'czce' : 'gfex');
      badge.textContent = EX_BADGE[ex] || ex;
      td.appendChild(badge);
    }
    return td;
  }

  function contractTd(it) {
    const td = document.createElement('td');
    td.className = 'ts-match-td-con';
    td.textContent = it.contract || '--';
    return td;
  }

  function numTd(text) {
    const td = document.createElement('td');
    td.className = 'ts-match-td-num';
    td.textContent = text;
    return td;
  }

  function todayTd(v) {
    const td = numTd(fmtInt(v));
    if (Number(v) > 0) {
      td.classList.add('ts-match-pos');
      td.classList.add('is-strong');
    } else {
      td.classList.add('is-zero');
    }
    return td;
  }

  function warehouseTd(it) {
    const td = document.createElement('td');
    td.className = 'ts-match-td-num';
    const q = it.warehouseQty;
    if (q == null || q === '' || !isFinite(Number(q))) {
      td.textContent = '-';
      td.classList.add('is-zero');
      td.title = '仓单数据暂缺';
      return td;
    }
    td.appendChild(document.createTextNode(fmtInt(q)));
    if (it.warehouseUnit) {
      const unit = document.createElement('span');
      unit.className = 'ts-match-unit';
      unit.textContent = ' ' + it.warehouseUnit;
      td.appendChild(unit);
    }
    if (it.warehouseAsOf) td.title = '仓单数据日：' + it.warehouseAsOf;
    return td;
  }

  function warehouseChgTd(it) {
    const chg = Number(it.warehouseChg);
    const has = it.warehouseChg != null && it.warehouseChg !== '' && isFinite(chg);
    const td = numTd(has ? (chg > 0 ? '+' : '') + fmtInt(chg) : '-');
    if (!has || chg === 0) td.classList.add('is-zero');
    else td.classList.add(chg > 0 ? 'ts-match-pos' : 'ts-match-neg');
    if (!has) td.title = '仓单增减数据暂缺';
    return td;
  }

  function dealCountTd(v) {
    const n = Number(v);
    const td = numTd(v == null || !isFinite(n) ? '-' : fmtInt(n));
    if (v == null || !isFinite(n) || n === 0) td.classList.add('is-zero');
    return td;
  }

  function seatsTd(list, seatCount, basis) {
    const td = document.createElement('td');
    td.className = 'ts-match-td-seats';
    if (!list || !list.length) {
      td.textContent = '-';
      td.classList.add('is-zero');
      return td;
    }
    const wrap = document.createElement('div');
    wrap.className = 'ts-match-seatcell';
    if (basis === 'month') {
      const tag = document.createElement('span');
      tag.className = 'ts-match-seat-basis';
      tag.textContent = '月';
      tag.title = '今日无新增配对，展示本月累计配对席位';
      wrap.appendChild(tag);
    }
    const max = 2;
    list.slice(0, max).forEach((s, i) => {
      if (i) {
        const sep = document.createElement('span');
        sep.className = 'ts-match-seat-sep';
        sep.textContent = '、';
        wrap.appendChild(sep);
      }
      const chip = document.createElement('span');
      chip.className = 'ts-match-seat';
      chip.textContent = s.name;
      chip.title = s.name + ' · ' + fmtInt(s.lots) + ' 手 · 占比 ' + fmtPct(s.share);
      wrap.appendChild(chip);
    });
    const total = Number(seatCount) || list.length;
    if (total > Math.min(max, list.length)) {
      const more = document.createElement('span');
      more.className = 'ts-match-seat-more';
      more.textContent = '等';
      more.title = '共 ' + total + ' 个席位';
      wrap.appendChild(more);
    }
    td.appendChild(wrap);
    return td;
  }

  function featureTd(it) {
    const td = document.createElement('td');
    td.className = 'ts-match-td-feature';
    const main = document.createElement('div');
    main.className = 'ts-match-feature-main';

    if ((it.exchange || 'GFEX') === 'CZCE') {
      const hasSeats = (it.topSellers && it.topSellers.length) || (it.topBuyers && it.topBuyers.length);
      const hasToday = Number(it.todayMatched) > 0;
      if (!hasSeats) {
        main.classList.add('is-zero');
        main.textContent = (hasToday ? fmtInt(it.dealCount) + '笔' : '本月') + ' · 暂无席位数据';
      } else {
        const head = hasToday ? fmtInt(it.dealCount) + '笔' : '本月';
        main.textContent = head +
          ' · 卖:' + seatNames(it.topSellers, 2) +
          ' · 买:' + seatNames(it.topBuyers, 2);
        main.title = '今日配对 ' + fmtInt(it.todayMatched) + ' 手 · 成交 ' +
          fmtInt(it.dealCount) + ' 笔 · 月累计 ' + fmtInt(it.monthMatched) + ' 手' +
          (it.seatBasis === 'month' ? ' · 席位为本月累计口径' : '');
      }
    } else {
      const prices = (it.dailyPrices || []).filter(p => p && p.price != null && isFinite(Number(p.price)));
      const trend = trendInfo(prices);
      main.classList.add(trend.cls);
      let text = trend.text;
      if (prices.length) {
        const first = prices[0];
        const last = prices[prices.length - 1];
        text += ' · ' + fmtPrice(first.price) + '→' + fmtPrice(last.price);
        main.title = '区间 ' + (first.date || '--') + ' → ' + (last.date || '--') +
          ' · 本月配对 ' + fmtInt(it.monthMatched) + ' 手';
      }
      main.textContent = text;
    }
    td.appendChild(main);
    return td;
  }

  function priceTd(it) {
    const td = document.createElement('td');
    td.className = 'ts-match-td-price';
    const all = (it.dailyPrices || []).filter(p => p && p.price != null && isFinite(Number(p.price)));
    if (!all.length) {
      td.textContent = '--';
      return td;
    }
    const shown = all.length > 5 ? all.slice(-5) : all;
    const many = shown.length >= 5;
    const wrap = document.createElement('div');
    wrap.className = 'ts-match-pricecell ' + (many ? 'is-many' : 'is-few');

    const cards = document.createElement('div');
    cards.className = 'ts-match-cards';
    if (all.length > 5) {
      const more = document.createElement('span');
      more.className = 'ts-match-more';
      more.textContent = '+' + (all.length - 5);
      more.title = '仅展示最近 5 个配对日；趋势按本月首次与最新配对价计算';
      cards.appendChild(more);
    }
    shown.forEach(p => {
      const card = document.createElement('div');
      card.className = 'ts-match-card' + (p.isToday ? ' is-today' : '');
      card.title = (p.fullDate || p.date) + ' · 交割结算价 ' + fmtPrice(p.price) +
        ' · 配对 ' + fmtInt(p.volume) + ' 手';

      const d = document.createElement('div');
      d.className = 'ts-match-card-d';
      d.textContent = p.date || '--';

      const pr = document.createElement('div');
      pr.className = 'ts-match-card-p';
      pr.textContent = fmtPrice(p.price);

      const v = document.createElement('div');
      v.className = 'ts-match-card-v';
      v.textContent = fmtInt(p.volume) + '手';

      card.appendChild(d);
      card.appendChild(pr);
      card.appendChild(v);
      cards.appendChild(card);
    });
    wrap.appendChild(cards);

    const trend = trendInfo(all);
    const trendEl = document.createElement('div');
    trendEl.className = 'ts-match-trend ' + trend.cls;
    trendEl.textContent = trend.text;
    wrap.appendChild(trendEl);

    td.appendChild(wrap);
    return td;
  }

  /* ========== 动态综述 ========== */
  function renderSummary(items) {
    const el = document.getElementById('tsMatchSummaryText');
    if (!el) return;
    const list = (items || []).filter(it => Number(it.monthMatched) > 0);
    if (!list.length) {
      el.textContent = state.loading ? '正在汇总…'
        : (state.exchange === 'CZCE' ? '本月暂无郑商所交割配对数据。' : '本月暂无交割配对数据。');
      return;
    }

    const keys = new Set(list.map(it => (it.exchange || 'GFEX') + ':' + it.symbol));
    const n = keys.size;
    const totalMatched = list.reduce((s, it) => s + (Number(it.monthMatched) || 0), 0);
    const totalToday = list.reduce((s, it) => s + (Number(it.todayMatched) || 0), 0);
    const maxIt = list.slice().sort((a, b) =>
      (Number(b.monthMatched) || 0) - (Number(a.monthMatched) || 0))[0];

    let html =
      '本月已有 <b>' + n + '</b> 个品种发生交割配对，累计 <b>' + fmtInt(totalMatched) + '</b> 手，' +
      '其中今日 <b>' + fmtInt(totalToday) + '</b> 手；' +
      '累计最大为 <b>' + esc(maxIt.name) + '</b>（<b>' + esc(maxIt.contract) + '</b>）' +
      '<b>' + fmtInt(maxIt.monthMatched) + '</b> 手。';

    if (state.exchange === 'ALL') {
      const g = list.filter(it => (it.exchange || 'GFEX') === 'GFEX');
      const c = list.filter(it => it.exchange === 'CZCE');
      const gsum = g.reduce((s, it) => s + (Number(it.monthMatched) || 0), 0);
      const csum = c.reduce((s, it) => s + (Number(it.monthMatched) || 0), 0);
      html += '（广期所 <b>' + fmtInt(gsum) + '</b> 手 · 郑商所 <b>' + fmtInt(csum) + '</b> 手）';
    }

    if (state.exchange !== 'CZCE') {
      const gItems = list.filter(it => (it.exchange || 'GFEX') === 'GFEX');
      const delVals = gItems.map(it => it.monthDelivered).filter(v => v != null && isFinite(Number(v)));
      if (delVals.length) {
        const totalDelivered = delVals.reduce((s, v) => s + Number(v), 0);
        const star = delVals.length === gItems.length ? '' : '*';
        html += ' 广期所累计已交割 <b>' + fmtInt(totalDelivered) + star + '</b> 手。';
      }
    }

    if ((maxIt.exchange || 'GFEX') === 'GFEX') {
      const prices = (maxIt.dailyPrices || []).filter(p => p && p.price != null);
      if (prices.length) {
        const first = prices[0];
        const last = prices[prices.length - 1];
        const trend = trendInfo(prices);
        html += ' 最大品种配对价 ' + esc(first.date) + ' <b>' + fmtPrice(first.price) + '</b> → ' +
          esc(last.date) + ' <b>' + fmtPrice(last.price) + '</b>（<b>' + esc(trend.pure) + '</b>）。';
      }
    }

    const hidden = (state.items || []).filter(it => !(Number(it.monthMatched) > 0)).length;
    if (hidden && state.hideZero) {
      html += '<span class="ts-match-star">已隐藏 ' + hidden + ' 个本月无配对品种</span>';
    }
    if (state.partial) {
      html += '<span class="ts-match-star">部分交易所数据暂不可用</span>';
    }
    el.innerHTML = html;
  }

  /* ========== 郑商所席位信号自动解读 ========== */
  function seatSignal(it) {
    if ((it.exchange || '') !== 'CZCE') return null;
    const today = Number(it.todayMatched) || 0;
    if (today <= 0) return null;
    const month = Number(it.monthMatched) || 0;
    const vols = (it.dailyVolumes || []).map(v => Number(v.lots) || 0);
    const maxDay = vols.length ? Math.max.apply(null, vols) : today;
    const surge = today >= 10 &&
      (today >= 100 || (month > 0 && today >= month * 0.3) || today >= maxDay);
    if (!surge) return null;

    const sTop = (it.topSellers || [])[0];
    const bTop = (it.topBuyers || [])[0];
    const sShare = sTop ? Number(sTop.share) || 0 : 0;
    const bShare = bTop ? Number(bTop.share) || 0 : 0;
    const sNames = (it.topSellers || []).map(s => s.name);
    const bNames = (it.topBuyers || []).map(b => b.name);
    const same = sNames.filter(n => bNames.indexOf(n) >= 0);
    const concentrated = sShare >= 0.6 || bShare >= 0.6;
    if (!concentrated && !same.length) return null;

    let tag = '';
    let text = '';
    let level = 'is-warn';
    if (same.length) {
      tag = '买卖同席';
      level = 'is-hot';
      text = same[0] + ' 同时出现在买卖双方头部席位，提示期现套保头寸了结或仓单对倒可能。';
    } else if (bShare >= sShare) {
      tag = '买方集中';
      text = '买方 ' + bTop.name + ' 占 ' + fmtPct(bShare) +
        '，提示产业大户集中接货或期现头寸了结。';
    } else {
      tag = '卖方集中';
      text = '卖方 ' + sTop.name + ' 占 ' + fmtPct(sShare) +
        '，提示产业卖方集中交货或套保头寸了结。';
    }

    return {
      tag: tag,
      level: level,
      title: (it.name || it.symbol) + ' ' + (it.contract || ''),
      meta: '今日配对 ' + fmtInt(today) + ' 手 · ' + fmtInt(it.dealCount) + ' 笔 · 月累计 ' + fmtInt(month) + ' 手',
      text: text,
      sub: '卖:' + seatNames(it.topSellers, 3) + ' · 买:' + seatNames(it.topBuyers, 3)
    };
  }

  function renderSignals(items) {
    const el = document.getElementById('tsMatchSeatSignals');
    if (!el) return;
    el.innerHTML = '';
    if (state.exchange === 'GFEX') {
      el.classList.add('hidden');
      return;
    }
    const signals = (items || []).map(seatSignal).filter(Boolean).slice(0, 4);
    if (!signals.length) {
      el.classList.add('hidden');
      return;
    }
    el.classList.remove('hidden');

    const title = document.createElement('div');
    title.className = 'ts-match-signals-title';
    title.textContent = '席位信号 · 郑商所';
    el.appendChild(title);

    signals.forEach(s => {
      const card = document.createElement('div');
      card.className = 'ts-match-signal ' + s.level;

      const head = document.createElement('div');
      head.className = 'ts-match-signal-head';
      const tag = document.createElement('span');
      tag.className = 'ts-match-signal-tag';
      tag.textContent = s.tag;
      const main = document.createElement('span');
      main.className = 'ts-match-signal-main';
      main.textContent = s.title + ' · ' + s.meta;
      head.appendChild(tag);
      head.appendChild(main);

      const txt = document.createElement('div');
      txt.className = 'ts-match-signal-text';
      txt.textContent = s.text;

      const sub = document.createElement('div');
      sub.className = 'ts-match-signal-sub';
      sub.textContent = s.sub;

      card.appendChild(head);
      card.appendChild(txt);
      card.appendChild(sub);
      el.appendChild(card);
    });
  }

  /* ========== 口径说明 ========== */
  function renderCaliber() {
    const el = document.getElementById('tsMatchCaliberNote');
    if (!el) return;
    const gfex = '广期所滚动交割，<b>配对 ≠ 当日出库</b>：配对日后第 2 个交易日为交收日。' +
      '本表“月累计已交割”取自交易所交割数据接口（真实出库/交收量），' +
      '与“月累计配对”之间的差额即尚未交收的在途配对。表中“存量”看仓单，“流量”看当日配对与仓单增减。';
    const czce = '郑商所实行滚动交割（交割月第 1 个交易日至最后交易日前一交易日），配对量为<b>单边口径</b>，' +
      '配对后 T+2 交收注销仓单，配对量与仓单注销存在时滞。';

    if (state.exchange === 'CZCE') {
      el.innerHTML = czce + '<br>「当前仓单 / 今日增减」取本地仓单缓存，暂无数据时显示 “-”。';
    } else if (state.exchange === 'GFEX') {
      el.innerHTML = gfex;
    } else {
      el.innerHTML = gfex + '<br>' + czce;
    }
  }

  /* ========== 头部元信息 ========== */
  function renderMeta() {
    const asOfEl = document.getElementById('tsMatchAsOf');
    if (asOfEl) {
      asOfEl.textContent = state.asOf ? '数据日 ' + state.asOf.slice(5).replace('-', '/') : '数据日 --';
      asOfEl.title = state.asOf ? '交割配对数据日期：' + state.asOf : '交割配对数据日期未知';
    }

    const modeEl = document.getElementById('tsMatchMode');
    if (modeEl) {
      const offline = state.mode !== 'live';
      modeEl.classList.toggle('hidden', !offline && !state.partial);
      if (offline) {
        modeEl.textContent = state.mode === 'snapshot' ? '静态快照 · 接口未连接'
          : state.mode === 'error' ? '接口异常' : '预览数据 · 接口未连接';
      } else if (state.partial) {
        modeEl.textContent = '部分数据 · 交易所接口异常';
      }
      modeEl.title = (state.warnings || []).join('\n');
    }

    const retryEl = document.getElementById('tsMatchRetry');
    if (retryEl) retryEl.classList.toggle('hidden', state.mode === 'live' && !state.partial);

    const monthSel = document.getElementById('tsMatchMonthSel');
    if (monthSel) {
      monthSel.disabled = state.mode !== 'live';
      monthSel.title = state.mode === 'live' ? '选择月份' : '重启 options_bridge 后可切换月份';
    }

    const exSel = document.getElementById('tsMatchExSel');
    if (exSel && exSel.value !== state.exchange) exSel.value = state.exchange;

    const srcEl = document.getElementById('tsMatchSource');
    if (srcEl) {
      const ts = state.mode === 'live'
        ? ' · ' + new Date().toLocaleTimeString('zh-CN', { hour12: false })
        : '';
      srcEl.textContent = state.source ? '数据源：' + state.source + ts : '数据源：--';
      if (state.warnings && state.warnings.length) srcEl.title = state.warnings.join('\n');
      else srcEl.title = '';
    }
  }

  /* ========== DOM 事件 ========== */
  function bindDom() {
    const monthSel = document.getElementById('tsMatchMonthSel');
    if (monthSel) {
      monthSel.innerHTML = monthOptions().map(m =>
        '<option value="' + m + '">' + m + '</option>'
      ).join('');
      monthSel.value = state.month;
      monthSel.addEventListener('change', () => {
        state.month = monthSel.value;
        state.loaded = false;
        state.items = [];
        state.loadError = '';
        state.partial = false;
        loadData();
      });
    }

    const exSel = document.getElementById('tsMatchExSel');
    if (exSel) {
      exSel.value = state.exchange;
      exSel.addEventListener('change', () => {
        state.exchange = exSel.value || 'ALL';
        state.items = [];
        state.loaded = false;
        state.loadError = '';
        state.partial = false;
        loadData();
      });
    }

    const hideZero = document.getElementById('tsMatchHideZero');
    if (hideZero) {
      hideZero.checked = state.hideZero;
      hideZero.addEventListener('change', () => {
        state.hideZero = !!hideZero.checked;
        render();
      });
    }

    const retry = document.getElementById('tsMatchRetry');
    if (retry) retry.addEventListener('click', () => loadData());
  }

  /* ========== 生命周期 ========== */
  function onViewSwitch(view) {
    if (view !== 'match') return;
    if (!state.loaded && !state.loading) {
      loadData();
    } else {
      render();
      if (Core && typeof Core.refreshHeader === 'function') Core.refreshHeader();
    }
  }

  function onSymbolChange(sym) {
    if (!state.loaded) return;
    const tbody = document.getElementById('tsMatchTbody');
    if (!tbody) return;
    tbody.querySelectorAll('tr.ts-match-row').forEach(tr => {
      tr.classList.toggle('is-active', tr.dataset.symbol === sym);
    });
  }

  function getAsOfDate() { return state.asOf || ''; }
  function getMonthLabel() { return state.month || ''; }

  function init() {
    bindDom();
    renderMeta();
    renderCaliber();
    renderSummary([]);
    renderSignals([]);
  }

  APP.TSMatchModule = {
    name: 'ts-match',
    init,
    onViewSwitch,
    onSymbolChange,
    getAsOfDate,
    getMonthLabel,
    reload: loadData
  };
})(window);
