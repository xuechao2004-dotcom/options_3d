'use strict';

    /* -------------------- 5.8 主应用控制器 (v6 机构级完整闭环) -------------------- */
    window.QuantApp = window.QuantApp || {};
    window.QuantApp.AppController = (() => {
      const CFG_KEY = 'opt3d_bridge_cfg_v2';
      const THEME_KEY = 'opt3d_theme_v1';
      let cfg = { optBase: 'http://127.0.0.1:8765', flowBase: 'http://127.0.0.1:8766' };
      try {
        const s = JSON.parse(localStorage.getItem(CFG_KEY) || 'null');
        if (s) cfg = Object.assign(cfg, s);
      } catch {}
      // 云端部署已停用：清理历史保存的 onrender 地址，统一回到本地服务
      if (typeof cfg.optBase === 'string' && cfg.optBase.includes('onrender.com')) cfg.optBase = 'http://127.0.0.1:8765';
      if (typeof cfg.flowBase === 'string' && cfg.flowBase.includes('onrender.com')) cfg.flowBase = 'http://127.0.0.1:8766';

      const CONF_META = {
        archived_close: { text: '置信: 归档收盘', cls: 'px-1.5 py-0.5 rounded bg-emerald-500/15 border border-emerald-500/35 text-emerald-300 font-mono text-[10px]' },
        official_eod: { text: '置信: 交易所官方EOD', cls: 'px-1.5 py-0.5 rounded bg-emerald-500/15 border border-emerald-500/35 text-emerald-300 font-mono text-[10px]' },
        official_settle: { text: '置信: 官方昨结', cls: 'px-1.5 py-0.5 rounded bg-emerald-500/15 border border-emerald-500/35 text-emerald-300 font-mono text-[10px]' },
        derived_chg: { text: '置信: 昨收反推', cls: 'px-1.5 py-0.5 rounded bg-[#4BC5F4]/15 border border-[#4BC5F4]/35 text-[#4BC5F4] font-mono text-[10px]' },
        approx_fallback: { text: '⚠ 近似兜底(已虚化)', cls: 'px-1.5 py-0.5 rounded bg-rose-500/20 border border-rose-500/45 text-rose-300 font-mono text-[10px]' },
        manual: { text: '置信: 手动快照', cls: 'px-1.5 py-0.5 rounded bg-amber-500/15 border border-amber-500/35 text-amber-300 font-mono text-[10px]' },
        session: { text: '置信: 会话初始', cls: 'px-1.5 py-0.5 rounded bg-slate-700/40 border border-slate-600/50 text-slate-300 font-mono text-[10px]' },
        sim: { text: '⚠ 仿真数据', cls: 'px-1.5 py-0.5 rounded bg-amber-500/20 border border-amber-500/45 text-amber-300 font-mono text-[10px]' }
      };

      /* ==================== 工作区持久化：刷新后恢复“我的屏” ==================== */
      const WS_KEY = 'quant_workspace_v1';
      function loadWorkspace() {
        try { return JSON.parse(localStorage.getItem(WS_KEY)) || {}; } catch (e) { return {}; }
      }
      function saveWorkspace() {
        clearTimeout(saveWorkspace._t);
        saveWorkspace._t = setTimeout(() => {
          try {
            const ws = {
              module: state.activeModule, symbol: state.symbol,
              zMetric: state.zMetric, cMetric: state.cMetric, xAxis: state.xAxis,
              logAxis: state.logAxis, autoSec: state.autoSec,
              flow: window.QuantApp.FlowModule && window.QuantApp.FlowModule.getPrefs ? window.QuantApp.FlowModule.getPrefs() : undefined
            };
            localStorage.setItem(WS_KEY, JSON.stringify(ws));
          } catch (e) { /* 隐私模式等场景静默降级 */ }
        }, 300);
      }
      function restoreWorkspace() {
        const ws = loadWorkspace();
        if (typeof ws.symbol === 'string' && ws.symbol) state.symbol = ws.symbol;
        if (['iv', 'gamma', 'cashGamma', 'gex', 'vega', 'vanna', 'volga'].includes(ws.zMetric)) state.zMetric = ws.zMetric;
        if (['silk', 'deltaIv', 'resid', 'gamma', 'vanna'].includes(ws.cMetric)) state.cMetric = ws.cMetric;
        if (['delta', 'k'].includes(ws.xAxis)) state.xAxis = ws.xAxis;
        state.logAxis = ws.logAxis === true;
        state.autoSec = [0, 15, 30, 60, 300].includes(ws.autoSec) ? ws.autoSec : 0;
        // 控件选中态同步（与 index.html 真实控件对齐）
        const zSel = document.getElementById('zMetricSelect'); if (zSel) zSel.value = state.zMetric;
        const cSel = document.getElementById('cMetricSelect'); if (cSel) cSel.value = state.cMetric;
        const logChk = document.getElementById('chkLogAxis'); if (logChk) logChk.checked = state.logAxis;
        document.querySelectorAll('#xAxisGroup button').forEach(b => {
          b.className = b.dataset.axis === state.xAxis
            ? 'h-full px-2 rounded bg-[#2563EB] text-white font-semibold cursor-pointer transition'
            : 'h-full px-2 rounded text-slate-400 hover:text-white cursor-pointer transition';
        });
        const autoSel = document.getElementById('autoRefreshSelect');
        if (autoSel) autoSel.value = String(state.autoSec);
        setupAutoRefresh(state.autoSec);
        if (window.QuantApp.FlowModule && window.QuantApp.FlowModule.setPrefs) window.QuantApp.FlowModule.setPrefs(ws.flow);
        const startModule = ['surface', 'flow', 'macro', 'globalMacro', 'termStruct', 'advisor'].includes(ws.module) ? ws.module : 'surface';
        switchModule(startModule);
      }

      const state = {
        symbol: 'P',
        activeModule: 'surface', // 当前激活模块（热键分区 / 工作区持久化共用）
        raw: null,
        processedExpiries: [],
        openBaseline: null,
        manualBaseline: null,
        sessionBaseline: null,
        baselineMode: 'open',
        selectedExpiryIdx: 0,
        gexRadarMode: 'main',    // 'main' (盯主力 is_main) | 'selected' (盯 Greeks 表当前月)
        timeMode: 'trading', // 'trading' (244) | 'calendar' (365)
        oiMode: 'oi',        // 'oi' | 'gex'
        xAxis: 'delta',
        zMetric: 'iv',
        cMetric: 'silk',
        logAxis: false,
        hideNear: false,
        onlyActive: true,
        chart2dTab: 'smile',
        sviShift: { level: 0, skew: 0, wing: 0, term: 0 },
        strategyLegs: [],    // [{ expiryIdx, contract, strike, cp, side: 'B'|'S', qty: 1 }]
        deltaAtmHistory: [],
        autoSec: 0,
        countdown: 0,
        autoTimer: null,
        syncing: false,
        surfaceDate: null,    // null = 实时最新；'YYYYMMDD' = 历史归档
        dateLoading: false,   // 日期已选但曲面尚未返回（标签明确显示加载中）
        archiveDates: [],     // 当前品种可用的历史归档交易日列表（倒序，排除当天）
        archiveFetchedSym: null, // 已拉取过归档列表的品种（避免重复请求）
        archiveFetching: false,
        archiveFetchPromise: null,
        archiveFetchSym: null,
        liveTradingDay: null, // 最近一次实时拉取的交易日（用于过滤重复归档）
        surfaceReqSeq: 0,     // 曲面请求序号：丢弃过期响应
        pendingDate: undefined, // 同步中再次切换日期时，排队最新一次
        pendingTimeMode: undefined,
        customBaselineDate: null, // 'YYYYMMDD' 指定日期基准
        customBaseline: null,
        customBaseSym: null,
        baselineSeq: 0,       // 基准异步加载序号
        baselineErr: null,
        archiveRawCache: {},  // `${sym}_${date}` -> 原始归档 JSON（严格数据，无仿真）
        // 区间回放（离散交易日帧，不做跨日插值）
        play: {
          active: false,
          playing: false,
          speed: 1,
          pos: 0,
          frames: [],
          range: null,        // { start: 'YYYYMMDD', end: 'YYYYMMDD' } 升序
          timer: null,
          seq: 0,
          preloading: false,
          preloadDone: 0,
          preloadTotal: 0,
          skipped: [],
          savedDate: null,
          savedOpenBaseline: null,
          savedDeltaHistory: null,
          savedDeltaSource: null,
          savedAutoSec: 0,
          autoWasOn: false,
          scale: null,
          captureScale: false
        }
      };
      const CUSTOM_BASE_KEY = sym => `opt3d_custom_base_v1_${sym}`;
      const PLAY_RANGE_KEY = 'opt3d_surface_play_range_v1';
      const MAX_PLAY_DAYS = 120;
      const PLAY_FRAME_MS = 1000;

      const GAMMA_SCALE = 1e4; // Gamma ×10⁻⁴ 显示口径
      const Z_BAR_MAX_H = 4.1 * 0.28; // OI/GEX 柱最高占 3D 坐标盒高度 28%

      function getCurrentTheme() {
        return document.documentElement.dataset.theme === 'light' ? 'light' : 'dark';
      }

      function updateThemeToggle() {
        const btn = document.getElementById('btnThemeToggle');
        const label = document.getElementById('themeToggleLabel');
        if (!btn || !label) return;
        const light = getCurrentTheme() === 'light';
        label.textContent = light ? '深色' : '浅色';
        btn.setAttribute('aria-pressed', light ? 'true' : 'false');
        btn.setAttribute('aria-label', light ? '切换到深色主题' : '切换到浅色主题');
      }

      function applyTheme(theme) {
        const next = theme === 'light' ? 'light' : 'dark';
        document.documentElement.dataset.theme = next;
        document.documentElement.classList.toggle('dark', next === 'dark');
        document.documentElement.classList.toggle('light', next === 'light');
        try { localStorage.setItem(THEME_KEY, next); } catch {}
        updateThemeToggle();
        // 异动雷达 chip 主题化：inline style 优先级最高，避免 Tailwind/CDN 覆写
        try {
          const isLight = next === 'light';
          const PAL = isLight ? {
            fn_a: '#FEF2F2', fn_b: '#FECACA', fn_fg: '#B91C1C',
            fn_fo: '#FEE2E2', fn_fo_fg: '#991B1B',
            pt_a: '#FFFBEB', pt_b: '#FDE68A', pt_fg: '#B45309',
            pt_fo: '#F1F5F9', pt_fo_b: '#CBD5E1', pt_fo_fg: '#475569'
          } : {
            fn_a: 'rgba(239,68,68,0.15)', fn_b: 'rgba(239,68,68,0.40)', fn_fg: '#FCA5A5',
            fn_fo: 'rgba(239,68,68,0.08)', fn_fo_fg: '#F87171',
            pt_a: 'rgba(245,158,11,0.12)', pt_b: 'rgba(245,158,11,0.32)', pt_fg: '#FCD34D',
            pt_fo: 'rgba(100,116,139,0.18)', pt_fo_b: 'rgba(100,116,139,0.30)', pt_fo_fg: '#94A3B8'
          };
          document.querySelectorAll('#tsRadarExpanded .ts-alert-chip').forEach(c => {
            const txt = c.textContent || '';
            const isFlipped = txt.includes('翻负') || txt.includes('翻正') || c.style.backgroundColor?.includes('239');
            const isFinished = txt.includes('已结束');
            if (isFlipped && !isFinished) c.style.cssText = 'padding:2px 6px;border-radius:4px;font-size:9.5px;font-family:"JetBrains Mono",ui-monospace,monospace;border:1px solid ' + PAL.fn_b + ';cursor:pointer;background:' + PAL.fn_a + ';color:' + PAL.fn_fg + ';white-space:nowrap;line-height:1.4;transition:filter 0.15s, transform 0.1s;';
            else if (isFlipped) c.style.cssText = 'padding:2px 6px;border-radius:4px;font-size:9.5px;font-family:"JetBrains Mono",ui-monospace,monospace;border:1px solid ' + PAL.fn_b + ';cursor:pointer;background:' + PAL.fn_fo + ';color:' + PAL.fn_fo_fg + ';opacity:0.75;white-space:nowrap;line-height:1.4;transition:filter 0.15s, transform 0.1s;';
            else if (!isFinished) c.style.cssText = 'padding:2px 6px;border-radius:4px;font-size:9.5px;font-family:"JetBrains Mono",ui-monospace,monospace;border:1px solid ' + PAL.pt_b + ';cursor:pointer;background:' + PAL.pt_a + ';color:' + PAL.pt_fg + ';white-space:nowrap;line-height:1.4;transition:filter 0.15s, transform 0.1s;';
            else c.style.cssText = 'padding:2px 6px;border-radius:4px;font-size:9.5px;font-family:"JetBrains Mono",ui-monospace,monospace;border:1px solid ' + PAL.pt_fo_b + ';cursor:pointer;background:' + PAL.pt_fo + ';color:' + PAL.pt_fo_fg + ';opacity:0.85;white-space:nowrap;line-height:1.4;transition:filter 0.15s, transform 0.1s;';
          });
          // 容器
          const bar = document.getElementById('tsRadarBar');
          const exp = document.getElementById('tsRadarExpanded');
          if (bar) bar.style.background = isLight ? '#FFFFFF' : '';
          if (exp) { exp.style.background = isLight ? '#F8FAFC' : ''; exp.style.borderTopColor = isLight ? '#E2E8F0' : ''; }
        } catch(e) {}
        if (state.processedExpiries.length) rebuildAllViews();
        else window.QuantApp.Charts2D.drawDeltaSpark(state.deltaAtmHistory);
        window.QuantApp.FlowModule.refreshTheme();
        if (window.QuantApp.MacroModule && window.QuantApp.MacroModule.refreshTheme) window.QuantApp.MacroModule.refreshTheme();
        // 主题总线：全球宏观与期限结构同步重绘，避免停留在旧主题配色
        if (window.QuantApp.GlobalMacroModule && window.QuantApp.GlobalMacroModule.refreshTheme) window.QuantApp.GlobalMacroModule.refreshTheme();
        if (window.QuantApp.TermStructModule && window.QuantApp.TermStructModule.refreshTheme) window.QuantApp.TermStructModule.refreshTheme();
      }

      function getManualKey(sym) { return `opt3d_manual_base_v3_${sym}`; }
      function loadManualBaseline(sym) {
        try { return JSON.parse(localStorage.getItem(getManualKey(sym)) || 'null'); } catch { return null; }
      }
      function saveManualBaseline(sym, snap) {
        try {
          if (snap) localStorage.setItem(getManualKey(sym), JSON.stringify(snap));
          else localStorage.removeItem(getManualKey(sym));
        } catch {}
      }

      function getExpiryT(ex) {
        return window.QuantApp.Charts2D.getT(ex, state.timeMode);
      }

      function processExpiries(rawExpiries) {
        return (rawExpiries || []).map(ex => {
          const T = getExpiryT(ex);
          const svi = window.QuantApp.QuantMath.fitSviSlice(ex.strikes, ex.forward, T);
          return Object.assign({}, ex, { svi });
        });
      }

      function getActiveBaseline() {
        if (state.baselineMode === 'custom') return state.customBaseline || null;
        if (state.baselineMode === 'open') {
          if (state.openBaseline) return state.openBaseline;
          // 归档视图没有前收归档时保持无基准，禁止用当前帧/会话基准冒充
          if (state.surfaceDate) return null;
        }
        if (state.baselineMode === 'manual' && state.manualBaseline) return state.manualBaseline;
        return state.sessionBaseline || state.openBaseline || null;
      }

      /* ---------- 交易日历 / 基准 / 回放共用的小工具（YYYYMMDD ↔ YYYY-MM-DD） ---------- */
      function ymdToDash(d) { return d ? `${d.slice(0, 4)}-${d.slice(4, 6)}-${d.slice(6, 8)}` : ''; }
      function dashToYmd(d) { return d ? d.replace(/-/g, '') : ''; }
      function fmtMd(ymd) { return ymd ? `${ymd.slice(4, 6)}-${ymd.slice(6, 8)}` : '--'; }
      function todayYmd() {
        const n = new Date();
        return `${n.getFullYear()}${String(n.getMonth() + 1).padStart(2, '0')}${String(n.getDate()).padStart(2, '0')}`;
      }
      function effectiveViewDate() {
        return state.surfaceDate || state.liveTradingDay || todayYmd();
      }
      function getArchivePrevDate(date) {
        const arr = state.archiveDates || [];
        if (!date) return null;
        const i = arr.indexOf(date);
        if (i >= 0) return i + 1 < arr.length ? arr[i + 1] : null;
        return arr.find(d => d < date) || null;
      }
      function loadCustomBaselineDate(sym) {
        try { return localStorage.getItem(CUSTOM_BASE_KEY(sym)) || null; } catch { return null; }
      }
      function saveCustomBaselineDate(sym, date) {
        try {
          if (date) localStorage.setItem(CUSTOM_BASE_KEY(sym), date);
          else localStorage.removeItem(CUSTOM_BASE_KEY(sym));
        } catch {}
      }
      function loadPlayRange() {
        try {
          const v = JSON.parse(localStorage.getItem(PLAY_RANGE_KEY) || 'null');
          if (v && /^\d{8}$/.test(v.start) && /^\d{8}$/.test(v.end) && v.start <= v.end) return v;
        } catch {}
        return null;
      }
      function savePlayRange(range) {
        try {
          if (range) localStorage.setItem(PLAY_RANGE_KEY, JSON.stringify(range));
          else localStorage.removeItem(PLAY_RANGE_KEY);
        } catch {}
      }
      function getRangeDates(range) {
        if (!range) return [];
        return (state.archiveDates || [])
          .filter(d => d >= range.start && d <= range.end)
          .slice()
          .sort();
      }
      function defaultPlayRange(n) {
        const latest = state.archiveDates || [];
        if (!latest.length) return null;
        const take = latest.slice(0, Math.max(2, n || 20));
        return { start: take[take.length - 1], end: take[0] };
      }
      /**
       * 严格读取某交易日归档（带缓存）。失败抛错，绝不回退仿真。
       * 与曲面查看共用同一份原始 expiries，SVI 由 processExpiries 按当前口径重算。
       */
      async function getArchiveRaw(date) {
        const key = `${state.symbol}_${date}`;
        const hit = state.archiveRawCache[key];
        if (hit) return hit;
        const raw = await window.QuantApp.DataEngine.fetchArchiveRaw(state.symbol, date, state.timeMode, cfg.optBase);
        state.archiveRawCache[key] = raw;
        const keys = Object.keys(state.archiveRawCache);
        if (keys.length > 180) delete state.archiveRawCache[keys[0]];
        return raw;
      }
      function buildArchiveBaseline(raw, date, source) {
        // Phase 3 双轨口径标注：surface_hist_archive = 交易所官方 EOD（结算价），
        // surface_snapshot_archive = 新浪收盘定格（收盘价），展示与置信度必须区分
        const isOfficial = raw && (raw.dataSource === 'surface_hist_archive' || raw.quoteSource === 'surface_hist_archive');
        const conf = isOfficial ? 'official_eod' : 'archived_close';
        const tag = isOfficial ? '交易所官方EOD' : '归档收盘';
        return {
          label: source === 'custom_date'
            ? `指定基准 (${fmtMd(date)} ${tag})`
            : `前收基准 (${fmtMd(date)} ${tag})`,
          timestamp: `${fmtMd(date)} ${tag}`,
          source,
          confidence: conf,
          dataSource: isOfficial ? 'exchange_official_eod' : 'sina_snapshot_eod',
          tradingDay: date,
          expiries: processExpiries(raw.expiries)
        };
      }

      function refreshBaselineDependentUI() {
        if (state.play.active || !state.processedExpiries.length) return;
        rebuildAllViews();
      }

      /**
       * 归档视图的「开盘基准(昨收)」：取当前日期之前最近一个可用归档日。
       * 严格数据：读取失败则明确无基准，不降级仿真、不挪用当前帧。
       */
      async function resolveArchivedOpenBaseline(date) {
        const seq = ++state.baselineSeq;
        state.baselineErr = null;
        if (!date) { state.openBaseline = null; return; }
        const prev = getArchivePrevDate(date);
        if (!prev) {
          state.openBaseline = null;
          state.baselineErr = '无更早归档可作为前收基准';
          refreshBaselineDependentUI();
          return;
        }
        try {
          const raw = await getArchiveRaw(prev);
          if (seq !== state.baselineSeq) return;
          state.openBaseline = buildArchiveBaseline(raw, prev, 'archived_prev_close');
        } catch (e) {
          if (seq !== state.baselineSeq) return;
          state.openBaseline = null;
          state.baselineErr = `前收 ${fmtMd(prev)} 归档读取失败`;
        }
        refreshBaselineDependentUI();
      }

      /** 指定日期基准：只持久化日期，每次按需严格读取归档并重算 SVI */
      async function resolveCustomBaseline() {
        const seq = ++state.baselineSeq;
        const d = state.customBaselineDate;
        state.baselineErr = null;
        if (!d) {
          state.customBaseline = null;
          state.baselineErr = '未选择基准日';
          refreshBaselineDependentUI();
          return;
        }
        const eff = effectiveViewDate();
        if (d >= eff) {
          state.customBaseline = null;
          state.baselineErr = `基准日 ${fmtMd(d)} 必须早于当前交易日 ${fmtMd(eff)}`;
          refreshBaselineDependentUI();
          return;
        }
        try {
          const raw = await getArchiveRaw(d);
          if (seq !== state.baselineSeq) return;
          state.customBaseline = buildArchiveBaseline(raw, d, 'custom_date');
        } catch (e) {
          if (seq !== state.baselineSeq) return;
          state.customBaseline = null;
          state.baselineErr = `基准日 ${fmtMd(d)} 归档读取失败`;
        }
        refreshBaselineDependentUI();
      }

      function applyCustomBaselineDate(ymd) {
        const eff = effectiveViewDate();
        if (!ymd || ymd >= eff) {
          state.baselineErr = `基准日必须早于当前交易日 ${fmtMd(eff)}`;
          refreshBaselineDependentUI();
          return false;
        }
        state.customBaselineDate = ymd;
        saveCustomBaselineDate(state.symbol, ymd);
        state.baselineMode = 'custom';
        const sel = document.getElementById('baselineModeSelect');
        if (sel) sel.value = 'custom';
        resolveCustomBaseline();
        return true;
      }

      function switchBaselineMode(mode) {
        state.baselineMode = mode;
        state.baselineErr = null;
        const sel = document.getElementById('baselineModeSelect');
        if (sel) sel.value = mode;
        if (mode === 'custom') {
          if (state.customBaselineDate) resolveCustomBaseline();
          else { rebuildAllViews(); openSurfaceCalendar('baseline', { revertOnCancel: true }); }
          return;
        }
        if (mode === 'open') {
          if (state.surfaceDate) { state.openBaseline = null; resolveArchivedOpenBaseline(state.surfaceDate); }
          else if (!state.openBaseline) syncSurface(state.symbol, true);
          else rebuildAllViews();
          return;
        }
        if (mode === 'manual' && !state.manualBaseline && state.processedExpiries.length) {
          const nowStr = new Date().toTimeString().slice(0, 5);
          state.manualBaseline = {
            label: `手动基准 ${nowStr}`,
            timestamp: nowStr,
            source: 'manual',
            confidence: 'manual',
            expiries: JSON.parse(JSON.stringify(getEffectiveExpiries()))
          };
          saveManualBaseline(state.symbol, state.manualBaseline);
        }
        rebuildAllViews();
      }

      /** 精确 SVI 情景推演：按目标 ATM IV 反解精确 a 值，真实体现偏度/凸度/期限扭转 */
      function applySviShift(ex, idx, count) {
        const svi = ex.svi;
        const { level, skew, wing, term } = state.sviShift;
        if (level === 0 && skew === 0 && wing === 0 && term === 0) return svi;

        const T = getExpiryT(ex);
        const termFrac = count > 1 ? (idx / (count - 1) - 0.5) : 0;
        const atm0 = window.QuantApp.QuantMath.sviIv(0, T, svi);
        const atmTarget = Math.max(0.02, atm0 + (level + term * termFrac) / 100.0);

        const newB = Math.max(0.002, svi.b + wing);
        const newRho = Math.max(-0.95, Math.min(0.95, svi.rho + skew));
        const m = svi.m;
        const sig = svi.sigma;
        const wAtmTarget = atmTarget * atmTarget * T;
        const wingAt0 = newB * (newRho * (-m) + Math.sqrt(m * m + sig * sig));
        const newA = wAtmTarget - wingAt0;

        return {
          a: newA,
          b: newB,
          rho: newRho,
          m,
          sigma: sig,
          rmseBp: svi.rmseBp,
          weighted: svi.weighted
        };
      }

      function getEffectiveExpiries() {
        const n = state.processedExpiries.length;
        return state.processedExpiries.map((ex, i) => Object.assign({}, ex, { svi: applySviShift(ex, i, n) }));
      }

      function computeSliceMetrics(ex, r) {
        const T = getExpiryT(ex);
        const atm = window.QuantApp.QuantMath.sviIv(0, T, ex.svi) * 100;
        const k25c = Math.log(window.QuantApp.QuantMath.solveStrikeForCallDelta(0.25, ex.forward, T, r, ex.svi) / ex.forward);
        const k25p = Math.log(window.QuantApp.QuantMath.solveStrikeForCallDelta(0.75, ex.forward, T, r, ex.svi) / ex.forward);
        const iv25c = window.QuantApp.QuantMath.sviIv(k25c, T, ex.svi) * 100;
        const iv25p = window.QuantApp.QuantMath.sviIv(k25p, T, ex.svi) * 100;
        return { atm, rr: iv25c - iv25p, bf: 0.5 * (iv25c + iv25p) - atm };
      }

      function isTradingTimeNow() {
        const now = new Date();
        const wd = now.getDay();
        if (wd === 0) return false;
        const hm = now.getHours() * 60 + now.getMinutes();
        if (wd === 6) return hm <= 2 * 60 + 30;
        return (hm >= 9 * 60 && hm <= 11 * 60 + 30) || (hm >= 13 * 60 + 30 && hm <= 15 * 60) || hm >= 21 * 60 || hm <= 2 * 60 + 30;
      }

      async function syncSurface(sym, forceNoCache) {
        if (state.syncing) {
          // 记录最后一次点击，当前请求结束后自动跟进，避免快速切品种/切日期被静默丢弃
          state.pendingSymbol = sym;
          state.pendingForce = !!forceNoCache;
          state.pendingDate = state.surfaceDate;
          state.pendingTimeMode = state.timeMode;
          state.surfaceReqSeq++;   // 使在途响应失效，避免旧日期短暂覆盖新选择
          return;
        }
        state.syncing = true;
        const lbl = document.getElementById('syncBtnLabel');
        const icon = document.getElementById('syncIcon');
        if (lbl) lbl.textContent = '同步中...';
        if (icon) icon.classList.add('animate-spin');

        const isNewSym = sym !== state.symbol;
        if (isNewSym && (state.play.active || state.play.preloading)) stopPlayback({ restore: false, silent: true });
        state.symbol = sym;
        // 品种单一事实源：无论是否新品种，只要期限结构模块品种不一致就同步（覆盖 TS→Surface 反向同步与边缘场景）
        if (window.QuantApp.TermStructModule && window.QuantApp.TermStructModule.syncSymbol
            && window.QuantApp.TermStructModule.state && window.QuantApp.TermStructModule.state.symbol !== sym) {
          try { window.QuantApp.TermStructModule.syncSymbol(sym); } catch (e) { console.warn('[syncSurface] TS 品种同步失败', e); }
        }

        if (isNewSym) {
          // 切品种时先重置日期到实时，避免带旧日期请求新品种归档
          state.surfaceDate = null;
          state.selectedExpiryIdx = 0;
          state.deltaAtmHistory = [];
          state.deltaSource = null;
          state.sessionBaseline = null;
          state.strategyLegs = [];
          state.openBaseline = null;
          state.customBaseline = null;
          state.customBaseSym = sym;
          state.customBaselineDate = loadCustomBaselineDate(sym);
          state.archiveRawCache = {};
          state.archiveDates = [];
          state.archiveFetchedSym = null;
        } else if (state.customBaseSym !== sym) {
          state.customBaseSym = sym;
          state.customBaselineDate = loadCustomBaselineDate(sym);
          state.customBaseline = null;
        }

        saveWorkspace();
        const nocache = forceNoCache || document.getElementById('toggleNoCacheTop').checked;
        const reqSeq = ++state.surfaceReqSeq;
        const reqDate = state.surfaceDate;
        const reqTimeMode = state.timeMode;

        try {
          const data = await window.QuantApp.DataEngine.sync(sym, cfg, nocache, reqTimeMode, reqDate);
          if (reqSeq !== state.surfaceReqSeq) return;   // 已有更新的选择，丢弃过期响应
          state.raw = data;
          state.dateLoading = false;
          if (reqDate === null && data.tradingDay) state.liveTradingDay = data.tradingDay;
          state.processedExpiries = processExpiries(data.expiries);
          updateSurfaceDateUI();   // 同步「实时 / YY-MM-DD 归档」标签与箭头禁用态

          // 每个品种首次加载时拉一次归档列表（首屏也生效，不依赖等一次品种切换）
          if (state.archiveFetchedSym !== sym) {
            state.archiveFetchedSym = sym;
            fetchArchiveDates(sym);
          }

          state.manualBaseline = loadManualBaseline(sym);
          if (data.openBaseline && Array.isArray(data.openBaseline.expiries) && data.openBaseline.expiries.length) {
            state.openBaseline = {
              label: data.openBaseline.label || '开盘基准 (昨收)',
              timestamp: data.openBaseline.timestamp || '昨收',
              source: data.openBaseline.source || 'prev_close',
              confidence: data.openBaseline.confidence || 'derived_chg',
              expiries: processExpiries(data.openBaseline.expiries)
            };
          } else {
            state.openBaseline = null;
          }
          if (!state.sessionBaseline) {
            state.sessionBaseline = {
              label: `会话基准 ${data.timestamp.slice(-8, -3)}`,
              timestamp: data.timestamp.slice(-8, -3),
              source: 'session',
              confidence: 'session',
              expiries: JSON.parse(JSON.stringify(state.processedExpiries))
            };
          }

          // 归档视图没有服务端 openBaseline：按「前一交易日归档收盘」重建基准
          state.baselineSeq++;   // 先让旧基准请求失效
          if (state.baselineMode === 'custom') {
            resolveCustomBaseline();
          } else if (state.surfaceDate && state.baselineMode === 'open') {
            state.openBaseline = null;
            resolveArchivedOpenBaseline(state.surfaceDate);
          }

          updateTopBadges(data);
          rebuildAllViews();
        } finally {
          state.syncing = false;
          if (lbl) lbl.textContent = '手动刷新';
          if (icon) icon.classList.remove('animate-spin');
          const nextSym = state.pendingSymbol;
          const nextForce = state.pendingForce;
          const hasPending = (state.pendingDate !== undefined) || (state.pendingTimeMode !== undefined);
          state.pendingSymbol = null;
          state.pendingForce = false;
          state.pendingDate = undefined;
          state.pendingTimeMode = undefined;
          if (nextSym && nextSym !== state.symbol) syncSurface(nextSym, nextForce);
          else if (hasPending) syncSurface(state.symbol, true);
        }
      }

      function updateTopBadges(data) {
        const meta = window.QuantApp.SymbolCatalog.get(data.symbol);
        const style = data.optionStyle || meta.style || 'AMERICAN';
        const mult = data.contractMultiplier || meta.mult || 10;

        document.getElementById('activeSymCode').textContent = data.symbol;
        document.getElementById('activeSymName').textContent = data.name || meta.name;
        document.getElementById('activeSymEx').textContent = data.exchange || meta.exchange;

        const styleEl = document.getElementById('activeSymStyle');
        if (styleEl) {
          styleEl.textContent = style === 'AMERICAN' ? '美式' : '欧式';
          styleEl.className = style === 'AMERICAN'
            ? 'px-1 py-0.2 rounded text-[9px] font-mono bg-[#63E3C8]/15 text-[#63E3C8] border border-[#63E3C8]/30'
            : 'px-1 py-0.2 rounded text-[9px] font-mono bg-[#4BC5F4]/15 text-[#4BC5F4] border border-[#4BC5F4]/30';
        }

        const dot = document.getElementById('channelDot');
        const txt = document.getElementById('channelText');
        const mEl = document.getElementById('channelMeta');
        const diagCh = document.getElementById('diagChannel');
        const diagPricing = document.getElementById('diagPricing');
        const diagOb = document.getElementById('diagOpenBase');
        const diagQual = document.getElementById('diagQuality');
        document.getElementById('strategyMultTag').textContent = `乘数 ${mult}`;

        // 品种身份 + 行情截取时间 / 本地抓取时间（明确区分基准日期，避免把 12-03 收盘误认为最新数据）
        // 主力合约按 is_main 动态识别，不再写死取 expiries[0]
        const mainExp = (data.expiries && data.expiries.find(e => e.is_main))
          || (data.expiries && data.expiries[0]) || null;
        const quoteTime = data.quoteTime || '';
        const fetchTime = data.fetchTime || data.timestamp || '';
        const quoteClock = data.quoteClock || (quoteTime ? quoteTime.slice(11, 19) : '');
        const shortTs = s => !s ? '--' : (s.length >= 19 ? s.slice(5, 19) : s);

        const idCode = document.getElementById('surfaceIdentityCode');
        const idName = document.getElementById('surfaceIdentityName');
        const idMeta = document.getElementById('surfaceIdentityMeta');
        const quoteEl = document.getElementById('quoteTimeLabel');
        const fetchEl = document.getElementById('fetchTimeLabel');
        const freshEl = document.getElementById('dataFreshBadge');
        if (idCode) idCode.textContent = data.symbol || '--';
        if (idName) idName.textContent = data.name || meta.name || '--';
        if (idMeta) {
          const dteTxt = mainExp && Number.isFinite(Number(mainExp.dte)) ? ` · ${Math.round(Number(mainExp.dte))}D` : '';
          idMeta.textContent = `${data.exchange || meta.exchange || '--'} · ${style === 'AMERICAN' ? '美式' : '欧式'} · ${mainExp ? `主力 ${mainExp.contract}` : '合约 --'}${dteTxt}`;
        }
        if (quoteEl) {
          quoteEl.textContent = shortTs(quoteTime);
          quoteEl.title = quoteTime || '后端未返回行情截取时间';
        }
        if (fetchEl) {
          fetchEl.textContent = shortTs(fetchTime);
          fetchEl.title = fetchTime || '本地抓取时间未知';
        }
        if (freshEl) {
          let freshText = '无行情时间';
          let freshCls = 'px-2 py-0.5 rounded bg-slate-700/40 border border-slate-600/40 text-slate-300 text-[10px] font-semibold';
          const qHm = quoteClock ? quoteClock.slice(0, 5) : '';
          const qMin = qHm ? parseInt(qHm.slice(0, 2), 10) * 60 + parseInt(qHm.slice(3, 5), 10) : null;
          const isNightQuote = qMin !== null && (qMin >= 21 * 60 || qMin <= 2 * 60 + 30);
          const qDate = data.quoteDate || (quoteTime ? quoteTime.slice(0, 10) : '');
          const qTs = qDate && quoteClock ? new Date(`${qDate}T${quoteClock}`).getTime() : NaN;
          const lagSec = Number.isFinite(qTs) ? Math.max(0, Math.round((Date.now() - qTs) / 1000)) : null;
          if (data.simulated) {
            freshText = '仿真数据';
            freshCls = 'px-2 py-0.5 rounded bg-slate-700/40 border border-slate-600/40 text-slate-300 text-[10px] font-semibold';
          } else if (!quoteTime) {
            freshText = '行情时间缺失';
            freshCls = 'px-2 py-0.5 rounded bg-rose-500/15 border border-rose-500/40 text-rose-300 text-[10px] font-semibold';
          } else if (isTradingTimeNow() && lagSec !== null && lagSec <= 120) {
            freshText = '盘中实时';
            freshCls = 'px-2 py-0.5 rounded bg-emerald-500/15 border border-emerald-500/40 text-emerald-300 text-[10px] font-semibold';
          } else if (isTradingTimeNow() && lagSec !== null && lagSec > 120) {
            freshText = `行情延迟 ${Math.max(1, Math.round(lagSec / 60))}m`;
            freshCls = 'px-2 py-0.5 rounded bg-rose-500/15 border border-rose-500/40 text-rose-300 text-[10px] font-semibold';
          } else {
            freshText = isNightQuote ? '夜盘收盘快照' : '日盘收盘快照';
            freshCls = 'px-2 py-0.5 rounded bg-amber-500/15 border border-amber-500/40 text-amber-300 text-[10px] font-semibold';
          }
          if (data.cached && !data.simulated) freshText += ' · 缓存';
          freshEl.textContent = freshText;
          freshEl.className = freshCls;
        }
        const diagClock = document.getElementById('diagClock');
        if (diagClock) {
          diagClock.textContent = `行情 ${quoteClock ? quoteClock.slice(0, 5) : '--'} · 抓取 ${fetchTime ? fetchTime.slice(-8) : '--'}`;
          diagClock.title = `行情截取 ${quoteTime || '--'} · 本地抓取 ${fetchTime || '--'}`;
        }

        if (data.channelMode === 'same_origin' || data.channelMode === 'local_bridge') {
          dot.className = 'w-2 h-2 rounded-full bg-emerald-400 dot-emerald shrink-0';
          txt.className = 'font-semibold text-emerald-400 truncate';
          txt.textContent = data.channelMode === 'same_origin' ? '通道A · 同源直连 v6' : '通道A · 本地Python v6';
          diagCh.textContent = `本地v6 (${data.probeMs || 0}ms / ${data.fetchMs || data.elapsedMs || 0}ms)`;
          diagCh.className = 'text-right text-emerald-400 font-semibold truncate';
        } else {
          dot.className = 'w-2 h-2 rounded-full bg-amber-400 dot-amber shrink-0';
          txt.className = 'font-semibold text-amber-300 truncate';
          txt.textContent = '通道C · SVI 仿真兜底';
          diagCh.textContent = '前端 SVI 仿真引擎';
          diagCh.className = 'text-right text-amber-300 font-semibold truncate';
        }
        mEl.textContent = `${data.fetchMs || data.elapsedMs || 0}ms`;

        const modelTag = style === 'AMERICAN' ? 'BAW 美式' : 'Black-76 欧式';
        const basisTag = state.timeMode === 'trading' ? '244交易日' : '365自然日';
        diagPricing.textContent = `${modelTag} · ${basisTag} · ×${mult}`;

        const activeBase = getActiveBaseline();
        if (activeBase) {
          const cm = CONF_META[activeBase.confidence] || CONF_META.derived_chg;
          diagOb.textContent = `${activeBase.timestamp} (${cm.text.replace('置信: ', '')})`;
        } else if (state.baselineMode === 'custom') {
          diagOb.textContent = state.baselineErr || '指定基准不可用';
        } else if (state.surfaceDate) {
          diagOb.textContent = state.baselineErr || '该日无前收归档基准';
        } else {
          diagOb.textContent = '未获取到昨收基准';
        }

        const hv = data.hv || {};
        const hvStr = [hv.hv10, hv.hv20, hv.hv60].map(v => typeof v === 'number' ? (v * 100).toFixed(0) : '--').join('/');
        diagQual.textContent = `滤脏点 ${data.dirtyFilteredCount || 0} · HV ${hvStr}%`;
      }

      function syncIvOnlyLayerControls() {
        const ivMode = state.zMetric === 'iv';
        // 盘口误差棒只属于盘中实时行情；历史归档/回放没有可信买卖盘口，强制禁用
        const historical = !!state.surfaceDate;
        const hint = '仅 IV 高度模式生效';
        [['lyrBaseSurf', '基准虚线面'], ['lyrPoints', '盘口误差棒']].forEach(([id, name]) => {
          const el = document.getElementById(id);
          if (!el) return;
          const blockedByHistory = id === 'lyrPoints' && historical;
          const enabled = ivMode && !blockedByHistory;
          el.disabled = !enabled;
          el.title = !ivMode ? `${name}${hint}` : (blockedByHistory ? '历史曲面无盘口报价，仅盘中实时显示' : '');
          const label = el.closest('label');
          if (label) {
            label.classList.toggle('opacity-40', !enabled);
            label.classList.toggle('cursor-not-allowed', !enabled);
            label.classList.toggle('cursor-pointer', enabled);
          }
        });
        const btn = document.getElementById('btnToggleBaseSurf');
        if (btn) {
          btn.disabled = !ivMode;
          btn.title = ivMode ? '' : `基准虚线面${hint}`;
          btn.classList.toggle('opacity-40', !ivMode);
          btn.classList.toggle('cursor-not-allowed', !ivMode);
        }
      }

      function rebuildAllViewsUnsafe() {
        // 以可见控件为准同步高度/着色状态，避免 Colorbar 与实际下拉框脱节
        const hSel = document.getElementById('zMetricSelect');
        const cSel = document.getElementById('cMetricSelect');
        if (hSel && hSel.value) state.zMetric = hSel.value;
        if (cSel && cSel.value) state.cMetric = cSel.value;
        syncIvOnlyLayerControls();
        const expiries = getEffectiveExpiries();
        if (!expiries.length) return;
        if (state.selectedExpiryIdx >= expiries.length) state.selectedExpiryIdx = 0;

        // 近端过滤仅作用于 3D 曲面与柱状图，避免影响右侧 Greeks / SVI 表格
        const plotExpiriesRaw = state.hideNear
          ? expiries.filter(e => (e.tradingDte || e.dte || 0) >= 5)
          : expiries;
        const plotExpiries = plotExpiriesRaw.length ? plotExpiriesRaw : [expiries[0]];

        const baseObj = getActiveBaseline();
        const baseExpiries = baseObj ? baseObj.expiries : [];
        const baseConf = baseObj ? (baseObj.confidence || baseObj.source || 'session') : 'session';
        const isApproxBase = baseConf === 'approx_fallback';
        const r = state.raw ? (state.raw.riskFreeRate || 0.018) : 0.018;
        const mult = state.raw ? (state.raw.contractMultiplier || window.QuantApp.SymbolCatalog.get(state.symbol).mult) : 10;

        // 基准状态徽章 & 置信度分级标签
        const stamp = document.getElementById('baselineStampTag');
        const clr = document.getElementById('btnClearBaseline');
        const badge = document.getElementById('driftBaseBadge');
        const confBadge = document.getElementById('driftConfBadge');
        document.getElementById('baselineModeSelect').value = state.baselineMode;

        const missingOpenBase = state.baselineMode === 'open' && !state.openBaseline;
        const missingCustomBase = state.baselineMode === 'custom' && !state.customBaseline;
        if (missingOpenBase) {
          stamp.textContent = '--';
          stamp.title = state.baselineErr || '无前收基准';
          if (state.surfaceDate) {
            badge.textContent = state.baselineErr || '该日无前收归档基准 · 不显示基准面';
            confBadge.textContent = '置信: 无基准';
          } else {
            badge.textContent = '未获昨收基准 · 暂用会话基准';
            confBadge.textContent = '置信: 会话回退';
          }
          badge.className = 'px-2 py-0.5 rounded bg-rose-500/15 border border-rose-500/40 text-rose-300 font-mono font-semibold text-[10.5px]';
          confBadge.className = CONF_META.session.cls;
        } else if (missingCustomBase) {
          stamp.textContent = '--';
          stamp.title = state.baselineErr || '指定基准不可用';
          badge.textContent = state.baselineErr || '指定基准不可用';
          badge.className = 'px-2 py-0.5 rounded bg-rose-500/15 border border-rose-500/40 text-rose-300 font-mono font-semibold text-[10.5px]';
          confBadge.textContent = '置信: 无基准';
          confBadge.className = CONF_META.session.cls;
        } else if (baseObj) {
          stamp.textContent = baseObj.timestamp || '--';
          stamp.title = `${baseObj.label || '当前基准'} · 点击选择基准交易日`;
          badge.textContent = (baseObj.label || '当前基准') + (state.play.active ? ' · 回放锁定' : '');
          badge.className = state.baselineMode === 'open'
            ? 'px-2 py-0.5 rounded bg-[#4BC5F4]/15 border border-[#4BC5F4]/40 text-[#4BC5F4] font-mono font-semibold text-[10.5px]'
            : 'px-2 py-0.5 rounded bg-amber-500/15 border border-amber-500/40 text-amber-300 font-mono font-semibold text-[10.5px]';
          const cm = CONF_META[baseConf] || CONF_META.session;
          confBadge.textContent = cm.text;
          confBadge.className = cm.cls;
        }
        clr.classList.toggle('hidden', !(state.baselineMode === 'manual' && state.manualBaseline));
        const diagObEl = document.getElementById('diagOpenBase');
        if (diagObEl) {
          if (baseObj) {
            const cm = CONF_META[baseConf] || CONF_META.session;
            diagObEl.textContent = `${baseObj.timestamp || baseObj.label || '--'} (${cm.text.replace('置信: ', '')})`;
          } else if (state.baselineMode === 'custom') {
            diagObEl.textContent = state.baselineErr || '指定基准不可用';
          } else if (state.surfaceDate) {
            diagObEl.textContent = state.baselineErr || '该日无前收归档基准';
          } else {
            diagObEl.textContent = '未获取到昨收基准';
          }
        }

        // 真实无套利检验（Gatheral 蝶式 + 日历总方差单调性）
        const arbReport = window.QuantApp.QuantMath.checkArbitrage(expiries);
        updateArbitrageUI(arbReport);

        // 1. 构建 3D 网格模型
        const nx = 29, ny = Math.max(2, plotExpiries.length);
        // 盘口 Bid/Ask 是盘中报价，仅实时视图有效；历史归档/回放不显示误差棒
        const isLiveSurface = !state.surfaceDate;
        const halfW = 4.6, halfD = 3.1;
        const cells = [];
        let zMin = Infinity, zMax = -Infinity, cMin = Infinity, cMax = -Infinity;
        let maxUpBp = -9999, maxDnBp = 9999, focusInfo = '--';
        const hasBaseline = baseExpiries.length > 0;
        const includeBaseScale = hasBaseline && window.QuantApp.Surface3D.getLayer('baseSurf');
        const front = plotExpiries[0];
        // 行权价轴优先使用市场上真实挂牌的行权价，避免标注出现 8416 这类不存在的价位
        const frontStrikes = ((front && front.strikes) || []).map(s => s.strike).sort((a, b) => a - b);
        const bandStrikes = frontStrikes.filter(k => k >= front.forward * 0.86 && k <= front.forward * 1.14);
        const useRealStrikes = bandStrikes.length >= 5;
        const bandK0 = useRealStrikes ? bandStrikes[0] : 0;
        const bandK1 = useRealStrikes ? bandStrikes[bandStrikes.length - 1] : 0;
        const bandSpan = bandK1 - bandK0;

        const xTicks = state.xAxis === 'delta'
          ? [
              { label: '10D Put', wx: -halfW },
              { label: '30D Put', wx: -halfW * 0.5 },
              { label: 'ATM 50D', wx: 0 },
              { label: '30D Call', wx: halfW * 0.5 },
              { label: '10D Call', wx: halfW }
            ]
          : (state.xAxis === 'moneyness'
            ? [
                { label: '0.86F', wx: -halfW }, { label: '0.93F', wx: -halfW * 0.5 },
                { label: '1.00F', wx: 0 }, { label: '1.07F', wx: halfW * 0.5 }, { label: '1.14F', wx: halfW }
              ]
            : (useRealStrikes
              ? [0, 0.25, 0.5, 0.75, 1].map(f => {
                  const k = bandStrikes[Math.round(f * (bandStrikes.length - 1))];
                  const pos = bandSpan > 0 ? (k - bandK0) / bandSpan : f;
                  return { label: String(Math.round(k)), wx: -halfW + 2 * halfW * pos };
                })
              : [
                  { label: String(Math.round(front.forward * 0.88)), wx: -halfW },
                  { label: String(Math.round(front.forward * 0.94)), wx: -halfW * 0.5 },
                  { label: String(Math.round(front.forward)), wx: 0 },
                  { label: String(Math.round(front.forward * 1.06)), wx: halfW * 0.5 },
                  { label: String(Math.round(front.forward * 1.12)), wx: halfW }
                ]));

        for (let j = 0; j < ny; j++) {
          const ex = plotExpiries[Math.min(j, plotExpiries.length - 1)];
          const nextEx = j < ny - 1 ? plotExpiries[Math.min(j + 1, plotExpiries.length - 1)] : null;
          const bEx = baseExpiries.find(b => b.contract === ex.contract)
            || (state.baselineMode === 'open' ? null : baseExpiries[Math.min(j, baseExpiries.length - 1)]);
          const T = getExpiryT(ex);
          const F = ex.forward;
          const wz = halfD - (2 * halfD * j) / Math.max(1, ny - 1);
          const row = [];
          for (let i = 0; i < nx; i++) {
            const frac = i / (nx - 1);
            const wx = -halfW + 2 * halfW * frac;
            let K;
            if (state.xAxis === 'delta') {
              const tgtCallDelta = 0.90 - frac * 0.80;
              K = window.QuantApp.QuantMath.solveStrikeForCallDelta(tgtCallDelta, F, T, r, ex.svi);
            } else if (state.xAxis === 'moneyness') {
              K = F * (0.86 + frac * 0.28);
            } else {
              K = useRealStrikes
                ? bandK0 + frac * bandSpan
                : front.forward * (0.88 + frac * 0.24);
            }
            const k = Math.log(K / F);
            const iv = window.QuantApp.QuantMath.sviIv(k, T, ex.svi);
            const g = window.QuantApp.QuantMath.greeksB76(F, K, T, r, iv);
            const arbG = window.QuantApp.QuantMath.sviButterflyG(k, ex.svi);
            const arbBfly = arbG < -1e-4;
            const arbCal = nextEx ? (window.QuantApp.QuantMath.sviTotalVar(k, nextEx.svi) - window.QuantApp.QuantMath.sviTotalVar(k, ex.svi) < -1e-5) : false;

            const bF = bEx ? bEx.forward : F;
            const bT = bEx ? getExpiryT(bEx) : T;
            const baseIv = bEx ? window.QuantApp.QuantMath.sviIv(Math.log(K / bF), bT, bEx.svi) : iv;
            const bg = bEx ? window.QuantApp.QuantMath.greeksB76(bF, K, bT, r, baseIv) : g;
            const deltaIvBp = (iv - baseIv) * 10000;

            let nearest = null, minDk = 1e12;
            (ex.strikes || []).forEach(st => {
              const dk = Math.abs(st.strike - K);
              if (dk < minDk) { minDk = dk; nearest = st; }
            });
            const nearValid = nearest && minDk / F < 0.03;
            const residBp = nearValid ? (nearest.iv - iv) * 10000 : 0;
            const nearBidIv = nearValid ? nearest.bidIv : null;
            const nearAskIv = nearValid ? nearest.askIv : null;

            if (deltaIvBp > maxUpBp) { maxUpBp = deltaIvBp; focusInfo = `${ex.contract} K=${Math.round(K)} (+${Math.round(deltaIvBp)}bp)`; }
            if (deltaIvBp < maxDnBp) { maxDnBp = deltaIvBp; if (Math.abs(deltaIvBp) > Math.abs(maxUpBp)) focusInfo = `${ex.contract} K=${Math.round(K)} (${Math.round(deltaIvBp)}bp)`; }

            // GEX 高度：用最近挂牌行权价的 Call/Put OI 计算，保持与 2D GEX 墙一致的口径
            const netGexAtK = nearest
              ? ((nearest.callOI || 0) - (nearest.putOI || 0)) * g.gamma * mult * F * F * 0.01 / 1e4
              : 0;
            const zVal = state.zMetric === 'iv' ? iv * 100
              : state.zMetric === 'gamma' ? g.gamma * GAMMA_SCALE
              : state.zMetric === 'cashGamma' ? g.gamma * F * F * 0.01
              : state.zMetric === 'gex' ? netGexAtK // 保留符号：+GEX 在零轴上方，-GEX 在下方
              : state.zMetric === 'vega' ? g.vega
              : state.zMetric === 'vanna' ? g.vanna : g.volga;
            const baseZVal = state.zMetric === 'iv' ? baseIv * 100
              : state.zMetric === 'gamma' ? bg.gamma * GAMMA_SCALE
              : state.zMetric === 'cashGamma' ? bg.gamma * bF * bF * 0.01
              : state.zMetric === 'gex' ? zVal
              : state.zMetric === 'vega' ? bg.vega
              : state.zMetric === 'vanna' ? bg.vanna : bg.volga;
            const colorMetric = state.zMetric === 'gex' ? 'gex' : state.cMetric;
            const cVal = colorMetric === 'gex' ? netGexAtK
              : colorMetric === 'silk' ? zVal
              : colorMetric === 'deltaIv' ? deltaIvBp
              : colorMetric === 'resid' ? residBp
              : colorMetric === 'gamma' ? g.gamma * GAMMA_SCALE : g.vanna;

            // Symlog：sign(z)*log1p(|z|)，只作用于几何高度，Colorbar 仍显示原始单位
            const zPlot = state.logAxis ? Math.sign(zVal) * Math.log1p(Math.abs(zVal)) : zVal;
            const baseZPlot = state.logAxis ? Math.sign(baseZVal) * Math.log1p(Math.abs(baseZVal)) : baseZVal;

            zMin = Math.min(zMin, zPlot); zMax = Math.max(zMax, zPlot);
            if (includeBaseScale) {
              zMin = Math.min(zMin, baseZPlot);
              zMax = Math.max(zMax, baseZPlot);
            }
            cMin = Math.min(cMin, cVal); cMax = Math.max(cMax, cVal);

            row.push({
              wx, wz, wy: 0, baseWy: 0, K, iv, baseIv, deltaIvBp, residBp, g,
              zVal, baseZVal, zPlot, baseZPlot, cVal, arbG, arbBfly, arbCal,
              nearBidIv, nearAskIv,
              contract: ex.contract, dte: ex.dte, tradingDte: ex.tradingDte || ex.dte
            });
          }
          cells.push(row);
        }

        // GEX：98% 分位截断 + 以 0 为中心的对称量程（Tooltip 仍显示原始 GEX）
        if (state.zMetric === 'gex') {
          const absVals = [];
          for (let j = 0; j < ny; j++) {
            for (let i = 0; i < nx; i++) {
              const v = Math.abs(cells[j][i].cVal);
              if (v > 1e-9) absVals.push(v);
            }
          }
          absVals.sort((a, b) => a - b);
          const q98 = absVals.length
            ? absVals[Math.min(absVals.length - 1, Math.floor((absVals.length - 1) * 0.98))]
            : 1;
          const gexLimit = Math.max(1e-6, q98);
          cMin = -gexLimit;
          cMax = gexLimit;
          if (state.logAxis) {
            let maxAbsPlot = 0;
            for (let j = 0; j < ny; j++) {
              for (let i = 0; i < nx; i++) {
                maxAbsPlot = Math.max(maxAbsPlot, Math.abs(cells[j][i].zPlot));
              }
            }
            if (!Number.isFinite(maxAbsPlot) || maxAbsPlot < 1e-6) maxAbsPlot = 1;
            zMin = -maxAbsPlot;
            zMax = maxAbsPlot;
          } else {
            for (let j = 0; j < ny; j++) {
              for (let i = 0; i < nx; i++) {
                cells[j][i].zPlot = Math.max(-gexLimit, Math.min(gexLimit, cells[j][i].zPlot));
                cells[j][i].baseZPlot = cells[j][i].zPlot;
              }
            }
            zMin = -gexLimit;
            zMax = gexLimit;
          }
        }

        // 回放量程冻结：避免逐帧重算 Z 轴 / Colorbar 造成视觉跳动与误判
        if (state.play.active && state.play.scale) {
          const sc = state.play.scale;
          const useRange = state.zMetric === 'iv' && Number.isFinite(sc.ivMin) && Number.isFinite(sc.ivMax);
          if (useRange) { zMin = sc.ivMin; zMax = sc.ivMax; }
          else if (Number.isFinite(sc.zMin) && Number.isFinite(sc.zMax)) { zMin = sc.zMin; zMax = sc.zMax; }
          if (Number.isFinite(sc.cMin) && Number.isFinite(sc.cMax)) { cMin = sc.cMin; cMax = sc.cMax; }
        }
        if (state.play.active && state.play.captureScale) {
          state.play.captureScale = false;
          const sc = state.play.scale || (state.play.scale = {});
          if (!Number.isFinite(sc.ivMin)) { sc.zMin = zMin; sc.zMax = zMax; }
          sc.cMin = cMin; sc.cMax = cMax;
        }
        const zSpan = Math.max(1e-4, zMax - zMin);
        // 回放冻结量程时夹紧越界值，防止个别帧极值把几何顶出坐标盒；Tooltip 仍显示原始值
        const mapZ = v => {
          const vv = (state.play.active && state.play.scale) ? Math.max(zMin, Math.min(zMax, v)) : v;
          return 0.65 + ((vv - zMin) / zSpan) * 3.25;
        };
        for (let j = 0; j < ny; j++) {
          for (let i = 0; i < nx; i++) {
            cells[j][i].wy = mapZ(cells[j][i].zPlot);
            cells[j][i].baseWy = mapZ(cells[j][i].baseZPlot);
          }
        }

        // 三条脊线
        const spines = { p25: [], atm: [], c25: [] };
        const iP25 = Math.round((nx - 1) * 0.25), iAtm = Math.round((nx - 1) * 0.5), iC25 = Math.round((nx - 1) * 0.75);
        for (let j = 0; j < ny; j++) {
          spines.p25.push(new THREE.Vector3(cells[j][iP25].wx, cells[j][iP25].wy + 0.03, cells[j][iP25].wz));
          spines.atm.push(new THREE.Vector3(cells[j][iAtm].wx, cells[j][iAtm].wy + 0.03, cells[j][iAtm].wz));
          spines.c25.push(new THREE.Vector3(cells[j][iC25].wx, cells[j][iC25].wy + 0.03, cells[j][iC25].wz));
        }

        // 盘口误差棒、OI/GEX 柱与主力持仓墙
        const scatterPoints = [];
        const oiBars = [];
        const oiSamples = [], gexSamples = [];
        const gexCache = [];
        plotExpiries.forEach((e, j) => {
          const T = getExpiryT(e);
          const F = e.forward;
          const arr = (e.strikes || []).map(s => {
            if (s.callOI > 0) oiSamples.push(s.callOI);
            if (s.putOI > 0) oiSamples.push(s.putOI);
            const fitIv = window.QuantApp.QuantMath.sviIv(Math.log(s.strike / F), T, e.svi);
            const g = window.QuantApp.QuantMath.greeksB76(F, s.strike, T, r, fitIv);
            const cGex = (s.callOI || 0) * g.gamma * mult * F * F * 0.01 / 1e4;
            const pGex = -(s.putOI || 0) * g.gamma * mult * F * F * 0.01 / 1e4;
            const netGex = cGex + pGex;
            if (Math.abs(netGex) > 1e-4) gexSamples.push(Math.abs(netGex));
            return { strike: s.strike, cGex, pGex, netGex };
          });
          gexCache[j] = arr;
        });
        // 95 分位归一化，避免单一极端 OI/GEX 把其余柱压成地板
        const p95 = vals => {
          const arr = vals.filter(v => v > 0).sort((a, b) => a - b);
          if (!arr.length) return 1;
          return Math.max(1e-6, arr[Math.min(arr.length - 1, Math.floor(arr.length * 0.95))]);
        };
        const maxOiRef = p95(oiSamples);
        const maxGexRef = p95(gexSamples);

        // 主力持仓墙按 is_main 定位，回退到原有下标兜底
        let mainIdx = plotExpiries.findIndex(e => e.is_main);
        if (mainIdx < 0) mainIdx = plotExpiries.length > 1 ? 1 : 0;
        const zToPlot = v => state.logAxis ? Math.sign(v) * Math.log1p(Math.abs(v)) : v;
        let putWall = null, callWall = null;

        plotExpiries.forEach((ex, j) => {
          const wz = halfD - (2 * halfD * j) / Math.max(1, ny - 1);
          let bestPut = { val: -1 }, bestCall = { val: -1 };
          (ex.strikes || []).forEach((st, sIdx) => {
            let bestI = 0, minDiff = 1e12;
            for (let i = 0; i < nx; i++) {
              const d = Math.abs(cells[j][i].K - st.strike);
              if (d < minDiff) { minDiff = d; bestI = i; }
            }
            const ref = cells[j][bestI];
            const isIvZ = state.zMetric === 'iv';
            const wy = isIvZ ? Math.max(0.25, Math.min(4.7, mapZ(zToPlot(st.iv * 100)))) : ref.wy;
            const hasBA = isIvZ && isLiveSurface && typeof st.bidIv === 'number' && typeof st.askIv === 'number' && st.askIv >= st.bidIv;
            const bidWy = hasBA ? Math.max(0.15, Math.min(4.8, mapZ(zToPlot(st.bidIv * 100)))) : null;
            const askWy = hasBA ? Math.max(0.15, Math.min(4.8, mapZ(zToPlot(st.askIv * 100)))) : null;
            scatterPoints.push({
              wx: ref.wx, wy, wz, bidWy, askWy,
              spreadIv: typeof st.spreadIv === 'number' ? st.spreadIv : 0.02,
              residBp: (st.iv - ref.iv) * 10000
            });

            const gx = gexCache[j][sIdx];
            if (state.oiMode === 'gex') {
              if (Math.abs(gx.netGex) > 1e-4) {
                oiBars.push({
                  wx: ref.wx, wz,
                  normH: Math.min(1, Math.abs(gx.netGex) / maxGexRef),
                  width: 0.15,
                  color: gx.netGex >= 0 ? 0x34d399 : 0xf43f5e
                });
              }
              if (j === mainIdx && gx.netGex < 0 && Math.abs(gx.netGex) > bestPut.val) {
                bestPut = { val: Math.abs(gx.netGex), strike: st.strike, wx: ref.wx, wy: ref.wy, wz, contract: ex.contract };
              }
              if (j === mainIdx && gx.netGex > 0 && gx.netGex > bestCall.val) {
                bestCall = { val: gx.netGex, strike: st.strike, wx: ref.wx, wy: ref.wy, wz, contract: ex.contract };
              }
            } else {
              if (st.putOI > 0) oiBars.push({ wx: ref.wx - 0.07, wz, normH: Math.min(1, st.putOI / maxOiRef), width: 0.11, color: 0xeb5772 });
              if (st.callOI > 0) oiBars.push({ wx: ref.wx + 0.07, wz, normH: Math.min(1, st.callOI / maxOiRef), width: 0.11, color: 0xe29f35 });
              if (j === mainIdx && st.strike <= ex.forward && (st.putOI || 0) > bestPut.val) {
                bestPut = { val: st.putOI, strike: st.strike, wx: ref.wx, wy: ref.wy, wz, contract: ex.contract };
              }
              if (j === mainIdx && st.strike >= ex.forward && (st.callOI || 0) > bestCall.val) {
                bestCall = { val: st.callOI, strike: st.strike, wx: ref.wx, wy: ref.wy, wz, contract: ex.contract };
              }
            }
          });
          if (j === mainIdx) {
            if (bestPut.val > 0) putWall = bestPut;
            if (bestCall.val > 0) callWall = bestCall;
          }
        });

        // 映射 3D 多腿策略节点
        const strategyNodes = [];
        state.strategyLegs.forEach(leg => {
          const j = Math.min(ny - 1, Math.max(0, leg.expiryIdx));
          const row = cells[j];
          if (!row) return;
          let best = row[0], minD = 1e12;
          row.forEach(c => { const d = Math.abs(c.K - leg.strike); if (d < minD) { minD = d; best = c; } });
          if (best) strategyNodes.push({ wx: best.wx, wy: best.wy, wz: best.wz, side: leg.side, leg });
        });

        window.QuantApp.Surface3D.rebuild({
          nx, ny, halfW, halfD, cells, zMin, zMax, cMin, cMax, hasBaseline,
          baselineConfidence: baseConf, timeMode: state.timeMode, oiMode: state.oiMode,
          colorMode: state.zMetric === 'gex' ? 'gexSign' : state.cMetric,
          zMetric: state.zMetric,
          xTicks, expiries: plotExpiries, spines, scatterPoints, oiBars, strategyNodes,
          walls: { put: putWall, call: callWall }
        });

        // ====== GEX 雷达条：仅 zMetric==='gex' 时渲染 ======
        updateGexRadar(state, mainIdx, state.selectedExpiryIdx, gexCache, expiries, plotExpiries, baseExpiries, mult, r);

        updateColorbar(cMin, cMax);
        updateKpiAndDrift(expiries, baseExpiries, maxUpBp, maxDnBp, focusInfo, putWall, callWall, r);
        updateRightPanels(expiries, baseExpiries, r, cells, mult, isApproxBase);
        renderStrategyPanel(expiries, r, mult);
      }

      function rebuildAllViews() {
        return window.QuantApp.safeMount('viewSurface', rebuildAllViewsUnsafe, '3D波动率曲面');
      }

      // ====== GEX 敞口雷达（仅 zMetric==='gex' 时渲染）======
      // 统一 GEX 口径：与 3D gexCache 完全相同，由 callOI/putOI × gamma × mult × F² × 0.01 / 1e4 得来
      function computeGexProfile(expiry, mult, r) {
        if (!expiry || !expiry.strikes || !expiry.strikes.length) return [];
        const T = getExpiryT(expiry);
        const F = expiry.forward;
        if (!T || T <= 0 || !F || F <= 0) return [];
        return expiry.strikes
          .slice()
          .sort((a, b) => a.strike - b.strike)
          .map(s => {
            const callOI = s.callOI || 0, putOI = s.putOI || 0;
            if (!callOI && !putOI) return null;
            const fitIv = window.QuantApp.QuantMath.sviIv(Math.log(s.strike / F), T, expiry.svi);
            const g = window.QuantApp.QuantMath.greeksB76(F, s.strike, T, r, fitIv);
            const cGex = callOI * g.gamma * mult * F * F * 0.01 / 1e4;
            const pGex = -putOI * g.gamma * mult * F * F * 0.01 / 1e4;
            return { strike: s.strike, callOI, putOI, cGex, pGex, netGex: cGex + pGex, gamma: g.gamma };
          })
          .filter(Boolean);
      }

      function analyzeRadar(profile, F) {
        // profile: [{strike, netGex, callOI, putOI}]（升序）
        const lowLiq = !profile.some(p => (p.callOI + p.putOI) >= 100);
        let callWall = null, putWall = null;
        let flip = null, flipExists = false;
        let status = 'no_signal'; // 'calming' | 'crushing' | 'neutral' | 'no_zero' | 'low_liq'

        profile.forEach(p => {
          if (p.netGex > 1e-4 && (!callWall || p.netGex > callWall.netGex)) callWall = p;
          if (p.netGex < -1e-4 && (!putWall || p.netGex < putWall.netGex)) putWall = p;
        });

        // Zero-crossing interpolation：找最近 F 的负→正交叉
        let prevNeg = null;
        for (let i = 0; i < profile.length; i++) {
          const cur = profile[i];
          if (cur.netGex <= 0) { prevNeg = cur; continue; }
          if (prevNeg && cur.netGex > 0) {
            // 线性插值
            const denom = cur.netGex - prevNeg.netGex;
            if (Math.abs(denom) > 1e-6) {
              flip = prevNeg.strike + (0 - prevNeg.netGex) / denom * (cur.strike - prevNeg.strike);
              flipExists = true;
              // 优先选离 F 更近的那个正→负或负→正交叉（升序只需一次 pass）
              // 若已找到，继续迭代只为保留最近 F 的 flip（升序遍历第一次负→正就是最左交叉；
              // 若 F < 最左交叉，那我们需要最左的；若 F 在中间，我们需要离 F 最近的）
              // 这里简化：选离 F 距离最小的 flip
              if (prevNeg && Math.abs(flip - F) > Math.abs(F - prevNeg.strike) + Math.abs(F - cur.strike)) {
                // 放弃这个 flip，继续往后找（找离 F 更近的）
                // 不做任何事，保留但覆盖
              }
            }
          }
        }

        // 重新找离 F 最近的负→正交叉
        let bestFlip = null, bestDist = Infinity, seenNeg = null;
        for (let i = 0; i < profile.length; i++) {
          const cur = profile[i];
          if (cur.netGex <= 0) { seenNeg = cur; continue; }
          if (seenNeg && cur.netGex > 0) {
            const denom = cur.netGex - seenNeg.netGex;
            if (Math.abs(denom) <= 1e-6) continue;
            const f = seenNeg.strike + (0 - seenNeg.netGex) / denom * (cur.strike - seenNeg.strike);
            const d = Math.abs(f - F);
            if (d < bestDist) { bestFlip = f; bestDist = d; }
          }
        }
        flip = bestFlip;
        flipExists = bestFlip !== null;

        // 状态判定
        if (lowLiq) { status = 'low_liq'; }
        else if (!flipExists) { status = 'no_zero'; }
        else if (F >= flip) { status = 'calming'; }   // 现价在零轴右 → 减震区（+GEX 压制）
        else { status = 'crushing'; }                 // 现价在零轴左 → 踩踏区（-GEX 加速）

        // 零轴两侧累计 GEX 强度
        let posSum = 0, negSum = 0;
        profile.forEach(p => { if (p.netGex > 0) posSum += p.netGex; else negSum += p.netGex; });

        return { callWall, putWall, flip, flipExists, status, posSum, negSum, lowLiq, F };
      }

      function fmtGex(v) {
        if (v === null || v === undefined || Number.isNaN(v)) return '--';
        const sign = v >= 0 ? '+' : '';
        return sign + v.toFixed(1);
      }
      // 墙强单位自动换算：>= 1亿 (10000万) 显示为"亿"保留2位小数，否则保持"万"
      function fmtWallStrength(v) {
        if (v === null || v === undefined || Number.isNaN(v)) return { num: '--', unit: '万' };
        const sign = v >= 0 ? '+' : '';
        const abs = Math.abs(v);
        if (abs >= 10000) return { num: sign + (v / 10000).toFixed(2), unit: '亿' };
        return { num: sign + v.toFixed(1), unit: '万' };
      }
      function fmtWallDelta(curStrike, baseStrike) {
        if (curStrike == null || baseStrike == null) return '';
        const d = curStrike - baseStrike;
        if (Math.abs(d) < 0.5) return '<span class="text-slate-500">无位移</span>';
        const arrow = d > 0 ? '↑' : '↓';
        const cls = d > 0 ? 'text-amber-300' : 'text-emerald-400';
        return `<span class="${cls}">${arrow}${Math.abs(d).toFixed(0)}点</span>`;
      }
      function fmtGexDelta(curGex, baseGex) {
        if (curGex == null || baseGex == null || Math.abs(baseGex) < 0.01) return '';
        const pct = (curGex - baseGex) / Math.abs(baseGex) * 100;
        const cls = pct >= 20 ? 'text-rose-300' : (pct <= -20 ? 'text-emerald-400' : 'text-slate-400');
        const tag = pct >= 20 ? '增厚' : (pct <= -20 ? '抽离' : '');
        const arrow = pct >= 0 ? '+' : '';
        return `<span class="${cls}">${arrow}${pct.toFixed(0)}%${tag ? ' (' + tag + ')' : ''}</span>`;
      }

      function updateGexRadar(state, mainIdx, selectedIdx, gexCache, expiries, plotExpiries, baseExpiries, mult, r) {
        const bar = document.getElementById('gexRadarBar');
        if (!bar) return;
        if (state.zMetric !== 'gex') { bar.classList.add('hidden'); bar.innerHTML = ''; return; }

        bar.classList.remove('hidden');

        // 按胶囊模式决定盯哪个到期月
        const effectiveIdx = state.gexRadarMode === 'selected' ? Math.min(selectedIdx, plotExpiries.length - 1) : mainIdx;
        const curEx = plotExpiries && plotExpiries[effectiveIdx];
        if (!curEx) { bar.innerHTML = '<span class="text-slate-500">无主力到期月</span>'; return; }
        const F = curEx.forward;
        const curContract = curEx.contract;
        const tte = state.timeMode === 'trading' ? (curEx.tradingDte || curEx.dte) : curEx.dte;
        const modeLabel = state.gexRadarMode === 'selected' ? '当前月' : '主力';

        // 当前 GEX profile：优先用现成 gexCache（省一次 SVI/greeks 重算），兜底重新算
        let curProfile = null;
        if (gexCache && gexCache[effectiveIdx] && gexCache[effectiveIdx].length) {
          curProfile = gexCache[effectiveIdx].map(c => ({
            strike: c.strike, cGex: c.cGex, pGex: c.pGex, netGex: c.netGex, callOI: 0, putOI: 0
          }));
          // 补齐 OI（从 plotExpiries 拿）
          const strikes = curEx.strikes || [];
          curProfile.forEach((p, i) => {
            const s = strikes.find(x => Math.abs(x.strike - p.strike) < 0.5);
            if (s) { p.callOI = s.callOI || 0; p.putOI = s.putOI || 0; }
          });
        } else {
          curProfile = computeGexProfile(curEx, mult, r);
        }

        // 基准：按 contract 匹配，走相同公式重算 GEX
        let baseProfile = [], baseEx = null;
        if (baseExpiries && baseExpiries.length) {
          baseEx = baseExpiries.find(b => b && b.contract === curContract);
          if (baseEx) baseProfile = computeGexProfile(baseEx, mult, r);
        }

        const cur = analyzeRadar(curProfile, F);
        const base = baseProfile.length ? analyzeRadar(baseProfile, baseEx.forward || F) : null;

        // ====== 状态徽章 & 距离 ======
        let statusBadge = '';
        let flipDistPct = '';
        if (cur.lowLiq) {
          statusBadge = '<span class="px-1.5 py-0.5 rounded bg-slate-500/20 text-slate-300 border border-slate-500/40 text-[10px] font-mono">筹码稀疏</span>';
        } else if (cur.status === 'no_zero') {
          statusBadge = '<span class="px-1.5 py-0.5 rounded bg-slate-500/20 text-slate-300 border border-slate-500/40 text-[10px] font-mono">单边分布</span>';
        } else if (cur.status === 'calming') {
          const d = cur.flip ? (F - cur.flip) / F * 100 : 0;
          flipDistPct = cur.flip ? `现价在零轴右侧 ${d.toFixed(2)}%` : '';
          const isCrit = cur.flip && Math.abs(F - cur.flip) / F <= 0.005;
          statusBadge = `<span class="px-1.5 py-0.5 rounded bg-emerald-500/15 text-emerald-400 border border-emerald-500/40 text-[10px] font-mono">🛡 减震区</span>${isCrit ? '<span class="ml-1 px-1.5 py-0.5 rounded bg-amber-500/20 text-amber-300 border border-amber-500/50 text-[10px] font-mono animate-pulse">⚠ 临界边缘</span>' : ''}`;
        } else if (cur.status === 'crushing') {
          const d = cur.flip ? (cur.flip - F) / F * 100 : 0;
          flipDistPct = cur.flip ? `现价在零轴左侧 ${d.toFixed(2)}%` : '';
          const isCrit = cur.flip && Math.abs(F - cur.flip) / F <= 0.005;
          statusBadge = `<span class="px-1.5 py-0.5 rounded bg-rose-500/20 text-rose-300 border border-rose-500/50 text-[10px] font-mono">⚡ 踩踏加速区</span>${isCrit ? '<span class="ml-1 px-1.5 py-0.5 rounded bg-amber-500/20 text-amber-300 border border-amber-500/50 text-[10px] font-mono animate-pulse">⚠ 临界边缘</span>' : ''}`;
        } else {
          statusBadge = '<span class="px-1.5 py-0.5 rounded bg-slate-500/20 text-slate-300 border border-slate-500/40 text-[10px] font-mono">中性</span>';
        }

        // 体制切换徽章
        let regimeSwitchBadge = '';
        if (base && cur.status !== base.status && !cur.lowLiq && cur.flipExists) {
          const fromTxt = base.status === 'calming' ? '减震' : (base.status === 'crushing' ? '踩踏' : base.status === 'no_zero' ? '单边' : '稀疏');
          const toTxt = cur.status === 'calming' ? '减震' : (cur.status === 'crushing' ? '踩踏' : cur.status === 'no_zero' ? '单边' : '稀疏');
          regimeSwitchBadge = `<span class="ml-2 px-1.5 py-0.5 rounded bg-amber-500/20 text-amber-200 border border-amber-500/50 text-[10px] font-mono animate-pulse">体制切换: ${fromTxt} → ${toTxt}</span>`;
        }

        // ====== 胶囊切换按钮（主力 / 当前月）======
        const pillMainCls = state.gexRadarMode === 'main' ? 'bg-emerald-500/25 text-emerald-300 border-emerald-500/60' : 'bg-slate-700/30 text-slate-400 border-slate-600/60 hover:text-slate-200';
        const pillSelCls  = state.gexRadarMode === 'selected' ? 'bg-amber-500/25 text-amber-300 border-amber-500/60' : 'bg-slate-700/30 text-slate-400 border-slate-600/60 hover:text-slate-200';
        const pillMain = `<button type="button" data-radar-mode="main" class="radar-pill px-1.5 py-0.5 rounded border text-[10px] font-mono transition ${pillMainCls}">主力</button>`;
        const pillSel  = `<button type="button" data-radar-mode="selected" class="radar-pill px-1.5 py-0.5 rounded border text-[10px] font-mono transition ${pillSelCls}">当前月</button>`;

        // ====== 区间与墙体：当前 + 边际 ======
        const curCallK = cur.callWall ? cur.callWall.strike.toLocaleString() : '--';
        const curPutK = cur.putWall ? cur.putWall.strike.toLocaleString() : '--';
        const curFlipK = cur.flip != null ? cur.flip.toFixed(0) : '--';  // 卡片标题用整数
        const curFlipKSub = cur.flip != null ? cur.flip.toFixed(1) : '--'; // 副文案用1位

        let callDelta = '', putDelta = '', flipDelta = '';
        if (base) {
          if (cur.callWall && base.callWall) callDelta = fmtWallDelta(cur.callWall.strike, base.callWall.strike) + '  ' + fmtGexDelta(cur.callWall.netGex, base.callWall.netGex);
          if (cur.putWall && base.putWall) putDelta = fmtWallDelta(cur.putWall.strike, base.putWall.strike) + '  ' + fmtGexDelta(Math.abs(cur.putWall.netGex), Math.abs(base.putWall.netGex));
          if (cur.flip != null && base.flip != null) {
            const d = cur.flip - base.flip;
            if (Math.abs(d) >= 0.5) {
              const arrow = d > 0 ? '↑' : '↓';
              const cls = d > 0 ? 'text-amber-300' : 'text-emerald-400';
              flipDelta = `<span class="${cls}">${arrow}${Math.abs(d).toFixed(0)}点</span>`;
            } else {
              flipDelta = '<span class="text-slate-500">无漂移</span>';
            }
          }
        }

        // ====== 墙强（亿/万自动换算）======
        const posSW = fmtWallStrength(cur.posSum);
        const negSW = fmtWallStrength(cur.negSum);

        // 基准徽章
        const baseTag = !base ? '<span class="text-slate-500">[' + (state.baselineMode === 'open' ? '无开盘基准' : state.baselineMode === 'manual' ? '无手动锁定' : '无会话基准') + '，仅展示静态区间]</span>' : '';

        // ====== 1D 价格标尺 & 卡片渲染 ======
        let cardsHTML = '';
        if (cur.lowLiq) {
          cardsHTML = `<div class="col-span-3 h-[72px] flex items-center justify-center text-slate-400 text-[11px] border border-dashed border-slate-700 rounded">筹码稀疏，暂无有效结构</div>`;
        } else if (cur.status === 'no_zero') {
          cardsHTML = `<div class="col-span-3 h-[72px] flex items-center justify-center text-slate-400 text-[11px] border border-dashed border-slate-700 rounded">单边 GEX 分布，暂无有效零轴</div>`;
        } else if (cur.flip != null && cur.callWall && cur.putWall) {
          // 标尺范围（含 8% padding）
          const kLo = Math.min(F, cur.putWall.strike, cur.flip);
          const kHi = Math.max(F, cur.callWall.strike, cur.flip);
          const pad = (kHi - kLo) * 0.08 || 1;
          const rangeLo = kLo - pad;
          const rangeHi = kHi + pad;
          const rangeSpan = rangeHi - rangeLo || 1;
          const flipPct = ((cur.flip - rangeLo) / rangeSpan * 100);
          const fPct = ((F - rangeLo) / rangeSpan * 100);
          const fInCalm = F >= cur.flip;  // F 在 Flip 右侧 = 减震区

          cardsHTML = `
            <!-- 左栏：Put Wall / 踩踏坑 -->
            <div class="h-[72px] rounded border border-rose-500/30 bg-rose-500/5 px-2 py-1.5 flex flex-col justify-between overflow-hidden">
              <div class="flex items-center gap-1">
                <span class="text-rose-300 text-[10px] font-semibold">⚡ 踩踏坑 · Put Wall</span>
              </div>
              <div class="flex items-baseline gap-1.5">
                <span class="text-[15px] font-bold text-rose-300 leading-none">${curPutK}</span>
                ${putDelta ? `<span class="text-[10px] shrink-0">${putDelta}</span>` : ''}
              </div>
              <div class="flex items-center gap-1 text-[9.5px] text-slate-400 leading-tight">
                <span>< ${curFlipKSub}</span>
                <span class="text-slate-500">触发加速</span>
              </div>
            </div>

            <!-- 中栏：Flip + 1D 价格标尺 -->
            <div class="h-[72px] rounded border border-slate-600/40 bg-slate-700/10 px-2 py-1 flex flex-col justify-between overflow-hidden">
              <div class="flex items-center justify-center gap-1 text-[10.5px]">
                <span class="text-slate-400">⚖️ 零轴 Flip</span>
                <span class="text-white font-bold">${curFlipKSub}</span>
                ${flipDelta ? `<span class="shrink-0">${flipDelta}</span>` : ''}
              </div>
              <!-- 标尺：6px 高，踩踏(红)/减震(绿)分色，Flip 竖线，现价圆点 -->
              <div class="relative h-1.5 w-full my-0.5" title="Put Wall ${curPutK}  <  Flip ${curFlipKSub}  <  Call Wall ${curCallK}">
                <div class="absolute top-0 left-0 h-full rounded-l bg-rose-500/30" style="width:${flipPct}%"></div>
                <div class="absolute top-0 h-full rounded-r bg-emerald-500/30" style="left:${flipPct}%; right:0"></div>
                <!-- Flip 竖线 -->
                <div class="absolute -top-0.5 bottom-0 w-[1.5px] bg-white/80 shadow-[0_0_4px_rgba(255,255,255,0.6)]" style="left:calc(${flipPct}% - 0.75px)"></div>
                <!-- 现价 F 圆点 -->
                <div class="absolute w-2 h-2 rounded-full border border-white shadow ${fInCalm ? 'bg-emerald-400' : 'bg-rose-400'}" style="left:calc(${fPct}% - 4px)"></div>
              </div>
              <div class="flex items-center justify-center gap-1 text-[9.5px] text-slate-400 leading-tight">
                <span>现价 <span class="${fInCalm ? 'text-emerald-300' : 'text-rose-300'}">${F.toLocaleString()}</span></span>
                ${cur.flip != null ? `<span>· ${fInCalm ? '右侧' : '左侧'} ${Math.abs((F - cur.flip) / F * 100).toFixed(2)}%</span>` : ''}
              </div>
            </div>

            <!-- 右栏：Call Wall / 减震墙 -->
            <div class="h-[72px] rounded border border-emerald-500/30 bg-emerald-500/5 px-2 py-1.5 flex flex-col justify-between overflow-hidden">
              <div class="flex items-center gap-1">
                <span class="text-emerald-300 text-[10px] font-semibold">🛡 减震墙 · Call Wall</span>
              </div>
              <div class="flex items-baseline gap-1.5">
                <span class="text-[15px] font-bold text-emerald-300 leading-none">${curCallK}</span>
                ${callDelta ? `<span class="text-[10px] shrink-0">${callDelta}</span>` : ''}
              </div>
              <div class="flex items-center gap-1 text-[9.5px] text-slate-400 leading-tight">
                <span>${curFlipKSub} ~ ${curCallK}</span>
                <span class="text-slate-500">压制</span>
              </div>
            </div>
          `;
        } else {
          // 有 flip 但墙数据不全 — 降级为居中 Flip 提示
          cardsHTML = `<div class="col-span-3 h-[72px] flex items-center justify-center text-slate-400 text-[11px] border border-dashed border-slate-700 rounded">结构数据不全</div>`;
        }

        // 渲染：顶部单行状态行（两端对齐 nowrap）+ grid 三栏卡片
        bar.innerHTML = `
          <div class="flex items-center justify-between gap-2">
            <!-- 左 -->
            <div class="flex items-center gap-1.5 whitespace-nowrap overflow-hidden">
              <span class="inline-flex items-center gap-0.5 shrink-0">${pillMain}${pillSel}</span>
              <span class="text-[#63E3C8] font-bold text-[11px] shrink-0">${curContract} · ${tte}${state.timeMode === 'trading' ? 'T' : 'd'}</span>
              ${statusBadge}
              ${regimeSwitchBadge}
              ${baseTag}
            </div>
            <!-- 右：总墙强（亿/万自动换算）-->
            <div class="whitespace-nowrap text-[10.5px] shrink-0">
              总墙强 <span class="text-emerald-400">${posSW.num}</span><span class="text-slate-500">${posSW.unit}</span>
              <span class="text-slate-600"> / </span>
              <span class="text-rose-300">${negSW.num}</span><span class="text-slate-500">${negSW.unit}</span>
            </div>
          </div>
          <div class="grid grid-cols-[1fr_1.5fr_1fr] gap-2 mt-2">
            ${cardsHTML}
          </div>
        `;

        // 绑定胶囊点击
        bar.querySelectorAll('.radar-pill').forEach(btn => {
          btn.addEventListener('click', () => {
            state.gexRadarMode = btn.dataset.radarMode;
            updateGexRadar(state, mainIdx, selectedIdx, gexCache, expiries, plotExpiries, baseExpiries, mult, r);
          });
        });
      }

      function updateArbitrageUI(arb) {
        const badge = document.getElementById('sviArbBadge');
        const detail = document.getElementById('sviArbDetail');
        const banner = document.getElementById('arb3dBanner');
        if (arb.ok) {
          badge.textContent = '无套利通过';
          badge.className = 'px-1.5 py-0.5 rounded text-[9.5px] font-mono bg-emerald-500/15 text-emerald-400 border border-emerald-500/30 truncate';
          detail.classList.add('hidden');
          banner.classList.add('hidden');
          return;
        }
        const bfly = arb.bflyViolations || [];
        const cal = arb.calViolations || [];

        // ===== 分级：蝶式负密度=红色告警；日历倒挂(跨月方差交叉)=琥珀轻提示 =====
        if (bfly.length) {
          // 红色告警（保留原样）
          const v = bfly[0];
          const msgs = [`蝶式负密度: ${v.contract} K≈${v.K} (g=${v.minG.toFixed(3)}<0)`];
          if (cal.length) {
            const cv = cal[0];
            msgs.push(`跨月方差交叉: ${cv.nearContract}/${cv.farContract} K≈${cv.K}`);
          }
          badge.textContent = `蝶式告警 (${bfly.length})`;
          badge.className = 'px-1.5 py-0.5 rounded text-[9.5px] font-mono bg-rose-500/25 text-rose-200 border border-rose-500/60 arb-alert-pulse truncate';
          detail.textContent = `⚠ ${msgs.join(' | ')}`;
          detail.classList.remove('hidden');
          banner.textContent = `⚠ SVI 无套利告警：${msgs.join(' · ')}`;
          banner.className = 'px-2.5 py-1 rounded-md bg-rose-950/90 border border-rose-500/70 text-[10.5px] font-mono text-rose-200 shadow-lg';
          banner.classList.remove('hidden');
        } else if (cal.length) {
          // 日历倒挂单独出现：琥珀色轻提示（非同标的跨月 SVI 拟合偏差，市场上普遍存在）
          const msgs = cal.slice(0, 2).map(cv => `跨月方差交叉(非同标的): ${cv.nearContract}/${cv.farContract} K≈${cv.K}`);
          badge.textContent = `日历倒挂 (${cal.length})`;
          badge.className = 'px-1.5 py-0.5 rounded text-[9.5px] font-mono bg-amber-500/15 text-amber-300 border border-amber-500/40 truncate';
          detail.textContent = `💡 ${msgs.join(' | ')}`;
          detail.classList.remove('hidden');
          banner.textContent = `💡 跨月方差交叉（非同标的）：${msgs.join(' · ')}`;
          banner.className = 'px-2.5 py-1 rounded-md bg-amber-500/15 border border-amber-500/40 text-[10.5px] font-mono text-amber-200 shadow-lg';
          banner.classList.remove('hidden');
        }
      }

      function updateColorbar(cMin, cMax) {
        const titleEl = document.getElementById('colorbarTitle');
        const maxEl = document.getElementById('colorbarMax');
        const midEl = document.getElementById('colorbarMid');
        const minEl = document.getElementById('colorbarMin');
        const grad = document.getElementById('colorbarGrad');
        const zeroTick = document.getElementById('colorbarZeroTick');
        const hint = document.getElementById('colorModeHint');
        const btnDelta = document.getElementById('btnToggleDeltaColor');

        // 以当前高度模式为准；同源高度着色时严格跟随高度指标，避免回退到 IV
        const effectiveMetric = state.zMetric === 'gex' ? 'gex'
          : (state.cMetric === 'silk' ? state.zMetric : state.cMetric);
        const metricMeta = (m) => {
          switch (m) {
            case 'deltaIv': return { title: 'ΔIV (bp)', decimals: 0, signed: true, grad: 'diverging' };
            case 'resid': return { title: '残差 (bp)', decimals: 0, signed: true, grad: 'diverging' };
            case 'vanna': return { title: 'Vanna', decimals: 3, signed: true, grad: 'diverging' };
            case 'gamma': return { title: 'Gamma (×10⁻⁴)', decimals: 2, signed: false };
            case 'cashGamma': return { title: 'Cash Gamma (1%)', decimals: 2, signed: false };
            case 'gex': return { title: 'GEX (万元/1%)', decimals: 1, signed: true, grad: 'gex' };
            case 'vega': return { title: 'Vega (每 1% IV)', decimals: 2, signed: false };
            case 'volga': return { title: 'Volga', decimals: 3, signed: false };
            default: return { title: 'IV (%)', decimals: 1, signed: false };
          }
        };
        const meta = metricMeta(effectiveMetric);
        const fmt = v => v.toFixed(meta.decimals);
        // 刻度颜色随主题切换：浅色玻璃底上使用深色高对比色板，避免浅蓝/玫红看不清
        const isLightCb = (document.documentElement.dataset.theme || state.theme) === 'light';
        const CB = isLightCb
          ? { pos: '#BE123C', neg: '#0369A1', mid: '#64748B', gexPos: '#047857', gexNeg: '#B91C1C' }
          : { pos: '#EA5AA8', neg: '#4BC5F4', mid: '#94A3B8', gexPos: '#34D399', gexNeg: '#FB7185' };

        // ===== 统一刻度色（按指标模式动态切换，不硬编码到 HTML）=====
        // 先清空旧色（class + inline style 双保险，兼容 Tailwind CDN 对任意值类的生成缺失）
        [maxEl, midEl, minEl].forEach(el => {
          el.classList.remove('text-[#EA5AA8]', 'text-emerald-400', 'text-[#4BC5F4]', 'text-rose-400', 'text-slate-400', 'text-slate-300');
          el.style.color = '';
        });

        if (meta.signed) {
          const absM = Math.max(1e-6, Math.max(Math.abs(cMin), Math.abs(cMax)));
          maxEl.textContent = `+${fmt(absM)}`;
          midEl.textContent = '0';
          minEl.textContent = `-${fmt(absM)}`;
          grad.style.background = meta.grad === 'gex'
            ? 'linear-gradient(to bottom, #047857 0%, #10B981 22%, #86EFAC 42%, #CBD5E1 50%, #FCA5A5 58%, #EF4444 78%, #B91C1C 100%)'
            : 'linear-gradient(to bottom, #F43F5E 0%, #1E293B 50%, #38BDF8 100%)';
          // GEX 专属：上绿下红（与色条上正GEX下负GEX 严格一致）；其他 diverging 保持 玫红/冰蓝
          if (meta.grad === 'gex') {
            maxEl.classList.add('text-emerald-400');   maxEl.style.color = CB.gexPos;
            minEl.classList.add('text-rose-400');       minEl.style.color = CB.gexNeg;
          } else {
            maxEl.classList.add('text-[#EA5AA8]');     maxEl.style.color = CB.pos;
            minEl.classList.add('text-[#4BC5F4]');     minEl.style.color = CB.neg;
          }
          midEl.classList.add('text-slate-400');        midEl.style.color = CB.mid;
          zeroTick && zeroTick.classList.remove('hidden');  // 显零轴标记
        } else {
          maxEl.textContent = fmt(cMax);
          midEl.textContent = fmt((cMin + cMax) * 0.5);
          minEl.textContent = fmt(cMin);
          grad.style.background = 'linear-gradient(to bottom, #EA5AA8 0%, #EF876B 25%, #E9DA78 50%, #63E3C8 75%, #4BC5F4 100%)';
          // 非对称模式：顶玫红 → 底冰蓝（保留原有语义，不改）
          maxEl.classList.add('text-[#EA5AA8]');       maxEl.style.color = CB.pos;
          midEl.classList.add('text-slate-400');        midEl.style.color = CB.mid;
          minEl.classList.add('text-[#4BC5F4]');       minEl.style.color = CB.neg;
          zeroTick && zeroTick.classList.add('hidden');  // 无零轴 → 隐藏刻度
        }
        titleEl.textContent = meta.title
          + (effectiveMetric === 'gex' && state.logAxis ? ' · Symlog' : '')
          + (state.play.active && state.play.scale ? ' · 回放冻结' : '');
        titleEl.dataset.metric = effectiveMetric;
        titleEl.title = state.logAxis ? 'Z 轴已启用 Symlog；色标刻度仍为原始指标单位' : '';

        if (state.zMetric === 'gex') {
          hint.textContent = 'GEX 高度模式：绿=正 Gamma（压制波动）/ 红=负 Gamma（放大波动）· 色标按 98% 分位截断，Hover 显示原始值';
          hint.classList.remove('hidden');
          btnDelta.textContent = '切换 ΔIV 漂移着色';
        } else if (state.cMetric === 'deltaIv') {
          hint.textContent = 'ΔIV 漂移热力模式：玫红=升波 / 冰蓝=降波（相对当前所选基准）';
          hint.classList.remove('hidden');
          btnDelta.textContent = '恢复丝绸粉彩着色';
        } else {
          hint.classList.add('hidden');
          btnDelta.textContent = '切换 ΔIV 漂移着色';
        }
      }

      function updateKpiAndDrift(expiries, baseExpiries, maxUpBp, maxDnBp, focusInfo, putWall, callWall, r) {
        // 近月（ATM IV / 漂移）与 主力（期货 F 卡）分离，主力按 is_main 动态识别
        const f = expiries[0];
        const mainF = expiries.find(e => e.is_main) || f;
        const bf = baseExpiries.find(b => b.contract === f.contract);
        const mainBf = baseExpiries.find(b => b.contract === mainF.contract);
        const curM = computeSliceMetrics(f, r);

        let dF = 0, dAtmBp = 0, dRrBp = 0, dBfBp = 0;
        if (bf) {
          const baseM = computeSliceMetrics(bf, r);
          dAtmBp = Math.round((curM.atm - baseM.atm) * 100);
          dRrBp = Math.round((curM.rr - baseM.rr) * 100);
          dBfBp = Math.round((curM.bf - baseM.bf) * 100);
        }
        if (mainBf) {
          dF = mainF.forward - mainBf.forward;
        }

        // 只在拿到新行情时追加，主题/轴切换等界面重建不再重复计数；回放帧不污染实时轨迹
        if (!state.play.active && state.deltaSource !== state.raw) {
          state.deltaSource = state.raw;
          state.deltaAtmHistory.push(dAtmBp);
          if (state.deltaAtmHistory.length > 36) state.deltaAtmHistory.shift();
        }
        window.QuantApp.Charts2D.drawDeltaSpark(state.deltaAtmHistory);

        document.getElementById('kpiFrontCode').textContent = mainF.contract;
        document.getElementById('kpiForward').textContent = mainF.forward.toLocaleString();
        const elDf = document.getElementById('kpiDeltaF');
        elDf.textContent = `${dF >= 0 ? '+' : ''}${dF.toFixed(1)}`;
        elDf.className = `text-[9.5px] font-mono tabular-nums ${dF >= 0 ? 'text-rose-400' : 'text-emerald-400'}`;

        document.getElementById('kpiFrontDte').textContent = state.timeMode === 'trading' ? `${f.tradingDte || f.dte}T` : `${f.dte}d`;
        document.getElementById('kpiAtmIv').textContent = `${curM.atm.toFixed(2)}%`;
        const elDa = document.getElementById('kpiDeltaAtm');
        elDa.textContent = `${dAtmBp >= 0 ? '+' : ''}${dAtmBp}bp`;
        elDa.className = `text-[9.5px] font-mono tabular-nums ${dAtmBp >= 0 ? 'text-rose-400' : 'text-[#4BC5F4]'}`;

        // VRP (ATM IV - HV20) 与本地 IV 分位
        const hv = (state.raw && state.raw.hv) ? state.raw.hv : {};
        const hv20 = typeof hv.hv20 === 'number' ? hv.hv20 * 100 : null;
        const hv60 = typeof hv.hv60 === 'number' ? hv.hv60 * 100 : null;
        const vrpPct = hv20 !== null ? (curM.atm - hv20) : null;
        document.getElementById('kpiHv20Tag').textContent = hv20 !== null ? `HV ${hv20.toFixed(1)}%` : 'HV --';
        const vrpEl = document.getElementById('kpiVrpVal');
        const vrpHint = document.getElementById('kpiVrpHint');
        if (vrpPct !== null) {
          vrpEl.textContent = `${vrpPct >= 0 ? '+' : ''}${vrpPct.toFixed(2)}%`;
          vrpEl.className = `text-[13px] font-bold font-mono tabular-nums ${vrpPct >= 2 ? 'text-rose-400' : (vrpPct <= -1.5 ? 'text-[#4BC5F4]' : 'text-amber-300')}`;
          vrpHint.textContent = vrpPct >= 2 ? '偏贵' : (vrpPct <= -1.5 ? '低估' : '中性');
          vrpHint.className = `text-[9px] font-mono ${vrpPct >= 2 ? 'text-rose-300' : (vrpPct <= -1.5 ? 'text-[#4BC5F4]' : 'text-slate-400')}`;
        } else {
          vrpEl.textContent = '--';
          vrpHint.textContent = '--';
        }

        const ivDays = state.raw ? (state.raw.ivHistoryDays || 0) : 0;
        const ivPct = state.raw ? state.raw.ivPercentile : null;
        document.getElementById('kpiIvDays').textContent = `${ivDays}日`;
        document.getElementById('kpiIvPct').textContent = typeof ivPct === 'number' ? `${ivPct.toFixed(0)}%` : (ivDays < 3 ? '积攒中' : '--');
        document.getElementById('kpiHv60Tag').textContent = hv60 !== null ? `60d ${hv60.toFixed(0)}%` : '60d --';

        document.getElementById('kpiRrVal').textContent = `${curM.rr >= 0 ? '+' : ''}${curM.rr.toFixed(2)}%`;
        document.getElementById('kpiRrTag').textContent = curM.rr < 0 ? 'Put贵' : 'Call贵';
        document.getElementById('kpiDeltaRr').textContent = `${dRrBp >= 0 ? '+' : ''}${dRrBp}bp`;

        document.getElementById('kpiBfVal').textContent = `${curM.bf >= 0 ? '+' : ''}${curM.bf.toFixed(2)}%`;
        document.getElementById('kpiDeltaBf').textContent = `${dBfBp >= 0 ? '+' : ''}${dBfBp}bp`;

        const avgRmse = Math.round(expiries.reduce((a, e) => a + (e.svi.rmseBp || 0), 0) / expiries.length);
        const totalPts = expiries.reduce((a, e) => a + (e.strikes ? e.strikes.length : 0), 0);
        const isWeighted = expiries.some(e => e.svi && e.svi.weighted);
        document.getElementById('kpiRmseVal').textContent = `${avgRmse} bp`;
        document.getElementById('kpiRmseTag').textContent = `${isWeighted ? '加权' : ''}${avgRmse < 80 ? '极佳' : (avgRmse < 180 ? '良好' : '宽松')}`;
        document.getElementById('kpiPtCount').textContent = `${totalPts}点`;

        document.getElementById('kpiWallTitle').textContent = state.oiMode === 'gex' ? '主力 GEX 墙' : '主力 OI 墙';
        document.getElementById('kpiWalls').textContent = `${putWall ? putWall.strike.toLocaleString() : '--'} / ${callWall ? callWall.strike.toLocaleString() : '--'}`;

        document.getElementById('driftMaxUp').textContent = `${maxUpBp >= 0 ? '+' : ''}${Math.round(maxUpBp)}bp`;
        document.getElementById('driftMaxDn').textContent = `${Math.round(maxDnBp)}bp`;
        document.getElementById('driftFocusText').textContent = `异动焦点: ${focusInfo}`;
        document.getElementById('surfaceStatsBadge').textContent = `29×${expiries.length} · ${state.timeMode === 'trading' ? '244T' : '365D'} · 实测 ${totalPts} 点`;
      }

      function updateRightPanels(expiries, baseExpiries, r, cells, mult, isApproxBase) {
        // 1. 合约对齐与盘口质量诊断表
        const tbody = document.getElementById('expiryDiagBody');
        tbody.innerHTML = expiries.map((ex, idx) => {
          const atm = (window.QuantApp.QuantMath.sviIv(0, getExpiryT(ex), ex.svi) * 100).toFixed(1);
          const sel = idx === state.selectedExpiryIdx;
          const baCnt = (ex.strikes || []).filter(s => typeof s.bidIv === 'number' && typeof s.askIv === 'number').length;
          const tot = (ex.strikes || []).length;
          return `
            <tr data-eidx="${idx}" class="cursor-pointer transition ${sel ? 'bg-[#172540] text-white' : 'hover:bg-[#131B2E] text-slate-300'}">
              <td class="py-1 px-2 text-left font-bold">${ex.contract}</td>
              <td class="py-1 px-1">${ex.tradingDte || ex.dte}T/${ex.dte}d</td>
              <td class="py-1 px-1">${ex.forward}</td>
              <td class="py-1 px-1 ${baCnt > 0 ? 'text-[#63E3C8]' : 'text-slate-500'}">${baCnt}/${tot}</td>
              <td class="py-1 px-2">${atm}%</td>
            </tr>
          `;
        }).join('');
        tbody.querySelectorAll('tr[data-eidx]').forEach(tr => {
          tr.addEventListener('click', () => {
            state.selectedExpiryIdx = parseInt(tr.dataset.eidx, 10) || 0;
            rebuildAllViews();
          });
        });

        // 2. 2D 切片图与动态图例
        const selEl = document.getElementById('expirySelect2d');
        selEl.innerHTML = expiries.map((ex, idx) => `<option value="${idx}" ${idx === state.selectedExpiryIdx ? 'selected' : ''}>${ex.contract} (${state.timeMode === 'trading' ? (ex.tradingDte || ex.dte) + 'T' : ex.dte + 'd'})</option>`).join('');
        const curEx = expiries[state.selectedExpiryIdx];
        const origEx = state.processedExpiries[state.selectedExpiryIdx] || curEx;
        const curBase = baseExpiries.find(b => b.contract === curEx.contract)
          || (state.baselineMode === 'open' ? null : baseExpiries[state.selectedExpiryIdx]);
        const hv20 = (state.raw && state.raw.hv) ? state.raw.hv.hv20 : null;

        document.getElementById('chart2dRmse').textContent = `加权RMSE: ${curEx.svi.rmseBp || 0} bp`;
        const legendEl = document.getElementById('chart2dLegend');
        if (state.chart2dTab === 'smile') {
          const showBidAsk = !state.surfaceDate;
          legendEl.innerHTML = `<span class="flex items-center gap-1"><i class="inline-block w-2.5 h-0.5 bg-[#4BC5F4]"></i>加权SVI</span><span class="flex items-center gap-1"><i class="inline-block w-2.5 h-0.5 border-t border-dashed border-amber-400"></i>基准</span><span class="flex items-center gap-1"><i class="inline-block w-1.5 h-1.5 rounded-full bg-[#EA5AA8]"></i>实测${showBidAsk ? '+BidAsk' : ''}</span>`;
          window.QuantApp.Charts2D.draw2D('smile', curEx, curBase, { r, timeMode: state.timeMode, isApproxBase, showBidAsk });
        } else if (state.chart2dTab === 'term') {
          legendEl.innerHTML = '<span class="flex items-center gap-1"><i class="inline-block w-2.5 h-0.5 bg-[#63E3C8]"></i>ATM期限</span><span class="flex items-center gap-1"><i class="inline-block w-2.5 h-0.5 border-t border-dashed border-[#A78BFA]"></i>HV20水位</span><span class="flex items-center gap-1"><i class="inline-block w-2.5 h-0.5 border-t border-dashed border-amber-400"></i>基准</span>';
          window.QuantApp.Charts2D.draw2D('term', expiries, baseExpiries, { r, timeMode: state.timeMode, hv20, isApproxBase });
        } else {
          legendEl.innerHTML = state.oiMode === 'gex'
            ? '<span class="flex items-center gap-1"><i class="inline-block w-2 h-2 bg-emerald-400"></i>+GEX (压制波动)</span><span class="flex items-center gap-1"><i class="inline-block w-2 h-2 bg-rose-500"></i>-GEX (放大波动)</span>'
            : '<span class="flex items-center gap-1"><i class="inline-block w-2 h-2 bg-[#EB5772]"></i>Put OI</span><span class="flex items-center gap-1"><i class="inline-block w-2 h-2 bg-[#E29F35]"></i>Call OI</span>';
          window.QuantApp.Charts2D.draw2D('oi', curEx, curBase, { r, timeMode: state.timeMode, oiMode: state.oiMode, mult });
        }

        // 3. 精确重算 SVI 情景差值（杜绝线性硬乘近似）
        const p = curEx.svi;
        document.getElementById('sviParamsRow').innerHTML = `
          <span>a ${p.a.toFixed(4)}</span><span>b ${p.b.toFixed(3)}</span><span>ρ ${p.rho.toFixed(2)}</span><span>m ${p.m.toFixed(3)}</span><span>σ ${p.sigma.toFixed(3)}</span>
        `;
        const shiftedM = computeSliceMetrics(curEx, r);
        const origM = computeSliceMetrics(origEx, r);
        const dAtm = shiftedM.atm - origM.atm;
        const dRr = shiftedM.rr - origM.rr;
        const dBf = shiftedM.bf - origM.bf;
        document.getElementById('sviDeltaAtm').textContent = `${dAtm >= 0 ? '+' : ''}${dAtm.toFixed(2)}%`;
        document.getElementById('sviDeltaRr').textContent = `${dRr >= 0 ? '+' : ''}${dRr.toFixed(2)}%`;
        document.getElementById('sviDeltaBf').textContent = `${dBf >= 0 ? '+' : ''}${dBf.toFixed(2)}%`;

        // 4. 希腊字母、盘口点差与多腿快捷锚定矩阵
        const gBody = document.getElementById('greeksTableBody');
        const T = getExpiryT(curEx);
        const F = curEx.forward;
        const matchJ = cells.findIndex(row => row && row[0] && row[0].contract === curEx.contract);
        const rowCells = cells[matchJ >= 0 ? matchJ : (state.selectedExpiryIdx || 0)] || cells[0];
        const gexRows = (curEx.strikes || []).map(st => {
          const cp = st.cp || (st.strike >= F ? 'C' : 'P');
          const k = Math.log(st.strike / F);
          const fitIv = window.QuantApp.QuantMath.sviIv(k, T, curEx.svi);
          const bIv = curBase ? window.QuantApp.QuantMath.sviIv(Math.log(st.strike / curBase.forward), getExpiryT(curBase), curBase.svi) : fitIv;
          const dIvBp = Math.round((fitIv - bIv) * 10000);
          const g = window.QuantApp.QuantMath.greeksB76(F, st.strike, T, r, fitIv);
          const deltaShow = cp === 'C' ? g.callDelta : g.putDelta;
          const callOi = st.callOI || 0, putOi = st.putOI || 0;
          const netGex = (callOi - putOi) * g.gamma * mult * F * F * 0.01 / 1e4;
          const isAtm = Math.abs(st.strike - F) / F < 0.015;
          const hasSp = typeof st.spreadIv === 'number' && st.spreadIv >= 0;
          const spBp = hasSp ? Math.round(st.spreadIv * 10000) : null;
          const spCls = !hasSp ? 'text-slate-600' : (spBp < 180 ? 'text-emerald-400' : (spBp < 450 ? 'text-amber-300' : 'text-rose-400'));
          return { st, cp, fitIv, dIvBp, g, deltaShow, callOi, putOi, netGex, isAtm, hasSp, spBp, spCls };
        });
        const activeRows = state.onlyActive ? gexRows.filter(x => Math.abs(x.deltaShow) > 0.05) : gexRows;
        gBody.innerHTML = activeRows.length ? activeRows.map(r => {
          const { st, cp, fitIv, dIvBp, g, deltaShow, callOi, putOi, netGex, isAtm, hasSp, spBp, spCls } = r;
          return `
            <tr data-k="${st.strike}" class="cursor-pointer hover:bg-[#162038] transition ${isAtm ? 'bg-[#132038]/70' : ''}">
              <td class="py-1 px-1.5 text-left font-bold ${isAtm ? 'text-[#63E3C8]' : 'text-slate-200'}">${st.strike}<span class="ml-0.5 text-[8.5px] ${cp === 'C' ? 'text-amber-300' : 'text-rose-300'}">${cp}</span></td>
              <td class="py-1 px-1 text-white">${(fitIv * 100).toFixed(2)}</td>
              <td class="py-1 px-1 ${spCls}">${hasSp ? spBp : '--'}</td>
              <td class="py-1 px-1 ${dIvBp >= 0 ? 'text-rose-400' : 'text-[#4BC5F4]'}">${dIvBp >= 0 ? '+' : ''}${dIvBp}</td>
              <td class="py-1 px-1 text-slate-300">${deltaShow.toFixed(2)}</td>
              <td class="py-1 px-1 text-[#63E3C8]" title="Gamma × 10⁻⁴">${(g.gamma * GAMMA_SCALE).toFixed(2)}</td>
              <td class="py-1 px-1 text-slate-300">${g.vega.toFixed(1)}</td>
              <td class="py-1 px-1 text-rose-300">${g.theta.toFixed(2)}</td>
              <td class="py-1 px-1 text-slate-300" title="Call ${callOi} / Put ${putOi}">${(callOi + putOi).toLocaleString()}</td>
              <td class="py-1 px-1 ${netGex >= 0 ? 'text-emerald-400' : 'text-rose-400'}" title="正=压制波动 / 负=放大波动">${netGex >= 0 ? '+' : ''}${netGex.toFixed(1)}</td>
              <td class="py-1 px-1.5 text-center">
                <button type="button" data-leg="B" data-strike="${st.strike}" data-cp="${cp}" class="px-1 py-0.2 rounded bg-emerald-500/20 hover:bg-emerald-500/40 text-emerald-300 text-[9px] cursor-pointer">+买</button>
                <button type="button" data-leg="S" data-strike="${st.strike}" data-cp="${cp}" class="ml-0.5 px-1 py-0.2 rounded bg-rose-500/20 hover:bg-rose-500/40 text-rose-300 text-[9px] cursor-pointer">-卖</button>
              </td>
            </tr>
          `;
        }).join('') : `<tr><td colspan="11" class="py-2 px-2 text-center text-[9.5px] text-slate-500">当前无 |Δ| &gt; 0.05 的活跃合约</td></tr>`;

        gBody.querySelectorAll('tr[data-k]').forEach(tr => {
          tr.addEventListener('click', e => {
            if (e.target && e.target.dataset && e.target.dataset.leg) return;
            const K = parseFloat(tr.dataset.k);
            let best = rowCells[0], minD = 1e12;
            rowCells.forEach(c => { const d = Math.abs(c.K - K); if (d < minD) { minD = d; best = c; } });
            if (best) window.QuantApp.Surface3D.showBeacon(best.wx, best.wy, best.wz);
          });
        });

        gBody.querySelectorAll('button[data-leg]').forEach(btn => {
          btn.addEventListener('click', e => {
            e.stopPropagation();
            addStrategyLeg(state.selectedExpiryIdx, curEx.contract, parseFloat(btn.dataset.strike), btn.dataset.cp, btn.dataset.leg);
          });
        });
      }

      function addStrategyLeg(expiryIdx, contract, strike, cp, side) {
        const existing = state.strategyLegs.find(l => l.expiryIdx === expiryIdx && l.strike === strike && l.cp === cp && l.side === side);
        if (existing) {
          existing.qty = Math.min(20, existing.qty + 1);
        } else {
          if (state.strategyLegs.length >= 4) state.strategyLegs.shift();
          state.strategyLegs.push({ expiryIdx, contract, strike, cp, side, qty: 1 });
        }
        rebuildAllViews();
      }

      function renderStrategyPanel(expiries, r, mult) {
        const listEl = document.getElementById('strategyLegsList');
        const netGrid = document.getElementById('strategyNetGrid');
        if (!state.strategyLegs.length) {
          listEl.innerHTML = '在下方 Greeks 矩阵点击 <b class="text-emerald-400">+买</b> / <b class="text-rose-400">-卖</b> 锚定 1–4 条期权腿，直接在 3D 曲面连线定位洼地/高地。';
          netGrid.classList.add('hidden');
          return;
        }
        let netDelta = 0, netGamma = 0, netVega = 0, netTheta = 0, netVanna = 0, netVolga = 0;
        listEl.innerHTML = `<div class="flex flex-wrap gap-1.5">${state.strategyLegs.map((leg, idx) => {
          const ex = expiries[Math.min(leg.expiryIdx, expiries.length - 1)];
          const T = getExpiryT(ex);
          const iv = window.QuantApp.QuantMath.sviIv(Math.log(leg.strike / ex.forward), T, ex.svi);
          const g = window.QuantApp.QuantMath.greeksB76(ex.forward, leg.strike, T, r, iv);
          const sign = (leg.side === 'B' ? 1 : -1) * leg.qty;
          const d = leg.cp === 'C' ? g.callDelta : g.putDelta;
          netDelta += sign * d;
          netGamma += sign * g.gamma * GAMMA_SCALE;
          netVega += sign * g.vega * mult;
          netTheta += sign * g.theta * mult;
          netVanna += sign * g.vanna;
          netVolga += sign * g.volga;

          const isBuy = leg.side === 'B';
          return `
            <span class="inline-flex items-center gap-1 px-1.5 py-0.5 rounded border ${isBuy ? 'bg-emerald-500/15 border-emerald-500/40 text-emerald-200' : 'bg-rose-500/15 border-rose-500/40 text-rose-200'}">
              <b>${isBuy ? '买' : '卖'}${leg.qty}</b> ${leg.contract} ${leg.strike}${leg.cp} <span class="text-slate-400">${(iv * 100).toFixed(1)}%</span>
              <button type="button" data-rmleg="${idx}" class="ml-0.5 text-slate-400 hover:text-white cursor-pointer">×</button>
            </span>
          `;
        }).join('')}</div>`;

        listEl.querySelectorAll('button[data-rmleg]').forEach(btn => {
          btn.addEventListener('click', () => {
            state.strategyLegs.splice(parseInt(btn.dataset.rmleg, 10), 1);
            rebuildAllViews();
          });
        });

        netGrid.classList.remove('hidden');
        document.getElementById('stNetDelta').textContent = `${netDelta >= 0 ? '+' : ''}${netDelta.toFixed(2)}手`;
        document.getElementById('stNetGamma').textContent = `${netGamma >= 0 ? '+' : ''}${netGamma.toFixed(3)}`;
        document.getElementById('stNetVega').textContent = `${netVega >= 0 ? '+' : ''}${netVega.toFixed(0)}元`;
        document.getElementById('stNetTheta').textContent = `${netTheta >= 0 ? '+' : ''}${netTheta.toFixed(0)}元`;
        document.getElementById('stNetVanna').textContent = `${netVanna >= 0 ? '+' : ''}${netVanna.toFixed(2)}`;
        document.getElementById('stNetVolga').textContent = `${netVolga >= 0 ? '+' : ''}${netVolga.toFixed(2)}`;
      }

      function setupAutoRefresh(sec) {
        state.autoSec = sec;
        saveWorkspace();
        if (state.autoTimer) { clearInterval(state.autoTimer); state.autoTimer = null; }
        const dot = document.getElementById('autoRefreshDot');
        const cd = document.getElementById('autoRefreshCountdown');
        if (state.play.active && sec > 0) {
          // 回放期间暂停定时刷新，退出回放后自动恢复
          dot.className = 'w-1.5 h-1.5 rounded-full bg-amber-400 shrink-0';
          cd.textContent = '暂停';
          cd.className = 'w-[34px] text-center font-mono text-[10.5px] text-amber-400 tabular-nums';
          return;
        }
        if (sec <= 0) {
          dot.className = 'w-1.5 h-1.5 rounded-full bg-slate-500 shrink-0';
          cd.textContent = '手动';
          cd.className = 'w-[34px] text-center font-mono text-[10.5px] text-slate-500 tabular-nums';
          return;
        }
        state.countdown = sec;
        dot.className = 'w-1.5 h-1.5 rounded-full bg-emerald-400 dot-emerald shrink-0';
        cd.textContent = `${state.countdown}s`;
        cd.className = 'w-[34px] text-center font-mono text-[10.5px] text-emerald-400 tabular-nums';
        state.autoTimer = setInterval(() => {
          state.countdown--;
          if (state.countdown <= 0) {
            state.countdown = state.autoSec;
            const onlyTrading = document.getElementById('toggleTradingOnly').checked;
            if (!onlyTrading || isTradingTimeNow()) syncSurface(state.symbol, true);
          }
          cd.textContent = `${state.countdown}s`;
        }, 1000);
      }

      function switchModule(mod) {
        state.activeModule = mod;
        if (mod !== 'surface' && (state.play.active || state.play.preloading)) stopPlayback({ restore: true, silent: true });
        const isSurface    = mod === 'surface';
        const isFlow       = mod === 'flow';
        const isMacro      = mod === 'macro';
        const isGlobal     = mod === 'globalMacro';
        const isTermStruct = mod === 'termStruct';
        const isAdvisor    = mod === 'advisor';
        const isAnyMacro   = isMacro || isGlobal;

        // 六个工作区 view 切换
        const views = [
          ['viewSurface',       isSurface],
          ['viewFlow',          isFlow],
          ['viewMacro',         isMacro],
          ['viewGlobalMacro',   isGlobal],
          ['viewTermStruct',    isTermStruct],
          ['viewAdvisor',       isAdvisor],
        ];
        views.forEach(([id, show]) => {
          const el = document.getElementById(id);
          if (el) {
            el.classList.toggle('hidden', !show);
            el.classList.toggle('flex', show);
          }
        });

        // 六个 header 控制条切换
        const bars = [
          ['headerSurfaceControls',    isSurface],
          ['headerFlowControls',       isFlow],
          ['headerMacroControls',      isMacro],
          ['headerGlobalMacroControls',isGlobal],
          ['headerTermStructControls', isTermStruct],
          ['headerAdvisorControls',    isAdvisor],
        ];
        bars.forEach(([id, show]) => {
          const el = document.getElementById(id);
          if (el) {
            el.classList.toggle('hidden', !show);
            el.classList.toggle('flex', show);
          }
        });

        // 导航按钮激活态
        document.querySelectorAll('#moduleSwitcher button').forEach(b => {
          const active = b.dataset.module === mod;
          b.className = active
            ? 'h-full px-2.5 rounded-md bg-[#1D4ED8] text-white shadow cursor-pointer transition flex items-center gap-1.5 whitespace-nowrap'
            : 'h-full px-2.5 rounded-md text-slate-400 hover:text-white cursor-pointer transition flex items-center gap-1.5 whitespace-nowrap';
        });

        // 模块启停：单个模块激活异常不得阻断其他 Tab 切换
        const safeActivate = (name, fn, viewId) => {
          try { fn(); } catch (err) {
            console.error(`[switchModule] ${name} 激活失败:`, err);
            // 不再只进控制台：模块容器内渲染可重试错误面板，用户可感知、可恢复
            if (viewId && window.QuantApp.safeMount) {
              try { window.QuantApp.safeMount(viewId, fn, name); } catch (e2) { console.error('[switchModule] 错误面板渲染失败', e2); }
            }
          }
        };
        safeActivate('FlowModule', () => window.QuantApp.FlowModule.setActive(isFlow), 'viewFlow');
        if (typeof window.QuantApp.MacroModule !== 'undefined' && window.QuantApp.MacroModule.setActive) safeActivate('MacroModule', () => window.QuantApp.MacroModule.setActive(isMacro), 'viewMacro');
        if (typeof window.QuantApp.GlobalMacroModule !== 'undefined' && window.QuantApp.GlobalMacroModule.setActive) safeActivate('GlobalMacroModule', () => window.QuantApp.GlobalMacroModule.setActive(isGlobal), 'viewGlobalMacro');
        if (typeof window.QuantApp.TermStructModule !== 'undefined' && window.QuantApp.TermStructModule.setActive) safeActivate('TermStructModule', () => window.QuantApp.TermStructModule.setActive(isTermStruct), 'viewTermStruct');
        if (typeof window.QuantApp.AdvisorModule !== 'undefined' && window.QuantApp.AdvisorModule.setActive) safeActivate('AdvisorModule', () => window.QuantApp.AdvisorModule.setActive(isAdvisor), 'viewAdvisor');

        // 3D 曲面 resize（仅切回 surface 时）
        if (isSurface) setTimeout(() => {
          window.QuantApp.Surface3D.handleResize(document.getElementById('threeContainer'));
          if (state.processedExpiries.length) rebuildAllViews();
        }, 40);
        saveWorkspace();
      }

      function jumpToSurfaceSymbol(sym) {
        switchModule('surface');
        syncSurface(sym, false);
      }

      function initPicker() {
        const modal = document.getElementById('symbolPickerModal');
        const input = document.getElementById('symbolSearchInput');
        const grid = document.getElementById('pickerGrid');
        let activeEx = 'ALL';

        function renderGrid() {
          const q = input.value.trim().toUpperCase();
          const list = window.QuantApp.SymbolCatalog.listAll().filter(item => {
            if (activeEx === 'FAV' && !window.QuantApp.SymbolCatalog.isFav(item.code)) return false;
            if (activeEx !== 'ALL' && activeEx !== 'FAV' && item.exchange !== activeEx) return false;
            if (q && !item.code.includes(q) && !item.name.includes(q) && !item.exchange.includes(q)) return false;
            return true;
          });
          grid.innerHTML = list.map(item => {
            const fav = window.QuantApp.SymbolCatalog.isFav(item.code);
            const cur = item.code === state.symbol;
            return `
              <div data-pick="${item.code}" class="p-2 rounded-lg border cursor-pointer transition flex items-center justify-between ${cur ? 'bg-[#172540] border-[#4BC5F4]' : 'bg-[#0A0D14] border-[#1E273B] hover:border-slate-500'}">
                <div class="truncate">
                  <div class="flex items-center gap-1">
                    <span class="font-mono font-bold text-white text-xs">${item.code}</span>
                    <span class="text-[9px] font-mono text-amber-300/90">${item.exchange}</span>
                    <span class="text-[8.5px] font-mono ${item.style === 'AMERICAN' ? 'text-[#63E3C8]' : 'text-[#4BC5F4]'}">${item.style === 'AMERICAN' ? '美' : '欧'}</span>
                  </div>
                  <div class="text-[11px] text-slate-300 truncate">${item.name}</div>
                </div>
                <button type="button" data-fav="${item.code}" class="text-sm px-1 cursor-pointer ${fav ? 'text-amber-400' : 'text-slate-600 hover:text-amber-300'}">★</button>
              </div>
            `;
          }).join('');
          grid.querySelectorAll('[data-pick]').forEach(el => {
            el.addEventListener('click', e => {
              if (e.target.dataset.fav) return;
              modal.classList.add('hidden');
              syncSurface(el.dataset.pick, false);
            });
          });
          grid.querySelectorAll('[data-fav]').forEach(btn => {
            btn.addEventListener('click', e => {
              e.stopPropagation();
              window.QuantApp.SymbolCatalog.toggleFav(btn.dataset.fav);
              renderGrid();
            });
          });
        }

        document.getElementById('btnSymbolPicker').addEventListener('click', () => {
          modal.classList.remove('hidden');
          input.value = '';
          renderGrid();
          setTimeout(() => input.focus(), 30);
        });
        document.getElementById('btnClosePicker').addEventListener('click', () => modal.classList.add('hidden'));
        modal.addEventListener('click', e => { if (e.target === modal) modal.classList.add('hidden'); });
        input.addEventListener('input', renderGrid);
        input.addEventListener('keydown', e => {
          if (e.key === 'Enter') {
            const raw = input.value.trim().replace(/[^A-Za-z]/g, '').toUpperCase();
            if (raw) { modal.classList.add('hidden'); syncSurface(raw, false); }
          }
        });
        document.querySelectorAll('#pickerExTabs button').forEach(btn => {
          btn.addEventListener('click', () => {
            activeEx = btn.dataset.ex;
            document.querySelectorAll('#pickerExTabs button').forEach(b => {
              b.className = b.dataset.ex === activeEx
                ? 'px-2.5 py-1 rounded-md bg-[#2563EB] text-white font-semibold cursor-pointer'
                : 'px-2.5 py-1 rounded-md text-slate-400 hover:text-white cursor-pointer';
            });
            renderGrid();
          });
        });
      }

      /* ====== 曲面交易日切换（模块级：syncSurface 与 bindEvents 共用） ====== */
      function updateSurfaceDateUI() {
        const lbl = document.getElementById('surfaceDateLabel');
        const tag = document.getElementById('surfaceArchiveTag');
        const prevBtn = document.getElementById('btnSurfacePrevDay');
        const nextBtn = document.getElementById('btnSurfaceNextDay');
        const todayBtn = document.getElementById('btnSurfaceToday');
        const pickBtn = document.getElementById('btnSurfaceDatePick');
        if (!lbl || !tag || !prevBtn || !nextBtn) return;
        const playing = state.play.active && state.play.frames.length;
        if (playing) {
          const fr = state.play.frames[Math.min(state.play.pos, state.play.frames.length - 1)];
          const fd = fr ? fr.date : state.surfaceDate;
          lbl.textContent = fd ? `${fd.slice(2, 4)}-${fd.slice(4, 6)}-${fd.slice(6, 8)}` : '--';
          lbl.className = 'text-amber-300';
          tag.textContent = '回放';
          tag.classList.remove('hidden');
        } else if (state.surfaceDate) {
          const d = state.surfaceDate;
          lbl.textContent = `${d.slice(2, 4)}-${d.slice(4, 6)}-${d.slice(6, 8)}`;
          lbl.className = state.dateLoading ? 'text-amber-300' : 'text-violet-300';
          tag.textContent = state.dateLoading ? '加载中' : '归档';
          tag.classList.remove('hidden');
        } else {
          lbl.textContent = '今天';
          lbl.className = 'text-[#4BC5F4]';
          if (state.dateLoading) {
            tag.textContent = '加载中';
            tag.classList.remove('hidden');
          } else {
            tag.classList.add('hidden');
          }
        }
        const dates = state.archiveDates;
        const idx = dates.indexOf(state.surfaceDate);
        // archiveDates 按日期倒序：[0]=最新归档。null(今天/实时) 比 index 0 更新
        prevBtn.disabled = playing || dates.length === 0 || (state.surfaceDate !== null && idx >= dates.length - 1);
        nextBtn.disabled = playing || (state.surfaceDate === null);
        if (todayBtn) {
          todayBtn.disabled = playing || state.surfaceDate === null;
          todayBtn.classList.toggle('opacity-40', todayBtn.disabled);
          todayBtn.classList.toggle('cursor-not-allowed', todayBtn.disabled);
          todayBtn.title = state.surfaceDate ? '回到最新交易日（实时拉取）' : '当前就是最新';
        }
        if (pickBtn) pickBtn.title = state.surfaceDate ? `当前查看 ${ymdToDash(state.surfaceDate)} · 点击打开交易日历` : '当前为实时数据 · 点击打开交易日历';
      }

      function applySurfaceDate(ymd) {
        if (state.play.active || state.play.preloading) stopPlayback({ restore: false, silent: true });
        state.surfaceDate = ymd || null;
        state.dateLoading = true;
        state.baselineErr = null;
        updateSurfaceDateUI();
        syncSurface(state.symbol, true);
      }

      async function fetchArchiveDates(sym, force) {
        // 同一品种正在拉取时共享同一个 Promise，避免日历打开时读到空列表
        if (state.archiveFetching) {
          const inflightSym = state.archiveFetchSym;
          try { await state.archiveFetchPromise; } catch {}
          if (inflightSym === sym) return;
        }
        if (!force && state.archiveFetchedSym === sym && state.archiveDates.length) {
          updateSurfaceDateUI();
          return;
        }
        state.archiveFetching = true;
        state.archiveFetchSym = sym;
        state.archiveFetchPromise = (async () => {
          // 优先调 /api/snapshots/list；404 或无接口时 fallback 到空列表
          let dates = [];
          try {
            const r = await fetch('/api/snapshots/list?symbol=' + encodeURIComponent(sym));
            if (r.ok) {
              const j = await r.json();
              const live = state.liveTradingDay;
              dates = (j.files || []).map(f => {
                const m = f.match(/_(\d{8})\.json$/);
                return m ? m[1] : null;
              }).filter(d => d && d !== live && d !== todayYmd())  // 当天归档可能是盘中快照，统一排除
                .sort().reverse();
            }
          } catch {
            dates = [];
          }
          // 请求期间已切品种：丢弃旧品种的归档列表，避免日期与品种错配
          if (state.symbol === sym) state.archiveDates = dates;
        })();
        try {
          await state.archiveFetchPromise;
        } finally {
          state.archiveFetching = false;
          state.archiveFetchPromise = null;
          state.archiveFetchSym = null;
          updateSurfaceDateUI();
          updatePlayBar();
        }
      }

      /* ==================== 3D 曲面交易日历（单日跳转 / 回放区间 / 基准日） ==================== */
      const SF_CAL = {
        mode: 'date',
        y: 0, m: 0,
        datesAsc: [],
        dragFrom: null, dragTo: null, dragging: false,
        autoTimer: null,
        tempDate: null,
        tempBaseline: null,
        tempRange: null,
        revertOnCancel: false,
        closeTimer: null
      };
      const SF_CAL_AUTO_MS = 520;

      function sfCalMonthIdx(d) { return +d.slice(0, 4) * 12 + (+d.slice(5, 7)) - 1; }
      function sfCalSetMonth(dashed) {
        if (!dashed) return;
        SF_CAL.y = +dashed.slice(0, 4);
        SF_CAL.m = +dashed.slice(5, 7);
      }
      function sfCalSelectableDates() {
        const effDash = ymdToDash(effectiveViewDate());
        const all = (state.archiveDates || []).slice().sort().map(ymdToDash);
        if (SF_CAL.mode !== 'baseline') return all;
        return all.filter(d => d < effDash);
      }

      async function openSurfaceCalendar(mode, opts) {
        SF_CAL.mode = mode || 'date';
        SF_CAL.revertOnCancel = !!(opts && opts.revertOnCancel);
        SF_CAL.dragging = false;
        SF_CAL.dragFrom = SF_CAL.dragTo = null;
        SF_CAL.autoTimer && clearInterval(SF_CAL.autoTimer);
        SF_CAL.autoTimer = null;
        if (SF_CAL.closeTimer) { clearTimeout(SF_CAL.closeTimer); SF_CAL.closeTimer = null; }

        if (!state.archiveDates.length) await fetchArchiveDates(state.symbol, true);
        SF_CAL.datesAsc = sfCalSelectableDates();

        const modal = document.getElementById('sfModalCal');
        const quick = document.getElementById('sfCalQuick');
        const head = document.getElementById('sfCalHeadTitle');
        const hint = document.getElementById('sfCalHint');
        if (!modal) return;

        if (SF_CAL.mode === 'range') {
          let r = state.play.range;
          if (!r || getRangeDates(r).length < 2) r = defaultPlayRange(20);
          SF_CAL.tempRange = r ? { start: ymdToDash(r.start), end: ymdToDash(r.end) } : null;
          SF_CAL.tempDate = null;
          SF_CAL.tempBaseline = null;
          sfCalSetMonth(SF_CAL.tempRange ? SF_CAL.tempRange.end : (SF_CAL.datesAsc[SF_CAL.datesAsc.length - 1] || null));
          if (head) head.textContent = '回放区间';
          if (hint) hint.textContent = '按住拖动＝选连续区间（拖到边缘可跨月）· 至少 2 个交易日';
          if (quick) quick.classList.remove('hidden');
        } else if (SF_CAL.mode === 'baseline') {
          SF_CAL.tempRange = null;
          SF_CAL.tempDate = null;
          const fallback = getArchivePrevDate(effectiveViewDate());
          SF_CAL.tempBaseline = ymdToDash(state.customBaselineDate || fallback || null);
          sfCalSetMonth(SF_CAL.tempBaseline || SF_CAL.datesAsc[SF_CAL.datesAsc.length - 1] || null);
          if (head) head.textContent = '选择基准日';
          if (hint) hint.textContent = `基准日必须早于当前交易日 ${ymdToDash(effectiveViewDate())}`;
          if (quick) quick.classList.add('hidden');
        } else {
          SF_CAL.tempRange = null;
          SF_CAL.tempBaseline = null;
          SF_CAL.tempDate = state.surfaceDate ? ymdToDash(state.surfaceDate) : null;
          sfCalSetMonth(SF_CAL.tempDate || SF_CAL.datesAsc[SF_CAL.datesAsc.length - 1] || null);
          if (head) head.textContent = '曲面交易日';
          if (hint) hint.textContent = '点击＝跳转该交易日（仅列出有归档的交易日）';
          if (quick) quick.classList.add('hidden');
        }
        if (!SF_CAL.y && !SF_CAL.m) {
          const now = new Date();
          SF_CAL.y = now.getFullYear();
          SF_CAL.m = now.getMonth() + 1;
        }
        renderSurfaceCalendar();
        modal.classList.remove('hidden');
        modal.classList.add('show');
      }

      function closeSurfaceCalendar() {
        SF_CAL.autoTimer && clearInterval(SF_CAL.autoTimer);
        SF_CAL.autoTimer = null;
        SF_CAL.dragging = false;
        SF_CAL.dragFrom = SF_CAL.dragTo = null;
        const modal = document.getElementById('sfModalCal');
        if (modal) {
          modal.classList.remove('show');
          if (SF_CAL.closeTimer) clearTimeout(SF_CAL.closeTimer);
          SF_CAL.closeTimer = setTimeout(() => {
            modal.classList.add('hidden');
            SF_CAL.closeTimer = null;
          }, 160);
        }
        if (SF_CAL.mode === 'baseline' && SF_CAL.revertOnCancel && !state.customBaselineDate) {
          state.baselineMode = state.openBaseline ? 'open' : 'session';
          const sel = document.getElementById('baselineModeSelect');
          if (sel) sel.value = state.baselineMode;
          rebuildAllViews();
        }
        SF_CAL.revertOnCancel = false;
      }

      function sfCalStep(dm) {
        SF_CAL.m += dm;
        if (SF_CAL.m > 12) { SF_CAL.m = 1; SF_CAL.y++; }
        if (SF_CAL.m < 1) { SF_CAL.m = 12; SF_CAL.y--; }
        renderSurfaceCalendar();
      }

      function renderSurfaceCalendar() {
        const grid = document.getElementById('sfCalGrid');
        const title = document.getElementById('sfCalTitle');
        const prev = document.getElementById('sfCalPrev');
        const next = document.getElementById('sfCalNext');
        const countEl = document.getElementById('sfCalHeaderCount');
        if (!grid) return;
        const ds = SF_CAL.datesAsc;
        if (countEl) countEl.textContent = `(共 ${ds.length} 个交易日)`;
        if (!ds.length) {
          grid.innerHTML = '';
          if (title) title.textContent = '暂无归档';
          if (prev) prev.disabled = true;
          if (next) next.disabled = true;
          renderSurfaceCalChips();
          return;
        }
        const firstM = sfCalMonthIdx(ds[0]), lastM = sfCalMonthIdx(ds[ds.length - 1]);
        const curM = SF_CAL.y * 12 + SF_CAL.m - 1;
        if (curM < firstM) { SF_CAL.y = +ds[0].slice(0, 4); SF_CAL.m = +ds[0].slice(5, 7); }
        if (curM > lastM) { SF_CAL.y = +ds[ds.length - 1].slice(0, 4); SF_CAL.m = +ds[ds.length - 1].slice(5, 7); }
        const curM2 = SF_CAL.y * 12 + SF_CAL.m - 1;
        if (prev) prev.disabled = curM2 <= firstM;
        if (next) next.disabled = curM2 >= lastM;
        if (title) title.textContent = SF_CAL.y + ' 年 ' + String(SF_CAL.m).padStart(2, '0') + ' 月';

        const daySet = {};
        ds.forEach(d => { daySet[d] = 1; });
        const off = (new Date(SF_CAL.y, SF_CAL.m - 1, 1).getDay() + 6) % 7;
        const dim = new Date(SF_CAL.y, SF_CAL.m, 0).getDate();
        let html = '';
        ['一', '二', '三', '四', '五', '六', '日'].forEach(w => { html += '<div class="cal-wd">' + w + '</div>'; });
        for (let i = 0; i < off; i++) html += '<div></div>';
        for (let d2 = 1; d2 <= dim; d2++) {
          const key = SF_CAL.y + '-' + String(SF_CAL.m).padStart(2, '0') + '-' + String(d2).padStart(2, '0');
          const ok = !!daySet[key];
          let on = false;
          if (SF_CAL.mode === 'range') {
            on = !!(SF_CAL.tempRange && key >= SF_CAL.tempRange.start && key <= SF_CAL.tempRange.end);
          } else if (SF_CAL.mode === 'baseline') {
            on = SF_CAL.tempBaseline === key;
          } else {
            on = SF_CAL.tempDate === key;
          }
          const cls = 'cal-d ' + (ok ? 'ok' : 'no') + (on ? ' on' : '');
          html += '<div class="' + cls + '"' + (ok ? ' data-d="' + key + '" data-base="' + cls + '"' : '') + '>'
            + d2 + '<span class="cd-mark"></span></div>';
        }
        grid.innerHTML = html;
        updateSurfaceCalPreview();
        renderSurfaceCalChips();
      }

      function updateSurfaceCalPreview() {
        const grid = document.getElementById('sfCalGrid');
        if (!grid) return;
        grid.classList.toggle('dragging', !!SF_CAL.dragging);
        let lo = null, hi = null;
        if (SF_CAL.dragging && SF_CAL.dragFrom && SF_CAL.dragTo) {
          lo = SF_CAL.dragFrom < SF_CAL.dragTo ? SF_CAL.dragFrom : SF_CAL.dragTo;
          hi = SF_CAL.dragFrom < SF_CAL.dragTo ? SF_CAL.dragTo : SF_CAL.dragFrom;
        }
        Array.prototype.forEach.call(grid.querySelectorAll('[data-base]'), c => {
          let cls = c.getAttribute('data-base');
          const d = c.getAttribute('data-d');
          if (d && lo && d >= lo && d <= hi) cls += ' mark';
          if (d && SF_CAL.dragging && (d === SF_CAL.dragFrom || d === SF_CAL.dragTo)) cls += ' end';
          if (c.className !== cls) c.className = cls;
        });
      }

      function renderSurfaceCalChips() {
        const list = document.getElementById('sfCalChips');
        if (!list) return;
        list.innerHTML = '';
        const add = text => {
          const el = document.createElement('div');
          el.className = 'dselchip';
          el.innerHTML = '<span class="sdot"></span>' + text;
          list.appendChild(el);
        };
        if (SF_CAL.mode === 'range') {
          if (SF_CAL.tempRange) {
            const n = (state.archiveDates || []).filter(d => ymdToDash(d) >= SF_CAL.tempRange.start && ymdToDash(d) <= SF_CAL.tempRange.end).length;
            add(`${SF_CAL.tempRange.start} ~ ${SF_CAL.tempRange.end} · ${n}日`);
          } else add('未选择回放区间');
        } else if (SF_CAL.mode === 'baseline') {
          add(SF_CAL.tempBaseline ? `基准 ${SF_CAL.tempBaseline}` : '未选择基准日');
        } else {
          add(state.surfaceDate ? `当前 ${ymdToDash(state.surfaceDate)}` : '当前 · 实时最新');
        }
      }

      function sfCalAutoStop() { if (SF_CAL.autoTimer) { clearInterval(SF_CAL.autoTimer); SF_CAL.autoTimer = null; } }
      function sfCalAutoStart(dir) {
        if (SF_CAL.autoTimer && SF_CAL.autoTimer.dir === dir) return;
        sfCalAutoStop();
        const step = () => {
          if (!SF_CAL.dragging) { sfCalAutoStop(); return; }
          const ds = SF_CAL.datesAsc;
          if (!ds.length) { sfCalAutoStop(); return; }
          const curM = SF_CAL.y * 12 + SF_CAL.m - 1;
          if (dir < 0 && curM <= sfCalMonthIdx(ds[0])) { sfCalAutoStop(); return; }
          if (dir > 0 && curM >= sfCalMonthIdx(ds[ds.length - 1])) { sfCalAutoStop(); return; }
          sfCalStep(dir);
        };
        step();
        SF_CAL.autoTimer = setInterval(step, SF_CAL_AUTO_MS);
        SF_CAL.autoTimer.dir = dir;
      }

      function sfCalPointerDown(e) {
        const cell = e.target.closest ? e.target.closest('.cal-d.ok') : null;
        if (!cell) return;
        SF_CAL.dragging = true;
        SF_CAL.dragFrom = SF_CAL.dragTo = cell.getAttribute('data-d');
        sfCalAutoStop();
        try { e.currentTarget.setPointerCapture(e.pointerId); } catch (err) {}
        e.preventDefault();
        updateSurfaceCalPreview();
      }
      function sfCalPointerMove(e) {
        if (!SF_CAL.dragging) return;
        if (SF_CAL.mode !== 'range') return;   // 单日/基准日模式只取按下/落点
        const grid = document.getElementById('sfCalGrid');
        if (!grid) return;
        const r = grid.getBoundingClientRect();
        const inX = e.clientX >= r.left - 4 && e.clientX <= r.right + 4;
        const dir = inX ? (e.clientY < r.top - 6 ? -1 : (e.clientY > r.bottom + 6 ? 1 : 0)) : 0;
        if (dir) { sfCalAutoStart(dir); return; }
        sfCalAutoStop();
        const el = document.elementFromPoint(e.clientX, e.clientY);
        const cell = el && el.closest ? el.closest('.cal-d.ok') : null;
        if (!cell) return;
        const d = cell.getAttribute('data-d');
        if (d && d !== SF_CAL.dragTo) { SF_CAL.dragTo = d; updateSurfaceCalPreview(); }
      }
      function sfCalPointerCancel() {
        sfCalAutoStop();
        SF_CAL.dragging = false;
        SF_CAL.dragFrom = SF_CAL.dragTo = null;
        updateSurfaceCalPreview();
      }
      function sfCalPointerUp() {
        sfCalAutoStop();
        const a = SF_CAL.dragFrom, b = SF_CAL.dragTo;
        SF_CAL.dragging = false;
        SF_CAL.dragFrom = SF_CAL.dragTo = null;
        if (!a) { updateSurfaceCalPreview(); return; }
        const hint = document.getElementById('sfCalHint');

        if (SF_CAL.mode === 'range') {
          if (!b || a === b) {
            if (hint) hint.textContent = '区间至少需要 2 个交易日，请按住拖动选择';
            updateSurfaceCalPreview();
            return;
          }
          const lo = a < b ? a : b, hi = a < b ? b : a;
          let dates = (state.archiveDates || []).filter(d => {
            const dd = ymdToDash(d); return dd >= lo && dd <= hi;
          }).sort();
          if (dates.length < 2) {
            if (hint) hint.textContent = '所选区间内没有足够交易日';
            updateSurfaceCalPreview();
            return;
          }
          if (dates.length > MAX_PLAY_DAYS) {
            dates = dates.slice(dates.length - MAX_PLAY_DAYS);
            if (hint) hint.textContent = `区间超过 ${MAX_PLAY_DAYS} 个交易日，已保留最近 ${MAX_PLAY_DAYS} 日`;
          }
          const range = { start: dates[0], end: dates[dates.length - 1] };
          state.play.range = range;
          savePlayRange(range);
          SF_CAL.tempRange = { start: ymdToDash(range.start), end: ymdToDash(range.end) };
          closeSurfaceCalendar();
          updatePlayBar();
          return;
        }

        const target = b || a;
        const ymd = dashToYmd(target);
        if (SF_CAL.mode === 'baseline') {
          const ok = applyCustomBaselineDate(ymd);
          if (!ok) { renderSurfaceCalendar(); return; }
          closeSurfaceCalendar();
          return;
        }
        SF_CAL.tempDate = target;
        closeSurfaceCalendar();
        applySurfaceDate(ymd);
      }
      function sfCalQuick(q) {
        const dates = state.archiveDates || [];
        if (!dates.length) return;
        if (SF_CAL.mode === 'range') {
          const n = q === 'latest' ? 2 : (parseInt(q.slice(1), 10) || 20);
          const take = dates.slice(0, Math.min(MAX_PLAY_DAYS, Math.max(2, n)));
          if (take.length < 2) return;
          const range = { start: take[take.length - 1], end: take[0] };
          state.play.range = range;
          savePlayRange(range);
          SF_CAL.tempRange = { start: ymdToDash(range.start), end: ymdToDash(range.end) };
          closeSurfaceCalendar();
          updatePlayBar();
          return;
        }
        const n = q === 'latest' ? 1 : (parseInt(q.slice(1), 10) || 1);
        const pick = dates[Math.min(n - 1, dates.length - 1)];
        if (SF_CAL.mode === 'baseline') {
          if (applyCustomBaselineDate(pick)) closeSurfaceCalendar();
          return;
        }
        SF_CAL.tempDate = ymdToDash(pick);
        closeSurfaceCalendar();
        applySurfaceDate(pick);
      }

      /* ==================== 曲面区间回放（离散交易日帧，不做跨日插值） ==================== */
      function suspendAutoRefresh() {
        if (state.autoTimer) { clearInterval(state.autoTimer); state.autoTimer = null; }
        const cd = document.getElementById('autoRefreshCountdown');
        if (cd && state.autoSec > 0) {
          cd.textContent = '暂停';
          cd.className = 'w-[34px] text-center font-mono text-[10.5px] text-amber-400 tabular-nums';
        }
      }
      function resumeAutoRefreshAfterPlayback() {
        if (state.autoSec > 0) setupAutoRefresh(state.autoSec);
      }

      function updatePlayBar() {
        const bar = document.getElementById('sfPlayBar');
        if (!bar) return;
        const p = state.play;
        const range = p.range;
        const running = p.active || p.preloading;
        const dates = range ? getRangeDates(range) : [];
        const btn = document.getElementById('sfPlayBtn');
        const icoPlay = document.getElementById('sfPlayIcoPlay');
        const icoPause = document.getElementById('sfPlayIcoPause');
        const txt = document.getElementById('sfPlayTxt');
        const spd = document.getElementById('sfPlaySpd');
        const rangeLabel = document.getElementById('sfRangeLabel');
        const frameLabel = document.getElementById('sfFrameLabel');
        const preloadTag = document.getElementById('sfPreloadTag');
        const fill = document.getElementById('sfPlayProgFill');

        bar.classList.toggle('active', running);
        if (btn) {
          btn.classList.toggle('playing', !!p.playing || !!p.active);
          btn.disabled = !!p.preloading;
          btn.classList.toggle('opacity-40', !!p.preloading);
          btn.classList.toggle('cursor-not-allowed', !!p.preloading);
        }
        if (icoPlay) icoPlay.style.display = p.playing ? 'none' : '';
        if (icoPause) icoPause.style.display = p.playing ? '' : 'none';
        if (txt) txt.textContent = p.preloading ? '预载中' : (p.playing ? '暂停' : (p.active ? '继续' : '播放'));
        if (spd) spd.textContent = p.speed + '×';
        if (rangeLabel) {
          rangeLabel.textContent = range
            ? `区间 ${fmtMd(range.start)}~${fmtMd(range.end)} · ${dates.length}日`
            : '区间 --';
        }
        if (frameLabel) {
          if (p.active && p.frames.length) {
            const fr = p.frames[Math.min(p.pos, p.frames.length - 1)];
            frameLabel.textContent = `${p.pos + 1}/${p.frames.length} · ${fmtMd(fr.date)}`;
          } else if (dates.length) {
            frameLabel.textContent = `共 ${dates.length} 日`;
          } else {
            frameLabel.textContent = '未选区间';
          }
        }
        if (preloadTag) {
          if (p.preloading) {
            preloadTag.textContent = `预载 ${p.preloadDone}/${p.preloadTotal}`;
            preloadTag.classList.remove('hidden');
          } else if (p.skipped && p.skipped.length) {
            preloadTag.textContent = `跳过 ${p.skipped.length} 日`;
            preloadTag.title = '以下交易日归档缺失或读取失败，已跳过：' + p.skipped.map(fmtMd).join('、');
            preloadTag.classList.remove('hidden');
          } else {
            preloadTag.classList.add('hidden');
            preloadTag.title = '';
          }
        }
        if (fill) {
          const pct = (p.active && p.frames.length > 1) ? (p.pos / (p.frames.length - 1)) * 100 : 0;
          fill.style.width = pct.toFixed(1) + '%';
        }
      }

      /**
       * 回放冻结量程：按 3D 实际绘制的 SVI 曲面取样（与 rebuildAllViews 同一套
       * x 轴/近端过滤逻辑），不再扫原始报价 IV。
       * 原因：归档里的深虚值最小跳动价会反解出 100%+ 的假 IV，若用它当量程，
       * 正常曲面（约 18%~35%）只会占 Z 轴一小条，回放看起来就是一块平板。
       */
      function computeIvViewRange(expiries, r) {
        if (!expiries || !expiries.length) return null;
        const plot = state.hideNear
          ? expiries.filter(e => (e.tradingDte || e.dte || 0) >= 5)
          : expiries;
        const list = plot.length ? plot : [expiries[0]];
        const front = list[0];
        const frontStrikes = ((front && front.strikes) || []).map(s => s.strike).sort((a, b) => a - b);
        const band = frontStrikes.filter(k => k >= front.forward * 0.86 && k <= front.forward * 1.14);
        const useReal = band.length >= 5;
        const bandK0 = useReal ? band[0] : 0;
        const bandK1 = useReal ? band[band.length - 1] : 0;
        const bandSpan = bandK1 - bandK0;
        const nx = 29;
        let lo = Infinity, hi = -Infinity;
        list.forEach(ex => {
          const T = getExpiryT(ex);
          const F = ex.forward;
          for (let i = 0; i < nx; i++) {
            const frac = i / (nx - 1);
            let K;
            if (state.xAxis === 'delta') {
              K = window.QuantApp.QuantMath.solveStrikeForCallDelta(0.90 - frac * 0.80, F, T, r, ex.svi);
            } else if (state.xAxis === 'moneyness') {
              K = F * (0.86 + frac * 0.28);
            } else {
              K = useReal ? bandK0 + frac * bandSpan : front.forward * (0.88 + frac * 0.24);
            }
            const iv = window.QuantApp.QuantMath.sviIv(Math.log(K / F), T, ex.svi) * 100;
            if (Number.isFinite(iv)) { if (iv < lo) lo = iv; if (iv > hi) hi = iv; }
          }
        });
        return (Number.isFinite(lo) && Number.isFinite(hi) && hi > lo) ? { lo, hi } : null;
      }

      function computePlayIvRange(frames) {
        let lo = Infinity, hi = -Infinity;
        const merge = rr => {
          if (!rr) return;
          if (rr.lo < lo) lo = rr.lo;
          if (rr.hi > hi) hi = rr.hi;
        };
        frames.forEach(fr => {
          const n = (fr.processed || []).length;
          const shifted = (fr.processed || []).map((ex, i) => Object.assign({}, ex, { svi: applySviShift(ex, i, n) }));
          merge(computeIvViewRange(shifted, (fr.raw && fr.raw.riskFreeRate) || 0.018));
        });
        const base = getActiveBaseline();
        if (base && window.QuantApp.Surface3D.getLayer('baseSurf')) {
          merge(computeIvViewRange(base.expiries, (state.raw && state.raw.riskFreeRate) || 0.018));
        }
        if (!Number.isFinite(lo) || !Number.isFinite(hi) || hi <= lo) return null;
        const pad = (hi - lo) * 0.02 + 0.05;
        return { ivMin: lo - pad, ivMax: hi + pad };
      }

      async function preloadPlayFrames(dates, seq) {
        const p = state.play;
        const out = new Array(dates.length).fill(null);
        p.frames = [];
        p.skipped = [];
        p.preloading = true;
        p.preloadDone = 0;
        p.preloadTotal = dates.length;
        updatePlayBar();
        let next = 0;
        const worker = async () => {
          while (next < dates.length) {
            if (seq !== p.seq) return;
            const i = next++;
            const d = dates[i];
            try {
              const raw = await getArchiveRaw(d);
              if (seq !== p.seq) return;
              out[i] = { date: d, raw, processed: processExpiries(raw.expiries) };
            } catch (e) {
              if (seq !== p.seq) return;
              p.skipped.push(d);
            }
            p.preloadDone++;
            updatePlayBar();
          }
        };
        await Promise.all([worker(), worker(), worker()]);
        if (seq !== p.seq) return;
        p.frames = out.filter(Boolean);
        p.preloading = false;
        updatePlayBar();
      }

      function applyPlaybackFrame(idx) {
        const p = state.play;
        if (!p.frames.length) return;
        const i = Math.max(0, Math.min(idx, p.frames.length - 1));
        const fr = p.frames[i];
        p.pos = i;
        state.dateLoading = false;
        state.surfaceDate = fr.date;
        state.raw = fr.raw;
        state.processedExpiries = fr.processed;
        updateSurfaceDateUI();
        updateTopBadges(fr.raw);
        updatePlayBar();
        rebuildAllViews();
      }

      function startPlaybackTimer() {
        const p = state.play;
        if (p.timer) clearInterval(p.timer);
        p.timer = setInterval(() => {
          if (!p.playing || !p.frames.length) return;
          applyPlaybackFrame(p.pos + 1 >= p.frames.length ? 0 : p.pos + 1);
        }, Math.max(120, PLAY_FRAME_MS / p.speed));
      }

      function pausePlayback() {
        const p = state.play;
        p.playing = false;
        if (p.timer) { clearInterval(p.timer); p.timer = null; }
        updatePlayBar();
      }

      function resumePlayback() {
        const p = state.play;
        if (!p.active) { startPlayback(); return; }
        p.playing = true;
        startPlaybackTimer();
        updatePlayBar();
      }

      function stopPlayback(opts) {
        const p = state.play;
        const restore = !opts || opts.restore !== false;
        const silent = !!(opts && opts.silent);
        const wasActive = p.active || p.preloading;
        if (!wasActive) { updatePlayBar(); return; }
        p.seq++;                       // 使预载/旧帧全部失效
        if (p.timer) { clearInterval(p.timer); p.timer = null; }
        p.playing = false;
        p.active = false;
        p.preloading = false;
        p.frames = [];
        p.pos = 0;
        p.preloadDone = 0;
        p.preloadTotal = 0;
        p.scale = null;
        p.captureScale = false;
        state.openBaseline = p.savedOpenBaseline;
        state.deltaAtmHistory = p.savedDeltaHistory || [];
        state.deltaSource = p.savedDeltaSource || null;
        p.savedOpenBaseline = null;
        p.savedDeltaHistory = null;
        p.savedDeltaSource = null;
        updatePlayBar();
        resumeAutoRefreshAfterPlayback();
        if (restore) {
          state.surfaceDate = p.savedDate;
          state.dateLoading = true;
          p.savedDate = null;
          updateSurfaceDateUI();
          syncSurface(state.symbol, true);
        } else if (!silent) {
          updateSurfaceDateUI();
        }
        p.savedDate = null;
      }

      async function startPlayback() {
        const p = state.play;
        if (p.preloading) return;
        if (p.active) { resumePlayback(); return; }
        if (!state.archiveDates.length) {
          await fetchArchiveDates(state.symbol, true);
          if (!state.archiveDates.length) {
            alert('暂无历史归档交易日，无法回放。请确认桥接服务已生成 surface_snapshots / surface_hist。');
            return;
          }
        }
        if (!p.range || getRangeDates(p.range).length < 2) {
          p.range = defaultPlayRange(20);
          if (p.range) savePlayRange(p.range);
        }
        if (!p.range) { openSurfaceCalendar('range'); return; }
        const dates = getRangeDates(p.range);
        if (dates.length < 2) { openSurfaceCalendar('range'); return; }

        const first = dates[0];
        const seq = ++p.seq;
        p.savedDate = state.surfaceDate;
        p.savedOpenBaseline = state.openBaseline;
        p.savedDeltaHistory = state.deltaAtmHistory.slice();
        p.savedDeltaSource = state.deltaSource;
        const savedCustomBaseline = state.customBaseline;
        // 回放优先：使在途曲面/基准响应失效，避免异步结果覆盖回放帧
        state.surfaceReqSeq++;
        state.baselineSeq++;
        state.pendingDate = undefined;
        state.pendingTimeMode = undefined;
        suspendAutoRefresh();

        // 回放基准：固定为「区间起始日前一交易日收盘」，全程不滚动
        if (state.baselineMode === 'open') {
          const prev = getArchivePrevDate(first);
          state.baselineErr = null;
          if (prev) {
            try {
              const raw = await getArchiveRaw(prev);
              if (seq !== p.seq) return;
              state.openBaseline = buildArchiveBaseline(raw, prev, 'archived_prev_close');
            } catch (e) {
              if (seq !== p.seq) return;
              state.openBaseline = null;
              state.baselineErr = `区间前收 ${fmtMd(prev)} 归档读取失败`;
            }
          } else {
            state.openBaseline = null;
            state.baselineErr = '区间起始日之前无可用归档，回放无前收基准';
          }
        } else if (state.baselineMode === 'custom') {
          if (!state.customBaselineDate || state.customBaselineDate >= first) {
            state.customBaseline = savedCustomBaseline;
            p.savedDate = null;
            p.savedOpenBaseline = null;
            p.savedDeltaHistory = null;
            p.savedDeltaSource = null;
            resumeAutoRefreshAfterPlayback();
            updatePlayBar();
            alert(`指定基准日必须早于回放区间起始日 ${fmtMd(first)}`);
            return;
          }
        }

        await preloadPlayFrames(dates, seq);
        if (seq !== p.seq) return;
        if (p.frames.length < 2) {
          state.openBaseline = p.savedOpenBaseline;
          p.savedDate = null;
          p.savedOpenBaseline = null;
          p.savedDeltaHistory = null;
          p.savedDeltaSource = null;
          p.preloading = false;
          resumeAutoRefreshAfterPlayback();
          alert('区间内有效交易日不足 2 天（归档缺失或读取失败），无法回放。');
          updatePlayBar();
          return;
        }

        p.active = true;
        p.playing = true;
        p.pos = 0;
        p.scale = computePlayIvRange(p.frames);
        p.captureScale = true;
        applyPlaybackFrame(0);
        startPlaybackTimer();
        updatePlayBar();
      }

      function cyclePlaySpeed() {
        const p = state.play;
        const seqs = [0.5, 1, 2, 4];
        const i = seqs.indexOf(p.speed);
        p.speed = seqs[(i + 1) % seqs.length];
        if (p.timer) startPlaybackTimer();
        updatePlayBar();
      }

      function bindPlayScrub() {
        const bar = document.getElementById('sfPlayProgress');
        if (!bar) return;
        let dragging = false;
        const seek = e => {
          const p = state.play;
          if (!p.active || !p.frames.length) return;
          const track = bar.querySelector('.track');
          if (!track) return;
          const r = track.getBoundingClientRect();
          const f = Math.max(0, Math.min(1, (e.clientX - r.left) / Math.max(1, r.width)));
          applyPlaybackFrame(Math.round(f * (p.frames.length - 1)));
        };
        bar.addEventListener('pointerdown', e => {
          if (!state.play.active) return;
          dragging = true;
          try { bar.setPointerCapture(e.pointerId); } catch {}
          seek(e);
          e.preventDefault();
        });
        bar.addEventListener('pointermove', e => { if (dragging) seek(e); });
        bar.addEventListener('pointerup', () => { dragging = false; });
        bar.addEventListener('pointercancel', () => { dragging = false; });
      }

      function bindEvents() {
        document.querySelectorAll('#moduleSwitcher button').forEach(b => {
          b.addEventListener('click', () => switchModule(b.dataset.module));
        });
        document.getElementById('btnThemeToggle').addEventListener('click', () => {
          applyTheme(getCurrentTheme() === 'dark' ? 'light' : 'dark');
        });
        document.getElementById('btnManualSync').addEventListener('click', () => {
          if (state.play.active || state.play.preloading) stopPlayback({ restore: false, silent: true });
          state.surfaceDate = null;  // 手动刷新 = 回实时
          state.dateLoading = true;
          updateSurfaceDateUI();
          syncSurface(state.symbol, false);
        });

        // ====== 曲面交易日切换：日历 / 逐日 / 实时 ======
        const prevBtn = document.getElementById('btnSurfacePrevDay');
        const nextBtn = document.getElementById('btnSurfaceNextDay');
        const todayBtn = document.getElementById('btnSurfaceToday');
        const pickBtn = document.getElementById('btnSurfaceDatePick');
        if (prevBtn) prevBtn.addEventListener('click', () => {
          const dates = state.archiveDates;
          if (!dates.length) return;
          if (state.surfaceDate === null) {
            applySurfaceDate(dates[0]);                    // 今天 → 最新归档
          } else {
            const idx = dates.indexOf(state.surfaceDate);
            if (idx >= 0 && idx < dates.length - 1) applySurfaceDate(dates[idx + 1]);
            else return;                                   // 已是最早归档
          }
        });
        if (nextBtn) nextBtn.addEventListener('click', () => {
          const dates = state.archiveDates;
          if (state.surfaceDate === null) return;          // 今天 → 没有更新
          const idx = dates.indexOf(state.surfaceDate);
          applySurfaceDate((idx <= 0) ? null : dates[idx - 1]);   // 最新归档再前进 → 回实时
        });
        if (todayBtn) todayBtn.addEventListener('click', () => {
          if (state.surfaceDate || state.play.active) applySurfaceDate(null);
        });
        if (pickBtn) pickBtn.addEventListener('click', () => openSurfaceCalendar('date'));
        document.getElementById('baselineModeSelect').addEventListener('change', e => {
          if (state.play.active || state.play.preloading) stopPlayback({ restore: true, silent: true });
          switchBaselineMode(e.target.value);
        });
        const baseStampBtn = document.getElementById('baselineStampTag');
        if (baseStampBtn) baseStampBtn.addEventListener('click', () => {
          if (state.play.active || state.play.preloading) stopPlayback({ restore: true, silent: true });
          openSurfaceCalendar('baseline');
        });

        // ====== 日历弹窗事件（结构/交互对齐期限结构日历） ======
        const sfCalCloseBtn = document.getElementById('sfModalCalClose');
        const sfCalModal = document.getElementById('sfModalCal');
        const sfCalPrev = document.getElementById('sfCalPrev');
        const sfCalNext = document.getElementById('sfCalNext');
        const sfCalGrid = document.getElementById('sfCalGrid');
        if (sfCalCloseBtn) sfCalCloseBtn.addEventListener('click', closeSurfaceCalendar);
        if (sfCalModal) sfCalModal.addEventListener('click', e => { if (e.target === sfCalModal) closeSurfaceCalendar(); });
        if (sfCalPrev) sfCalPrev.addEventListener('click', () => sfCalStep(-1));
        if (sfCalNext) sfCalNext.addEventListener('click', () => sfCalStep(1));
        document.querySelectorAll('#sfCalQuick .chip').forEach(btn => {
          btn.addEventListener('click', () => sfCalQuick(btn.dataset.q));
        });
        if (sfCalGrid) {
          sfCalGrid.addEventListener('pointerdown', sfCalPointerDown);
          sfCalGrid.addEventListener('pointermove', sfCalPointerMove);
          sfCalGrid.addEventListener('pointerup', sfCalPointerUp);
          sfCalGrid.addEventListener('pointercancel', sfCalPointerCancel);
          sfCalGrid.addEventListener('contextmenu', e => { if (SF_CAL.dragging) e.preventDefault(); });
        }

        // ====== 区间回放控制栏 ======
        const sfPlayBtn = document.getElementById('sfPlayBtn');
        const sfPlaySpd = document.getElementById('sfPlaySpd');
        const sfRangeBtn = document.getElementById('sfRangeBtn');
        const sfPlayExit = document.getElementById('sfPlayExit');
        if (sfPlayBtn) sfPlayBtn.addEventListener('click', () => {
          const p = state.play;
          if (p.active) { if (p.playing) pausePlayback(); else resumePlayback(); }
          else startPlayback();
        });
        if (sfPlaySpd) sfPlaySpd.addEventListener('click', cyclePlaySpeed);
        if (sfRangeBtn) sfRangeBtn.addEventListener('click', () => {
          if (state.play.active || state.play.preloading) stopPlayback({ restore: true, silent: true });
          openSurfaceCalendar('range');
        });
        if (sfPlayExit) sfPlayExit.addEventListener('click', () => stopPlayback({ restore: true }));
        bindPlayScrub();
        document.getElementById('btnToggleBaseSurf').addEventListener('click', () => {
          const next = !window.QuantApp.Surface3D.getLayer('baseSurf');
          window.QuantApp.Surface3D.setLayer('baseSurf', next);
          const chk = document.getElementById('lyrBaseSurf');
          if (chk) chk.checked = next;
          document.getElementById('btnToggleBaseSurf').textContent = next ? '隐藏基准虚线面' : '显示基准虚线面';
          rebuildAllViews();
        });
        document.getElementById('btnLockBaseline').addEventListener('click', () => {
          if (!state.processedExpiries.length) return;
          const nowStr = new Date().toTimeString().slice(0, 5);
          state.manualBaseline = {
            label: `手动基准 ${nowStr}`,
            timestamp: nowStr,
            source: 'manual',
            confidence: 'manual',
            expiries: JSON.parse(JSON.stringify(getEffectiveExpiries()))
          };
          saveManualBaseline(state.symbol, state.manualBaseline);
          state.baselineMode = 'manual';
          rebuildAllViews();
        });
        document.getElementById('btnClearBaseline').addEventListener('click', () => {
          state.manualBaseline = null;
          saveManualBaseline(state.symbol, null);
          state.baselineMode = state.openBaseline ? 'open' : 'session';
          rebuildAllViews();
        });
        document.getElementById('btnToggleDeltaColor').addEventListener('click', () => {
          state.cMetric = state.cMetric === 'deltaIv' ? 'silk' : 'deltaIv';
          document.getElementById('cMetricSelect').value = state.cMetric;
          rebuildAllViews();
        });
        document.getElementById('autoRefreshSelect').addEventListener('change', e => setupAutoRefresh(parseInt(e.target.value, 10) || 0));
        const resetPlayScale = () => {
          if (!state.play.active) return;
          state.play.scale = null;
          state.play.captureScale = true;
        };
        document.getElementById('zMetricSelect').addEventListener('change', e => {
          state.zMetric = e.target.value;
          // GEX 默认启用 Symlog，压制单点极值；用户仍可手动取消
          if (state.zMetric === 'gex') {
            state.logAxis = true;
            const chk = document.getElementById('chkLogAxis');
            if (chk) chk.checked = true;
          }
          resetPlayScale();
          saveWorkspace();
          rebuildAllViews();
        });
        document.getElementById('cMetricSelect').addEventListener('change', e => { state.cMetric = e.target.value; resetPlayScale(); saveWorkspace(); rebuildAllViews(); });
        document.getElementById('chkLogAxis').addEventListener('change', e => { state.logAxis = e.target.checked; resetPlayScale(); saveWorkspace(); rebuildAllViews(); });
        document.getElementById('chkHideNear').addEventListener('change', e => { state.hideNear = e.target.checked; resetPlayScale(); rebuildAllViews(); });
        document.getElementById('onlyActiveToggle').addEventListener('change', e => { state.onlyActive = e.target.checked; rebuildAllViews(); });

        // 右侧曲面调节台抽屉：默认展开，可收起释放右栏高度
        const btnTuning = document.getElementById('btnToggleTuning');
        const tuningBody = document.getElementById('surfaceTuningBody');
        const tuningChevron = document.getElementById('tuningChevron');
        if (btnTuning && tuningBody) {
          btnTuning.addEventListener('click', () => {
            const collapsed = tuningBody.classList.toggle('hidden');
            btnTuning.setAttribute('aria-expanded', collapsed ? 'false' : 'true');
            if (tuningChevron) tuningChevron.textContent = collapsed ? '展开 ▸' : '收起 ▾';
          });
        }

        document.querySelectorAll('#xAxisGroup button').forEach(btn => {
          btn.addEventListener('click', () => {
            state.xAxis = btn.dataset.axis;
            document.querySelectorAll('#xAxisGroup button').forEach(b => {
              b.className = b.dataset.axis === state.xAxis
                ? 'h-full px-2 rounded bg-[#2563EB] text-white font-semibold cursor-pointer transition'
                : 'h-full px-2 rounded text-slate-400 hover:text-white cursor-pointer transition';
            });
            saveWorkspace();
            rebuildAllViews();
          });
        });

        // 交易日 (244) / 自然日 (365) 口径一键切换
        document.querySelectorAll('#timeModeGroup button').forEach(btn => {
          btn.addEventListener('click', () => {
            if (state.timeMode === btn.dataset.tmode) return;
            if (state.play.active || state.play.preloading) stopPlayback({ restore: true, silent: true });
            state.timeMode = btn.dataset.tmode;
            state.dateLoading = true;
            updateSurfaceDateUI();
            document.querySelectorAll('#timeModeGroup button').forEach(b => {
              b.className = b.dataset.tmode === state.timeMode
                ? 'h-full px-2 rounded bg-emerald-600/80 text-white font-semibold cursor-pointer transition'
                : 'h-full px-2 rounded text-slate-400 hover:text-white cursor-pointer transition';
            });
            syncSurface(state.symbol, false);
          });
        });

        // 持仓柱 OI / 理论 GEX 切换
        document.querySelectorAll('#oiModeGroup button').forEach(btn => {
          btn.addEventListener('click', () => {
            state.oiMode = btn.dataset.oimode;
            document.querySelectorAll('#oiModeGroup button').forEach(b => {
              b.className = b.dataset.oimode === state.oiMode
                ? 'h-full px-2 rounded bg-[#EA5AA8]/25 text-[#F472B6] border border-[#EA5AA8]/40 font-semibold cursor-pointer transition'
                : 'h-full px-2 rounded text-slate-400 hover:text-white cursor-pointer transition';
            });
            rebuildAllViews();
          });
        });

        document.getElementById('btnToggleProj').addEventListener('click', () => {
          const ortho = window.QuantApp.Surface3D.setProjection(!window.QuantApp.Surface3D.isOrtho());
          document.getElementById('btnToggleProj').textContent = ortho ? '正交投影 (O)' : '透视投影 (O)';
        });
        document.querySelectorAll('#viewPresetGroup button').forEach(btn => {
          btn.addEventListener('click', () => {
            const v = parseInt(btn.dataset.view, 10);
            if (v === 1) window.QuantApp.Surface3D.setProjection(false);
            window.QuantApp.Surface3D.setViewPreset(v);
            document.getElementById('btnToggleProj').textContent = window.QuantApp.Surface3D.isOrtho() ? '正交投影 (O)' : '透视投影 (O)';
            document.querySelectorAll('#viewPresetGroup button').forEach(b => {
              b.className = parseInt(b.dataset.view, 10) === v
                ? 'h-full px-2 rounded bg-[#2563EB] text-white font-semibold cursor-pointer transition whitespace-nowrap'
                : 'h-full px-2 rounded text-slate-400 hover:text-white cursor-pointer transition whitespace-nowrap';
            });
          });
        });

        const lyrMap = [
          ['lyrBaseSurf', 'baseSurf'], ['lyrQuad', 'quad'], ['lyrWalls', 'walls'], ['lyrDrops', 'drops'], ['lyrWire', 'wire'],
          ['lyrSlices', 'slices'], ['lyrContours', 'contours'], ['lyrSpines', 'spines'],
          ['lyrPoints', 'points'], ['lyrOiBars', 'oiBars'], ['lyrCage', 'cage']
        ];
        lyrMap.forEach(([id, key]) => {
          document.getElementById(id).addEventListener('change', e => {
            window.QuantApp.Surface3D.setLayer(key, e.target.checked);
            if (key === 'baseSurf') {
              document.getElementById('btnToggleBaseSurf').textContent = e.target.checked ? '隐藏基准虚线面' : '显示基准虚线面';
            }
            if (key !== 'wire' && key !== 'slices') rebuildAllViews();
          });
        });

        document.querySelectorAll('#chart2dTabs button').forEach(btn => {
          btn.addEventListener('click', () => {
            state.chart2dTab = btn.dataset.tab;
            document.querySelectorAll('#chart2dTabs button').forEach(b => {
              b.className = b.dataset.tab === state.chart2dTab
                ? 'px-2 py-0.5 rounded bg-[#2563EB] text-white font-semibold cursor-pointer'
                : 'px-2 py-0.5 rounded text-slate-400 hover:text-white cursor-pointer';
            });
            rebuildAllViews();
          });
        });
        document.getElementById('expirySelect2d').addEventListener('change', e => {
          state.selectedExpiryIdx = parseInt(e.target.value, 10) || 0;
          rebuildAllViews();
        });

        const bindSlider = (id, valId, key, fmt) => {
          document.getElementById(id).addEventListener('input', e => {
            const v = parseFloat(e.target.value);
            state.sviShift[key] = v;
            document.getElementById(valId).textContent = fmt(v);
            rebuildAllViews();
          });
        };
        bindSlider('sviLevel', 'valSviLevel', 'level', v => `${v.toFixed(1)}%`);
        bindSlider('sviSkew', 'valSviSkew', 'skew', v => v.toFixed(2));
        bindSlider('sviWing', 'valSviWing', 'wing', v => v.toFixed(3));
        bindSlider('sviTerm', 'valSviTerm', 'term', v => `${v.toFixed(1)}%`);
        document.getElementById('btnResetSvi').addEventListener('click', () => {
          state.sviShift = { level: 0, skew: 0, wing: 0, term: 0 };
          ['sviLevel', 'sviSkew', 'sviWing', 'sviTerm'].forEach(id => { document.getElementById(id).value = 0; });
          document.getElementById('valSviLevel').textContent = '0.0%';
          document.getElementById('valSviSkew').textContent = '0.00';
          document.getElementById('valSviWing').textContent = '0.000';
          document.getElementById('valSviTerm').textContent = '0.0%';
          rebuildAllViews();
        });

        document.getElementById('btnClearStrategy').addEventListener('click', () => {
          state.strategyLegs = [];
          rebuildAllViews();
        });

        const cModal = document.getElementById('configModal');
        document.getElementById('btnOpenConfig').addEventListener('click', () => {
          document.getElementById('cfgOptBase').value = cfg.optBase;
          document.getElementById('cfgFlowBase').value = cfg.flowBase;
          cModal.classList.remove('hidden');
        });
        document.getElementById('btnCloseConfig').addEventListener('click', () => cModal.classList.add('hidden'));
        cModal.addEventListener('click', e => { if (e.target === cModal) cModal.classList.add('hidden'); });
        document.getElementById('btnSaveConfig').addEventListener('click', () => {
          cfg.optBase = document.getElementById('cfgOptBase').value.trim() || 'http://127.0.0.1:8765';
          cfg.flowBase = document.getElementById('cfgFlowBase').value.trim() || 'http://127.0.0.1:8766';
          try { localStorage.setItem(CFG_KEY, JSON.stringify(cfg)); } catch {}
          cModal.classList.add('hidden');
          syncSurface(state.symbol, true);
          window.QuantApp.FlowModule.fetchFlowData(false);
          window.QuantApp.MacroModule.fetchAll();
          window.QuantApp.GlobalMacroModule.fetchAll();
        });

        window.addEventListener('keydown', e => {
          const tag = e.target && e.target.tagName;
          if (tag === 'INPUT' || tag === 'SELECT' || tag === 'TEXTAREA' || (e.target && e.target.isContentEditable)) return;
          const surfaceVisible = !document.getElementById('viewSurface').classList.contains('hidden');
          const calOpen = !document.getElementById('sfModalCal').classList.contains('hidden');
          if (e.key === 'Escape') {
            if (SF_CAL.dragging) { sfCalPointerCancel(); e.preventDefault(); return; }
            if (calOpen) { closeSurfaceCalendar(); e.preventDefault(); return; }
            if (state.play.active || state.play.preloading) { stopPlayback({ restore: true }); e.preventDefault(); return; }
            document.getElementById('symbolPickerModal').classList.add('hidden');
            cModal.classList.add('hidden');
            return;
          }
          if (calOpen || SF_CAL.dragging) { if (e.code === 'Space') e.preventDefault(); return; }
          // 终端热键层：Alt+1..6 切模块、/ 聚焦搜索、G 回 3D 曲面
          const modKeys = { '1': 'surface', '2': 'flow', '3': 'macro', '4': 'globalMacro', '5': 'termStruct', '6': 'advisor' };
          if (e.altKey && modKeys[e.key]) { e.preventDefault(); switchModule(modKeys[e.key]); return; }
          if (e.key === '/') {
            e.preventDefault();
            if (state.activeModule === 'flow') {
              const inp = document.getElementById('flowSearchInput');
              if (inp) inp.focus();
            } else {
              const m = document.getElementById('symbolPickerModal');
              if (m) {
                m.classList.remove('hidden');
                const si = m.querySelector('input');
                if (si) { si.value = ''; si.dispatchEvent(new Event('input')); si.focus(); }
              }
            }
            return;
          }
          if ((e.key === 'g' || e.key === 'G') && !surfaceVisible) { e.preventDefault(); jumpToSurfaceSymbol(state.symbol); return; }
          if (surfaceVisible && e.code === 'Space') {
            if (tag === 'BUTTON') return;
            e.preventDefault();
            if (state.play.active) {
              if (state.play.playing) pausePlayback(); else resumePlayback();
            } else startPlayback();
            return;
          }
          // 数字预设与投影热键仅在曲面可见时生效，避免在其他模块误触隐藏控件
          if (surfaceVisible && ['1', '2', '3', '4'].includes(e.key)) {
            const btn = document.querySelector(`#viewPresetGroup button[data-view="${e.key}"]`);
            if (btn) btn.click();
          } else if (surfaceVisible && (e.key === 'o' || e.key === 'O')) {
            document.getElementById('btnToggleProj').click();
          }
        });
      }

      function start() {
        updateThemeToggle();
        state.customBaseSym = state.symbol;
        state.customBaselineDate = loadCustomBaselineDate(state.symbol);
        state.play.range = loadPlayRange();
        updatePlayBar();
        window.QuantApp.Surface3D.init(document.getElementById('threeContainer'), cell => {
          const hud = document.getElementById('hoverHud');
          if (!cell) { hud.classList.add('hidden'); return; }
          const dTag = state.timeMode === 'trading' ? `${cell.tradingDte}T` : `${cell.dte}d`;
          document.getElementById('hudContract').textContent = `${cell.contract} (${dTag})`;
          // 悬浮标注对齐该月份真实挂牌行权价
          const hudEx = state.processedExpiries.find(e => e.contract === cell.contract);
          let hudK = cell.K, hudD = Infinity;
          ((hudEx && hudEx.strikes) || []).forEach(s => {
            const d = Math.abs(s.strike - cell.K);
            if (d < hudD) { hudD = d; hudK = s.strike; }
          });
          document.getElementById('hudStrike').textContent = `K=${Math.round(hudK)}`;
          const zLabelMap = { iv: '高度 IV', gamma: '高度 Γ×10⁻⁴', cashGamma: '高度 Cash Γ(1%)', gex: '高度 GEX', vega: '高度 Vega', vanna: '高度 Vanna', volga: '高度 Volga' };
          document.getElementById('hudZLabel').textContent = zLabelMap[state.zMetric] || state.zMetric.toUpperCase();
          document.getElementById('hudZVal').textContent = state.zMetric === 'iv'
            ? `${cell.zVal.toFixed(2)}%`
            : (state.zMetric === 'gex' ? `${cell.zVal >= 0 ? '+' : ''}${cell.zVal.toFixed(1)} 万/1%`
              : (state.zMetric === 'cashGamma' ? cell.zVal.toFixed(2) : cell.zVal.toFixed(3)));
          document.getElementById('hudBaseIv').textContent = `${(cell.baseIv * 100).toFixed(2)}%`;
          const hudColor = state.zMetric === 'gex' ? 'gex'
            : (state.cMetric === 'silk' ? state.zMetric : state.cMetric);
          const hudColorLabel = { deltaIv: '基准 ΔIV', resid: '市场残差', gamma: 'Γ×10⁻⁴', cashGamma: 'Cash Γ(1%)', vanna: 'Vanna', gex: 'GEX', iv: '隐波 IV' }[hudColor] || '隐波 IV';
          document.getElementById('hudCLabel').textContent = hudColorLabel;
          document.getElementById('hudCVal').textContent = hudColor === 'deltaIv' || hudColor === 'resid'
            ? `${cell.cVal >= 0 ? '+' : ''}${Math.round(cell.cVal)} bp`
            : (hudColor === 'gex' ? `${cell.cVal >= 0 ? '+' : ''}${cell.cVal.toFixed(1)} 万/1%`
              : (hudColor === 'gamma' ? cell.cVal.toFixed(2)
                : (hudColor === 'cashGamma' ? cell.cVal.toFixed(2)
                  : (hudColor === 'vanna' ? cell.cVal.toFixed(3) : `${(cell.iv * 100).toFixed(2)}%`))));

          const baEl = document.getElementById('hudBidAsk');
          if (typeof cell.nearBidIv === 'number' && typeof cell.nearAskIv === 'number') {
            baEl.textContent = `${(cell.nearBidIv * 100).toFixed(1)}% / ${(cell.nearAskIv * 100).toFixed(1)}%`;
          } else {
            baEl.textContent = '-- / --';
          }
          document.getElementById('hudDg').textContent = `${cell.g.callDelta.toFixed(2)} / ${(cell.g.gamma * GAMMA_SCALE).toFixed(3)}`;
          document.getElementById('hudVt').textContent = `${cell.g.vega.toFixed(1)} / ${cell.g.theta.toFixed(2)}`;

          const gEl = document.getElementById('hudArbG');
          gEl.textContent = `${cell.arbG.toFixed(3)}${cell.arbBfly ? ' ⚠' : ''}`;
          gEl.className = `text-right font-semibold ${cell.arbBfly ? 'text-rose-400' : 'text-emerald-400'}`;
          hud.classList.remove('hidden');
        });
        initPicker();
        bindEvents();
        window.QuantApp.FlowModule.init();
        if (typeof window.QuantApp.MacroModule !== 'undefined' && window.QuantApp.MacroModule.init) window.QuantApp.MacroModule.init();
        if (typeof window.QuantApp.GlobalMacroModule !== 'undefined' && window.QuantApp.GlobalMacroModule.init) window.QuantApp.GlobalMacroModule.init();
        restoreWorkspace();
        syncSurface(state.symbol, false);

        // 初始化期限结构 × 仓单模块（不做首屏 fetch — 首次 setActive(true) 时再加载）
        if (typeof window.QuantApp.TermStructModule !== 'undefined' && window.QuantApp.TermStructModule.init) {
          window.QuantApp.TermStructModule.init();
        }

        // 初始化投顾机会扫描模块（同样懒加载，首次进入 Tab 才请求扫描）
        if (typeof window.QuantApp.AdvisorModule !== 'undefined' && window.QuantApp.AdvisorModule.init) {
          window.QuantApp.AdvisorModule.init();
        }

        // 初始化维护巡检日志（右上角一键巡检 + 日志面板）
        if (typeof window.QuantApp.MaintenanceModule !== 'undefined' && window.QuantApp.MaintenanceModule.init) {
          window.QuantApp.MaintenanceModule.init();
        }

        // 初始化每日收盘数据推送（收盘推送入口 + 推送日志面板）
        if (typeof window.QuantApp.DailyPushModule !== 'undefined' && window.QuantApp.DailyPushModule.init) {
          window.QuantApp.DailyPushModule.init();
        }
      }

      return { start, getConfig: () => cfg, jumpToSurfaceSymbol, switchModule, syncSurface, state, saveWorkspace };
    })();

    // ===== 启动入口：AppController 已就绪，DOM 加载完立刻起跑 =====
    if (typeof window.QuantApp !== 'undefined' && window.QuantApp.AppController) {
      if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', () => window.QuantApp.AppController.start());
      } else {
        window.QuantApp.AppController.start();
      }
    }

/* ==================== 顶栏三通道健康灯（8765 / 8766 / 8767 + 五所 EOD） ==================== */
(function () {
  'use strict';
  const dot = () => document.getElementById('sysHealthDot');
  const text = () => document.getElementById('sysHealthText');
  const meta = () => document.getElementById('sysHealthMeta');
  const badge = () => document.getElementById('sysHealthBadge');
  let busy = false;

  function setState(kind, label, metaText, title) {
    const d = dot(), t = text(), m = meta(), b = badge();
    if (d) d.className = 'w-2 h-2 rounded-full shrink-0 '
      + (kind === 'ok' ? 'bg-emerald-400' : kind === 'warn' ? 'bg-amber-400' : 'bg-rose-500');
    if (t) {
      t.textContent = label;
      t.className = 'font-semibold truncate '
        + (kind === 'ok' ? 'text-emerald-300' : kind === 'warn' ? 'text-amber-300' : 'text-rose-300');
    }
    if (m) m.textContent = metaText || '--';
    if (t) t.title = title || '';
    if (b) b.title = title || '三通道健康聚合';
  }

  function detailTitle(j) {
    const lines = [];
    ['8765', '8766', '8767'].forEach((k) => {
      const s = (j.services || {})[k] || {};
      lines.push(`${k}: ${s.ok ? 'OK' : '异常'}`
        + (s.latencyMs != null ? ` ${s.latencyMs}ms` : '')
        + (s.error ? ` ${s.error}` : ''));
    });
    Object.keys(j.exchanges || {}).forEach((k) => {
      const v = j.exchanges[k];
      if (v && typeof v === 'object') {
        lines.push(`${k}: ${v.latest || '--'} ${v.status || ''} lag=${v.lagTradingDays}`);
      }
    });
    if (j.expectedEodDate) lines.push(`期望 EOD: ${j.expectedEodDate}`);
    return lines.join('\n');
  }

  async function poll() {
    if (busy) return;
    busy = true;
    try {
      const resp = await fetch('/api/system/health', { cache: 'no-store' });
      if (!resp.ok) throw new Error('HTTP ' + resp.status);
      const j = await resp.json();
      const degraded = j.degradedServices || [];
      const ex = j.exchanges || {};
      const dates = Object.keys(ex)
        .map((k) => ex[k] && ex[k].latest)
        .filter(Boolean)
        .sort();
      const latest = dates.length ? dates[dates.length - 1] : '--';
      const lagged = Object.keys(ex).some((k) => ex[k] && ex[k].ok === false);
      const flowMs = ((j.services || {})['8766'] || {}).latencyMs;
      const macroMs = ((j.services || {})['8767'] || {}).latencyMs;
      const latency = [flowMs != null ? 'F' + flowMs : '', macroMs != null ? 'M' + macroMs : '']
        .filter(Boolean).join('/') || '--';
      if (degraded.length) {
        setState('bad', degraded.map((s) => s + ' 异常').join(' · '), '中断', detailTitle(j));
      } else if (!j.eodOk || lagged) {
        setState('warn', 'EOD 滞后 · ' + (j.expectedEodDate || '--'), latest.slice(5), detailTitle(j));
      } else {
        setState('ok', '三通道正常', latest.slice(5), detailTitle(j));
      }
    } catch (e) {
      setState('bad', '健康接口不可达', '--', String((e && e.message) || e));
    } finally {
      busy = false;
    }
  }

  function boot() {
    if (!badge()) return;
    setTimeout(poll, 2500);
    setInterval(poll, 60000);
    document.addEventListener('visibilitychange', () => {
      if (!document.hidden) poll();
    });
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', boot);
  } else {
    boot();
  }
})();
