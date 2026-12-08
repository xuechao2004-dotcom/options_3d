/* ==========================================================================
 * 投顾机会扫描 × 飞书推送（零构建模块，挂载 window.QuantApp.AdvisorModule）
 * 数据来源：本地 8765 /api/advisor/scan（聚合曲面/资金/VIX/期限结构/仓单）
 * ========================================================================== */
(window.QuantApp = window.QuantApp || {});

window.QuantApp.AdvisorModule = (() => {
  'use strict';

  const STRATEGY_COLOR = {
    neg_gamma: '#F87171',
    vrp_sell: '#34D399',
    term_extreme: '#FBBF24',
    macro_resonance: '#4BC5F4',
    watch: '#94A3B8',
  };
  const FILTER_LABEL = {
    ALL: '全部',
    neg_gamma: '负Gamma',
    vrp_sell: '高VRP',
    term_extreme: '结构极值',
    macro_resonance: '宏观共振',
    watch: '观察',
  };
  // 推送长图的极简四字策略标签（禁用 Emoji 与营销化长文案）
  const SHORT_TAG = {
    term_extreme: '结构极值',
    macro_resonance: '宏观共振',
    neg_gamma: '负Gamma',
    vrp_sell: '高VRP',
    watch: '观察',
  };
  const DIR_BADGE = {
    LONG: 'LONG',
    SHORT: 'SHORT',
    SPREAD_LONG: '正套',
    SPREAD_SHORT: '反套',
    RANGE: 'RANGE',
    SHORT_VOL: 'SELL VOL',
    LONG_VOL: 'BUY VOL',
  };
  const DIR_COLOR = {
    LONG: '#3FB950',
    SHORT: '#F85149',
    SPREAD_LONG: '#58A6FF',
    SPREAD_SHORT: '#D29922',
    RANGE: '#8B949E',
    SHORT_VOL: '#8B949E',
    LONG_VOL: '#8B949E',
  };
  const STRATEGY_KEY_BY_CN = {
    宏观共振: 'macro_resonance',
    结构极值: 'term_extreme',
    负Gamma: 'neg_gamma',
    高VRP: 'vrp_sell',
  };
  const BATCH_LABEL = {
    '2045_night': { tag: '[夜]', label: '20:45 夜盘档', cls: 'adv-rev-batch-night' },
    '0845_day': { tag: '[早]', label: '08:45 早盘档', cls: 'adv-rev-batch-day' },
  };

  const state = {
    inited: false,
    active: false,
    loading: false,
    pushing: false,
    data: null,
    filter: 'ALL',
    selected: new Set(),
    config: null,
    cfgTimes: [],
    params: null,
    paramsDefaults: null,
    logs: [],
    lastError: null,
    clockTimer: null,
    // 盘后复盘
    view: 'scan',
    reviewData: null,
    reviewDate: '',
    reviewDates: [],
    reviewLoading: false,
    reviewRunning: false,
    reviewPushing: false,
    reviewSeq: 0,
    seenRuns: new Set(),
    statusTimer: null,
    // 与「资金流向热力」同源的保证金率快照（/api/flow/eod 的 marginRateWeighted）
    marginRates: null,
    marginRatesAt: 0,
    marginRatesAsOf: '',
    marginRatesLoading: false,
    marginRatesError: false,
  };

  const $ = (id) => document.getElementById(id);

  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  // 后端文案可能携带 Emoji（策略标签/触发原因），投顾界面统一净化
  function stripEmoji(text) {
    return String(text === undefined || text === null ? '' : text)
      .replace(/[\u{1F300}-\u{1FAFF}\u{2600}-\u{27BF}\u{FE0F}\u{200D}\u{E0020}-\u{E007F}]/gu, '')
      .replace(/\s{2,}/g, ' ')
      .trim();
  }

  function optBase() {
    try {
      const cfg = window.QuantApp.AppController.getConfig();
      return String(cfg.optBase || 'http://127.0.0.1:8765').replace(/\/+$/, '');
    } catch (e) {
      return 'http://127.0.0.1:8765';
    }
  }

  function isNum(v) {
    return typeof v === 'number' && isFinite(v);
  }

  function fmtPx(v) {
    if (!isNum(v)) return '--';
    return Number(v).toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  }

  function fmtPct(v, digits = 2, signed = true) {
    if (!isNum(v)) return '--';
    const n = Number(v);
    return `${signed && n > 0 ? '+' : ''}${n.toFixed(digits)}%`;
  }

  function fmtYi(v) {
    if (!isNum(v)) return '--';
    return `${v > 0 ? '+' : ''}${Number(v).toFixed(2)}亿`;
  }

  function fmtNum(v, digits = 0) {
    if (!isNum(v)) return '--';
    return Number(v).toLocaleString('zh-CN', {
      minimumFractionDigits: digits,
      maximumFractionDigits: digits,
    });
  }

  // 一手人民币金额：千分位 + 2 位小数，正数显式 + 号
  function fmtMoney(v, digits = 2, signed = true) {
    if (!isNum(v)) return '--';
    const n = Number(v);
    const sign = signed && n > 0 ? '+' : '';
    return `${sign}${n.toLocaleString('zh-CN', {
      minimumFractionDigits: digits,
      maximumFractionDigits: digits,
    })}`;
  }

  // KPI 紧凑金额（万 / 亿）
  function fmtMoneyShort(v, signed = true) {
    if (!isNum(v)) return '--';
    const n = Number(v);
    const a = Math.abs(n);
    const sign = signed ? (n > 0 ? '+' : (n < 0 ? '-' : '')) : (n < 0 ? '-' : '');
    if (a >= 1e8) return `${sign}${(a / 1e8).toFixed(2)}亿`;
    if (a >= 1e4) return `${sign}${(a / 1e4).toFixed(2)}万`;
    return `${sign}${a.toFixed(0)}`;
  }

  function shortTime(v) {
    if (!v) return '--';
    const s = String(v);
    if (/^\d{8}$/.test(s)) return `${s.slice(0, 4)}-${s.slice(4, 6)}-${s.slice(6)}`;
    return s.length > 16 ? s.slice(0, 16) : s;
  }

  function nowClock() {
    return new Date().toLocaleTimeString('zh-CN', { hour12: false });
  }

  function tickClock() {
    const node = $('advStatusClock');
    if (node) node.textContent = nowClock();
  }

  /* ------------------------------------------------------------------
   * 初始化 / 启停
   * ------------------------------------------------------------------ */
  function init() {
    if (state.inited) return;
    state.inited = true;

    if ($('advScanBtn')) $('advScanBtn').addEventListener('click', () => fetchScan(true));
    if ($('advExportPng')) $('advExportPng').addEventListener('click', exportPng);
    if ($('advCopyWechat')) $('advCopyWechat').addEventListener('click', copyWechat);
    if ($('advPushBtn')) $('advPushBtn').addEventListener('click', pushNow);
    if ($('advFeishuConfigBtn')) $('advFeishuConfigBtn').addEventListener('click', openConfig);
    if ($('advParamsBtn')) $('advParamsBtn').addEventListener('click', openParams);
    if ($('advClearLog')) $('advClearLog').addEventListener('click', () => {
      state.logs = [];
      renderLogs();
    });

    document.querySelectorAll('#advFilterChips [data-adv-filter]').forEach((btn) => {
      btn.addEventListener('click', () => {
        state.filter = btn.dataset.advFilter || 'ALL';
        document.querySelectorAll('#advFilterChips [data-adv-filter]').forEach((b) => {
          b.dataset.active = (b.dataset.advFilter === state.filter) ? '1' : '0';
        });
        renderCards();
      });
    });

    // 顶部视图切换：实时扫描 / 盘后复盘
    document.querySelectorAll('#advViewTabs [data-adv-view]').forEach((btn) => {
      btn.addEventListener('click', () => showView(btn.dataset.advView || 'scan'));
    });
    const reviewDateInput = $('advReviewDate');
    if (reviewDateInput) {
      reviewDateInput.value = reviewDateInput.value || todayInputDate();
      reviewDateInput.addEventListener('change', () => loadReview(reviewDateInput.value));
    }
    if ($('advReviewPrevDate')) $('advReviewPrevDate').addEventListener('click', () => stepReviewDate(1));
    if ($('advReviewNextDate')) $('advReviewNextDate').addEventListener('click', () => stepReviewDate(-1));
    if ($('advReviewToday')) $('advReviewToday').addEventListener('click', () => {
      if (reviewDateInput) reviewDateInput.value = todayInputDate();
      loadReview(todayInputDate());
    });
    if ($('advReviewRunBtn')) $('advReviewRunBtn').addEventListener('click', runReviewManual);
    if ($('advReviewPushBtn')) $('advReviewPushBtn').addEventListener('click', pushReviewManual);

    bindConfigModal();
    bindParamsModal();
    renderLogs();
    tickClock();
    state.clockTimer = setInterval(tickClock, 1000);
    state.statusTimer = setInterval(() => {
      if (state.active) loadStatus();
    }, 60000);
  }

  function setActive(active) {
    state.active = !!active;
    if (!active) return;
    if (state.view === 'review') {
      if (!state.reviewData && !state.reviewLoading) loadReview(state.reviewDate || null);
    } else if (!state.data && !state.loading) {
      renderReport();
      fetchScan(false);
    }
    ensureMarginRates(false);
    loadStatus();
  }

  /* ------------------------------------------------------------------
   * 视图切换：实时扫描 / 盘后复盘
   * ------------------------------------------------------------------ */
  function showView(view, forceReload) {
    const next = view === 'review' ? 'review' : 'scan';
    state.view = next;
    document.querySelectorAll('#advViewTabs [data-adv-view]').forEach((btn) => {
      btn.dataset.active = btn.dataset.advView === next ? '1' : '0';
    });
    const scan = $('advScanView');
    const review = $('advReviewView');
    if (scan) {
      scan.classList.toggle('hidden', next !== 'scan');
      scan.classList.toggle('flex', next === 'scan');
    }
    if (review) {
      review.classList.toggle('hidden', next !== 'review');
      review.classList.toggle('flex', next === 'review');
    }
    const hint = $('advViewHint');
    if (hint) {
      hint.textContent = next === 'review'
        ? '历史留档 × 收盘验证 × 飞书复盘长图'
        : '08:45 / 20:45 自动留档 · 15:10 收盘验证并推送飞书';
    }
    if (next === 'review' && (forceReload || !state.reviewData)) {
      loadReview(state.reviewDate || null);
    }
    if (next === 'scan') renderReport();
  }

  function setHeaderStatus(kind, text) {
    const dot = $('advStatusDot');
    const txt = $('advStatusText');
    if (txt) txt.textContent = text;
    if (!dot) return;
    dot.className = 'w-2 h-2 rounded-full shrink-0 ' + (
      kind === 'loading' ? 'bg-amber-400 animate-pulse' :
      kind === 'ok' ? 'bg-emerald-400' :
      kind === 'error' ? 'bg-rose-500' : 'bg-slate-400'
    );
  }

  /* ------------------------------------------------------------------
   * 扫描
   * ------------------------------------------------------------------ */
  async function fetchScan(force) {
    if (state.loading) return;
    state.loading = true;
    state.lastError = null;
    setHeaderStatus('loading', force ? '重新扫描中...' : '扫描中...');
    const btn = $('advScanBtn');
    if (btn) btn.disabled = true;
    if (!state.data) renderLoading();

    try {
      const url = `${optBase()}/api/advisor/scan?force=${force ? 'true' : 'false'}`;
      const res = await fetch(url, { cache: 'no-store' });
      const data = await res.json();
      if (!res.ok || data.ok === false) throw new Error(data.error || data.detail || `HTTP ${res.status}`);
      state.data = data;
      ensureSelection();
      renderAll();
      setHeaderStatus('ok', `扫描完成 · ${data.stats && data.stats.qualified || 0} 个合格`);
      addLog('ok', `扫描完成：${data.stats ? data.stats.scanned : 0} 个品种，${data.stats ? data.stats.qualified : 0} 个合格，耗时 ${data.elapsedMs || 0}ms`);
    } catch (e) {
      state.lastError = String(e.message || e);
      setHeaderStatus('error', '扫描失败');
      renderError(state.lastError);
      addLog('err', `扫描失败：${state.lastError}`);
    } finally {
      state.loading = false;
      if (btn) btn.disabled = false;
    }
  }

  function ensureSelection() {
    const list = (state.data && state.data.opportunities) || [];
    const valid = new Set(list.map((o) => o.symbol));
    const kept = [...state.selected].filter((s) => valid.has(s));
    state.selected = new Set(kept);
    if (!state.selected.size) {
      const qualified = list.filter((o) => o.qualified);
      const picks = (qualified.length >= 3 ? qualified : list).slice(0, 5);
      picks.forEach((o) => state.selected.add(o.symbol));
    }
  }

  function renderAllUnsafe() {
    renderCards();
    renderMeta();
    renderReport();
    updateSelectedStat();
  }

  function renderAll() {
    return window.QuantApp.safeMount('viewAdvisor', renderAllUnsafe, '投顾机会扫描');
  }

  function renderMeta() {
    const d = state.data;
    if (!d) return;
    const stats = d.stats || {};
    if ($('advScanMeta')) $('advScanMeta').textContent = `生成 ${shortTime(d.generatedAt)}${d.cached ? ' · 缓存' : ''} · 耗时 ${d.elapsedMs || 0}ms${d.paramsVersion ? ` · 参数v${d.paramsVersion}` : ''}`;
    const qstat = stats.quality || {};
    if ($('advQualifiedBadge')) {
      $('advQualifiedBadge').textContent = `${stats.qualified || 0} 个合格机会`
        + (qstat.lowConfidence ? ` · 低置信 ${qstat.lowConfidence}` : '');
      $('advQualifiedBadge').title = `数据完备度门禁 · IV样本<20日 ${qstat.ivRankShort || 0} · RMSE不可用 ${qstat.rmseUnavailable || 0} · EOD缺失 ${qstat.eodMissing || 0}`;
    }
    const cov = $('advCoverageBadge');
    if (cov) {
      cov.classList.remove('hidden');
      cov.textContent = `曲面覆盖 ${stats.surfaceCoverage || '--'}`;
    }
    const fresh = d.dataFreshness || {};
    const bits = [
      `曲面 ${fresh.surfaceLatest || '--'}`,
      `资金 ${shortTime(fresh.flow)}`,
      `VIX ${shortTime(fresh.vix)}`,
      `期限 ${fresh.termStruct || '--'}`,
    ];
    let note = `数据：${bits.join(' · ')}`;
    if (d.flowMeta && d.flowMeta.note) note += `；${d.flowMeta.note}`;
    if (!d.macro || d.macro.ok === false) note += '；8767 宏观未连接，宏观共振规则已暂停';
    const node = $('advDataNote');
    if (node) node.textContent = note;
  }

  function renderLoading() {
    const list = $('advCardList');
    if (!list) return;
    list.innerHTML = '';
    const box = el('div', 'h-full min-h-[220px] flex flex-col items-center justify-center gap-2');
    box.append(el('div', 'w-6 h-6 rounded-full border-2 border-t-transparent animate-spin', ''));
    box.lastChild.style.borderColor = 'var(--accent)';
    box.lastChild.style.borderTopColor = 'transparent';
    const txt = el('div', 'text-[11px]', '正在聚合曲面 / 资金 / VIX / 期限结构因子...');
    txt.style.color = 'var(--text-muted)';
    box.append(txt);
    list.append(box);
  }

  function renderError(msg) {
    const list = $('advCardList');
    if (!list) return;
    list.innerHTML = '';
    const box = el('div', 'h-full min-h-[220px] flex flex-col items-center justify-center gap-2 text-center px-6');
    const title = el('div', 'text-[12px] font-bold', '扫描失败');
    title.style.color = 'var(--down)';
    const body = el('div', 'text-[10.5px] leading-relaxed', msg || '未知错误');
    body.style.color = 'var(--text-muted)';
    const retry = el('button', 'h-[28px] px-3 rounded-lg text-[10.5px] font-semibold cursor-pointer', '重新扫描');
    retry.style.background = 'var(--bg-accent)';
    retry.style.color = 'var(--accent-text)';
    retry.addEventListener('click', () => fetchScan(true));
    box.append(title, body, retry);
    list.append(box);
  }

  /* ------------------------------------------------------------------
   * 卡片流
   * ------------------------------------------------------------------ */
  function renderCards() {
    const list = $('advCardList');
    if (!list) return;
    if (!state.data) {
      if (!state.loading) renderLoading();
      return;
    }
    list.innerHTML = '';

    const all = state.data.opportunities || [];
    const counts = { ALL: all.length, watch: all.filter((o) => !o.qualified).length };
    all.forEach((o) => { if (o.qualified) counts[o.strategy] = (counts[o.strategy] || 0) + 1; });
    document.querySelectorAll('#advFilterChips [data-adv-filter]').forEach((btn) => {
      const key = btn.dataset.advFilter;
      btn.textContent = `${FILTER_LABEL[key] || key} ${counts[key] || 0}`;
    });

    let items;
    if (state.filter === 'ALL') items = all;
    else if (state.filter === 'watch') items = all.filter((o) => !o.qualified);
    else items = all.filter((o) => o.strategy === state.filter && o.qualified);
    if (!items.length) {
      const empty = el('div', 'h-full min-h-[200px] flex items-center justify-center text-[11px]', '当前筛选下暂无机会');
      empty.style.color = 'var(--text-muted)';
      list.append(empty);
      return;
    }

    const frag = document.createDocumentFragment();
    items.forEach((o) => frag.append(buildCard(o)));
    list.append(frag);
  }

  function buildCard(o) {
    const color = STRATEGY_COLOR[o.strategy] || STRATEGY_COLOR.watch;
    const quality = o.quality || {};
    const card = el('div', 'adv-card p-2.5');
    card.dataset.symbol = o.symbol;
    card.dataset.qualified = o.qualified ? '1' : '0';

    const row = el('div', 'flex items-start gap-2');
    const cb = document.createElement('input');
    cb.type = 'checkbox';
    cb.className = 'mt-0.5 w-3.5 h-3.5 shrink-0';
    cb.checked = state.selected.has(o.symbol);
    cb.title = '勾选纳入飞书报告 / 客户长图';
    cb.addEventListener('change', () => {
      if (cb.checked) state.selected.add(o.symbol);
      else state.selected.delete(o.symbol);
      updateSelectedStat();
      renderReport();
    });
    row.append(cb);

    const main = el('div', 'flex-1 min-w-0');

    // 标题行
    const head = el('div', 'flex items-center gap-1.5 flex-wrap');
    const sym = el('span', 'font-mono font-bold text-[12.5px]', o.symbol);
    sym.style.color = 'var(--accent)';
    const name = el('span', 'text-[12px] font-semibold', o.name || '');
    name.style.color = 'var(--text-primary)';
    head.append(sym, name);
    head.append(metaBadge(o.exchange || '--'));
    head.append(metaBadge(o.sector || '--'));

    const scoreWrap = el('span', 'ml-auto flex items-baseline gap-0.5 shrink-0');
    const score = el('span', 'text-[19px] leading-none font-bold font-mono tabular-nums', Number(o.score || 0).toFixed(1));
    score.style.color = color;
    const scoreMax = el('span', 'text-[9px]', '/100');
    scoreMax.style.color = 'var(--text-muted)';
    scoreWrap.append(score, scoreMax);
    head.append(scoreWrap);
    main.append(head);

    // 策略行
    const tagRow = el('div', 'flex items-center gap-1.5 flex-wrap mt-1');
    const tag = el('span', 'adv-strategy');
    tag.dataset.strategy = o.strategy || 'watch';
    tag.textContent = stripEmoji(o.strategyLabel) || '观察';
    tagRow.append(tag);
    const qual = el('span', 'adv-status-pill', o.qualified ? '共振成立' : '观察');
    qual.style.color = o.qualified ? color : 'var(--text-muted)';
    tagRow.append(qual);
    if (quality.lowConfidence) {
      const qb = el('span', 'text-[9px] px-1.5 py-0.5 rounded font-semibold', quality.label || '低置信');
      qb.style.background = 'rgba(245,158,11,0.14)';
      qb.style.border = '1px solid rgba(245,158,11,0.40)';
      qb.style.color = 'var(--warn-text)';
      qb.title = (quality.reasons || []).join(' · ')
        + `\nIV样本 ${quality.ivRankDays == null ? '--' : quality.ivRankDays}日`
        + ` · SVI RMSE ${quality.surfaceRmseBp == null ? '--' : quality.surfaceRmseBp + 'bp'}`
        + ` · EOD ${quality.eodSynced === true ? '已同步' : (quality.eodSynced === false ? '缺失' : '--')}`;
      tagRow.append(qb);
    }
    (o.reasons || []).slice(0, 3).forEach((r) => {
      const chipText = stripEmoji(r);
      if (!chipText) return;
      const chip = el('span', 'text-[9px] px-1.5 py-0.5 rounded', chipText);
      chip.style.color = 'var(--text-secondary)';
      chip.style.background = 'var(--bg-soft)';
      chip.style.border = '1px solid var(--border-subtle)';
      tagRow.append(chip);
    });    main.append(tagRow);

    // 指标网格
    const grid = el('div', 'grid grid-cols-2 sm:grid-cols-4 gap-1.5 mt-2');
    grid.append(kv('现价', fmtPx(o.price), fmtPct(o.chgPct), o.chgPct == null ? 'var(--text-primary)' : (o.chgPct >= 0 ? 'var(--down)' : 'var(--up)')));
    const zoneTxt = o.zeroGamma == null ? '无交叉' : (o.gammaZone === 'negative' ? '下方 · 负Γ' : (o.gammaZone === 'positive' ? '上方 · 正Γ' : '--'));
    grid.append(kv('零Gamma', fmtPx(o.zeroGamma), zoneTxt, o.gammaZone === 'negative' ? STRATEGY_COLOR.neg_gamma : 'var(--text-secondary)'));
    grid.append(kv('Put Wall', fmtPx(o.putWall), '最大Put OI', 'var(--text-primary)'));
    grid.append(kv('Call Wall', fmtPx(o.callWall), '最大Call OI', 'var(--text-primary)'));
    main.append(grid);

    const grid2 = el('div', 'grid grid-cols-2 sm:grid-cols-4 gap-1.5 mt-1.5');
    const vrpCol = o.vrp == null ? 'var(--text-primary)' : (o.vrp > 0.005 ? 'var(--down)' : (o.vrp < -0.005 ? '#4BC5F4' : 'var(--warn-text)'));
    grid2.append(kv('VRP', o.vrp == null ? '--' : fmtPct(o.vrp * 100), o.atmIv == null ? 'ATM IV --' : `IV ${fmtPct(o.atmIv * 100, 1, false)} / HV ${fmtPct((o.hv20 || 0) * 100, 1, false)}`, vrpCol));
    const rrTxt = o.rr25 == null ? '--' : fmtPct(o.rr25 * 100);
    const rrSub = o.rr25Chg == null ? '25D 偏度' : `较前值 ${o.rr25Chg >= 0 ? '+' : ''}${(o.rr25Chg * 100).toFixed(2)}pct`;
    grid2.append(kv('25D RR', rrTxt, rrSub, o.rr25 == null ? 'var(--text-primary)' : (o.rr25 >= 0 ? 'var(--down)' : 'var(--up)')));
    grid2.append(kv('资金净流', fmtYi(o.flowYi), o.flowRank ? `排名 ${o.flowRank}` : '8766 不可用', o.flowYi == null ? 'var(--text-primary)' : (o.flowYi >= 0 ? 'var(--down)' : 'var(--up)')));
    if (o.term && o.term.pct != null) {
      grid2.append(kv('期限分位', `${o.term.pct}%`, `${o.term.near || '--'}−${o.term.far || '--'}${o.warehouse && o.warehouse.z != null ? ` · 仓单z ${o.warehouse.z}` : ''}`, (o.term.pct < 10 || o.term.pct > 90) ? STRATEGY_COLOR.term_extreme : 'var(--text-primary)'));
    } else {
      grid2.append(kv('期限分位', '--', '数据暂缺', 'var(--text-primary)'));
    }
    main.append(grid2);

    // 交易计划（期货跨期 / 单边 GEX / 区间收租）
    const plan = o.tradePlan || null;
    if (plan && (plan.family || plan.planType)) {
      const planStatusMap = {
        ready: '计划成立',
        watch: '盈亏比不足',
        insufficient: '数据不足',
        illiquid: '流动性不足',
        invalid: '方向不成立',
        range: '区间规则',
      };
      const planColor = plan.status === 'ready' ? 'var(--up)'
        : (plan.status === 'range' ? 'var(--accent)'
          : (plan.status === 'watch' ? 'var(--warn-text)' : 'var(--down)'));
      const box = el('div', 'mt-2 rounded-lg px-2 py-1.5 text-[10px] leading-relaxed');
      box.style.background = 'var(--bg-soft)';
      box.style.border = '1px solid var(--border-subtle)';
      const ph = el('div', 'flex items-center gap-1.5 flex-wrap font-bold');
      const phLabel = el('span', '', `交易计划 · ${stripEmoji(plan.familyLabel || o.familyLabel || '')}`);
      phLabel.style.color = planColor;
      ph.append(phLabel);
      const phStatus = el('span', '', planStatusMap[plan.status] || plan.status || '--');
      phStatus.style.color = planColor;
      ph.append(phStatus);
      if (plan.rr != null) {
        const phRr = el('span', 'ml-auto font-mono', `R:R ${Number(plan.rr).toFixed(2)}`);
        phRr.style.color = planColor;
        ph.append(phRr);
      }
      box.append(ph);

      const legs = Array.isArray(plan.legs) ? plan.legs : [];
      if (legs.length) {
        const sideCn = (s) => ({ long: '多', short: '空', range: '区间' }[s] || '');
        const legsTxt = legs.map((l) => `${sideCn(l.side)} ${l.code || ''}`.trim()).join(' / ');
        const row = el('div', 'mt-1 font-mono');
        row.style.color = 'var(--text-primary)';
        row.textContent = `合约：${legsTxt}`;
        box.append(row);
      }

      const entry = plan.entry || {};
      const zone = Array.isArray(entry.zone) ? entry.zone : [null, null];
      const target = plan.target || {};
      const stop = plan.stop || {};
      const isSpread = plan.family === 'futures_spread';
      const isRange = plan.family === 'option_range';
      const entryTxt = isSpread
        ? `开仓价差 ${fmtPx(entry.ref)}（${fmtPx(zone[0])}~${fmtPx(zone[1])}）`
        : (isRange ? `区间 ${fmtPx(zone[0])}~${fmtPx(zone[1])}` : `进场 ${fmtPx(zone[0])}~${fmtPx(zone[1])}`);
      const targetTxt = target.value == null ? '--' : fmtPx(target.value);
      const stopTxt = stop.value == null ? '--' : fmtPx(stop.value);
      const row2 = el('div', 'mt-1 font-mono');
      row2.style.color = 'var(--text-primary)';
      row2.textContent = isRange
        ? `${entryTxt}（突破区间则规则失效）`
        : `${entryTxt} ｜ 止盈 ${targetTxt} ｜ 止损 ${stopTxt}`;
      box.append(row2);

      const basis = [];
      if (entry.basis) basis.push(`进场：${entry.basis}`);
      if (target.basis) basis.push(`止盈：${target.basis}`);
      if (stop.basis) basis.push(`止损：${stop.basis}`);
      if (basis.length) {
        const row3 = el('div', 'mt-0.5 text-[9px]');
        row3.style.color = 'var(--text-muted)';
        row3.textContent = basis.join(' ｜ ');
        box.append(row3);
      }
      if (plan.optionExpression && plan.optionExpression.code) {
        const oe = el('div', 'mt-1 font-mono text-[9.5px]');
        oe.style.color = 'var(--accent)';
        oe.textContent = `期权表达：${plan.optionExpression.code}（Δ ${plan.optionExpression.delta}，仅代码参考）`;
        box.append(oe);
      }
      const warns = Array.isArray(plan.warnings) ? plan.warnings.slice(0, 3) : [];
      if (warns.length) {
        const w = el('div', 'mt-1 text-[9px]');
        w.style.color = 'var(--warn-text)';
        w.textContent = `风险：${warns.map(stripEmoji).filter(Boolean).join('；')}`;
        box.append(w);
      }
      main.append(box);
    }

    // 核心逻辑
    const logic = el('div', 'mt-2 rounded-lg px-2 py-1.5 text-[10.5px] leading-relaxed');
    logic.style.background = 'var(--bg-soft)';
    logic.style.border = '1px solid var(--border-subtle)';
    logic.style.color = 'var(--text-secondary)';
    const logicLabel = el('span', 'font-bold mr-1', '核心逻辑');
    logicLabel.style.color = color;
    logic.append(logicLabel, document.createTextNode(stripEmoji(o.logic) || '暂无摘要'));
    main.append(logic);

    const dir = el('div', 'mt-1 text-[10px] leading-relaxed');
    dir.style.color = 'var(--text-secondary)';
    const dirLabel = el('span', 'font-bold', '方向参考：');
    dirLabel.style.color = color;
    dir.append(dirLabel, document.createTextNode(stripEmoji(o.direction) || '等待信号确认'));
    main.append(dir);

    // 底部操作
    const foot = el('div', 'mt-1.5 flex items-center gap-2 flex-wrap');
    const jump = el('button', 'h-[24px] px-2 rounded text-[9.5px] font-semibold cursor-pointer shrink-0', '跳转曲面核验');
    jump.style.background = 'var(--bg-soft)';
    jump.style.border = '1px solid var(--border-strong)';
    jump.style.color = 'var(--accent)';
    jump.addEventListener('click', () => {
      if (window.QuantApp.AppController && window.QuantApp.AppController.jumpToSurfaceSymbol) {
        window.QuantApp.AppController.jumpToSurfaceSymbol(o.symbol);
      }
    });
    foot.append(jump);
    const asOf = o.dataAsOf || {};
    const meta = el('span', 'text-[8.5px] font-mono truncate', `曲面 ${asOf.surface || '--'} · 仓单 ${asOf.warehouse || '--'} · 期限 ${asOf.term || '--'}`);
    meta.style.color = 'var(--text-muted)';
    foot.append(meta);
    const qmeta = el('span', 'text-[8.5px] font-mono shrink-0',
      `IV样本 ${quality.ivRankDays == null ? '--' : quality.ivRankDays}日`
      + ` · RMSE ${quality.surfaceRmseBp == null ? '--' : quality.surfaceRmseBp + 'bp'}`
      + ` · EOD ${quality.eodSynced === true ? '已同步' : (quality.eodSynced === false ? '缺失' : '--')}`);
    qmeta.style.color = quality.lowConfidence ? 'var(--warn-text)' : 'var(--text-muted)';
    qmeta.title = (quality.reasons || []).join(' · ') || '数据完备度正常';
    foot.append(qmeta);
    main.append(foot);

    row.append(main);
    card.append(row);
    return card;
  }

  function metaBadge(text) {
    const b = el('span', 'px-1 py-0.5 rounded text-[8.5px] font-mono shrink-0', text);
    b.style.color = 'var(--text-secondary)';
    b.style.background = 'var(--bg-soft)';
    b.style.border = '1px solid var(--border-subtle)';
    return b;
  }

  function kv(label, value, sub, color) {
    const box = el('div', 'adv-kv');
    box.append(el('div', 'k', label));
    const v = el('div', 'v', value);
    if (color) v.style.color = color;
    box.append(v);
    if (sub !== undefined && sub !== null && sub !== '') {
      const s = el('div', 'text-[8.5px] truncate', sub);
      s.style.color = 'var(--text-muted)';
      box.append(s);
    }
    return box;
  }

  function updateSelectedStat() {
    const node = $('advSelectedStat');
    if (!node) return;
    const total = ((state.data && state.data.opportunities) || []).length;
    node.textContent = `已选 ${state.selected.size} / ${total}`;
    const meta = $('advReportMeta');
    if (meta && state.data) {
      const selected = state.selected.size;
      const shown = Math.min(REPORT_MAX, selected || 5);
      meta.textContent = selected
        ? `已选 ${selected} 个品种 · 长图展示 ${shown} 个${selected > REPORT_MAX ? `（最多 ${REPORT_MAX} 个）` : ''}`
        : `未勾选品种，默认展示 Top ${shown}`;
    }
  }

  /* ------------------------------------------------------------------
   * 9:16 指令单长图（Canvas 1080×1920）
   * 机构终端风格：无 Emoji / 无渐变 / 无策略解释长文，仅保留
   * 品种与合约、极简策略标签、交易计划（方向/入场/止盈/止损）、综合评分。
   * ------------------------------------------------------------------ */
  const REPORT_FONT = '"Microsoft YaHei", "PingFang SC", "Inter", "Noto Sans SC", sans-serif';
  const REPORT_MONO = '"JetBrains Mono", "Consolas", "SF Mono", "Roboto Mono", monospace';
  const REPORT = {
    bg: '#0B0E12',
    rowAlt: 'rgba(255,255,255,0.018)',
    line: 'rgba(230,237,243,0.10)',
    lineStrong: 'rgba(230,237,243,0.22)',
    text: '#E6EDF3',
    muted: '#8B949E',
    dim: '#6E7681',
    accent: '#D6A84B',
  };
  const REPORT_MAX = 8;

  function reportItems() {
    const all = (state.data && state.data.opportunities) || [];
    let items = all.filter((o) => state.selected.has(o.symbol));
    if (!items.length) items = all.slice(0, 5);
    return items.slice(0, REPORT_MAX);
  }

  function renderReportUnsafe() {
    const canvas = $('advReportCanvas');
    if (!canvas) return;
    const ctx = canvas.getContext('2d');
    const W = canvas.width, H = canvas.height;
    ctx.fillStyle = REPORT.bg;
    ctx.fillRect(0, 0, W, H);

    const data = state.data;
    const dt = data && data.generatedAt ? String(data.generatedAt) : new Date().toLocaleString('zh-CN', { hour12: false });
    const items = reportItems();
    const X = 56, RIGHT = 1024;

    // 顶部：终端标识 + 生成时间
    ctx.textAlign = 'left';
    ctx.fillStyle = REPORT.muted;
    ctx.font = `600 16px ${REPORT_MONO}`;
    ctx.fillText('QUANT v6 / ADVISOR DESK', X, 56);
    ctx.textAlign = 'right';
    ctx.fillText(dt, RIGHT, 56);

    // 标题（指令单，无营销副标题）
    ctx.textAlign = 'left';
    ctx.fillStyle = REPORT.text;
    ctx.font = `700 44px ${REPORT_FONT}`;
    ctx.fillText('商品期权 · 投顾机会扫描', X, 112);
    ctx.textAlign = 'right';
    ctx.fillStyle = REPORT.muted;
    ctx.font = `500 17px ${REPORT_MONO}`;
    ctx.fillText(`${items.length} POSITIONS · 1 LOT · CNY`, RIGHT, 110);

    // 细线：单一强调色短线 + 1px 分割线
    ctx.fillStyle = REPORT.accent;
    ctx.fillRect(X, 132, 64, 2);
    ctx.fillStyle = REPORT.line;
    ctx.fillRect(X + 72, 133, RIGHT - X - 72, 1);

    const cols = { sym: X, tag: 310, dir: 416, entry: 616, target: 752, stop: 888, score: RIGHT };
    const headY = 168;
    drawReportHead(ctx, cols, headY);

    if (!items.length) {
      ctx.fillStyle = REPORT.muted;
      ctx.font = `500 26px ${REPORT_FONT}`;
      ctx.textAlign = 'center';
      ctx.fillText('暂无扫描数据，请先执行扫描', W / 2, 900);
    } else {
      const rowTop = headY + 34;
      const footerY = 1786;
      const rowH = Math.min(206, Math.max(150, (footerY - rowTop) / items.length));
      items.forEach((o, idx) => drawReportRow(ctx, o, idx, rowTop + idx * rowH, rowH, cols));
      const usedBottom = rowTop + items.length * rowH;
      if (footerY - usedBottom >= 124) {
        drawReportSummary(ctx, items, footerY - 96, footerY - 12, cols);
      }
    }

    // 底部：数据溯源 + 合规
    ctx.fillStyle = REPORT.lineStrong;
    ctx.fillRect(X, 1812, RIGHT - X, 1);
    ctx.textAlign = 'left';
    const fresh = (data && data.dataFreshness) || {};
    const dataLine = `数据截取 曲面 ${fresh.surfaceLatest || '--'} | 资金 ${shortTime(fresh.flow)} | VIX ${shortTime(fresh.vix)} | 期限 ${fresh.termStruct || '--'} | 仓单 ${fresh.warehouse || '--'}`;
    ctx.fillStyle = REPORT.muted;
    ctx.font = `400 15px ${REPORT_MONO}`;
    ctx.fillText(clipText(ctx, dataLine, 900), X, 1848);
    ctx.fillStyle = REPORT.dim;
    ctx.font = `400 13px ${REPORT_FONT}`;
    ctx.fillText(clipText(ctx, '本报告由本地量化工作台自动生成，仅供内部研究参考，不构成任何投资建议。', 780), X, 1876);
    ctx.textAlign = 'right';
    ctx.font = `600 13px ${REPORT_MONO}`;
    ctx.fillText('QUANT v6 / ADVISOR', RIGHT, 1876);
  }

  function renderReport() {
    return window.QuantApp.safeMount('viewAdvisor', renderReportUnsafe, '投顾机会扫描 · 报告');
  }

  function reportContractLine(o) {
    const plan = (o && o.tradePlan) || {};
    const legs = Array.isArray(plan.legs) ? plan.legs : [];
    if (legs.length) {
      const sideCn = { long: '多', short: '空', range: '区间' };
      return legs.slice(0, 2)
        .map((l) => `${sideCn[l.side] || ''} ${String(l.code || '').toUpperCase()}`.trim())
        .join(' / ');
    }
    return String((o && (o.mainContract || plan.underlying)) || '--').toUpperCase();
  }

  function shortStrategyTag(o) {
    const key = o && o.strategy;
    if (SHORT_TAG[key]) return SHORT_TAG[key];
    const raw = String((o && (o.strategyShort || o.strategyLabel)) || '观察')
      .replace(/[^\u4e00-\u9fa5A-Za-z0-9]/g, '');
    return raw.slice(0, 6) || '观察';
  }

  function reportLevels(o) {
    const plan = (o && o.tradePlan) || {};
    const entry = plan.entry || {};
    const zone = Array.isArray(entry.zone) ? entry.zone : [null, null];
    const toNum = (v) => (v === null || v === undefined || v === '' || !isFinite(Number(v)) ? null : Number(v));
    let entryVal = toNum(entry.ref);
    if (entryVal == null) {
      const z0 = toNum(zone[0]);
      const z1 = toNum(zone[1]);
      if (z0 != null && z1 != null) entryVal = (z0 + z1) / 2;
      else entryVal = z0 != null ? z0 : z1;
    }
    return {
      entry: entryVal,
      target: toNum((plan.target || {}).value),
      stop: toNum((plan.stop || {}).value),
    };
  }

  function drawReportHead(ctx, cols, y) {
    ctx.textAlign = 'left';
    ctx.fillStyle = REPORT.dim;
    ctx.font = `600 17px ${REPORT_FONT}`;
    ctx.fillText('品种 / 合约', cols.sym, y + 20);
    ctx.fillText('策略', cols.tag, y + 20);
    ctx.fillText('方向', cols.dir, y + 20);
    ctx.textAlign = 'right';
    ctx.fillText('入场参考', cols.entry, y + 20);
    ctx.fillText('止盈', cols.target, y + 20);
    ctx.fillText('止损', cols.stop, y + 20);
    ctx.fillText('综合评分', cols.score, y + 20);
    ctx.fillStyle = REPORT.lineStrong;
    ctx.fillRect(cols.sym, y + 32, cols.score - cols.sym, 1);
  }

  function drawLevelValue(ctx, value, xRight, y) {
    ctx.textAlign = 'right';
    ctx.font = `500 21px ${REPORT_MONO}`;
    ctx.fillStyle = value == null ? REPORT.dim : REPORT.text;
    ctx.fillText(value == null ? '--' : fmtPx(value), xRight, y);
  }

  function drawReportRow(ctx, o, idx, y, h, cols) {
    const plan = o.tradePlan || {};
    const dirKey = String(plan.direction || o.direction || '');
    const dirColor = DIR_COLOR[dirKey] || REPORT.muted;
    const score = Number(o.score);
    const levels = reportLevels(o);

    // 高密度表格：交替行底色 + 1px 行分隔线
    if (idx % 2 === 1) {
      ctx.fillStyle = REPORT.rowAlt;
      ctx.fillRect(cols.sym, y, cols.score - cols.sym, h - 1);
    }
    ctx.fillStyle = REPORT.line;
    ctx.fillRect(cols.sym, y + h - 1, cols.score - cols.sym, 1);

    // 序号 + 品种 / 合约
    ctx.textAlign = 'left';
    ctx.fillStyle = REPORT.dim;
    ctx.font = `500 18px ${REPORT_MONO}`;
    ctx.fillText(String(idx + 1).padStart(2, '0'), cols.sym, y + 44);
    const nameX = cols.sym + 26;
    const nameW = cols.tag - nameX - 14;
    ctx.fillStyle = REPORT.text;
    ctx.font = `700 27px ${REPORT_FONT}`;
    ctx.fillText(clipText(ctx, `${o.name || o.symbol} ${o.symbol}`, nameW), nameX, y + 44);
    ctx.fillStyle = REPORT.muted;
    ctx.font = `500 17px ${REPORT_MONO}`;
    ctx.fillText(clipText(ctx, reportContractLine(o), nameW), nameX, y + 74);

    // 策略：极简几何色块 + 四字标签
    ctx.fillStyle = STRATEGY_COLOR[o.strategy] || REPORT.muted;
    ctx.fillRect(cols.tag, y + 26, 8, 8);
    ctx.fillStyle = REPORT.text;
    ctx.font = `600 19px ${REPORT_FONT}`;
    ctx.fillText(clipText(ctx, shortStrategyTag(o), cols.dir - cols.tag - 24), cols.tag + 16, y + 42);

    // 方向徽章：LONG / SHORT / 正套 / 反套
    const dirLabel = DIR_BADGE[dirKey] || dirKey || '--';
    ctx.font = `600 17px ${REPORT_MONO}`;
    const badgeW = Math.max(54, ctx.measureText(dirLabel).width + 16);
    roundRect(ctx, cols.dir, y + 21, badgeW, 28, 2);
    ctx.strokeStyle = dirColor;
    ctx.lineWidth = 1;
    ctx.stroke();
    ctx.fillStyle = dirColor;
    ctx.textAlign = 'center';
    ctx.fillText(dirLabel, cols.dir + badgeW / 2, y + 41);

    // 交易计划：入场参考 / 止盈 / 止损（等宽数字，右对齐）
    drawLevelValue(ctx, levels.entry, cols.entry, y + 46);
    drawLevelValue(ctx, levels.target, cols.target, y + 46);
    drawLevelValue(ctx, levels.stop, cols.stop, y + 46);

    // 综合评分：0~100，视觉层级最高
    ctx.textAlign = 'right';
    ctx.fillStyle = REPORT.accent;
    ctx.font = `700 40px ${REPORT_MONO}`;
    ctx.fillText(isFinite(score) ? score.toFixed(1) : '--', cols.score, y + 54);
    ctx.fillStyle = REPORT.dim;
    ctx.font = `500 15px ${REPORT_MONO}`;
    ctx.fillText('/100', cols.score, y + 76);
  }

  function drawReportSummary(ctx, items, y, bottom, cols) {
    const h = Math.max(72, bottom - y);
    const qualified = items.filter((o) => o.qualified).length;
    const avgScore = items.reduce((a, o) => a + (Number(o.score) || 0), 0) / (items.length || 1);
    let longs = 0;
    let shorts = 0;
    items.forEach((o) => {
      const d = String((o.tradePlan || {}).direction || o.direction || '');
      if (d === 'LONG' || d === 'SPREAD_LONG' || d === 'LONG_VOL') longs += 1;
      else if (d === 'SHORT' || d === 'SPREAD_SHORT' || d === 'SHORT_VOL') shorts += 1;
    });
    ctx.fillStyle = REPORT.rowAlt;
    ctx.fillRect(cols.sym, y, cols.score - cols.sym, h);
    ctx.strokeStyle = REPORT.line;
    ctx.lineWidth = 1;
    ctx.strokeRect(cols.sym + 0.5, y + 0.5, cols.score - cols.sym - 1, h - 1);
    const cells = [
      ['机会数', String(items.length)],
      ['合格数', String(qualified)],
      ['平均评分', avgScore.toFixed(1)],
      ['多 / 空', `${longs} / ${shorts}`],
    ];
    const cellW = (cols.score - cols.sym) / cells.length;
    cells.forEach(([label, value], i) => {
      const cx = cols.sym + i * cellW;
      if (i > 0) {
        ctx.fillStyle = REPORT.line;
        ctx.fillRect(cx, y + 14, 1, h - 28);
      }
      ctx.textAlign = 'left';
      ctx.fillStyle = REPORT.dim;
      ctx.font = `500 15px ${REPORT_FONT}`;
      ctx.fillText(label, cx + 18, y + 30);
      ctx.fillStyle = REPORT.text;
      ctx.font = `600 24px ${REPORT_MONO}`;
      ctx.fillText(value, cx + 18, y + 62);
    });
  }

  function roundRect(ctx, x, y, w, h, r) {
    const rr = Math.min(r, w / 2, h / 2);
    ctx.beginPath();
    ctx.moveTo(x + rr, y);
    ctx.arcTo(x + w, y, x + w, y + h, rr);
    ctx.arcTo(x + w, y + h, x, y + h, rr);
    ctx.arcTo(x, y + h, x, y, rr);
    ctx.arcTo(x, y, x + w, y, rr);
    ctx.closePath();
  }

  function clipText(ctx, text, maxWidth) {
    let s = String(text || '');
    if (ctx.measureText(s).width <= maxWidth) return s;
    while (s.length > 1 && ctx.measureText(s + '…').width > maxWidth) s = s.slice(0, -1);
    return s + '…';
  }

  function exportPng() {
    if (!state.data) {
      addLog('warn', '暂无扫描数据，无法导出长图');
      return;
    }
    try {
      const canvas = $('advReportCanvas');
      const url = canvas.toDataURL('image/png');
      const stamp = (state.data.generatedAt || new Date().toISOString()).replace(/[^\d]/g, '').slice(0, 12);
      const a = document.createElement('a');
      a.href = url;
      a.download = `商品期权投顾扫描_${stamp}.png`;
      document.body.appendChild(a);
      a.click();
      a.remove();
      addLog('ok', '已导出 1080×1920 高清长图');
    } catch (e) {
      addLog('err', `导出失败：${e.message}`);
    }
  }

  function wechatText() {
    const d = state.data;
    if (!d) return '';
    const items = reportItems();
    const fresh = d.dataFreshness || {};
    const lines = [];
    lines.push(`商品期权 · 投顾机会扫描 ${shortTime(d.generatedAt)}`);
    items.forEach((o, i) => {
      const plan = o.tradePlan || {};
      const dirKey = String(plan.direction || o.direction || '');
      const levels = reportLevels(o);
      lines.push('');
      lines.push(`${i + 1}. ${o.name || o.symbol} ${o.symbol} | ${shortStrategyTag(o)} | 评分 ${Number(o.score || 0).toFixed(1)}`);
      lines.push(`合约：${reportContractLine(o)}`);
      lines.push(`方向 ${DIR_BADGE[dirKey] || dirKey || '--'} | 入场 ${fmtPx(levels.entry)} | 止盈 ${fmtPx(levels.target)} | 止损 ${fmtPx(levels.stop)}`);
    });
    lines.push('');
    lines.push(`数据：曲面 ${fresh.surfaceLatest || '--'}｜资金 ${shortTime(fresh.flow)}｜VIX ${shortTime(fresh.vix)}｜期限 ${fresh.termStruct || '--'}`);
    lines.push('本内容仅供研究参考，不构成投资建议。期权交易有杠杆与波动风险，请独立决策。');
    return lines.join('\n');
  }

  async function copyWechat() {
    if (!state.data) {
      addLog('warn', '暂无扫描数据，无法复制文案');
      return;
    }
    const text = wechatText();
    let ok = false;
    try {
      await navigator.clipboard.writeText(text);
      ok = true;
    } catch (e) {
      try {
        const ta = document.createElement('textarea');
        ta.value = text;
        ta.style.position = 'fixed';
        ta.style.opacity = '0';
        document.body.appendChild(ta);
        ta.select();
        ok = document.execCommand('copy');
        ta.remove();
      } catch (e2) {
        ok = false;
      }
    }
    addLog(ok ? 'ok' : 'err', ok ? '已复制微信文案，可直接粘贴转发' : '复制失败，请手动选择文本');
  }

  /* ------------------------------------------------------------------
   * 盘后复盘看板
   * ------------------------------------------------------------------ */
  function todayInputDate() {
    const d = new Date();
    const p = (n) => String(n).padStart(2, '0');
    return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`;
  }

  function toApiDate(v) {
    const s = String(v || '').trim();
    if (/^\d{8}$/.test(s)) return s;
    if (/^\d{4}-\d{2}-\d{2}$/.test(s)) return s.replace(/-/g, '');
    return '';
  }

  function fromApiDate(v) {
    const s = toApiDate(v);
    if (!s) return todayInputDate();
    return `${s.slice(0, 4)}-${s.slice(4, 6)}-${s.slice(6)}`;
  }

  /* ------------------------------------------------------------------
   * 保证金率快照：复用「资金流向热力」同一份口径
   * 8765 /api/flow/eod 的 symbols[].marginRateWeighted 来自
   * contract_margin_rates.json / margin_rates.json（逐合约当前交易所
   * 保证金率按沉淀加权），与资金流热力沉淀资金计算同源。
   * 此处不硬编码任何品种费率；缺失时以 -- 降级，绝不伪造。
   * ------------------------------------------------------------------ */
  async function ensureMarginRates(force) {
    const now = Date.now();
    if (!force && state.marginRates && (now - state.marginRatesAt) < 300000) return state.marginRates;
    if (state.marginRatesLoading) return state.marginRates;
    state.marginRatesLoading = true;
    const wasError = state.marginRatesError;
    try {
      const res = await fetch(`${optBase()}/api/flow/eod`, { cache: 'no-store' });
      const data = await res.json();
      if (!res.ok || !data || data.ok === false || !Array.isArray(data.symbols)) {
        throw new Error((data && (data.error || data.detail)) || `HTTP ${res.status}`);
      }
      const map = {};
      data.symbols.forEach((row) => {
        const sym = String((row && row.symbol) || '').toUpperCase();
        const rate = Number(row && row.marginRateWeighted);
        if (sym && isFinite(rate) && rate > 0) map[sym] = rate;
      });
      if (!Object.keys(map).length) throw new Error('保证金率快照为空');
      state.marginRates = map;
      state.marginRatesAt = Date.now();
      state.marginRatesAsOf = data.tradeDate || '';
      state.marginRatesError = false;
      if (state.view === 'review' && state.reviewData) renderReview();
    } catch (e) {
      state.marginRatesError = true;
      if (!wasError) addLog('warn', `保证金率快照不可用（资金流 EOD）：${e.message || e}`);
    } finally {
      state.marginRatesLoading = false;
    }
    return state.marginRates;
  }

  function setReviewActionState(kind, text) {
    const node = $('advReviewActionState');
    if (!node) return;
    node.textContent = text;
    node.style.color = kind === 'ok' ? 'var(--up)'
      : kind === 'err' ? 'var(--down)'
      : kind === 'loading' ? '#FBBF24'
      : 'var(--text-secondary)';
  }

  function updateReviewDateNav() {
    const dates = state.reviewDates || [];
    const idx = dates.indexOf(state.reviewDate);
    const prev = $('advReviewPrevDate');
    const next = $('advReviewNextDate');
    if (prev) prev.disabled = !dates.length || (idx >= 0 && idx >= dates.length - 1);
    if (next) next.disabled = !dates.length || idx === 0;
  }

  function stepReviewDate(dir) {
    const dates = state.reviewDates || [];
    if (!dates.length) return;
    let idx = dates.indexOf(state.reviewDate);
    if (idx < 0) idx = dir > 0 ? -1 : 0;
    const target = idx + dir;
    if (target < 0 || target >= dates.length) return;
    const td = dates[target];
    const input = $('advReviewDate');
    if (input) input.value = fromApiDate(td);
    loadReview(td);
  }

  async function loadReview(date) {
    const seq = ++state.reviewSeq;
    state.reviewLoading = true;
    setReviewActionState('loading', '加载中...');
    try {
      const td = toApiDate(date);
      const url = `${optBase()}/api/advisor/review${td ? `?date=${td}` : ''}`;
      const res = await fetch(url, { cache: 'no-store' });
      const data = await res.json();
      if (seq !== state.reviewSeq) return;
      if (!res.ok || data.ok === false) throw new Error(data.error || data.detail || `HTTP ${res.status}`);
      state.reviewData = data;
      state.reviewDate = data.tradeDate || td;
      state.reviewDates = Array.isArray(data.availableDates) ? data.availableDates : [];
      const input = $('advReviewDate');
      if (input) input.value = fromApiDate(state.reviewDate);
      renderReview();
      ensureMarginRates(false);
      setReviewActionState('ok', `已加载 ${data.tradeDateLabel || ''}`);
    } catch (e) {
      if (seq !== state.reviewSeq) return;
      renderReviewError(String(e.message || e));
      setReviewActionState('err', '加载失败');
      addLog('err', `盘后复盘加载失败：${e.message || e}`);
    } finally {
      if (seq === state.reviewSeq) state.reviewLoading = false;
    }
  }

  function renderReviewError(msg) {
    const meta = $('advReviewMeta');
    if (meta) meta.textContent = msg || '复盘数据加载失败';
    const box = $('advReviewKpis');
    if (box) {
      box.innerHTML = '';
      const empty = el('div', 'adv-review-panel adv-review-empty col-span-2 md:col-span-3 xl:col-span-6', msg || '复盘数据加载失败');
      box.append(empty);
    }
    ['advReviewTrend7', 'advReviewTrend30', 'advReviewBatches', 'advReviewStrategies'].forEach((id) => {
      const node = $(id);
      if (node) {
        node.innerHTML = '';
        node.append(el('div', 'adv-review-empty', '--'));
      }
    });
    renderReviewTable([]);
  }

  function renderReview() {
    const d = state.reviewData;
    if (!d) return;
    const summary = d.summary || {};
    const records = d.records || [];
    const meta = $('advReviewMeta');
    if (meta) {
      meta.textContent = `交易日 ${d.tradeDateLabel || '--'} · 留档 ${summary.total || 0} 笔 · `
        + `已复盘 ${summary.reviewed || 0} 笔 · 生成 ${shortTime(d.generatedAt)}`;
    }
    renderReviewKpis(summary, d.batchStats || [], records);
    renderReviewTrend('7', (d.trend || {})['7'] || [], $('advReviewTrend7'), $('advReviewTrend7Meta'));
    renderReviewTrend('30', (d.trend || {})['30'] || [], $('advReviewTrend30'), $('advReviewTrend30Meta'));
    renderStatRows($('advReviewBatches'), d.batchStats || [], 'batch', records);
    renderStatRows($('advReviewStrategies'), d.strategyStats || [], 'strategy', records);
    renderReviewTable(records);
    const tableMeta = $('advReviewTableMeta');
    if (tableMeta) {
      const rateState = state.marginRates
        ? `保证金 ${state.marginRatesAsOf || '--'}`
        : (state.marginRatesError ? '保证金率不可用' : '保证金率加载中');
      tableMeta.textContent = `共 ${records.length} 笔 · 总胜率 ${fmtPct(summary.winRate, 1, false)}`
        + ` · 计划命中 ${fmtPct(summary.planHitRate, 1, false)}`
        + ` · 夜 ${fmtPct((d.batchStats || [])[0] && (d.batchStats || [])[0].winRate, 1, false)}`
        + ` / 早 ${fmtPct((d.batchStats || [])[1] && (d.batchStats || [])[1].winRate, 1, false)}`
        + ` · ${rateState}`;
    }
    updateReviewDateNav();
  }

  function renderReviewKpis(summary, batches, records) {
    const box = $('advReviewKpis');
    if (!box) return;
    box.innerHTML = '';
    const winRate = isNum(summary.winRate) ? summary.winRate : null;
    const avgPnl = isNum(summary.avgPnlPct) ? summary.avgPnlPct : null;
    const pf = summary.profitFactor;
    const pfText = isNum(pf) ? Number(pf).toFixed(2)
      : ((summary.wins || 0) > 0 && (summary.losses || 0) === 0 ? '∞' : '--');
    const night = batches.find((b) => b.batch === '2045_night') || {};
    const day = batches.find((b) => b.batch === '0845_day') || {};
    const oneLot = aggregateOneLot(records);
    const avgRoe = oneLot.avgRoe;
    const pnlColor = !isNum(oneLot.pnlSum) ? 'var(--text-muted)'
      : (oneLot.pnlSum > 0 ? 'var(--up)' : (oneLot.pnlSum < 0 ? 'var(--down)' : 'var(--text-secondary)'));
    // MFE（浮盈）与 MAE（回撤）分别按各自符号着色：浮盈绿、回撤红，不再共用合计色
    const mfeMaeNode = (oneLot.mfeN || oneLot.maeN)
      ? (() => {
        const frag = document.createDocumentFragment();
        const mfe = el('span', '', fmtMoneyShort(oneLot.mfeSum));
        mfe.style.color = toneColor(oneLot.mfeSum);
        const mae = el('span', '', fmtMoneyShort(oneLot.maeSum));
        mae.style.color = toneColor(oneLot.maeSum);
        frag.append(mfe, document.createTextNode(' / '), mae);
        return frag;
      })()
      : '--';
    const cards = [
      ['验证总数', String(summary.total || 0), `已复盘 ${summary.reviewed || 0} · 留档 ${summary.total || 0}`, 'var(--text-primary)'],
      ['总胜率', fmtPct(winRate, 1, false), `${summary.wins || 0}胜 / ${summary.losses || 0}负 / ${summary.flats || 0}平`,
        winRate == null ? 'var(--text-muted)' : (winRate >= 50 ? 'var(--up)' : 'var(--down)')],
      ['平均保证金收益率', avgRoe == null ? '--' : fmtPct(avgRoe),
        avgRoe == null
          ? (state.marginRatesError ? '保证金率不可用，无法核算' : '保证金率加载中')
          : `${oneLot.roeN} 笔 · 价格均值 ${fmtPct(avgPnl)}`,
        avgRoe == null ? 'var(--text-muted)' : (avgRoe >= 0 ? 'var(--up)' : 'var(--down)')],
      ['盈亏比', pfText, `均盈 ${fmtPct(summary.avgWinPct)} / 均亏 ${fmtPct(summary.avgLossPct)}`, '#FBBF24'],
      ['1手收盘盈亏 (¥)', oneLot.pnlN ? fmtMoneyShort(oneLot.pnlSum) : '--',
        oneLot.pnlN ? `可核算 ${oneLot.pnlN} 笔 · 均 ${fmtMoneyShort(oneLot.avgPnl)}` : '按开盘价进场 · 收盘平仓',
        pnlColor],
      ['1手MFE / MAE (¥)', mfeMaeNode,
        (oneLot.mfeN || oneLot.maeN) ? '盘中最高浮盈 / 最大回撤合计' : '暂无行情样本',
        mfeMaeNode === '--' ? 'var(--text-muted)' : 'var(--text-secondary)'],
      ['[夜] 夜盘档胜率', fmtPct(night.winRate, 1, false), `${night.total || 0} 笔 · ${night.wins || 0}胜/${night.losses || 0}负`,
        isNum(night.winRate) ? (night.winRate >= 50 ? 'var(--up)' : 'var(--down)') : 'var(--text-muted)'],
      ['[早] 早盘档胜率', fmtPct(day.winRate, 1, false), `${day.total || 0} 笔 · ${day.wins || 0}胜/${day.losses || 0}负`,
        isNum(day.winRate) ? (day.winRate >= 50 ? 'var(--up)' : 'var(--down)') : 'var(--text-muted)'],
      ['计划命中率', fmtPct(summary.planHitRate, 1, false),
        `目标 ${summary.planTargetHits || 0} / 止损 ${summary.planStopHits || 0} / 未触及 ${summary.planNeither || 0} / 未触发 ${summary.planNotTriggered || 0}`,
        isNum(summary.planHitRate) ? (summary.planHitRate >= 50 ? 'var(--up)' : 'var(--down)') : 'var(--text-muted)'],
    ];
    cards.forEach(([k, v, s, color]) => {
      const card = el('div', 'adv-review-kpi');
      card.append(el('div', 'k', k));
      const value = el('div', 'v');
      if (v && (v.nodeType === 1 || v.nodeType === 11)) {
        value.append(v);
      } else {
        value.textContent = v;
      }
      value.style.color = color;
      card.append(value, el('div', 's', s));
      box.append(card);
    });
  }

  function renderReviewTrend(tag, points, node, metaNode) {
    if (!node) return;
    node.innerHTML = '';
    const valid = (points || []).filter((p) => isNum(p.cumWinRate));
    if (!valid.length) {
      node.append(el('div', 'adv-review-empty', '暂无足够样本'));
      if (metaNode) metaNode.textContent = '--';
      return;
    }
    const W = 340, H = 112, pl = 28, pr = 12, pt = 10, pb = 20;
    const xAt = (i) => pl + (valid.length === 1 ? (W - pl - pr) / 2 : i * (W - pl - pr) / (valid.length - 1));
    const yAt = (v) => pt + (100 - Math.max(0, Math.min(100, Number(v)))) / 100 * (H - pt - pb);
    let svg = `<svg class="adv-review-trend-svg" viewBox="0 0 ${W} ${H}" preserveAspectRatio="xMidYMid meet">`;
    [0, 50, 100].forEach((v) => {
      const y = yAt(v);
      svg += `<line x1="${pl}" y1="${y}" x2="${W - pr}" y2="${y}" stroke="var(--border-subtle)" stroke-width="1"${v === 50 ? ' stroke-dasharray="3 3"' : ''}/>`;
      svg += `<text x="${pl - 4}" y="${y + 3}" text-anchor="end" font-size="7" fill="var(--text-muted)">${v}</text>`;
    });
    const pts = valid.map((p, i) => `${xAt(i).toFixed(1)},${yAt(p.cumWinRate).toFixed(1)}`);
    svg += `<path d="M ${xAt(0).toFixed(1)} ${H - pb} L ${pts.join(' L ')} L ${xAt(valid.length - 1).toFixed(1)} ${H - pb} Z" fill="var(--accent)" opacity="0.10"/>`;
    svg += `<path d="M ${pts.join(' L ')}" fill="none" stroke="var(--accent)" stroke-width="1.8" stroke-linejoin="round" stroke-linecap="round"/>`;
    const last = valid[valid.length - 1];
    svg += `<circle cx="${xAt(valid.length - 1)}" cy="${yAt(last.cumWinRate)}" r="2.8" fill="var(--accent)"/>`;
    svg += `<text x="${pl}" y="${H - 5}" font-size="7" fill="var(--text-muted)">${valid[0].label || ''}</text>`;
    svg += `<text x="${W - pr}" y="${H - 5}" text-anchor="end" font-size="7" fill="var(--text-muted)">${last.label || ''}</text>`;
    svg += '</svg>';
    node.innerHTML = svg;
    if (metaNode) {
      metaNode.textContent = `样本 ${last.reviewed || 0} 笔 · 累计胜率 ${fmtPct(last.cumWinRate, 1, false)}`;
    }
  }

  function renderStatRows(node, items, kind, records) {
    if (!node) return;
    node.innerHTML = '';
    if (!items.length) {
      node.append(el('div', 'adv-review-empty', '暂无数据'));
      return;
    }
    items.forEach((item) => {
      const row = el('div', 'adv-review-row');
      const top = el('div', 'flex items-center gap-2');
      let label = '';
      let color = 'var(--text-primary)';
      if (kind === 'batch') {
        const meta = BATCH_LABEL[item.batch] || { tag: '', label: item.label || item.batch };
        label = `${meta.tag} ${meta.label}`;
        color = item.batch === '2045_night' ? '#4BC5F4' : '#FBBF24';
      } else {
        label = item.strategy || '--';
        color = STRATEGY_COLOR[STRATEGY_KEY_BY_CN[item.strategy]] || 'var(--text-primary)';
      }
      const lot = aggregateOneLot(records, (snap) => (
        kind === 'batch' ? snap.batch === item.batch : snap.strategy_type === item.strategy
      ));
      const name = el('span', 'text-[10px] font-bold', label);
      name.style.color = color;
      const wr = isNum(item.winRate) ? item.winRate : null;
      const wrNode = el('span', 'ml-auto text-[11px] font-bold font-mono tabular-nums', fmtPct(wr, 1, false));
      wrNode.style.color = wr == null ? 'var(--text-muted)' : (wr >= 50 ? 'var(--up)' : 'var(--down)');
      top.append(name, wrNode);
      row.append(top);
      const bar = el('div', 'adv-review-bar mt-1');
      const fill = el('span');
      fill.style.width = wr == null ? '0%' : `${Math.max(0, Math.min(100, wr))}%`;
      fill.style.background = wr == null ? 'var(--border-strong)' : (wr >= 50 ? 'var(--up)' : 'var(--down)');
      bar.append(fill);
      row.append(bar);
      const avgRoe = lot.avgRoe;
      const sub = el('div', 'mt-1 text-[8.5px] font-mono tabular-nums',
        `${item.total || 0} 笔 · ${item.wins || 0}胜/${item.losses || 0}负/${item.flats || 0}平`
        + ` · ROE均 ${fmtPct(avgRoe)}`
        + ` · 1手 ${lot.pnlN ? fmtMoneyShort(lot.pnlSum) : '--'}`);
      sub.style.color = 'var(--text-muted)';
      row.append(sub);
      node.append(row);
    });
  }

  function tableCell(tr, text, color, title) {
    const td = document.createElement('td');
    td.textContent = text === undefined || text === null ? '--' : String(text);
    if (color) td.style.color = color;
    if (title) td.title = title;
    tr.append(td);
    return td;
  }

  function tableTwoLine(tr, main, sub, color) {
    const td = document.createElement('td');
    const m = el('div', 'font-mono text-[10px]', main === undefined || main === null ? '--' : main);
    if (color) m.style.color = color;
    const s = el('div', 'text-[8.5px] font-mono', sub === undefined || sub === null ? '' : sub);
    s.style.color = 'var(--text-muted)';
    td.append(m, s);
    tr.append(td);
    return td;
  }

  function parseJsonField(obj, key) {
    const raw = obj && obj[key];
    if (!raw) return null;
    if (typeof raw === 'object') return raw;
    try { return JSON.parse(raw); } catch (e) { return null; }
  }

  function snapshotLegs(s) {
    const legs = parseJsonField(s, 'legs_json');
    if (Array.isArray(legs) && legs.length) return legs;
    const codes = String((s && s.spread_legs) || '').split(',').map((x) => x.trim()).filter(Boolean);
    if (codes.length === 2) {
      const shortNear = s.direction === 'SPREAD_SHORT';
      return [
        { code: codes[0].toUpperCase(), role: 'near', side: shortNear ? 'short' : 'long' },
        { code: codes[1].toUpperCase(), role: 'far', side: shortNear ? 'long' : 'short' },
      ];
    }
    return [];
  }

  function legsDisplay(s) {
    const legs = snapshotLegs(s);
    if (legs.length) {
      const sideCn = (side) => ({ long: '多', short: '空', range: '区间' }[side] || '');
      return legs.map((l) => `${sideCn(l.side)} ${l.code || ''}`.trim()).join(' / ');
    }
    return String((s && s.main_contract) || '--').toUpperCase();
  }

  function planStatusCn(status) {
    return {
      target_first: '先止盈', target_hit: '触及止盈',
      stop_first: '先止损', stop_hit: '触及止损',
      both_same_bar: '同柱双触', neither: '未触及',
      entry_not_triggered: '未触发进场',
      no_plan: '无计划', range_hit: '区间内', range_break: '突破区间',
    }[status] || (status || '--');
  }

  /* ------------------------------------------------------------------
   * 一手人民币核算（按 1 手、开盘价进场）
   * 乘数：window.QuantApp.SymbolCatalog（全站品种目录，与 3D/资金流同源）
   * 保证金率：8765 /api/flow/eod 的 marginRateWeighted
   *           （资金流热力沉淀资金同源口径，不在此处硬编码费率）
   * ------------------------------------------------------------------ */
  function reviewLegsOf(rec) {
    const legs = parseJsonField(rec && rec.review, 'legs_json');
    if (Array.isArray(legs) && legs.length) return legs;
    return snapshotLegs((rec && rec.snapshot) || {});
  }

  function calcOneLotMetrics(rec) {
    const s = (rec && rec.snapshot) || {};
    const r = (rec && rec.review) || null;
    const sym = String(s.symbol || '').toUpperCase();
    const strategy = String(s.strategy_type || '');
    const isSpread = strategy === '结构极值';
    const isVol = strategy === '高VRP' || strategy === '负Gamma';
    const catalog = window.QuantApp.SymbolCatalog;
    const catalogMeta = catalog ? catalog.get(sym) : null;
    // 目录兜底项 exchange= AUTO 表示未收录品种，乘数不可信，按缺失降级
    const catalogKnown = !!(catalogMeta && String(catalogMeta.exchange || '').toUpperCase() !== 'AUTO');
    const multRaw = catalogKnown ? Number(catalogMeta.mult) : NaN;
    const mult = isFinite(multRaw) && multRaw > 0 ? multRaw : null;
    const rate = (state.marginRates && isNum(state.marginRates[sym])) ? state.marginRates[sym] : null;
    const out = {
      mult, rate, isSpread, isVol,
      entryRef: null, marginYuan: null,
      pnlYuan: null, roe: null,
      mfeYuan: null, maeYuan: null, mfeRoe: null, maeRoe: null,
      pnlPts: null, pnlPct: null, mfePct: null, maePct: null,
    };
    if (!r) return out;
    // 后端一份口径同时用于复盘UI与飞书推送，避免两处计算漂移
    const backendLot = r.oneLot;
    if (backendLot && typeof backendLot === 'object') {
      const pick = (k) => (isNum(backendLot[k]) ? backendLot[k] : null);
      out.mult = pick('mult') != null ? pick('mult') : out.mult;
      out.rate = pick('rate');
      out.entryRef = pick('entryRef');
      out.marginYuan = pick('marginYuan');
      out.pnlYuan = pick('pnlYuan');
      out.roe = pick('roe');
      out.mfeYuan = pick('mfeYuan');
      out.maeYuan = pick('maeYuan');
      out.mfeRoe = pick('mfeRoe');
      out.maeRoe = pick('maeRoe');
      out.pnlPts = pick('pnlPts');
      out.pnlPct = pick('pnlPct');
      out.mfePct = pick('mfePct');
      out.maePct = pick('maePct');
      return out;
    }
    out.pnlPts = isNum(r.pnl_points) ? Number(r.pnl_points) : null;
    out.pnlPct = isNum(r.pnl_pct) ? Number(r.pnl_pct) : null;
    out.mfePct = isNum(r.mfe_pct) ? Number(r.mfe_pct) : null;
    out.maePct = isNum(r.mae_pct) ? Number(r.mae_pct) : null;

    const entries = reviewLegsOf(rec)
      .map((l) => (isNum(l && l.entry) ? Number(l.entry) : null))
      .filter((v) => v != null && v > 0);
    let denom = null;
    let marginBase = null;
    if (isSpread) {
      denom = entries.length ? entries[0] : null;
      // 跨期套利按单边大边优惠：取两腿中较大一腿保证金，不重复累加
      marginBase = entries.length > 1 ? Math.max(entries[0], entries[1]) : denom;
    } else {
      const entry = isNum(r.entry_price) ? Number(r.entry_price) : null;
      denom = entry != null && entry > 0 ? entry : null;
      marginBase = denom;
    }
    out.entryRef = denom;

    if (mult && !isVol) {
      if (out.pnlPts != null) out.pnlYuan = out.pnlPts * mult;
      if (denom != null) {
        if (out.mfePct != null) out.mfeYuan = (out.mfePct / 100) * denom * mult;
        if (out.maePct != null) out.maeYuan = (out.maePct / 100) * denom * mult;
      }
    }
    if (mult && rate && marginBase) {
      out.marginYuan = marginBase * mult * rate;
      if (out.marginYuan > 0) {
        if (out.pnlYuan != null) out.roe = (out.pnlYuan / out.marginYuan) * 100;
        if (out.mfeYuan != null) out.mfeRoe = (out.mfeYuan / out.marginYuan) * 100;
        if (out.maeYuan != null) out.maeRoe = (out.maeYuan / out.marginYuan) * 100;
      }
    }
    return out;
  }

  function aggregateOneLot(records, filterFn) {
    let pnlSum = 0, pnlN = 0, roeSum = 0, roeN = 0;
    let mfeSum = 0, mfeN = 0, maeSum = 0, maeN = 0;
    (records || []).forEach((rec) => {
      if (filterFn && !filterFn(rec.snapshot || {}, rec)) return;
      const m = calcOneLotMetrics(rec);
      if (m.pnlYuan != null) { pnlSum += m.pnlYuan; pnlN += 1; }
      if (m.roe != null) { roeSum += m.roe; roeN += 1; }
      if (m.mfeYuan != null) { mfeSum += m.mfeYuan; mfeN += 1; }
      if (m.maeYuan != null) { maeSum += m.maeYuan; maeN += 1; }
    });
    return {
      pnlSum, pnlN, mfeSum, mfeN, maeSum, maeN,
      avgRoe: roeN ? roeSum / roeN : null,
      roeN,
      avgPnl: pnlN ? pnlSum / pnlN : null,
    };
  }

  function toneColor(v) {
    if (!isNum(v)) return 'var(--text-muted)';
    return v > 0 ? 'var(--up)' : (v < 0 ? 'var(--down)' : 'var(--text-secondary)');
  }

  function dirBadgeNode(direction) {
    const key = String(direction || '');
    const node = el('span', 'adv-dir', DIR_BADGE[key] || key || '--');
    node.dataset.dir = key || 'NA';
    return node;
  }

  function tableNumTwo(tr, mainText, subText, color, title) {
    const td = document.createElement('td');
    td.className = 'adv-num';
    const m = el('div', 'font-mono text-[10px] tabular-nums', mainText === undefined || mainText === null ? '--' : mainText);
    if (color) m.style.color = color;
    const s = el('div', 'text-[8px] font-mono tabular-nums', subText === undefined || subText === null ? '' : subText);
    s.style.color = 'var(--text-muted)';
    td.append(m, s);
    if (title) td.title = title;
    tr.append(td);
    return td;
  }

  function renderReviewTable(records) {
    const tb = $('advReviewTableBody');
    if (!tb) return;
    tb.innerHTML = '';
    if (!records.length) {
      const tr = document.createElement('tr');
      const td = document.createElement('td');
      td.colSpan = 11;
      td.className = 'adv-review-empty';
      td.textContent = state.reviewData && (state.reviewData.summary || {}).total
        ? '该交易日已留档，尚未完成 15:10 收盘验证；可点击「手动执行今日复盘」补跑。'
        : '该交易日暂无留档机会。08:45 / 20:45 扫描后会自动留档。';
      tr.append(td);
      tb.append(tr);
      return;
    }
    records.forEach((rec) => {
      const s = rec.snapshot || {};
      const r = rec.review || null;
      const lot = calcOneLotMetrics(rec);
      const tr = document.createElement('tr');

      const td1 = document.createElement('td');
      const name = el('div', 'text-[10px] font-bold', `${s.name || ''} ${s.symbol || ''}`.trim());
      name.style.color = 'var(--text-primary)';
      const contract = el('div', 'text-[8.5px] font-mono', legsDisplay(s));
      contract.style.color = 'var(--text-muted)';
      td1.append(name, contract);
      tr.append(td1);

      const td2 = document.createElement('td');
      const bMeta = BATCH_LABEL[s.batch] || { tag: s.batch || '--', cls: '' };
      const badge = el('span', `px-1.5 py-0.5 rounded text-[9px] font-bold ${bMeta.cls}`, bMeta.tag);
      td2.append(badge);
      tr.append(td2);

      const td3 = document.createElement('td');
      const st = el('span', 'adv-strategy', s.strategy_type || '--');
      st.dataset.strategy = STRATEGY_KEY_BY_CN[s.strategy_type] || 'watch';
      td3.append(st);
      const famKey = s.family || (s.strategy_type === '结构极值' ? 'futures_spread'
        : (s.strategy_type === '高VRP' ? 'option_range' : 'option_directional'));
      const famCn = { futures_spread: '期货跨期', option_directional: '期权方向', option_range: '期权区间' }[famKey];
      if (famCn) {
        const fam = el('div', 'text-[8px] mt-0.5', famCn);
        fam.style.color = 'var(--text-muted)';
        td3.append(fam);
      }
      tr.append(td3);

      const td4 = document.createElement('td');
      td4.append(dirBadgeNode(s.direction));
      tr.append(td4);

      let priceMain = '待 15:10 验证';
      let priceSub = '--';
      if (r) {
        const scanMain = s.scan_spread != null ? `价差 ${fmtPx(s.scan_spread)}` : `扫描 ${fmtPx(s.scan_price)}`;
        const scanBits = [
          scanMain,
          s.scan_iv == null ? '' : `IV ${fmtPct(s.scan_iv * 100, 1, false)}`,
          isNum(s.scan_pct) ? `分位 ${Number(s.scan_pct).toFixed(1)}%` : '',
          isNum(r.gap_pct) ? `跳空 ${fmtPct(r.gap_pct)}` : '',
        ].filter(Boolean);
        if (s.strategy_type === '结构极值') {
          priceMain = `价差 ${fmtPx(r.entry_price)} → ${fmtPx(r.exit_price)}`;
          priceSub = scanBits.join(' · ');
        } else if (s.strategy_type === '高VRP' || s.strategy_type === '负Gamma') {
          priceMain = `${fmtPx(r.entry_price)} → ${fmtPx(r.exit_price)}`;
          priceSub = `${scanBits.join(' · ')} · 高 ${fmtPx(r.high_price)} / 低 ${fmtPx(r.low_price)}`;
        } else {
          priceMain = `${fmtPx(r.entry_price)} → ${fmtPx(r.exit_price)}`;
          priceSub = `${scanBits.join(' · ')} · 高 ${fmtPx(r.high_price)} / 低 ${fmtPx(r.low_price)}`;
        }
      }
      tableNumTwo(tr, priceMain, priceSub, 'var(--text-primary)', priceSub);

      const plan = parseJsonField(s, 'plan_json');
      let planMain = '--';
      let planSub = '历史无计划';
      if (plan) {
        const entry = plan.entry || {};
        const target = plan.target || {};
        const stop = plan.stop || {};
        if (plan.family === 'futures_spread') {
          planMain = `价差 ${fmtPx(entry.ref)} · 止盈 ${fmtPx(target.value)} / 止损 ${fmtPx(stop.value)}`;
        } else if (plan.family === 'option_range') {
          const zone = entry.zone || [null, null];
          planMain = `区间 ${fmtPx(zone[0])}~${fmtPx(zone[1])}`;
        } else {
          const zone = entry.zone || [null, null];
          planMain = `进 ${fmtPx(zone[0])}~${fmtPx(zone[1])} · 止盈 ${fmtPx(target.value)} / 止损 ${fmtPx(stop.value)}`;
        }
        planSub = `R:R ${plan.rr == null ? '--' : Number(plan.rr).toFixed(2)} · ${planStatusCn(r && r.plan_status)}`;
      }
      tableTwoLine(tr, planMain, planSub, plan ? '#FBBF24' : 'var(--text-muted)');

      // 一手收盘盈亏（¥）
      if (!r) {
        tableNumTwo(tr, '--', '待验证');
      } else if (lot.isVol) {
        tableNumTwo(tr, '--', '规则验证', 'var(--text-muted)');
      } else if (lot.pnlYuan == null) {
        tableNumTwo(tr, '--', lot.mult == null ? '乘数缺失' : '行情缺失', 'var(--text-muted)');
      } else {
        tableNumTwo(tr, fmtMoney(lot.pnlYuan), `${fmtMoney(lot.pnlPts, 2)} 点`, toneColor(lot.pnlYuan));
      }

      // 保证金收益率 ROE
      if (!r || lot.isVol) {
        tableNumTwo(tr, '--', r ? '规则验证' : '待验证', 'var(--text-muted)');
      } else if (lot.roe == null) {
        tableNumTwo(tr, '--', lot.rate == null ? '保证金率 --' : '保证金 --', 'var(--text-muted)');
      } else {
        const title = `保证金率 ${fmtPct(lot.rate * 100, 2, false)} · 乘数 ${lot.mult} · 一手保证金 ¥${fmtNum(lot.marginYuan, 2)}`;
        tableNumTwo(tr, fmtPct(lot.roe), `保证金 ${fmtMoneyShort(lot.marginYuan, false)}`, toneColor(lot.roe), title);
      }

      // 一手 MFE / MAE（¥，百分比以一手保证金为分母）
      const td9 = document.createElement('td');
      td9.className = 'adv-num';
      if (r && !lot.isVol && (lot.mfeYuan != null || lot.maeYuan != null)) {
        const main = el('div', 'font-mono text-[10px] tabular-nums');
        const mfeNode = el('span', '', lot.mfeYuan == null ? '--' : fmtMoney(lot.mfeYuan));
        mfeNode.style.color = toneColor(lot.mfeYuan);
        const maeNode = el('span', '', lot.maeYuan == null ? '--' : fmtMoney(lot.maeYuan));
        maeNode.style.color = toneColor(lot.maeYuan);
        main.append(mfeNode, document.createTextNode(' / '), maeNode);
        const sub = el('div', 'text-[8px] font-mono tabular-nums',
          (lot.mfeRoe == null && lot.maeRoe == null)
            ? '保证金率 --'
            : `${fmtPct(lot.mfeRoe)} / ${fmtPct(lot.maeRoe)}`);
        sub.style.color = 'var(--text-muted)';
        td9.append(main, sub);
        td9.title = '盘中 MFE / MAE（一手，¥）；百分比分母为一手占用保证金';
      } else if (r && lot.isVol) {
        const main = el('div', 'font-mono text-[10px] tabular-nums', `${fmtPct(lot.mfePct)} / ${fmtPct(lot.maePct)}`);
        main.style.color = 'var(--text-secondary)';
        const sub = el('div', 'text-[8px]', '标的幅度 · 规则验证');
        sub.style.color = 'var(--text-muted)';
        td9.append(main, sub);
      } else {
        const main = el('div', 'font-mono text-[10px]', '--');
        main.style.color = 'var(--text-muted)';
        td9.append(main);
      }
      tr.append(td9);

      const td10 = document.createElement('td');
      const iw = r && r.is_win !== null && r.is_win !== undefined ? Number(r.is_win) : null;
      const resNode = el('span', 'adv-result', !r ? 'WAIT' : (iw === 1 ? 'WIN' : iw === 0 ? 'LOSS' : 'FLAT'));
      resNode.dataset.result = !r ? 'wait' : (iw === 1 ? 'win' : iw === 0 ? 'loss' : 'flat');
      td10.append(resNode);
      tr.append(td10);

      const td11 = document.createElement('td');
      td11.style.maxWidth = '300px';
      td11.style.whiteSpace = 'normal';
      const note = el('div', 'text-[9px] leading-relaxed', r ? (r.status_note || '--') : '15:10 自动验证');
      note.style.color = 'var(--text-muted)';
      note.style.overflow = 'hidden';
      note.style.display = '-webkit-box';
      note.style.webkitLineClamp = '2';
      note.style.webkitBoxOrient = 'vertical';
      if (r && r.status_note) td11.title = String(r.status_note);
      td11.append(note);
      tr.append(td11);

      tb.append(tr);
    });
  }

  async function runReviewManual() {
    if (state.reviewRunning) return;
    state.reviewRunning = true;
    const btn = $('advReviewRunBtn');
    if (btn) btn.disabled = true;
    setReviewActionState('loading', '复盘执行中...');
    const input = $('advReviewDate');
    const td = toApiDate(state.reviewDate || (input && input.value) || '');
    try {
      const res = await fetch(`${optBase()}/api/advisor/review/run`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ date: td, force: true }),
      });
      const data = await res.json();
      if (!res.ok || data.ok === false) throw new Error(data.error || data.detail || `HTTP ${res.status}`);
      if (data.payload) {
        state.reviewData = data.payload;
        state.reviewDate = data.payload.tradeDate || td;
        state.reviewDates = Array.isArray(data.payload.availableDates) ? data.payload.availableDates : state.reviewDates;
        if (input) input.value = fromApiDate(state.reviewDate);
        renderReview();
      }
      const summary = (data.payload && data.payload.summary) || {};
      addLog('ok', `盘后复盘完成：${data.reviewed || 0} 笔 · 胜率 ${fmtPct(summary.winRate, 2, false)} · `
        + `平均收益 ${fmtPct(summary.avgPnlPct)}`);
      if (data.push && data.push.ok) {
        addLog('ok', `复盘已同步推送飞书 · ${data.push.tradeDateLabel || state.reviewDate}`);
        if (data.push.image && data.push.image.attempted) {
          addLog(data.push.image.ok ? 'ok' : 'warn',
            data.push.image.ok ? '复盘 9:16 长图已上传并发送' : `复盘长图未发送：${data.push.image.note || '未知原因'}`);
        }
      } else if (data.push && data.push.ok === false) {
        addLog('err', `复盘飞书推送失败：${data.push.error || data.push.message || 'unknown'}`);
      }
      setReviewActionState('ok', `复盘完成 · ${data.reviewed || 0} 笔`);
    } catch (e) {
      setReviewActionState('err', '复盘失败');
      addLog('err', `盘后复盘执行失败：${e.message || e}`);
    } finally {
      state.reviewRunning = false;
      if (btn) btn.disabled = false;
    }
  }

  async function pushReviewManual() {
    if (state.reviewPushing) return;
    state.reviewPushing = true;
    const btn = $('advReviewPushBtn');
    if (btn) btn.disabled = true;
    setReviewActionState('loading', '推送中...');
    const input = $('advReviewDate');
    const td = toApiDate(state.reviewDate || (input && input.value) || '');
    try {
      const res = await fetch(`${optBase()}/api/advisor/review/push`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ date: td }),
      });
      const data = await res.json();
      if (!res.ok || data.ok === false) throw new Error(data.error || data.detail || `HTTP ${res.status}`);
      const summary = data.summary || {};
      addLog('ok', `复盘推送成功 · ${data.tradeDateLabel || td} · ${summary.reviewed || 0} 笔 · `
        + `胜率 ${fmtPct(summary.winRate, 2, false)}`);
      if (data.image && data.image.attempted) {
        addLog(data.image.ok ? 'ok' : 'warn',
          data.image.ok ? '复盘 9:16 长图已上传并发送' : `复盘长图未发送：${data.image.note || '未知原因'}`);
      } else if (data.image && data.image.note) {
        addLog('warn', `复盘长图未发送：${data.image.note}`);
      }
      setReviewActionState('ok', '已推送飞书');
    } catch (e) {
      setReviewActionState('err', '推送失败');
      addLog('err', `复盘推送失败：${e.message || e}`);
    } finally {
      state.reviewPushing = false;
      if (btn) btn.disabled = false;
    }
  }

  function ingestSchedulerRuns(scheduler) {
    if (!scheduler || !Array.isArray(scheduler.lastRuns)) return;
    scheduler.lastRuns.forEach((r) => {
      const key = `${r.ts || ''}|${r.slot || ''}|${r.message || ''}`;
      if (state.seenRuns.has(key)) return;
      state.seenRuns.add(key);
      const ts = r.ts ? String(r.ts).slice(11, 16) : '';
      addLog(r.ok ? 'ok' : 'err', `${ts ? ts + ' ' : ''}[${r.slot || 'run'}] ${r.message || ''}`);
    });
    if (state.seenRuns.size > 300) state.seenRuns = new Set([...state.seenRuns].slice(-200));
  }

  /* ------------------------------------------------------------------
   * 飞书配置
   * ------------------------------------------------------------------ */
  async function getConfig(force) {
    if (state.config && !force) return state.config;
    try {
      const res = await fetch(`${optBase()}/api/feishu/config`, { cache: 'no-store' });
      const cfg = await res.json();
      if (cfg && cfg.ok) state.config = cfg;
      updateSchedState();
    } catch (e) {
      addLog('err', `读取飞书配置失败：${e.message}`);
    }
    return state.config;
  }

  async function loadStatus() {
    await getConfig(true);
    updateSchedState();
    ingestSchedulerRuns(state.config && state.config.scheduler);
  }

  function updateSchedState() {
    const node = $('advSchedState');
    if (!node) return;
    const cfg = state.config;
    if (!cfg) {
      node.textContent = '飞书状态待连接';
      return;
    }
    if (!cfg.enabled) {
      node.textContent = '定时未启用';
      node.style.color = 'var(--text-muted)';
    } else {
      const next = cfg.scheduler && cfg.scheduler.nextRun ? cfg.scheduler.nextRun.slice(5) : '--';
      node.textContent = `定时 ${cfg.times.join(' / ')} · 下次 ${next}`;
      node.style.color = 'var(--up)';
    }
    const imageReady = !!(cfg.appIdSet && cfg.appSecretSet);
    const imgNode = $('advImageMode');
    if (imgNode) {
      imgNode.textContent = imageReady
        ? '长图推送：已配置自建应用凭证，推送时附带 9:16 长图'
        : '长图推送：未配置自建应用凭证，当前仅发送消息卡片';
      imgNode.style.color = imageReady ? 'var(--up)' : 'var(--warn-text)';
    }
    const reviewNode = $('advReviewSchedState');
    if (reviewNode) {
      const rev = (cfg.scheduler && cfg.scheduler.review) || {};
      const next = rev.nextRun ? String(rev.nextRun).slice(5) : '--';
      reviewNode.textContent = `复盘 15:10 · 下次 ${next}`;
      reviewNode.style.color = cfg.enabled ? 'var(--up)' : 'var(--text-secondary)';
    }
    const pushBtn = $('advPushBtn');
    if (pushBtn) {
      pushBtn.title = imageReady
        ? '发送消息卡片，并上传附带 9:16 客户版长图'
        : '当前仅发送消息卡片；在「飞书定时配置」中填写 App ID / App Secret 后可附带 9:16 长图';
    }
  }

  function bindConfigModal() {
    if ($('advCfgCloseBtn')) $('advCfgCloseBtn').addEventListener('click', closeConfig);
    if ($('advCfgCancelBtn')) $('advCfgCancelBtn').addEventListener('click', closeConfig);
    if ($('advCfgSaveBtn')) $('advCfgSaveBtn').addEventListener('click', saveConfig);
    if ($('advCfgTestBtn')) $('advCfgTestBtn').addEventListener('click', testWebhook);
    if ($('advCfgAddTime')) $('advCfgAddTime').addEventListener('click', addTime);
    const modal = $('advFeishuModal');
    if (modal) {
      modal.addEventListener('click', (e) => { if (e.target === modal) closeConfig(); });
    }
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && modal && !modal.classList.contains('hidden')) closeConfig();
    });
  }

  async function openConfig() {
    const cfg = await getConfig(true);
    if (!cfg) {
      addLog('err', '无法读取飞书配置，请确认 8765 服务已启动');
      return;
    }
    renderConfig(cfg);
    const modal = $('advFeishuModal');
    if (modal) modal.classList.remove('hidden');
  }

  function closeConfig() {
    const modal = $('advFeishuModal');
    if (modal) modal.classList.add('hidden');
    const msg = $('advCfgMsg');
    if (msg) msg.classList.add('hidden');
  }

  function renderConfig(cfg) {
    state.config = cfg;
    state.cfgTimes = Array.isArray(cfg.times) ? [...cfg.times] : [];
    if ($('advCfgEnabled')) $('advCfgEnabled').checked = !!cfg.enabled;
    if ($('advCfgWeekdays')) $('advCfgWeekdays').checked = cfg.weekdays_only !== false;
    if ($('advCfgTopN')) $('advCfgTopN').value = String(cfg.top_n || 5);
    if ($('advCfgFormat')) $('advCfgFormat').value = cfg.pushFormat === 'text' ? 'text' : 'image';

    const wh = $('advCfgWebhook');
    if (wh) {
      wh.value = '';
      wh.placeholder = cfg.webhookSet ? `已保存：${cfg.webhookMasked}（留空保持不变）` : 'https://open.feishu.cn/open-apis/bot/v2/hook/xxxxxxxx';
    }
    const wsHint = $('advCfgWebhookHint');
    if (wsHint) wsHint.textContent = cfg.webhookSet ? `已保存 ${cfg.webhookMasked}，留空保持不变` : '在飞书群「设置 → 群机器人」中添加自定义机器人后获取';

    const sec = $('advCfgSecret');
    if (sec) {
      sec.value = '';
      sec.placeholder = cfg.secretSet ? '已配置签名 Secret（留空保持不变）' : '飞书机器人「签名校验」密钥（选填）';
    }
    const secHint = $('advCfgSecretHint');
    if (secHint) secHint.textContent = cfg.secretSet ? '已配置 Secret；留空保持不变，重新填写则覆盖' : '留空 = 不启用签名校验；配置后自动附加 timestamp + HMAC-SHA256 sign';

    if ($('advCfgAppId')) {
      $('advCfgAppId').value = '';
      $('advCfgAppId').placeholder = cfg.appIdSet ? `已保存 ${cfg.appIdMasked || 'App ID'}（留空保持不变）` : 'App ID（cli_xxx，选填）';
    }
    if ($('advCfgAppSecret')) {
      $('advCfgAppSecret').value = '';
      $('advCfgAppSecret').placeholder = cfg.appSecretSet ? '已保存 App Secret（留空保持不变）' : 'App Secret';
    }
    const imageReady = !!(cfg.appIdSet && cfg.appSecretSet);
    const imgState = $('advCfgImageState');
    if (imgState) {
      imgState.textContent = imageReady
        ? '长图推送：已启用（推送时先上传 im/v1/images，再附带发送图片消息）'
        : '长图推送：未启用（需同时填写 App ID + App Secret）';
      imgState.style.color = imageReady ? 'var(--up)' : 'var(--warn-text)';
    }
    const appDetails = $('advCfgAppDetails');
    if (appDetails && !imageReady) appDetails.open = true;
    renderTimes();
    updateSchedState();
  }

  function renderTimes() {
    const box = $('advCfgTimesList');
    if (!box) return;
    box.innerHTML = '';
    if (!state.cfgTimes.length) {
      const empty = el('span', 'text-[10px]', '尚未配置时间点');
      empty.style.color = 'var(--text-muted)';
      box.append(empty);
      return;
    }
    state.cfgTimes.forEach((t) => {
      const chip = el('span', 'inline-flex items-center gap-1 h-7 px-2 rounded-lg text-[10.5px] font-mono');
      chip.style.background = 'var(--bg-soft)';
      chip.style.border = '1px solid var(--border-subtle)';
      chip.style.color = 'var(--text-primary)';
      chip.append(document.createTextNode(t));
      const x = el('button', 'text-[12px] leading-none cursor-pointer px-0.5', '×');
      x.style.color = 'var(--text-muted)';
      x.title = `删除 ${t}`;
      x.addEventListener('click', () => {
        state.cfgTimes = state.cfgTimes.filter((v) => v !== t);
        renderTimes();
      });
      chip.append(x);
      box.append(chip);
    });
  }

  function addTime() {
    const input = $('advCfgNewTime');
    const raw = (input && input.value || '').trim();
    if (!/^\d{2}:\d{2}$/.test(raw)) {
      showCfgMsg('err', '请选择有效的时间点（HH:MM）');
      return;
    }
    if (state.cfgTimes.includes(raw)) {
      showCfgMsg('warn', `${raw} 已存在`);
      return;
    }
    state.cfgTimes.push(raw);
    state.cfgTimes.sort();
    renderTimes();
    showCfgMsg('ok', `已添加 ${raw}，点击「保存并生效」后启动定时任务`);
  }

  function showCfgMsg(kind, text) {
    const box = $('advCfgMsg');
    if (!box) return;
    box.classList.remove('hidden');
    box.textContent = text;
    if (kind === 'ok') {
      box.style.background = 'rgba(52,211,153,0.12)';
      box.style.color = 'var(--up)';
      box.style.border = '1px solid rgba(52,211,153,0.35)';
    } else if (kind === 'err') {
      box.style.background = 'rgba(248,113,113,0.12)';
      box.style.color = 'var(--down)';
      box.style.border = '1px solid rgba(248,113,113,0.35)';
    } else {
      box.style.background = 'rgba(245,158,11,0.12)';
      box.style.color = 'var(--warn-text)';
      box.style.border = '1px solid rgba(245,158,11,0.35)';
    }
  }

  async function saveConfig() {
    const btn = $('advCfgSaveBtn');
    if (btn) { btn.disabled = true; btn.textContent = '保存中...'; }
    try {
      const appId = (($('advCfgAppId') && $('advCfgAppId').value) || '').trim();
      const appSecret = (($('advCfgAppSecret') && $('advCfgAppSecret').value) || '').trim();
      const prevCfg = state.config || {};
      if ((appId && !appSecret && !prevCfg.appSecretSet) || (!appId && appSecret && !prevCfg.appIdSet)) {
        showCfgMsg('err', '长图推送需要同时填写 App ID 与 App Secret');
        return;
      }
      const payload = {
        enabled: !!($('advCfgEnabled') && $('advCfgEnabled').checked),
        weekdays_only: !!($('advCfgWeekdays') && $('advCfgWeekdays').checked),
        top_n: Number(($('advCfgTopN') && $('advCfgTopN').value) || 5),
        push_format: (($('advCfgFormat') && $('advCfgFormat').value) || 'image'),
        times: state.cfgTimes,
        webhook: (($('advCfgWebhook') && $('advCfgWebhook').value) || '').trim(),
        secret: (($('advCfgSecret') && $('advCfgSecret').value) || '').trim(),
        app_id: appId,
        app_secret: appSecret,
      };
      const res = await fetch(`${optBase()}/api/feishu/config`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      const data = await res.json();
      if (!res.ok || data.ok === false) {
        showCfgMsg('err', data.error || data.detail || `HTTP ${res.status}`);
        addLog('err', `飞书配置保存失败：${data.error || data.detail || res.status}`);
        return;
      }
      state.config = data;
      renderConfig(data);
      showCfgMsg('ok', '保存成功，定时任务已热加载，无需重启 Python 服务');
      addLog('ok', `飞书配置已保存：${data.enabled ? '定时已启用' : '定时未启用'} · ${data.times.join(' / ') || '无时间点'}`);
      updateSchedState();
      setTimeout(closeConfig, 700);
    } catch (e) {
      showCfgMsg('err', `保存失败：${e.message}`);
      addLog('err', `飞书配置保存异常：${e.message}`);
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = '保存并生效'; }
    }
  }

  /* ------------------------------------------------------------------
   * 策略参数（投顾页可调）
   * ------------------------------------------------------------------ */
  async function getParams(force) {
    if (!force && state.params) return { ok: true, params: state.params, defaults: state.paramsDefaults };
    try {
      const res = await fetch(`${optBase()}/api/advisor/params`);
      const data = await res.json();
      if (!res.ok || data.ok === false) throw new Error(data.error || `HTTP ${res.status}`);
      state.params = data.params || null;
      state.paramsDefaults = data.defaults || null;
      return data;
    } catch (e) {
      addLog('err', `策略参数读取失败：${e.message || e}`);
      return null;
    }
  }

  function setParamValue(id, value) {
    const node = $(id);
    if (!node) return;
    node.value = value === undefined || value === null ? '' : String(value);
  }

  function setParamChecked(id, value) {
    const node = $(id);
    if (node) node.checked = !!value;
  }

  function fillParamsForm(params) {
    const ss = (params && params.single_side) || {};
    const sp = (params && params.spread) || {};
    const d = (params && params.display) || {};
    setParamValue('advParamsEntryBuffer', ss.entry_buffer_pct);
    setParamValue('advParamsStopBuffer', ss.stop_buffer_pct);
    setParamValue('advParamsSsTargetMode', ss.target_mode || 'wall_then_r');
    setParamValue('advParamsTargetR', ss.target_r_multiple);
    setParamValue('advParamsMinRr', ss.min_rr);
    setParamValue('advParamsStaleMinutes', ss.stale_minutes);
    setParamValue('advParamsMaxEntryDist', ss.max_entry_distance_pct);
    setParamChecked('advParamsNegGamma', ss.enable_neg_gamma !== false);

    setParamValue('advParamsEntryTolPct', sp.entry_tolerance_pct);
    setParamValue('advParamsEntryTolMin', sp.entry_tolerance_min_points);
    setParamValue('advParamsSpTargetMode', sp.target_mode || 'p50');
    setParamValue('advParamsTargetPct', sp.target_percentile);
    setParamValue('advParamsStopMode', sp.stop_mode || 'percentile');
    setParamValue('advParamsStopPct', sp.stop_percentile);
    setParamValue('advParamsStopZ', sp.stop_z);
    setParamValue('advParamsSpMinRr', sp.min_rr);
    setParamValue('advParamsMinHist', sp.min_history_days);
    setParamValue('advParamsMinLegOi', sp.min_leg_oi);
    setParamValue('advParamsMaxOiRank', sp.max_leg_oi_rank);
    setParamValue('advParamsMinDte', sp.min_leg_dte);

    setParamChecked('advParamsShowCard', d.show_plan_in_card !== false);
    setParamChecked('advParamsShowReview', d.show_plan_in_review !== false);
    setParamChecked('advParamsShowWarn', d.show_risk_warnings !== false);
    setParamChecked('advParamsShowOptionExpr', !!d.show_option_expression);
    setParamValue('advParamsOptionDelta', d.option_delta);
  }

  function formNum(id, fallback) {
    const node = $(id);
    const v = node ? parseFloat(node.value) : NaN;
    return Number.isFinite(v) ? v : fallback;
  }

  function formChecked(id, fallback) {
    const node = $(id);
    return node ? !!node.checked : !!fallback;
  }

  function formValue(id, fallback) {
    const node = $(id);
    return node && node.value ? node.value : fallback;
  }

  function readParamsForm() {
    return {
      single_side: {
        entry_buffer_pct: formNum('advParamsEntryBuffer', 0.3),
        stop_buffer_pct: formNum('advParamsStopBuffer', 0.5),
        target_mode: formValue('advParamsSsTargetMode', 'wall_then_r'),
        target_r_multiple: formNum('advParamsTargetR', 2.0),
        min_rr: formNum('advParamsMinRr', 1.5),
        stale_minutes: formNum('advParamsStaleMinutes', 30),
        max_entry_distance_pct: formNum('advParamsMaxEntryDist', 5),
        enable_neg_gamma: formChecked('advParamsNegGamma', true),
      },
      spread: {
        entry_tolerance_pct: formNum('advParamsEntryTolPct', 0.05),
        entry_tolerance_min_points: formNum('advParamsEntryTolMin', 1.0),
        target_mode: formValue('advParamsSpTargetMode', 'p50'),
        target_percentile: formNum('advParamsTargetPct', 50),
        stop_mode: formValue('advParamsStopMode', 'percentile'),
        stop_percentile: formNum('advParamsStopPct', 5),
        stop_z: formNum('advParamsStopZ', 3),
        min_rr: formNum('advParamsSpMinRr', 1.0),
        min_history_days: formNum('advParamsMinHist', 30),
        min_leg_oi: formNum('advParamsMinLegOi', 1000),
        max_leg_oi_rank: formNum('advParamsMaxOiRank', 8),
        min_leg_dte: formNum('advParamsMinDte', 10),
      },
      display: {
        show_plan_in_card: formChecked('advParamsShowCard', true),
        show_plan_in_review: formChecked('advParamsShowReview', true),
        show_risk_warnings: formChecked('advParamsShowWarn', true),
        show_option_expression: formChecked('advParamsShowOptionExpr', false),
        option_delta: formNum('advParamsOptionDelta', 0.3),
      },
    };
  }

  function showParamsMsg(kind, text) {
    const box = $('advParamsMsg');
    if (!box) return;
    box.classList.remove('hidden');
    box.textContent = text;
    if (kind === 'ok') {
      box.style.background = 'rgba(52,211,153,0.12)';
      box.style.color = 'var(--up)';
      box.style.border = '1px solid rgba(52,211,153,0.35)';
    } else if (kind === 'err') {
      box.style.background = 'rgba(248,113,113,0.12)';
      box.style.color = 'var(--down)';
      box.style.border = '1px solid rgba(248,113,113,0.35)';
    } else {
      box.style.background = 'rgba(245,158,11,0.12)';
      box.style.color = 'var(--warn-text)';
      box.style.border = '1px solid rgba(245,158,11,0.35)';
    }
  }

  async function openParams() {
    const data = await getParams(true);
    if (!data) {
      addLog('err', '无法读取策略参数，请确认 8765 服务已启动');
      return;
    }
    fillParamsForm(data.params || {});
    const modal = $('advParamsModal');
    if (modal) modal.classList.remove('hidden');
  }

  function closeParams() {
    const modal = $('advParamsModal');
    if (modal) modal.classList.add('hidden');
    const msg = $('advParamsMsg');
    if (msg) msg.classList.add('hidden');
  }

  function resetParamsForm() {
    const defaults = state.paramsDefaults;
    if (!defaults) return;
    fillParamsForm(defaults);
    showParamsMsg('warn', '已恢复默认值，点击「保存并生效」后写入');
  }

  async function saveParams() {
    const btn = $('advParamsSaveBtn');
    if (btn) { btn.disabled = true; btn.textContent = '保存中...'; }
    try {
      const payload = readParamsForm();
      const res = await fetch(`${optBase()}/api/advisor/params`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      const data = await res.json();
      if (!res.ok || data.ok === false) throw new Error(data.error || data.detail || `HTTP ${res.status}`);
      state.params = data.params || payload;
      state.paramsDefaults = data.defaults || state.paramsDefaults;
      fillParamsForm(state.params);
      showParamsMsg('ok', '参数已保存，扫描缓存已失效，正在重新扫描...');
      addLog('ok', '策略参数已保存，下一次扫描使用新参数');
      setTimeout(() => {
        closeParams();
        fetchScan(true);
      }, 600);
    } catch (e) {
      showParamsMsg('err', `保存失败：${e.message || e}`);
      addLog('err', `策略参数保存失败：${e.message || e}`);
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = '保存并生效'; }
    }
  }

  function bindParamsModal() {
    if ($('advParamsCloseBtn')) $('advParamsCloseBtn').addEventListener('click', closeParams);
    if ($('advParamsCancelBtn')) $('advParamsCancelBtn').addEventListener('click', closeParams);
    if ($('advParamsSaveBtn')) $('advParamsSaveBtn').addEventListener('click', saveParams);
    if ($('advParamsResetBtn')) $('advParamsResetBtn').addEventListener('click', resetParamsForm);
    const modal = $('advParamsModal');
    if (modal) {
      modal.addEventListener('click', (e) => { if (e.target === modal) closeParams(); });
    }
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && modal && !modal.classList.contains('hidden')) closeParams();
    });
  }

  async function testWebhook() {
    const btn = $('advCfgTestBtn');
    if (btn) { btn.disabled = true; btn.textContent = '发送中...'; }
    try {
      const payload = {
        webhook: (($('advCfgWebhook') && $('advCfgWebhook').value) || '').trim(),
        secret: (($('advCfgSecret') && $('advCfgSecret').value) || '').trim(),
      };
      const res = await fetch(`${optBase()}/api/feishu/test`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      const data = await res.json();
      if (data.ok) {
        showCfgMsg('ok', '测试消息已发送，请到飞书群查看');
        addLog('ok', '飞书 Webhook 连接测试成功');
      } else {
        showCfgMsg('err', data.error || data.message || '测试失败');
        addLog('err', `飞书连接测试失败：${data.error || data.message || 'unknown'}`);
      }
    } catch (e) {
      showCfgMsg('err', `测试异常：${e.message}`);
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = '发送测试消息'; }
    }
  }

  /* ------------------------------------------------------------------
   * 立即推送
   * ------------------------------------------------------------------ */
  async function pushNow() {
    if (state.pushing) return;
    if (!state.data) {
      addLog('warn', '尚未完成扫描，请先点击「重新扫描」');
      return;
    }
    const cfg = await getConfig(true);
    if (!cfg || !cfg.webhookSet) {
      addLog('warn', '尚未配置飞书 Webhook，请先在「飞书定时配置」中填写');
      openConfig();
      return;
    }
    state.pushing = true;
    const btn = $('advPushBtn');
    if (btn) btn.disabled = true;
    setPushState('loading', '推送中...');

    const all = state.data.opportunities || [];
    const chosen = all.filter((o) => state.selected.has(o.symbol));
    const symbols = (chosen.length ? chosen : all.slice(0, 5)).map((o) => o.symbol);
    const session = (() => {
      const h = new Date().getHours();
      if (h < 12) return 'pre';
      if (h < 20) return 'post';
      return 'night';
    })();
    const pushFormat = cfg.pushFormat === 'text' ? 'text' : 'image';
    let image;
    const imageReady = pushFormat === 'image' && !!(cfg.appIdSet && cfg.appSecretSet);
    if (imageReady) {
      try { image = $('advReportCanvas').toDataURL('image/png'); } catch (e) { image = undefined; }
    }

    addLog('info', `正在推送 ${symbols.length} 个品种到飞书（${pushFormat === 'image' ? '长图' : '文本卡片'}）...`);
    if (pushFormat === 'text') {
      addLog('info', '当前为文本卡片模式，本次不发送长图');
    } else if (!imageReady) {
      addLog('warn', '未配置 App ID / App Secret：长图无法上传，后端将回退文本卡片');
    } else if (!image) {
      addLog('warn', '本地长图导出失败，将由后端重新生成长图');
    }
    try {
      const res = await fetch(`${optBase()}/api/feishu/push`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ symbols, session, format: pushFormat, image }),
      });
      const data = await res.json();
      if (data.ok) {
        setPushState('ok', `已推送 ${data.pushedCount || 0} 个`);
        addLog('ok', `推送成功 · ${data.sessionLabel || session} · ${data.pushedCount || 0} 个机会 · ${data.format === 'image' ? '长图' : '文本卡片'} · code=${data.code == null ? 0 : data.code}`);
        if (data.image && data.image.attempted) {
          addLog(data.image.ok ? 'ok' : 'warn', data.image.ok ? '客户版 9:16 长图已上传并发送' : `长图未发送：${data.image.note || '未知原因'}`);
        } else if (pushFormat === 'text') {
          // 文本卡片模式：无需长图
        } else if (data.image && data.image.note) {
          addLog('warn', `长图未发送：${data.image.note}`);
        }
      } else {
        setPushState('err', '推送失败');
        addLog('err', `推送失败：${data.error || data.message || 'unknown'}${data.code != null ? ` · code=${data.code}` : ''}`);
      }
    } catch (e) {
      setPushState('err', '推送异常');
      addLog('err', `推送异常：${e.message}`);
    } finally {
      state.pushing = false;
      if (btn) btn.disabled = false;
      loadStatus();
    }
  }

  function setPushState(kind, text) {
    const node = $('advPushState');
    if (!node) return;
    node.textContent = text;
    if (kind === 'ok') node.style.color = 'var(--up)';
    else if (kind === 'err') node.style.color = 'var(--down)';
    else if (kind === 'loading') node.style.color = '#FBBF24';
    else node.style.color = 'var(--text-secondary)';
  }

  /* ------------------------------------------------------------------
   * 日志
   * ------------------------------------------------------------------ */
  function addLog(kind, text) {
    state.logs.push({ t: nowClock(), kind, text });
    if (state.logs.length > 40) state.logs = state.logs.slice(-40);
    renderLogs();
  }

  function renderLogs() {
    const box = $('advPushLog');
    if (!box) return;
    box.innerHTML = '';
    if (!state.logs.length) {
      const empty = el('div', 'text-[9.5px]', '暂无日志');
      empty.style.color = 'var(--text-muted)';
      box.append(empty);
      return;
    }
    state.logs.forEach((item) => {
      const row = el('div', 'flex items-start gap-1.5');
      const ts = el('span', 'shrink-0 tabular-nums', item.t);
      ts.style.color = 'var(--text-muted)';
      const txt = el('span', 'flex-1 break-words adv-log-' + (item.kind || 'info'), item.text);
      row.append(ts, txt);
      box.append(row);
    });
    box.scrollTop = box.scrollHeight;
  }

  return {
    init,
    setActive,
    fetchScan,
    renderReport,
    getState: () => state,
  };
})();
