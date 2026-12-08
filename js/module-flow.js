'use strict';

    /* -------------------- 5.7 资金流向热力模块 (对齐 flow_bridge v3.0) -------------------- */
    window.QuantApp = window.QuantApp || {};
    window.QuantApp.FlowModule = (() => {
      const SECTOR_COLORS = {
        '贵金属': '#FBBF24', '有色金属': '#38BDF8', '黑色系': '#94A3B8',
        '能源化工': '#EA5AA8', '油脂油料': '#34D399', '农副软商': '#A78BFA', '新能源/建材': '#FB7185'
      };
      const fState = {
        activeModule: 'surface',
        granularity: 5,
        sessionMode: 'full',
        metric: 'deposit2x',
        includeApprox: false,
        sectorFilter: 'ALL',
        sortMode: 'sector',
        rankTab: 'inflow',
        palette: 'cn',
        search: '',
        pollTimer: null,
        data: null,
        rowHitMap: [],
        cellLayout: null,
        dailyMode: 'sector',
        dailyChart: 'deposit',
        dailyBaseDate: null,
        baseCal: { y: 0, m: 0 },
        netLayout: null,
        dailyView: null,
        dailyDrag: null,
        dailyLayout: null,
        eodHist: null,
        eodHistFetchedAt: 0,
        eodHistSeq: 0,
        eodHistError: false
      };

      // 预生成斜纹 Pattern，用于回补热度估算格子的双轨视觉隔离
      let hatchPatternCanvas = null;
      function getSectorColor(sector) {
        const palette = window.QuantApp.getThemePalette();
        return palette.sectorColors[sector] || palette.cyan;
      }
      function getHatchCanvas() {
        if (hatchPatternCanvas) return hatchPatternCanvas;
        const c = document.createElement('canvas');
        c.width = 8; c.height = 8;
        const g = c.getContext('2d');
        g.strokeStyle = window.QuantApp.getThemePalette().hatch;
        g.lineWidth = 1.6;
        g.beginPath();
        g.moveTo(-2, 8); g.lineTo(8, -2);
        g.moveTo(2, 10); g.lineTo(10, 2);
        g.stroke();
        hatchPatternCanvas = c;
        return c;
      }

      function sessionMinOffset(hhmm) {
        const [h, m] = hhmm.split(':').map(Number);
        const total = h * 60 + m;
        return total >= 20 * 60 + 50 ? (total - 21 * 60) : ((24 - 21) * 60 + total);
      }

      function buildFixedSchedule(gran, mode) {
        const step = Math.max(1, gran);
        const out = [];
        const add = (s, e) => {
          for (let m = s; m < e; m += step) {
            out.push(`${String(Math.floor(m / 60) % 24).padStart(2, '0')}:${String(m % 60).padStart(2, '0')}`);
          }
        };
        if (mode !== 'day') { add(21 * 60, 24 * 60); add(0, 2 * 60 + 30); }
        add(9 * 60, 10 * 60 + 15);
        add(10 * 60 + 30, 11 * 60 + 30);
        add(13 * 60 + 30, 15 * 60);
        return out;
      }

      function buildSimFlowData() {
        const all = window.QuantApp.SymbolCatalog.listAll();
        const now = new Date();
        const timestamps = buildFixedSchedule(fState.granularity, fState.sessionMode);
        const hm = now.getHours() * 60 + now.getMinutes();
        const isFrozen = (hm > 15 * 60 && hm < 20 * 60 + 50);
        const nowOff = sessionMinOffset(now.toTimeString().slice(0, 5));
        let curIdx = isFrozen ? (timestamps.length - 1) : -1;
        if (!isFrozen) {
          for (let i = 0; i < timestamps.length; i++) {
            if (sessionMinOffset(timestamps[i]) <= nowOff) curIdx = i;
          }
        }
        const approxCut = Math.floor(Math.max(0, curIdx) * 0.35);
        const scaleMult = fState.metric === 'nominal' ? 10.0 : (fState.metric === 'deposit2x' ? 2.0 : 1.0);
        const sectorsOrder = Object.keys(SECTOR_COLORS);
        const secMap = {};
        sectorsOrder.forEach(s => {
          secMap[s] = { sector: s, totalDepositYi: 0, netFlowYi: 0, symbolCount: 0, upOiCount: 0, series: new Array(timestamps.length).fill(0) };
        });

        const symbols = [];
        let totalDep = 0, totalNet = 0, upOiSym = 0;
        let realCnt = 0, approxCnt = 0;
        if (curIdx >= 0) {
          approxCnt = Math.min(curIdx + 1, approxCut);
          realCnt = Math.max(0, (curIdx + 1) - approxCnt);
        }

        all.forEach((item, sIdx) => {
          const sec = item.sector || '能源化工';
          const seed = (sIdx + 1) * 1.37;
          const baseDep = 14 * scaleMult * (0.4 + Math.abs(Math.sin(seed * 3.1)) * 2.1);
          const chgPct = Number((Math.sin(seed * 2.3 + Date.now() / 60000) * 2.6).toFixed(2));
          let dayNet = 0, dayDoi = 0;
          const cells = [];
          for (let t = 0; t < timestamps.length; t++) {
            if (t > curIdx) { cells.push(null); continue; }
            const isApprox = t < approxCut;
            const wave = Math.sin(seed * 1.7 + t * 0.28) + 0.55 * Math.cos(seed * 0.9 - t * 0.19);
            const flow = Number((wave * 0.18 * scaleMult).toFixed(3));
            const dOi = isApprox ? 0 : Math.round(wave * 1500);
            const dp = Number((wave * item.spot * 0.0022).toFixed(2));
            const nature = isApprox ? '量价热度' : (dOi > 0 ? (dp >= 0 ? '多增' : '空增') : (dOi < 0 ? (dp >= 0 ? '空平' : '多平') : '持平'));
            const counted = (!isApprox || fState.includeApprox) ? flow : 0;
            dayNet += counted;
            dayDoi += dOi;
            secMap[sec].series[t] += counted;
            cells.push({
              ts: timestamps[t], p: Number((item.spot + dp).toFixed(1)),
              dOi, dp, flow, realFlow: isApprox ? 0 : flow, nature, approx: isApprox
            });
          }
          totalDep += baseDep; totalNet += dayNet;
          if (dayDoi > 0) upOiSym++;
          secMap[sec].totalDepositYi += baseDep;
          secMap[sec].netFlowYi += dayNet;
          secMap[sec].symbolCount++;
          if (dayDoi > 0) secMap[sec].upOiCount++;
          symbols.push({
            symbol: item.code, name: item.name, exchange: item.exchange, sector: sec,
            price: item.spot, chgPct, oi: Math.round(45000 + Math.abs(Math.sin(seed)) * 380000),
            dayDeltaOi: dayDoi, totalCapYi: Number(baseDep.toFixed(2)), netFlowYi: Number(dayNet.toFixed(3)),
            nature: dayDoi > 0 ? (chgPct >= 0 ? '多增' : '空增') : (dayDoi < 0 ? (chgPct >= 0 ? '空平' : '多平') : '持平'),
            cells
          });
        });

        const sectors = sectorsOrder.map(sec => {
          const s = secMap[sec];
          let cum = 0;
          const cumSeries = s.series.map((v, idx) => {
            if (idx > curIdx) return null;
            cum += v;
            return Number(cum.toFixed(3));
          });
          return {
            sector: sec, totalDepositYi: Number(s.totalDepositYi.toFixed(2)),
            netFlowYi: Number(s.netFlowYi.toFixed(3)),
            flowPct: Number(((s.netFlowYi / Math.max(0.1, s.totalDepositYi)) * 100).toFixed(2)),
            symbolCount: s.symbolCount, upOiCount: s.upOiCount, cumSeries
          };
        });
        const sortedSec = [...sectors].sort((a, b) => b.netFlowYi - a.netFlowYi);
        const topSym = [...symbols].sort((a, b) => Math.abs(b.netFlowYi) - Math.abs(a.netFlowYi))[0];
        return {
          source: 'sim_flow_v3',
          metric: fState.metric,
          includeApprox: fState.includeApprox,
          marketStatus: isFrozen ? 'CLOSED_FROZEN' : 'TRADING_DAY',
          isFrozen, backfilled: true,
          realBucketCount: realCnt, approxBucketCount: approxCnt,
          rolloverFilteredCount: 0, marginOverridesCount: 0,
          lastPollTime: now.toTimeString().slice(0, 8),
          timestamps, currentSlotIndex: curIdx,
          kpi: {
            totalDepositYi: Number(totalDep.toFixed(1)), netFlowYi: Number(totalNet.toFixed(2)),
            topInSector: sortedSec[0], topOutSector: sortedSec[sortedSec.length - 1],
            topBurstSymbol: topSym, upOiRatioPct: Number(((upOiSym / Math.max(1, symbols.length)) * 100).toFixed(1))
          },
          sectors, symbols
        };
      }

      async function fetchFlowData(forcePoll = false) {
        const seq = (fState.reqSeq = (fState.reqSeq || 0) + 1);
        if (fState._flowCtrl) fState._flowCtrl.abort();
        const dot = document.getElementById('flowStatusDot');
        const txt = document.getElementById('flowStatusText');
        const clk = document.getElementById('flowStatusClock');
        const navDot = document.getElementById('navFlowDot');
        const flowBase = (window.QuantApp.AppController.getConfig().flowBase || 'http://127.0.0.1:8766').replace(/\/+$/, '');
        const statusMap = {
          TRADING_DAY: '日盘采集中', TRADING_NIGHT: '夜盘采集中',
          MID_BREAK: '盘中休市', PRE_OPEN: '待开盘', CLOSED_FROZEN: '已收盘 · 冻结'
        };
        const ctrl = new AbortController();
        fState._flowCtrl = ctrl;
        const tid = setTimeout(() => ctrl.abort(), 2400);
        try {
          if (forcePoll) await fetch(`${flowBase}/api/flow/refresh`, { signal: ctrl.signal }).catch(() => {});
          const url = `${flowBase}/api/flow?granularity=${fState.granularity}&metric=${encodeURIComponent(fState.metric)}&session=${encodeURIComponent(fState.sessionMode)}&includeApprox=${fState.includeApprox ? 'true' : 'false'}`;
          const res = await fetch(url, { cache: 'no-store', signal: ctrl.signal });
          if (!res.ok) throw new Error('err');
          const json = await res.json();
          if (seq !== fState.reqSeq) return;
          if (!json || !Array.isArray(json.symbols) || !json.symbols.length) throw new Error('empty');
          fState.data = json;
          dot.className = json.isFrozen ? 'w-2 h-2 rounded-full bg-[#4BC5F4] shrink-0' : 'w-2 h-2 rounded-full bg-[#10B981] dot-emerald shrink-0';
          txt.className = json.isFrozen ? 'font-semibold text-[#4BC5F4] truncate' : 'font-semibold text-[#10B981] truncate';
          txt.textContent = `8766 ${statusMap[json.marketStatus] || '实盘在线'}`;
          clk.textContent = json.lastPollTime || '--:--:--';
          if (navDot) navDot.className = json.isFrozen ? 'w-1.5 h-1.5 rounded-full bg-[#4BC5F4]' : 'w-1.5 h-1.5 rounded-full bg-[#10B981]';
        } catch {
          // 过期请求（被更新请求打断）不落地仿真数据，避免覆盖新结果
          if (seq !== fState.reqSeq) return;
          fState.data = buildSimFlowData();
          dot.className = 'w-2 h-2 rounded-full bg-[#F59E0B] dot-amber shrink-0';
          txt.className = 'font-semibold text-amber-300 truncate';
          txt.textContent = '8766 未启 · 仿真预览';
          clk.textContent = fState.data.lastPollTime;
          if (navDot) navDot.className = 'w-1.5 h-1.5 rounded-full bg-[#F59E0B]';
        } finally {
          clearTimeout(tid);
        }
        fetchEodHistory(false);
        renderAll();
      }

      function cellColor(val, absMax, isApprox) {
        const palette = window.QuantApp.getThemePalette();
        const ratio = Math.max(-1, Math.min(1, val / Math.max(1e-4, absMax)));
        const mag = Math.pow(Math.abs(ratio), 0.72);
        if (mag < 0.04) return isApprox ? palette.approxZeroCell : palette.zeroCell;
        const alpha = isApprox ? (0.10 + mag * 0.34) : (0.18 + mag * 0.78);
        if (fState.palette === 'silk') {
          return ratio >= 0
            ? `rgba(234, 90, 168, ${alpha.toFixed(2)})`
            : `rgba(75, 197, 244, ${alpha.toFixed(2)})`;
        }
        // 「红流/蓝出」口径：负值统一冰蓝，与榜单 / HUD / 按钮文案严格一致
        return ratio >= 0
          ? `rgba(244, 63, 94, ${alpha.toFixed(2)})`
          : `rgba(75, 197, 244, ${alpha.toFixed(2)})`;
      }

      function getFilteredSymbols() {
        if (!fState.data) return [];
        const q = fState.search.trim().toUpperCase();
        let arr = fState.data.symbols.filter(s => {
          if (fState.sectorFilter !== 'ALL' && s.sector !== fState.sectorFilter) return false;
          if (q && !s.symbol.includes(q) && !s.name.includes(q) && !s.sector.includes(q)) return false;
          return true;
        });
        if (fState.sortMode === 'net') arr.sort((a, b) => b.netFlowYi - a.netFlowYi);
        else {
          const order = Object.keys(SECTOR_COLORS);
          arr.sort((a, b) => (order.indexOf(a.sector) - order.indexOf(b.sector)) || (b.netFlowYi - a.netFlowYi));
        }
        return arr;
      }

      function renderAllUnsafe() {
        if (!fState.data) return;
        const d = fState.data;
        const k = d.kpi;

        const metricLblMap = { deposit2x: '全市场沉淀(2x)', deposit1x: '全市场沉淀(1x)', nominal: '全市场名义市值' };
        const capLblEl = document.getElementById('flowKpiCapLabel');
        capLblEl.textContent = `${metricLblMap[fState.metric] || '全市场沉淀'} · 加权`;
        capLblEl.title = '按交易所当前各合约一般持仓保证金率逐合约估算，数据时间见接口 marginAsOf';
        document.getElementById('flowKpiNetLabel').textContent = fState.includeApprox ? '含回补加权净流' : '加权全合约净流';
        document.getElementById('flowKpiTotalDep').textContent = `${k.totalDepositYi.toLocaleString()} 亿`;

        const netEl = document.getElementById('flowKpiNetTotal');
        netEl.textContent = `${k.netFlowYi >= 0 ? '+' : ''}${k.netFlowYi.toFixed(2)} 亿`;
        netEl.className = `text-sm font-bold font-mono tabular-nums mt-0.5 ${k.netFlowYi >= 0 ? 'text-[#F43F5E]' : 'text-[#4BC5F4]'}`;
        document.getElementById('flowKpiTopIn').textContent = k.topInSector ? `${k.topInSector.sector} ${k.topInSector.netFlowYi >= 0 ? '+' : ''}${k.topInSector.netFlowYi.toFixed(2)}亿` : '--';
        document.getElementById('flowKpiTopOut').textContent = k.topOutSector ? `${k.topOutSector.sector} ${k.topOutSector.netFlowYi >= 0 ? '+' : ''}${k.topOutSector.netFlowYi.toFixed(2)}亿` : '--';
        document.getElementById('flowKpiTopSym').textContent = k.topBurstSymbol ? `${k.topBurstSymbol.symbol} ${k.topBurstSymbol.name} (${k.topBurstSymbol.netFlowYi >= 0 ? '+' : ''}${k.topBurstSymbol.netFlowYi.toFixed(2)}亿)` : '--';
        document.getElementById('flowKpiUpOi').textContent = `${k.upOiRatioPct.toFixed(1)}%`;

        const totalSlots = (d.timestamps || []).length;
        const filledSlots = Math.max(0, Math.min(totalSlots, (d.currentSlotIndex ?? -1) + 1));
        const badge = document.getElementById('flowScheduleBadge');
        if (badge) {
          const tag = d.isFrozen ? '冻结' : (d.backfilled ? '已回补' : '实时');
          badge.textContent = `${tag} · 进度 ${filledSlots}/${totalSlots} 格`;
        }
        const guard = document.getElementById('flowGuardBadge');
        if (guard) {
          const parts = ['全合约加权', `真实${d.realBucketCount ?? 0}桶`, `回补${d.approxBucketCount ?? 0}桶(斜纹)`];
          if (d.rolloverFilteredCount > 0) parts.push(`滤换月${d.rolloverFilteredCount}`);
          if (d.marginOverridesCount > 0) parts.push(`提保覆盖${d.marginOverridesCount}`);
          guard.textContent = parts.join(' · ');
        }

        const trendUnit = document.getElementById('flowTrendUnit');
        if (trendUnit) {
          trendUnit.textContent = fState.includeApprox ? '加权 · 含回补热度 (亿元)' : '加权 · 仅真实 ΔOI (亿元)';
          trendUnit.className = fState.includeApprox ? 'text-[10px] font-mono text-amber-300' : 'text-[10px] font-mono text-emerald-400';
        }
        const barUnit = document.getElementById('flowSectorBarUnit');
        if (barUnit) {
          const mTxt = fState.metric === 'nominal' ? '名义市值' : (fState.metric === 'deposit1x' ? '单边1x' : '双边2x');
          barUnit.textContent = `${mTxt} · 加权 · ${fState.includeApprox ? '含回补' : '纯净ΔOI'} (亿元)`;
        }

        const tagEl = document.getElementById('flowActiveSectorTag');
        if (tagEl) {
          if (fState.sectorFilter === 'ALL') tagEl.classList.add('hidden');
          else { tagEl.textContent = `聚焦: ${fState.sectorFilter} ×`; tagEl.classList.remove('hidden'); }
        }
        renderHeatmap();
        renderSectorBars();
        renderSectorTrend();
        renderDailyTrend();
        renderRankTable();
      }

      function renderAll() {
        return window.QuantApp.safeMount('viewFlow', renderAllUnsafe, '资金流向热力');
      }

      // HUD 内容填充（鼠标悬停与轮询重绘后刷新共用，避免显示过期数值）
      function fillFlowHud(item, cIdx) {
        const cell = item && item.cells ? item.cells[cIdx] : null;
        if (!cell) return false;
        const isApprox = !!cell.approx;
        document.getElementById('fhTitle').textContent = `${item.symbol} ${item.name} (${item.sector})`;
        document.getElementById('fhTime').textContent = `${cell.ts}${isApprox ? ' · 回补' : ''}`;
        document.getElementById('fhApproxWarn').classList.toggle('hidden', !isApprox);
        document.getElementById('fhFlowLbl').textContent = isApprox ? '量价热度估算' : '区间真实净流';
        const fl = document.getElementById('fhFlow');
        fl.textContent = `${cell.flow >= 0 ? '+' : ''}${cell.flow.toFixed(3)} 亿`;
        fl.className = `text-right font-bold ${isApprox ? 'text-amber-300' : (cell.flow >= 0 ? 'text-rose-400' : 'text-[#4BC5F4]')}`;
        document.getElementById('fhPrice').textContent = `${cell.p} (${cell.dp >= 0 ? '+' : ''}${cell.dp})`;
        document.getElementById('fhDoi').textContent = isApprox ? '-- (K线无OI)' : `${cell.dOi >= 0 ? '+' : ''}${cell.dOi}`;
        const natEl = document.getElementById('fhNature');
        natEl.textContent = cell.nature;
        natEl.className = `text-right font-semibold ${isApprox ? 'text-amber-300' : (cell.nature === '多增' ? 'text-rose-400' : (cell.nature === '空增' ? 'text-[#4BC5F4]' : 'text-slate-200'))}`;
        return true;
      }

      function isSimData() { return !!(fState.data && fState.data.source === 'sim_flow_v3'); }

      // ===== 偏好持久化（由宿主 workspace_v1 统一落盘） =====
      function getPrefs() {
        return {
          granularity: fState.granularity, sessionMode: fState.sessionMode, metric: fState.metric,
          includeApprox: fState.includeApprox, sectorFilter: fState.sectorFilter, sortMode: fState.sortMode,
          rankTab: fState.rankTab, palette: fState.palette, dailyMode: fState.dailyMode, dailyChart: fState.dailyChart
        };
      }
      function setPrefs(p) {
        if (!p || typeof p !== 'object') return;
        if ([1, 5, 15, 30, 60].includes(p.granularity)) fState.granularity = p.granularity;
        if (typeof p.sessionMode === 'string') fState.sessionMode = p.sessionMode;
        if (typeof p.metric === 'string') fState.metric = p.metric;
        if (typeof p.includeApprox === 'boolean') fState.includeApprox = p.includeApprox;
        if (typeof p.sectorFilter === 'string') fState.sectorFilter = p.sectorFilter;
        if (['sector', 'net'].includes(p.sortMode)) fState.sortMode = p.sortMode;
        if (typeof p.rankTab === 'string') fState.rankTab = p.rankTab;
        if (['cn', 'silk'].includes(p.palette)) fState.palette = p.palette;
        if (typeof p.dailyMode === 'string') fState.dailyMode = p.dailyMode;
        if (typeof p.dailyChart === 'string') fState.dailyChart = p.dailyChart;
        syncPrefButtons();
        if (fState.data) renderAll();
      }
      // 恢复偏好时同步各控件选中态（类名规则与各 click handler 保持一致）
      function syncPrefButtons() {
        document.querySelectorAll('#flowGranularityGroup button').forEach(b => {
          b.className = parseInt(b.dataset.gran, 10) === fState.granularity
            ? 'h-full px-1.5 rounded bg-[#3B82F6] text-white font-semibold cursor-pointer transition'
            : 'h-full px-1.5 rounded text-slate-400 hover:text-white cursor-pointer transition';
        });
        document.querySelectorAll('#flowSessionGroup button').forEach(b => {
          b.className = b.dataset.session === fState.sessionMode
            ? 'h-full px-2 rounded bg-[#EA5AA8]/20 text-[#F472B6] border border-[#EA5AA8]/40 font-semibold cursor-pointer transition'
            : 'h-full px-2 rounded text-slate-400 hover:text-white cursor-pointer transition';
        });
        document.querySelectorAll('#flowMetricGroup button').forEach(b => {
          b.className = b.dataset.metric === fState.metric
            ? 'h-full px-2 rounded bg-[#1D4ED8] text-white font-semibold cursor-pointer transition'
            : 'h-full px-2 rounded text-slate-400 hover:text-white cursor-pointer transition';
        });
        document.querySelectorAll('#flowSortGroup button').forEach(b => {
          b.className = b.dataset.sort === fState.sortMode
            ? 'px-2 py-0.5 rounded bg-[#2563EB] text-white font-semibold cursor-pointer'
            : 'px-2 py-0.5 rounded text-slate-400 hover:text-white cursor-pointer';
        });
        document.querySelectorAll('#flowRankTabs button').forEach(b => {
          b.className = b.dataset.rtab === fState.rankTab
            ? 'px-2 py-0.5 rounded bg-[#F43F5E]/25 text-[#FDA4AF] border border-[#F43F5E]/40 font-semibold cursor-pointer'
            : 'px-2 py-0.5 rounded text-slate-400 hover:text-white cursor-pointer';
        });
        document.querySelectorAll('#flowDailyModeTabs button').forEach(b => {
          b.className = b.dataset.dmode === fState.dailyMode
            ? 'px-1.5 py-0.5 rounded bg-[#2563EB] text-white font-semibold cursor-pointer'
            : 'px-1.5 py-0.5 rounded text-slate-400 hover:text-white cursor-pointer';
        });
        document.querySelectorAll('#flowDailyChartTabs button').forEach(b => {
          b.className = b.dataset.dchart === fState.dailyChart
            ? 'px-1.5 py-0.5 rounded bg-[#2563EB] text-white font-semibold cursor-pointer'
            : 'px-1.5 py-0.5 rounded text-slate-400 hover:text-white cursor-pointer';
        });
        const palBtn = document.getElementById('flowPaletteBtn');
        if (palBtn) palBtn.textContent = fState.palette === 'cn' ? '红流/蓝出' : '玫粉/冰蓝';
        const apBtn = document.getElementById('flowApproxToggleBtn');
        if (apBtn) {
          apBtn.textContent = fState.includeApprox ? '含回补估算' : '仅真实ΔOI';
          apBtn.className = fState.includeApprox
            ? 'h-[32px] px-2 rounded-lg bg-amber-500/20 hover:bg-amber-500/30 border border-amber-500/45 text-[10.5px] font-semibold text-amber-300 cursor-pointer transition shrink-0 whitespace-nowrap'
            : 'h-[32px] px-2 rounded-lg bg-emerald-500/15 hover:bg-emerald-500/25 border border-emerald-500/40 text-[10.5px] font-semibold text-emerald-300 cursor-pointer transition shrink-0 whitespace-nowrap';
        }
      }
      function notifyPrefsChanged() {
        if (window.QuantApp.AppController && window.QuantApp.AppController.saveWorkspace) {
          window.QuantApp.AppController.saveWorkspace();
        }
      }

      function renderHeatmap() {
        const canvas = document.getElementById('canvasFlowHeatmap');
        const wrap = document.getElementById('flowHeatmapWrap');
        if (!canvas || !wrap || !fState.data) return;
        const palette = window.QuantApp.getThemePalette();

        const timestamps = fState.data.timestamps || [];
        const curIdx = fState.data.currentSlotIndex ?? (timestamps.length - 1);
        const syms = getFilteredSymbols();
        const rows = [];
        let lastSec = null;
        syms.forEach(s => {
          if (fState.sortMode === 'sector' && s.sector !== lastSec) { rows.push({ kind: 'header', sector: s.sector }); lastSec = s.sector; }
          rows.push({ kind: 'sym', item: s });
        });

        const w = Math.max(360, wrap.clientWidth);
        const headerH = 26, rowH = 23, secH = 22;
        const totalH = headerH + rows.reduce((acc, r) => acc + (r.kind === 'header' ? secH : rowH), 14);
        const dpr = Math.min(window.devicePixelRatio || 1, 2);
        canvas.style.height = `${totalH}px`;
        canvas.width = Math.round(w * dpr);
        canvas.height = Math.round(totalH * dpr);
        const ctx = canvas.getContext('2d');
        ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
        ctx.clearRect(0, 0, w, totalH);

        const hatchPat = ctx.createPattern(getHatchCanvas(), 'repeat');
        const leftW = 114, rightW = 86;
        const gridW = Math.max(120, w - leftW - rightW);
        const colCount = Math.max(1, timestamps.length);
        const colW = gridW / colCount;

        const vals = [];
        syms.forEach(s => s.cells.forEach(c => { if (c && Math.abs(c.flow) > 1e-6) vals.push(Math.abs(c.flow)); }));
        vals.sort((a, b) => a - b);
        const absMax = vals.length ? Math.max(0.05, vals[Math.floor(vals.length * 0.94)]) : 0.5;
        // 色阶口径显性化：94 分位截断值 + 越界格标记说明，不做静默截断
        const scaleTag = document.getElementById('flowScaleTag');
        if (scaleTag) scaleTag.textContent = `色阶 ±${absMax.toFixed(2)}亿 · 越界格标■`;

        ctx.fillStyle = palette.headerBg; ctx.fillRect(0, 0, w, headerH);
        ctx.strokeStyle = palette.divider; ctx.beginPath(); ctx.moveTo(0, headerH - 0.5); ctx.lineTo(w, headerH - 0.5); ctx.stroke();
        ctx.font = '600 10px "JetBrains Mono", monospace'; ctx.fillStyle = palette.secondary;
        ctx.textAlign = 'left'; ctx.fillText('品种 / 代码', 10, 16);
        ctx.textAlign = 'right'; ctx.fillText(fState.includeApprox ? '含估算流' : '真实净流', w - 10, 16);
        ctx.textAlign = 'center';
        const step = Math.max(1, Math.ceil(colCount / 9));
        for (let c = 0; c < colCount; c += step) {
          ctx.fillStyle = c <= curIdx ? palette.secondary : palette.futureTick;
          ctx.fillText(timestamps[c], leftW + (c + 0.5) * colW, 16);
        }

        fState.rowHitMap = [];
        fState.cellLayout = { leftW, rightW, w, colW, colCount, curIdx };
        let y = headerH;
        rows.forEach(r => {
          if (r.kind === 'header') {
            ctx.fillStyle = palette.sectionBg; ctx.fillRect(0, y, w, secH);
            ctx.fillStyle = getSectorColor(r.sector); ctx.fillRect(0, y + 3, 3, secH - 6);
            ctx.font = '700 10.5px "Inter", "PingFang SC", sans-serif'; ctx.textAlign = 'left';
            ctx.fillText(r.sector, 10, y + 15);
            y += secH; return;
          }
          const s = r.item;
          fState.rowHitMap.push({ y0: y, y1: y + rowH, item: s });
          ctx.strokeStyle = palette.divider; ctx.beginPath(); ctx.moveTo(0, y + rowH - 0.5); ctx.lineTo(w, y + rowH - 0.5); ctx.stroke();

          ctx.textAlign = 'left';
          ctx.font = '700 11px "JetBrains Mono", monospace'; ctx.fillStyle = palette.primary; ctx.fillText(s.symbol, 10, y + 15);
          ctx.font = '500 10.5px "Inter", "PingFang SC", sans-serif'; ctx.fillStyle = palette.secondary; ctx.fillText(s.name.slice(0, 4), 40, y + 15);

          const cellW = Math.max(1.2, colW - 1.0);
          for (let c = 0; c < colCount; c++) {
            const cx = leftW + c * colW + 0.5;
            const cell = s.cells[c];
            if (!cell || c > curIdx) {
              ctx.fillStyle = palette.emptyCell;
              ctx.fillRect(cx, y + 2.5, cellW, rowH - 5);
              if (colW >= 5) {
                ctx.strokeStyle = palette.emptyStroke;
                ctx.lineWidth = 0.6;
                ctx.strokeRect(cx, y + 2.5, cellW, rowH - 5);
              }
            } else {
              const isApprox = !!cell.approx;
              ctx.fillStyle = cellColor(cell.flow, absMax, isApprox);
              ctx.fillRect(cx, y + 2, cellW, rowH - 4);
              // 回补热度估算格子叠加斜纹隔离，一眼与真实 ΔOI 区分
              if (isApprox && hatchPat) {
                ctx.fillStyle = hatchPat;
                ctx.fillRect(cx, y + 2, cellW, rowH - 4);
              }
              // 超出 94 分位色阶的格子右上角标小方块：显式“已饱和”而非静默截断
              if (cellW >= 6 && Math.abs(cell.flow) > absMax) {
                ctx.fillStyle = palette.primary;
                ctx.fillRect(cx + cellW - 3, y + 3.5, 2, 2);
              }
            }
          }

          const net = s.netFlowYi;
          ctx.textAlign = 'right';
          ctx.font = '600 10.5px "JetBrains Mono", monospace';
          ctx.fillStyle = net > 0.005 ? palette.positive : (net < -0.005 ? palette.negative : palette.neutral);
          ctx.fillText(`${net >= 0 ? '+' : ''}${net.toFixed(2)}`, w - 26, y + 15);
          ctx.fillStyle = palette.cyan; ctx.font = '600 9.5px "JetBrains Mono", monospace';
          ctx.fillText('3D', w - 7, y + 15);
          y += rowH;
        });

        ['09:00', '13:30'].forEach(mark => {
          const idx = timestamps.indexOf(mark);
          if (idx > 0) {
            const mx = leftW + idx * colW;
            ctx.save();
            ctx.strokeStyle = palette.gridSoft;
            ctx.setLineDash([3, 3]);
            ctx.lineWidth = 1;
            ctx.beginPath(); ctx.moveTo(mx, headerH); ctx.lineTo(mx, totalH); ctx.stroke();
            ctx.restore();
          }
        });

        if (curIdx >= 0 && curIdx < colCount - 1) {
          const px = leftW + (curIdx + 1) * colW;
          ctx.save();
          ctx.strokeStyle = palette.cyan;
          ctx.lineWidth = 1.5;
          ctx.beginPath(); ctx.moveTo(px, headerH); ctx.lineTo(px, totalH); ctx.stroke();
          ctx.restore();
        }

        // 仿真降级：对角水印 + 顶条徽章，杜绝仿真被当真实行情截图/研判
        const sim = isSimData();
        const simBadge = document.getElementById('flowSimBadge');
        if (simBadge) simBadge.classList.toggle('hidden', !sim);
        if (sim) {
          ctx.save();
          ctx.translate(w / 2, Math.min(totalH / 2, 420));
          ctx.rotate(-Math.PI / 10);
          ctx.font = '700 44px "Inter", sans-serif';
          ctx.textAlign = 'center';
          ctx.fillStyle = 'rgba(245,158,11,0.13)';
          ctx.fillText('SIMULATED · 仿真预览', 0, 0);
          ctx.restore();
        }

        // 轮询重绘后按最新数据刷新悬停 HUD，避免显示过期数值
        const hudEl = document.getElementById('flowHoverHud');
        if (fState.lastHover && hudEl && !hudEl.classList.contains('hidden')) {
          if (!fillFlowHud(fState.lastHover.item, fState.lastHover.cIdx)) hudEl.classList.add('hidden');
        }
      }

      function renderSectorBars() {
        const box = document.getElementById('flowSectorBars');
        if (!box || !fState.data) return;
        const sectors = fState.data.sectors || [];
        const maxAbs = Math.max(0.5, ...sectors.map(s => Math.abs(s.netFlowYi)));
        box.innerHTML = sectors.map(s => {
          const pct = Math.min(100, (Math.abs(s.netFlowYi) / maxAbs) * 100);
          const pos = s.netFlowYi >= 0;
          const active = fState.sectorFilter === s.sector;
          return `
            <button type="button" data-sec="${s.sector}" class="text-left p-2 rounded-lg border transition cursor-pointer ${active ? 'bg-[#172136] border-[#EA5AA8]/60' : 'bg-[#0D1322] border-[#1E273B] hover:border-slate-600'}">
              <div class="flex items-center justify-between text-[11px]">
                <span class="font-semibold text-slate-200 flex items-center gap-1.5">
                  <i class="w-2 h-2 rounded-full" style="background:${getSectorColor(s.sector)}"></i>${s.sector}
                </span>
                <span class="font-mono font-bold ${pos ? 'text-rose-400' : 'text-[#4BC5F4]'}">${pos ? '+' : ''}${s.netFlowYi.toFixed(2)}亿</span>
              </div>
              <div class="mt-1.5 h-1.5 rounded-full bg-[#1A2336] overflow-hidden flex">
                <div class="h-full rounded-full ${pos ? 'bg-rose-500' : 'bg-[#4BC5F4]'}" style="width:${pct.toFixed(1)}%"></div>
              </div>
              <div class="mt-1 flex justify-between text-[9.5px] font-mono text-slate-500">
                <span>体量 ${s.totalDepositYi.toFixed(0)}亿</span>
                <span>增仓 ${s.upOiCount}/${s.symbolCount}</span>
              </div>
            </button>
          `;
        }).join('');
        box.querySelectorAll('button[data-sec]').forEach(btn => {
          btn.addEventListener('click', () => {
            fState.sectorFilter = fState.sectorFilter === btn.dataset.sec ? 'ALL' : btn.dataset.sec;
            renderAll();
          });
        });
      }

      function renderSectorTrend() {
        const canvas = document.getElementById('canvasSectorTrend');
        const legend = document.getElementById('flowSectorLegend');
        if (!canvas || !fState.data) return;
        const palette = window.QuantApp.getThemePalette();
        const sectors = fState.data.sectors || [];
        const ts = fState.data.timestamps || [];
        const curIdx = fState.data.currentSlotIndex ?? (ts.length - 1);
        if (legend) {
          legend.innerHTML = sectors.map(s => `<span class="inline-flex items-center gap-1 text-slate-300"><i class="inline-block w-2.5 h-0.5" style="background:${getSectorColor(s.sector)}"></i>${s.sector}</span>`).join('');
        }
        const rect = canvas.getBoundingClientRect();
        const w = Math.max(120, rect.width || 340), h = Math.max(90, rect.height || 168);
        const dpr = Math.min(window.devicePixelRatio || 1, 2);
        canvas.width = Math.round(w * dpr); canvas.height = Math.round(h * dpr);
        const ctx = canvas.getContext('2d');
        ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
        ctx.clearRect(0, 0, w, h);

        const pad = { l: 46, r: 14, t: 12, b: 20 };
        const pw = w - pad.l - pad.r, ph = h - pad.t - pad.b;
        let minV = -0.2, maxV = 0.2;
        sectors.forEach(s => (s.cumSeries || []).forEach(v => {
          if (v !== null && v !== undefined) { minV = Math.min(minV, v); maxV = Math.max(maxV, v); }
        }));
        const n = Math.max(1, ts.length);
        const toX = i => (n === 1 ? pad.l + pw / 2 : pad.l + (i / (n - 1)) * pw);

        // 未来时段遮罩（先画，网格叠其上）
        if (curIdx >= 0 && curIdx < n - 1) {
          const curX = toX(curIdx);
          ctx.fillStyle = palette.futureMask;
          ctx.fillRect(curX, pad.t, w - pad.r - curX, ph);
          ctx.strokeStyle = palette.cyan; ctx.lineWidth = 1.2;
          ctx.beginPath(); ctx.moveTo(curX, pad.t); ctx.lineTo(curX, pad.t + ph); ctx.stroke();
        }
        // 网格 + 左轴 nice 刻度（含 0 基线虚线）
        const yTicks = window.QuantApp.ChartKit.niceTicks(minV, maxV, 4);
        const toY = window.QuantApp.ChartKit.drawYAxis(ctx, pad, w, h, yTicks, v => v.toFixed(1), palette.tick);

        ctx.textAlign = 'center'; ctx.font = '9px "JetBrains Mono", monospace';
        const tStep = Math.max(1, Math.ceil(n / 6));
        for (let i = 0; i < n; i += tStep) {
          ctx.fillStyle = i <= curIdx ? palette.secondary : palette.futureTick;
          ctx.fillText(ts[i] || '', toX(i), h - 4);
        }
        sectors.forEach(s => {
          const arr = s.cumSeries || [];
          if (!arr.length) return;
          const focus = (fState.sectorFilter === 'ALL' || fState.sectorFilter === s.sector);
          const col = getSectorColor(s.sector);
          const pts = [];
          for (let i = 0; i < arr.length; i++) {
            if (i > curIdx) break;
            const v = arr[i];
            if (v === null || v === undefined) break;
            pts.push({ x: toX(i), y: toY(v) });
          }
          ctx.globalAlpha = focus ? 0.96 : 0.22;
          window.QuantApp.ChartKit.strokePath(ctx, pts, col, { width: focus ? 2 : 0.8, dot: false });
          if (focus && pts.length) {
            const last = pts[pts.length - 1];
            ctx.fillStyle = col; ctx.beginPath(); ctx.arc(last.x, last.y, 2.8, 0, Math.PI * 2); ctx.fill();
            ctx.strokeStyle = '#0A0D14'; ctx.lineWidth = 1; ctx.stroke();
          }
        });
        ctx.globalAlpha = 1;
      }

      function renderDailyTrend() {
        syncDailySectorChips();
        if (fState.dailyChart === 'deposit') { renderDepositTrend(); return; }
        renderNetFlowTrend();
      }

      async function fetchEodHistory(force) {
        const now = Date.now();
        const ttl = fState.eodHist ? 300000 : 60000;
        if (!force && (now - fState.eodHistFetchedAt) < ttl) {
          renderDailyTrend();
          return;
        }
        const prevLast = fState.eodHist ? fState.eodHist.lastDate : null;
        const seq = (fState.eodHistSeq = (fState.eodHistSeq || 0) + 1);
        const cfg = window.QuantApp.AppController.getConfig();
        const base = (cfg.optBase || '').replace(/\/+$/, '');
        const ctrl = new AbortController();
        const tid = setTimeout(() => ctrl.abort(), 12000);
        try {
          const res = await fetch(`${base}/api/flow/eod/history?days=600&_=${now}`, { cache: 'no-store', signal: ctrl.signal });
          if (!res.ok) throw new Error('err');
          const json = await res.json();
          if (seq !== fState.eodHistSeq) return;
          if (!json || !json.ok || !Array.isArray(json.days) || !json.days.length) throw new Error('empty');
          fState.eodHist = json;
          fState.eodHistError = false;
          // 仅当数据末日变化（新 EOD 入库）时重置缩放视窗，避免定时刷新打断用户缩放
          if (prevLast !== json.lastDate) fState.dailyView = null;
        } catch {
          if (seq !== fState.eodHistSeq) return;
          // 诚实口径：失败时保留上次真实快照，绝不生成仿真历史
          fState.eodHist = fState.eodHist || null;
          fState.eodHistError = true;
        } finally {
          clearTimeout(tid);
        }
        fState.eodHistFetchedAt = Date.now();
        renderDailyTrend();
      }

      function applyDailyPreset(range) {
        const d = fState.eodHist;
        if (!d || !Array.isArray(d.days) || !d.days.length) return;
        const n = d.days.length;
        const span = range === 'all' ? n : Math.min(n, Math.max(5, parseInt(range, 10) || 60));
        fState.dailyView = { lo: n - span, hi: n - 1 };
        syncDailyRangeTabs(range);
        renderDailyTrend();
      }

      function syncDailyRangeTabs(range) {
        document.querySelectorAll('#flowDailyRangeTabs button').forEach(b => {
          const active = range !== null && String(b.dataset.drange) === String(range);
          b.className = active
            ? 'px-1.5 py-[1px] rounded bg-[#1E293B] text-slate-200 font-semibold cursor-pointer'
            : 'px-1.5 py-[1px] rounded text-slate-500 hover:text-white cursor-pointer';
        });
      }

      function setDailyToolbar(mode) {
        const title = document.getElementById('flowDailyTitle');
        const range = document.getElementById('flowDailyRangeTabs');
        const baseWrap = document.getElementById('flowDailyBaseWrap');
        const hint = document.getElementById('flowDailyHint');
        const unitEl = document.getElementById('flowDailyUnit');
        if (mode === 'deposit') {
          if (title) title.textContent = '日度沉淀资金 · 同比';
          if (range) range.classList.remove('hidden');
          if (baseWrap) { baseWrap.classList.add('hidden'); baseWrap.classList.remove('flex'); }
          if (hint) hint.textContent = '滚轮缩放 · 拖拽平移 · 双击复位';
          if (unitEl) unitEl.title = '历史沉淀资金按当前逐合约保证金率同口径重算；同比对齐去年同日或最近的更早交易日';
        } else {
          if (title) title.textContent = '日度累计净流';
          if (range) range.classList.add('hidden');
          if (baseWrap) { baseWrap.classList.remove('hidden'); baseWrap.classList.add('flex'); }
          if (hint) hint.textContent = '相对基准累计 · 琥珀线=环比增加(右轴)';
          if (unitEl) unitEl.title = 'SQLite 官方EOD全史：ΔOI × 结算价 × 合约乘数 × 当前保证金率（单边，亿元）；不与 8766 分时资金流混算';
        }
      }

      /* ---------- 累计净流：板块切换 chips（与全局板块聚焦联动） ---------- */
      function syncDailySectorChips() {
        const box = document.getElementById('flowDailySectorChips');
        if (!box) return;
        const show = fState.dailyChart === 'netflow' && fState.dailyMode === 'sector';
        box.classList.toggle('hidden', !show);
        box.classList.toggle('flex', show);
        if (!show) return;
        const d = fState.eodHist;
        const activeKey = fState.sectorFilter || 'ALL';
        const items = [{ key: 'ALL', name: '板块合计', color: window.QuantApp.getThemePalette().cyan }];
        ((d && d.sectors) || []).forEach(s => items.push({ key: s.sector, name: s.sector, color: getSectorColor(s.sector) }));
        const isLight = document.documentElement.dataset.theme === 'light';
        box.innerHTML = items.map(it => {
          const active = it.key === activeKey;
          // 选中态使用主题变量，避免浅色主题下深色底压成黑块；hover 文字随主题切换
          const activeStyle = active ? 'background:var(--bg-active);color:var(--text-primary);' : '';
          const hoverCls = active ? '' : (isLight ? 'hover:text-slate-900' : 'hover:text-white');
          return `<button type="button" data-dsec="${it.key}" class="inline-flex items-center gap-1 px-1.5 py-[1px] rounded cursor-pointer transition ${active ? 'font-semibold' : `text-slate-400 ${hoverCls}`}" style="${activeStyle}"><i class="inline-block w-1.5 h-1.5 rounded-full" style="background:${it.color}"></i>${it.name}</button>`;
        }).join('');
        box.querySelectorAll('button[data-dsec]').forEach(btn => {
          btn.addEventListener('click', () => {
            fState.sectorFilter = btn.dataset.dsec;
            // 先刷新 EOD 图表（不依赖分时数据），再同步其余板块视图
            renderDailyTrend();
            renderAll();
          });
        });
      }

      /* ---------- 基准日选择：交易日历弹窗（单日选择，年/月快捷跳转） ---------- */
      function baseCalDays() {
        const d = fState.eodHist;
        return (d && Array.isArray(d.days)) ? d.days : [];
      }

      function baseCalMonthIdx(d) { return +d.slice(0, 4) * 12 + (+d.slice(5, 7)) - 1; }

      function baseCalYears() {
        const out = [];
        baseCalDays().forEach(d => {
          const y = +d.slice(0, 4);
          if (!out.includes(y)) out.push(y);
        });
        return out.sort((a, b) => a - b);
      }

      function baseCalMonthsOfYear(y) {
        const out = [];
        baseCalDays().forEach(d => {
          if (+d.slice(0, 4) !== y) return;
          const m = +d.slice(5, 7);
          if (!out.includes(m)) out.push(m);
        });
        return out.sort((a, b) => a - b);
      }

      function syncBaseButton(baseDate, enabled) {
        const btn = document.getElementById('flowDailyBaseBtn');
        const txt = document.getElementById('flowDailyBaseText');
        if (txt) txt.textContent = baseDate || '----';
        if (!btn) return;
        btn.disabled = !enabled;
        btn.classList.toggle('opacity-40', !enabled);
        btn.classList.toggle('cursor-not-allowed', !enabled);
        btn.classList.toggle('cursor-pointer', !!enabled);
      }

      function openFlowBaseCal() {
        const days = baseCalDays();
        if (!days.length) return;
        const cur = (fState.dailyBaseDate && days.includes(fState.dailyBaseDate))
          ? fState.dailyBaseDate : days[days.length - 1];
        fState.baseCal = { y: +cur.slice(0, 4), m: +cur.slice(5, 7) };
        renderFlowBaseCal();
        const m = document.getElementById('flowBaseCalModal');
        if (m) { m.classList.remove('hidden'); m.classList.add('show'); }
      }

      function closeFlowBaseCal() {
        const m = document.getElementById('flowBaseCalModal');
        if (!m) return;
        m.classList.remove('show');
        setTimeout(() => { if (!m.classList.contains('show')) m.classList.add('hidden'); }, 160);
      }

      function baseCalStep(dm) {
        const days = baseCalDays();
        if (!days.length) return;
        const firstM = baseCalMonthIdx(days[0]);
        const lastM = baseCalMonthIdx(days[days.length - 1]);
        let curM = fState.baseCal.y * 12 + fState.baseCal.m - 1 + dm;
        curM = Math.max(firstM, Math.min(lastM, curM));
        const y = Math.floor(curM / 12);
        fState.baseCal = { y, m: curM - y * 12 + 1 };
        renderFlowBaseCal();
      }

      function renderFlowBaseCal() {
        const grid = document.getElementById('flowBaseCalGrid');
        const yearSel = document.getElementById('flowBaseCalYear');
        const monthSel = document.getElementById('flowBaseCalMonth');
        const prev = document.getElementById('flowBaseCalPrev');
        const next = document.getElementById('flowBaseCalNext');
        if (!grid) return;
        const days = baseCalDays();
        if (!days.length) { grid.innerHTML = ''; return; }
        const firstM = baseCalMonthIdx(days[0]);
        const lastM = baseCalMonthIdx(days[days.length - 1]);
        let curM = fState.baseCal.y * 12 + fState.baseCal.m - 1;
        curM = Math.max(firstM, Math.min(lastM, curM));
        const y = Math.floor(curM / 12);
        let m = curM - y * 12 + 1;
        fState.baseCal = { y, m };

        if (yearSel) {
          const years = baseCalYears();
          const ySig = years.join('|');
          if (yearSel.dataset.sig !== ySig) {
            yearSel.innerHTML = years.map(v => `<option value="${v}">${v}年</option>`).join('');
            yearSel.dataset.sig = ySig;
          }
          yearSel.value = String(y);
        }
        if (monthSel) {
          const months = baseCalMonthsOfYear(y);
          if (!months.includes(m)) {
            // 该年无当前月时，自动落到最近可用月
            const best = months.reduce((a, b) => Math.abs(b - m) < Math.abs(a - m) ? b : a, months[0]);
            if (best) { fState.baseCal = { y, m: best }; renderFlowBaseCal(); return; }
          }
          const mSig = `${y}|${months.join('|')}`;
          if (monthSel.dataset.sig !== mSig) {
            monthSel.innerHTML = months.map(v => `<option value="${v}">${String(v).padStart(2, '0')}月</option>`).join('');
            monthSel.dataset.sig = mSig;
          }
          monthSel.value = String(fState.baseCal.m);
          m = fState.baseCal.m;
        }
        if (prev) prev.disabled = curM <= firstM;
        if (next) next.disabled = curM >= lastM;

        const daySet = {};
        days.forEach(d => { daySet[d] = 1; });
        const off = (new Date(y, m - 1, 1).getDay() + 6) % 7;
        const dim = new Date(y, m, 0).getDate();
        let html = '';
        ['一', '二', '三', '四', '五', '六', '日'].forEach(w => { html += `<div class="cal-wd">${w}</div>`; });
        for (let i = 0; i < off; i++) html += '<div></div>';
        for (let d = 1; d <= dim; d++) {
          const key = `${y}-${String(m).padStart(2, '0')}-${String(d).padStart(2, '0')}`;
          const ok = !!daySet[key];
          const on = ok && key === fState.dailyBaseDate;
          html += `<div class="cal-d ${ok ? 'ok' : 'no'}${on ? ' on' : ''}"${ok ? ` data-d="${key}"` : ''}>${d}<span class="cd-mark"></span></div>`;
        }
        grid.innerHTML = html;
      }

      function applyFlowBaseQuick(q) {
        const days = baseCalDays();
        const n = days.length;
        if (!n) return;
        const spans = { n20: 20, n60: 60, n120: 120, n250: 250 };
        const idx = (q === 'first') ? 0 : Math.max(0, n - (spans[q] || 60));
        fState.dailyBaseDate = days[idx];
        renderDailyTrend();
        closeFlowBaseCal();
      }

      function baseCalPick(d) {
        if (!d) return;
        fState.dailyBaseDate = d;
        renderDailyTrend();
        closeFlowBaseCal();
      }

      function dailyIndexFromEvent(e) {
        const canvas = document.getElementById('canvasFlowDaily');
        const layout = fState.dailyLayout;
        if (!canvas || !layout) return null;
        const rect = canvas.getBoundingClientRect();
        const x = e.clientX - rect.left;
        if (x < layout.pad.l - 2 || x > layout.w - layout.pad.r + 2) return null;
        const frac = (x - layout.pad.l) / Math.max(1, layout.w - layout.pad.l - layout.pad.r);
        const idx = Math.round(layout.lo + Math.max(0, Math.min(1, frac)) * (layout.span - 1));
        return Math.max(0, Math.min(layout.n - 1, idx));
      }

      function showDailyHud(e, idx) {
        const hud = document.getElementById('flowDailyHud');
        const wrap = document.getElementById('flowDailyWrap');
        const layout = fState.dailyLayout;
        const d = fState.eodHist;
        if (!hud || !wrap || !layout || !d) return;
        const total = layout.bars.reduce((s, b) => s + (Number(b.arr[idx]) || 0), 0);
        const yoy = layout.yoyArr[idx];
        const net = layout.netArr[idx];
        const hasYoy = !(yoy === null || yoy === undefined);
        const yoyTxt = hasYoy ? `${yoy >= 0 ? '+' : ''}${Number(yoy).toFixed(2)}%` : '去年同期不足';
        const yoyCls = hasYoy ? (yoy >= 0 ? 'text-amber-300' : 'text-[#7DD3FC]') : 'text-slate-500';
        const netTxt = (net === null || net === undefined) ? '--' : `${net >= 0 ? '+' : ''}${Number(net).toFixed(2)} 亿`;
        const prevDep = hasYoy && Math.abs(1 + Number(yoy) / 100) > 1e-9 ? total / (1 + Number(yoy) / 100) : null;
        const scope = layout.isMarket ? '全市场' : (layout.focus === 'ALL' ? '板块合计' : layout.focus);
        hud.innerHTML = `
          <div class="text-slate-300">${d.days[idx] || ''} · ${scope}</div>
          <div>沉淀 <b class="text-white">${total.toFixed(1)}</b> 亿 <span class="${yoyCls}">同比 ${yoyTxt}</span></div>
          <div class="text-slate-400">去年同期 <b class="text-slate-300">${prevDep === null ? '--' : prevDep.toFixed(1)}</b> 亿</div>
          <div class="text-slate-400">日净流 <b class="${net >= 0 ? 'text-rose-400' : 'text-[#4BC5F4]'}">${netTxt}</b></div>
        `;
        hud.classList.remove('hidden');
        const wrapRect = wrap.getBoundingClientRect();
        const hw = hud.offsetWidth || 150, hh = hud.offsetHeight || 46;
        const hx = e.clientX - wrapRect.left + 12;
        const hy = e.clientY - wrapRect.top + 10;
        hud.style.left = `${Math.max(4, Math.min(wrapRect.width - hw - 4, hx))}px`;
        hud.style.top = `${Math.max(4, Math.min(wrapRect.height - hh - 4, hy))}px`;
      }

      function renderDepositTrend() {
        const canvas = document.getElementById('canvasFlowDaily');
        if (!canvas) return;
        const palette = window.QuantApp.getThemePalette();
        const d = fState.eodHist;
        const countEl = document.getElementById('flowDailyCount');
        const unitEl = document.getElementById('flowDailyUnit');
        const legend = document.getElementById('flowDailyLegend');
        const hud = document.getElementById('flowDailyHud');
        if (hud) hud.classList.add('hidden');
        setDailyToolbar('deposit');
        if (unitEl) {
          unitEl.textContent = (!d && fState.eodHistError) ? 'EOD历史不可用' : 'EOD结算 · 亿元';
          unitEl.className = (!d && fState.eodHistError)
            ? 'text-[9.5px] font-mono text-amber-300 shrink-0 text-right'
            : 'text-[9.5px] font-mono text-emerald-400 shrink-0 text-right';
        }
        if (countEl) countEl.textContent = (d && d.days) ? `${d.days.length} 日` : '--';

        const rect = canvas.getBoundingClientRect();
        const w = Math.max(120, rect.width || 340), h = Math.max(90, rect.height || 150);
        const dpr = Math.min(window.devicePixelRatio || 1, 2);
        const pxW = Math.round(w * dpr), pxH = Math.round(h * dpr);
        if (canvas.width !== pxW || canvas.height !== pxH) {
          canvas.width = pxW; canvas.height = pxH;
        }
        const ctx = canvas.getContext('2d');
        ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
        ctx.clearRect(0, 0, w, h);

        if (!d || !Array.isArray(d.days) || !d.days.length) {
          if (legend) legend.innerHTML = '';
          fState.dailyLayout = null;
          const failed = fState.eodHistError;
          ctx.textAlign = 'center'; ctx.fillStyle = failed ? palette.baseline : palette.secondary; ctx.font = '600 11px Inter, sans-serif';
          ctx.fillText(failed ? '官方 EOD 历史不可用' : '官方 EOD 历史加载中…', w / 2, h / 2 - 4);
          ctx.fillStyle = palette.tick; ctx.font = '10px Inter, sans-serif';
          ctx.fillText(failed ? '请检查 8765 服务与 SQLite 官方日行情 · 不生成仿真序列' : '仅使用 SQLite 官方日行情，不生成仿真序列', w / 2, h / 2 + 12);
          return;
        }

        const n = d.days.length;
        if (!fState.dailyView) {
          const span = Math.min(n, 60);
          fState.dailyView = { lo: n - span, hi: n - 1 };
          syncDailyRangeTabs('60');
        }
        let { lo, hi } = fState.dailyView || { lo: 0, hi: n - 1 };
        lo = Math.max(0, Math.min(n - 1, Number(lo)));
        hi = Math.max(lo, Math.min(n - 1, Number(hi)));
        if (hi - lo < 4) { lo = Math.max(0, hi - 4); }
        const span = hi - lo + 1;
        if (countEl) countEl.textContent = `${Math.round(span)} / ${n} 日`;
        const i0 = Math.max(0, Math.floor(lo));
        const i1 = Math.min(n - 1, Math.ceil(hi));

        const isMarket = fState.dailyMode === 'market';
        const focus = fState.sectorFilter;
        const sectorList = (d.sectors || []).filter(s => focus === 'ALL' || s.sector === focus);
        const focusSector = (!isMarket && focus !== 'ALL') ? sectorList[0] : null;
        let bars = isMarket
          ? [{ label: '全市场', color: palette.cyan, arr: (d.market || {}).deposit || [] }]
          : sectorList.map(s => ({ label: s.sector, color: getSectorColor(s.sector), arr: s.deposit || [] }));
        if (!bars.length) bars = [{ label: '全市场', color: palette.cyan, arr: (d.market || {}).deposit || [] }];
        const effectiveFocus = (!isMarket && focusSector) ? focus : 'ALL';
        const yoyArr = (focusSector && focusSector.yoy) || (d.market || {}).yoy || [];
        const netArr = (focusSector && focusSector.netFlow) || (d.market || {}).netFlow || [];

        let maxDep = 0;
        for (let i = i0; i <= i1; i++) {
          let total = 0;
          bars.forEach(b => { total += Number(b.arr[i]) || 0; });
          if (total > maxDep) maxDep = total;
        }
        let yMin = 0, yMax = 0;
        for (let i = i0; i <= i1; i++) {
          const v = yoyArr[i];
          if (v === null || v === undefined) continue;
          yMin = Math.min(yMin, Number(v));
          yMax = Math.max(yMax, Number(v));
        }

        const pad = { l: 46, r: 44, t: 12, b: 18 };
        const pw = w - pad.l - pad.r, ph = h - pad.t - pad.b;
        const yTicks = window.QuantApp.ChartKit.niceTicks(0, maxDep > 0 ? maxDep * 1.04 : 1, 4);
        const toY = window.QuantApp.ChartKit.drawYAxis(ctx, pad, w, h, yTicks, v => (v >= 1000 ? (v / 1000).toFixed(1) + 'k' : v.toFixed(0)), palette.tick);
        const toX = i => pad.l + ((i - lo + 0.5) / span) * pw;

        // 沉淀资金柱（板块模式为 7 板块堆叠，聚焦时仅该板块）
        const slotW = pw / span;
        const barW = Math.max(0.8, Math.min(12, slotW * 0.72));
        for (let i = i0; i <= i1; i++) {
          let base = 0;
          const cx = toX(i);
          bars.forEach(b => {
            const v = Number(b.arr[i]) || 0;
            if (v <= 0) return;
            const yTop = toY(base + v), yBot = toY(base);
            ctx.globalAlpha = 0.9;
            ctx.fillStyle = b.color;
            ctx.fillRect(cx - barW / 2, yTop, barW, Math.max(1, yBot - yTop));
            base += v;
          });
        }
        ctx.globalAlpha = 1;

        // 前一年同比（右轴）
        const yoyTicks = window.QuantApp.ChartKit.niceTicks(yMin, yMax, 3);
        const toYoy = window.QuantApp.ChartKit.drawRightAxisLabels(ctx, pad, w, h, yoyTicks, v => `${v > 0 ? '+' : ''}${v.toFixed(1)}%`, palette.baseline);
        if (yMin <= 0 && yMax >= 0) {
          const y0 = toYoy(0);
          ctx.save();
          ctx.strokeStyle = palette.zeroLine; ctx.setLineDash([4, 3]); ctx.lineWidth = 1;
          ctx.beginPath(); ctx.moveTo(pad.l, y0); ctx.lineTo(pad.l + pw, y0); ctx.stroke();
          ctx.restore();
        }
        const pts = [];
        for (let i = i0; i <= i1; i++) {
          const v = yoyArr[i];
          if (v === null || v === undefined) continue;
          pts.push({ x: toX(i), y: toYoy(Number(v)) });
        }
        if (pts.length > 1) {
          window.QuantApp.ChartKit.strokePath(ctx, pts, palette.baseline, { width: 1.8, dot: false });
        }
        if (pts.length) {
          const last = pts[pts.length - 1];
          ctx.fillStyle = palette.baseline; ctx.beginPath(); ctx.arc(last.x, last.y, 2.6, 0, Math.PI * 2); ctx.fill();
          ctx.strokeStyle = '#0A0D14'; ctx.lineWidth = 1; ctx.stroke();
        }

        // X 轴日期（跨年窗口显示 YY-MM，避免 MM-DD 歧义）
        ctx.fillStyle = palette.secondary; ctx.textAlign = 'center'; ctx.font = '9px "JetBrains Mono", monospace';
        const fmtDate = dd => (span > 180 ? String(dd || '').slice(2, 7) : String(dd || '').slice(5));
        const labelCount = Math.max(2, Math.min(6, Math.floor(pw / 58)));
        for (let k = 0; k <= labelCount; k++) {
          const idx = Math.round(lo + (span - 1) * (k / labelCount));
          const clamped = Math.max(0, Math.min(n - 1, idx));
          const x = Math.min(w - pad.r + 6, Math.max(pad.l + 12, toX(clamped)));
          ctx.fillText(fmtDate(d.days[clamped]), x, h - 5);
        }

        // 图例：最新一日各板块沉淀 + 同比线
        if (legend) {
          const lastIdx = n - 1;
          const items = [];
          if (isMarket) {
            const dep = Number((d.market || {}).deposit?.[lastIdx] || 0);
            const yoy = (d.market || {}).yoy?.[lastIdx];
            const yoyTxt = (yoy === null || yoy === undefined) ? '同比 --' : `同比 ${yoy >= 0 ? '+' : ''}${Number(yoy).toFixed(1)}%`;
            items.push(`<span class="inline-flex items-center gap-1 text-slate-300"><i class="inline-block w-2.5 h-2" style="background:${palette.cyan}"></i>全市场 ${dep.toFixed(0)}亿 <span class="${(yoy === null || yoy === undefined) ? 'text-slate-500' : (yoy >= 0 ? 'text-amber-300' : 'text-[#7DD3FC]')}">${yoyTxt}</span></span>`);
          } else {
            bars.forEach(b => {
              const dep = Number(b.arr[lastIdx] || 0);
              items.push(`<span class="inline-flex items-center gap-1 text-slate-300"><i class="inline-block w-2.5 h-2" style="background:${b.color}"></i>${b.label} ${dep.toFixed(0)}</span>`);
            });
            const yoy = yoyArr[lastIdx];
            if (yoy !== null && yoy !== undefined) {
              items.push(`<span class="inline-flex items-center gap-1 text-slate-400"><i class="inline-block w-3" style="border-top:2px dashed ${palette.baseline}"></i>同比 ${yoy >= 0 ? '+' : ''}${Number(yoy).toFixed(1)}%</span>`);
            }
          }
          legend.innerHTML = items.join('');
        }

        fState.dailyLayout = { pad, w, h, n, lo, hi, span, isMarket, focus: effectiveFocus, bars, yoyArr, netArr };
      }

      function flowBarColors() {
        const light = document.documentElement.dataset.theme === 'light';
        return { up: light ? '#BE123C' : '#F43F5E', down: light ? '#059669' : '#10B981' };
      }

      function sumSectorArr(sectors, field) {
        const len = sectors.reduce((m, s) => Math.max(m, ((s && s[field]) || []).length), 0);
        const out = new Array(len).fill(null);
        sectors.forEach(s => {
          ((s && s[field]) || []).forEach((v, i) => {
            if (v === null || v === undefined) return;
            out[i] = (out[i] === null ? 0 : out[i]) + Number(v);
          });
        });
        return out;
      }

      function showNetFlowHud(e) {
        const hud = document.getElementById('flowDailyHud');
        const wrap = document.getElementById('flowDailyWrap');
        const canvas = document.getElementById('canvasFlowDaily');
        const L = fState.netLayout;
        if (!hud || !wrap || !canvas || !L) return;
        const rect = canvas.getBoundingClientRect();
        const x = e.clientX - rect.left;
        if (x < L.pad.l - 2 || x > L.pad.l + L.pw + 2) { hud.classList.add('hidden'); return; }
        const i = Math.max(0, Math.min(L.m - 1, Math.floor((x - L.pad.l) / Math.max(1e-6, L.slot))));
        const idx = L.baseIdx + i;
        const cumV = L.cum[idx];
        const baseV = L.cum[L.baseIdx];
        const rel = (cumV === null || cumV === undefined || baseV === null || baseV === undefined) ? null : Number(cumV) - Number(baseV);
        const relNum = (rel === null || !Number.isFinite(rel)) ? null : rel;
        const incV = L.inc ? L.inc[idx] : null;
        const incNum = (incV === null || incV === undefined || !Number.isFinite(Number(incV))) ? null : Number(incV);
        const relCls = relNum === null ? 'text-slate-500' : (relNum >= 0 ? 'text-rose-400' : 'text-emerald-400');
        const incCls = incNum === null ? 'text-slate-500' : (incNum >= 0 ? 'text-rose-400' : 'text-emerald-400');
        const relTxt = relNum === null ? '--' : `${relNum >= 0 ? '+' : ''}${relNum.toFixed(2)} 亿`;
        const incTxt = incNum === null ? '--' : `${incNum >= 0 ? '+' : ''}${incNum.toFixed(2)} 亿`;
        hud.innerHTML = `
          <div class="text-slate-300">${L.days[idx] || ''} · ${L.label}</div>
          <div>较基准累计 <b class="${relCls}">${relTxt}</b></div>
          <div class="text-slate-400">环比增加 <b class="${incCls}">${incTxt}</b> <span class="text-slate-500">(右轴)</span></div>
          <div class="text-slate-400">基准 ${L.baseDate || '--'} · 琥珀线=环比增加</div>
        `;
        hud.classList.remove('hidden');
        const wrapRect = wrap.getBoundingClientRect();
        const hw = hud.offsetWidth || 170, hh = hud.offsetHeight || 60;
        const hx = e.clientX - wrapRect.left + 12;
        const hy = e.clientY - wrapRect.top + 10;
        hud.style.left = `${Math.max(4, Math.min(wrapRect.width - hw - 4, hx))}px`;
        hud.style.top = `${Math.max(4, Math.min(wrapRect.height - hh - 4, hy))}px`;
      }

      function renderNetFlowTrend() {
        const canvas = document.getElementById('canvasFlowDaily');
        if (!canvas) return;
        const hud = document.getElementById('flowDailyHud');
        if (hud) hud.classList.add('hidden');
        fState.dailyLayout = null;
        fState.netLayout = null;
        setDailyToolbar('netflow');
        const palette = window.QuantApp.getThemePalette();
        const col = flowBarColors();
        const d = fState.eodHist;
        const countEl = document.getElementById('flowDailyCount');
        const unitEl = document.getElementById('flowDailyUnit');
        const legend = document.getElementById('flowDailyLegend');

        // 诚实口径：仅使用 SQLite 官方 EOD 已同步完成的交易日
        const now = new Date();
        const todayStr = `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, '0')}-${String(now.getDate()).padStart(2, '0')}`;
        const allDays = (d && d.days) || [];
        const validIdx = allDays.map((dd, i) => (dd && dd <= todayStr) ? i : -1).filter(i => i >= 0);
        const days = validIdx.map(i => allDays[i]);

        // 基准日：默认展示末端 60 个交易日；原基准日移出全史时回退该默认窗口首日
        let baseDate = fState.dailyBaseDate;
        let baseIdx = days.indexOf(baseDate);
        if (baseIdx < 0) {
          baseIdx = Math.max(0, days.length - 60);
          baseDate = days[baseIdx] || null;
          fState.dailyBaseDate = baseDate;
        }
        syncBaseButton(baseDate, days.length > 0);

        const span = days.length - baseIdx;
        if (countEl) countEl.textContent = baseDate ? `基准 ${baseDate.slice(5)} · ${span} 日` : `近 ${days.length} 日`;
        if (unitEl) {
          if (!d && fState.eodHistError) {
            unitEl.textContent = 'EOD历史不可用';
            unitEl.className = 'text-[9.5px] font-mono text-amber-300 shrink-0 text-right';
          } else if (!d) {
            unitEl.textContent = 'EOD历史加载中 · 不生成仿真';
            unitEl.className = 'text-[9.5px] font-mono text-amber-300 shrink-0 text-right';
          } else {
            unitEl.textContent = `EOD全史 ${days.length} 日 · 单边 (亿元)`;
            unitEl.className = 'text-[9.5px] font-mono text-emerald-400 shrink-0 text-right';
          }
        }

        const rect = canvas.getBoundingClientRect();
        const w = Math.max(120, rect.width || 340), h = Math.max(90, rect.height || 150);
        const dpr = Math.min(window.devicePixelRatio || 1, 2);
        const pxW = Math.round(w * dpr), pxH = Math.round(h * dpr);
        if (canvas.width !== pxW || canvas.height !== pxH) {
          canvas.width = pxW; canvas.height = pxH;
        }
        const ctx = canvas.getContext('2d');
        ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
        ctx.clearRect(0, 0, w, h);

        // 单序列：全市场 / 指定板块 / 板块合计（相对基准累计净流，SQLite 官方 EOD）
        const sectors = (d && d.sectors) || [];
        const focusSector = fState.sectorFilter !== 'ALL' ? sectors.find(x => x.sector === fState.sectorFilter) : null;
        let label, cumArr;
        if (fState.dailyMode === 'market' || !sectors.length) {
          label = '全市场';
          cumArr = (d && d.market && d.market.cumNetFlow) || [];
        } else if (focusSector) {
          label = focusSector.sector;
          cumArr = focusSector.cumNetFlow || [];
        } else {
          label = '板块合计';
          cumArr = sumSectorArr(sectors, 'cumNetFlow');
        }
        const cum = validIdx.map(i => (cumArr[i] === null || cumArr[i] === undefined) ? null : Number(cumArr[i]));

        const hasData = cum.some(v => v !== null && Number.isFinite(v));
        if (!d || !days.length || !hasData) {
          if (legend) legend.innerHTML = '';
          const failed = fState.eodHistError;
          ctx.textAlign = 'center'; ctx.fillStyle = failed ? palette.baseline : palette.secondary; ctx.font = '600 11px Inter, sans-serif';
          ctx.fillText(failed ? '官方 EOD 历史不可用' : '官方 EOD 历史加载中…', w / 2, h / 2 - 4);
          ctx.fillStyle = palette.tick; ctx.font = '10px Inter, sans-serif';
          ctx.fillText(failed ? '请检查 8765 服务与 SQLite 官方日行情 · 不生成仿真序列' : '仅使用 SQLite 官方日行情，不生成仿真序列', w / 2, h / 2 + 12);
          return;
        }

        const baseCum = cum[baseIdx];
        if (baseCum === null || !Number.isFinite(baseCum)) {
          if (legend) legend.innerHTML = '';
          ctx.textAlign = 'center'; ctx.fillStyle = palette.secondary; ctx.font = '600 11px Inter, sans-serif';
          ctx.fillText('基准日该口径数据缺失 · 请切换基准日', w / 2, h / 2);
          return;
        }

        const rel = cum.map(v => (v === null || !Number.isFinite(v)) ? null : v - baseCum);
        let latest = null;
        for (let i = rel.length - 1; i >= 0; i--) { if (rel[i] !== null) { latest = rel[i]; break; } }
        // 环比增加 = 相邻交易日相对基准累计净流之差（等价于当日官方 EOD 净流，亿元）
        const inc = new Array(days.length).fill(null);
        for (let i = baseIdx + 1; i < rel.length; i++) {
          const a = rel[i], b = rel[i - 1];
          if (a === null || b === null || !Number.isFinite(a) || !Number.isFinite(b)) continue;
          inc[i] = a - b;
        }
        let latestInc = null;
        for (let i = inc.length - 1; i >= 0; i--) { if (inc[i] !== null) { latestInc = inc[i]; break; } }
        if (legend) {
          const latestCol = latest === null ? palette.neutral : (latest >= 0 ? col.up : col.down);
          const latestTxt = latest === null ? '--' : `${latest >= 0 ? '+' : ''}${latest.toFixed(1)}`;
          const incTxt = latestInc === null ? '--' : `${latestInc >= 0 ? '+' : ''}${latestInc.toFixed(1)}`;
          legend.innerHTML = `<span class="inline-flex items-center gap-1 text-slate-300"><i class="inline-block w-2 h-2 rounded-[2px]" style="background:${latestCol}"></i>${label} 较基准累计 <b style="color:${latestCol}">${latestTxt}</b> 亿</span>`
            + `<span class="inline-flex items-center gap-1 text-slate-400"><i class="inline-block w-3" style="border-top:2px solid ${palette.baseline}"></i>环比增加 <b style="color:${palette.baseline}">${incTxt}</b> 亿 <span class="text-slate-500">(右轴)</span></span>`
            + `<span class="text-slate-500">基准 ${baseDate}</span>`;
        }

        const pad = { l: 50, r: 44, t: 12, b: 18 };
        const pw = w - pad.l - pad.r, ph = h - pad.t - pad.b;
        const m = days.length - baseIdx;
        let minV = 0, maxV = 0;
        for (let i = baseIdx; i < rel.length; i++) {
          const v = rel[i];
          if (v !== null && Number.isFinite(v)) { minV = Math.min(minV, v); maxV = Math.max(maxV, v); }
        }
        // 0 轴居中：正负对称刻度
        const absMax = Math.max(Math.abs(minV), Math.abs(maxV), 1e-6);
        const yTicks = window.QuantApp.ChartKit.niceTicks(-absMax, absMax, 4);
        const toY = window.QuantApp.ChartKit.drawYAxis(ctx, pad, w, h, yTicks, v => v.toFixed(1), palette.tick);
        const slot = pw / Math.max(1, m);
        const toX = i => pad.l + slot * (i + 0.5);
        window.QuantApp.ChartKit.drawXLabels(ctx, days.slice(baseIdx).map(dd => (dd || '').slice(5)), toX, pad, h, 6, palette.secondary);

        const zeroY = toY(0);
        const barW = Math.max(1, Math.min(26, slot * 0.62));
        for (let i = 0; i < m; i++) {
          const v = rel[baseIdx + i];
          if (v === null || !Number.isFinite(v) || Math.abs(v) < 1e-9) continue;
          const y = toY(v);
          const x = toX(i) - barW / 2;
          const top = Math.min(y, zeroY);
          const hgt = Math.max(1, Math.abs(y - zeroY));
          ctx.fillStyle = v >= 0 ? col.up : col.down;
          ctx.fillRect(x, top, barW, hgt);
        }
        // 0 轴重绘于柱体之上：上方净流入红 / 下方净流出绿
        ctx.strokeStyle = palette.zeroLine;
        ctx.lineWidth = 1;
        ctx.setLineDash([4, 3]);
        ctx.beginPath(); ctx.moveTo(pad.l, zeroY); ctx.lineTo(pad.l + pw, zeroY); ctx.stroke();
        ctx.setLineDash([]);

        // 环比增加（右轴）：左右轴均为 0 居中的对称刻度，零轴共用中央虚线
        const hasInc = inc.some(v => v !== null && Number.isFinite(v));
        if (hasInc) {
          let incMin = 0, incMax = 0;
          for (let i = baseIdx; i < inc.length; i++) {
            const v = inc[i];
            if (v !== null && Number.isFinite(v)) { incMin = Math.min(incMin, v); incMax = Math.max(incMax, v); }
          }
          const incAbsMax = Math.max(Math.abs(incMin), Math.abs(incMax), 1e-6);
          const incTicks = window.QuantApp.ChartKit.niceTicks(-incAbsMax, incAbsMax, 3);
          const toIncY = window.QuantApp.ChartKit.drawRightAxisLabels(ctx, pad, w, h, incTicks, v => `${v > 0 ? '+' : ''}${v.toFixed(1)}`, palette.baseline);
          const incPts = [];
          for (let i = baseIdx; i < inc.length; i++) {
            const v = inc[i];
            if (v === null || !Number.isFinite(v)) continue;
            incPts.push({ x: toX(i - baseIdx), y: toIncY(v) });
          }
          if (incPts.length > 1) {
            window.QuantApp.ChartKit.strokePath(ctx, incPts, palette.baseline, { width: 1.6, dot: false });
          }
          if (incPts.length) {
            const last = incPts[incPts.length - 1];
            ctx.fillStyle = palette.baseline; ctx.beginPath(); ctx.arc(last.x, last.y, 2.4, 0, Math.PI * 2); ctx.fill();
            ctx.strokeStyle = '#0A0D14'; ctx.lineWidth = 1; ctx.stroke();
          }
        }

        if (m <= 1) {
          ctx.textAlign = 'center'; ctx.fillStyle = palette.secondary; ctx.font = '600 10.5px Inter, sans-serif';
          ctx.fillText('基准日之后暂无交易日 · 请选择更早的基准日', w / 2, pad.t + ph / 2);
        }

        fState.netLayout = { days, cum, inc, baseIdx, baseDate, label, pad, pw, w, m, slot };
      }

      function renderRankTable() {
        const tbody = document.getElementById('flowRankTableBody');
        if (!tbody || !fState.data) return;
        // 6s 轮询重绘时保留滚动位置，避免盯盘被弹回顶部
        const scroller = tbody.closest('div.overflow-x-auto');
        const keepTop = scroller ? scroller.scrollTop : 0;
        let arr = getFilteredSymbols().slice();
        if (fState.rankTab === 'inflow') arr.sort((a, b) => b.netFlowYi - a.netFlowYi);
        else if (fState.rankTab === 'outflow') arr.sort((a, b) => a.netFlowYi - b.netFlowYi);
        else arr.sort((a, b) => b.dayDeltaOi - a.dayDeltaOi);

        tbody.innerHTML = arr.slice(0, 24).map(s => {
          const natCol = s.nature === '多增' ? 'text-rose-400' : (s.nature === '空增' ? 'text-[#4BC5F4]' : (s.nature === '持平' ? 'text-slate-500' : 'text-amber-300'));
          return `
            <tr data-sym="${s.symbol}" class="hover:bg-[#141C2E]/80 transition cursor-pointer" title="点击查看 ${s.symbol} 3D 隐波曲面">
              <td class="py-1.5 px-2 text-left"><b class="text-white">${s.symbol}</b> <span class="text-slate-400">${s.name}</span><span class="ml-1 px-1 py-[1px] rounded bg-[#38BDF8]/15 border border-[#38BDF8]/35 text-[9px] text-[#38BDF8] align-middle" title="价格与持仓按全部挂牌合约持仓加权">加权</span></td>
              <td class="py-1.5 px-1 text-slate-200">${s.price}</td>
              <td class="py-1.5 px-1 ${s.chgPct >= 0 ? 'text-rose-400' : 'text-emerald-400'}">${s.chgPct >= 0 ? '+' : ''}${s.chgPct.toFixed(2)}%</td>
              <td class="py-1.5 px-1 ${s.dayDeltaOi >= 0 ? 'text-amber-200' : 'text-slate-400'}">${s.dayDeltaOi >= 0 ? '+' : ''}${s.dayDeltaOi}</td>
              <td class="py-1.5 px-1 font-semibold ${s.netFlowYi >= 0 ? 'text-rose-400' : 'text-[#4BC5F4]'}">${s.netFlowYi >= 0 ? '+' : ''}${s.netFlowYi.toFixed(2)}</td>
              <td class="py-1.5 px-1 text-center ${natCol}">${s.nature}</td>
              <td class="py-1.5 px-1.5 text-center"><button type="button" data-jump="${s.symbol}" class="px-1.5 py-0.5 rounded bg-[#2563EB]/25 hover:bg-[#2563EB] text-[#60A5FA] hover:text-white text-[10px] cursor-pointer transition">3D↗</button></td>
            </tr>
          `;
        }).join('');
        if (scroller) scroller.scrollTop = keepTop;
        const simRank = document.getElementById('flowSimBadgeRank');
        if (simRank) simRank.classList.toggle('hidden', !isSimData());
      }

      function setActive(isFlow) {
        fState.activeModule = isFlow ? 'flow' : 'surface';
        if (isFlow) {
          fetchFlowData(false);
          if (!fState.pollTimer) fState.pollTimer = setInterval(() => { if (fState.activeModule === 'flow') fetchFlowData(false); }, 6000);
        }
      }

      // 榜单整行点击（事件委托一次绑定，轮询 innerHTML 重建后仍生效）
      function bindRankRowJump() {
        const tbody = document.getElementById('flowRankTableBody');
        if (!tbody) return;
        tbody.addEventListener('click', e => {
          const tr = e.target.closest('tr[data-sym]');
          if (tr && tr.dataset.sym) window.QuantApp.AppController.jumpToSurfaceSymbol(tr.dataset.sym);
        });
      }

      function init() {
        bindRankRowJump();
        // 任一偏好控件点击后通知宿主落盘（委托一次绑定，覆盖全部口径/筛选/调色控件）
        const flowView = document.getElementById('viewFlow');
        if (flowView) flowView.addEventListener('click', e => {
          const t = e.target.closest('#flowGranularityGroup button, #flowSessionGroup button, #flowMetricGroup button, #flowSortGroup button, #flowRankTabs button, #flowDailyModeTabs button, #flowDailyChartTabs button, #flowPaletteBtn, #flowApproxToggleBtn, #flowActiveSectorTag, #flowSectorBars button[data-sec]');
          if (t) setTimeout(notifyPrefsChanged, 0);
        });
        document.querySelectorAll('#flowGranularityGroup button').forEach(btn => {
          btn.addEventListener('click', () => {
            fState.granularity = parseInt(btn.dataset.gran, 10) || 5;
            document.querySelectorAll('#flowGranularityGroup button').forEach(b => {
              b.className = parseInt(b.dataset.gran, 10) === fState.granularity
                ? 'h-full px-1.5 rounded bg-[#3B82F6] text-white font-semibold cursor-pointer transition'
                : 'h-full px-1.5 rounded text-slate-400 hover:text-white cursor-pointer transition';
            });
            fetchFlowData(false);
          });
        });
        document.querySelectorAll('#flowSessionGroup button').forEach(btn => {
          btn.addEventListener('click', () => {
            fState.sessionMode = btn.dataset.session;
            document.querySelectorAll('#flowSessionGroup button').forEach(b => {
              b.className = b.dataset.session === fState.sessionMode
                ? 'h-full px-2 rounded bg-[#EA5AA8]/20 text-[#F472B6] border border-[#EA5AA8]/40 font-semibold cursor-pointer transition'
                : 'h-full px-2 rounded text-slate-400 hover:text-white cursor-pointer transition';
            });
            fetchFlowData(false);
          });
        });
        document.querySelectorAll('#flowMetricGroup button').forEach(btn => {
          btn.addEventListener('click', () => {
            fState.metric = btn.dataset.metric;
            document.querySelectorAll('#flowMetricGroup button').forEach(b => {
              b.className = b.dataset.metric === fState.metric
                ? 'h-full px-2 rounded bg-[#1D4ED8] text-white font-semibold cursor-pointer transition'
                : 'h-full px-2 rounded text-slate-400 hover:text-white cursor-pointer transition';
            });
            fetchFlowData(false);
          });
        });
        document.getElementById('flowApproxToggleBtn').addEventListener('click', e => {
          fState.includeApprox = !fState.includeApprox;
          if (fState.includeApprox) {
            e.target.textContent = '含回补估算';
            e.target.className = 'h-[32px] px-2 rounded-lg bg-amber-500/20 hover:bg-amber-500/30 border border-amber-500/45 text-[10.5px] font-semibold text-amber-300 cursor-pointer transition shrink-0 whitespace-nowrap';
          } else {
            e.target.textContent = '仅真实ΔOI';
            e.target.className = 'h-[32px] px-2 rounded-lg bg-emerald-500/15 hover:bg-emerald-500/25 border border-emerald-500/40 text-[10.5px] font-semibold text-emerald-300 cursor-pointer transition shrink-0 whitespace-nowrap';
          }
          fetchFlowData(false);
        });
        document.getElementById('flowPaletteBtn').addEventListener('click', e => {
          fState.palette = fState.palette === 'cn' ? 'silk' : 'cn';
          e.target.textContent = fState.palette === 'cn' ? '红流/蓝出' : '玫粉/冰蓝';
          renderHeatmap();
        });
        document.getElementById('flowSearchInput').addEventListener('input', e => {
          fState.search = e.target.value;
          renderAll();
        });
        document.getElementById('btnFlowRefresh').addEventListener('click', () => fetchFlowData(true));
        document.getElementById('flowActiveSectorTag').addEventListener('click', () => { fState.sectorFilter = 'ALL'; renderAll(); });
        document.querySelectorAll('#flowSortGroup button').forEach(btn => {
          btn.addEventListener('click', () => {
            fState.sortMode = btn.dataset.sort;
            document.querySelectorAll('#flowSortGroup button').forEach(b => {
              b.className = b.dataset.sort === fState.sortMode
                ? 'px-2 py-0.5 rounded bg-[#2563EB] text-white font-semibold cursor-pointer'
                : 'px-2 py-0.5 rounded text-slate-400 hover:text-white cursor-pointer';
            });
            renderHeatmap();
          });
        });
        document.querySelectorAll('#flowRankTabs button').forEach(btn => {
          btn.addEventListener('click', () => {
            fState.rankTab = btn.dataset.rtab;
            document.querySelectorAll('#flowRankTabs button').forEach(b => {
              b.className = b.dataset.rtab === fState.rankTab
                ? 'px-2 py-0.5 rounded bg-[#F43F5E]/25 text-[#FDA4AF] border border-[#F43F5E]/40 font-semibold cursor-pointer'
                : 'px-2 py-0.5 rounded text-slate-400 hover:text-white cursor-pointer';
            });
            renderRankTable();
          });
        });

        document.querySelectorAll('#flowDailyModeTabs button').forEach(btn => {
          btn.addEventListener('click', () => {
            fState.dailyMode = btn.dataset.dmode;
            document.querySelectorAll('#flowDailyModeTabs button').forEach(b => {
              b.className = b.dataset.dmode === fState.dailyMode
                ? 'px-1.5 py-0.5 rounded bg-[#2563EB] text-white font-semibold cursor-pointer'
                : 'px-1.5 py-0.5 rounded text-slate-400 hover:text-white cursor-pointer';
            });
            renderDailyTrend();
          });
        });

        document.querySelectorAll('#flowDailyChartTabs button').forEach(btn => {
          btn.addEventListener('click', () => {
            fState.dailyChart = btn.dataset.dchart;
            document.querySelectorAll('#flowDailyChartTabs button').forEach(b => {
              b.className = b.dataset.dchart === fState.dailyChart
                ? 'px-1.5 py-0.5 rounded bg-[#2563EB] text-white font-semibold cursor-pointer'
                : 'px-1.5 py-0.5 rounded text-slate-400 hover:text-white cursor-pointer';
            });
            if (!fState.eodHist) fetchEodHistory(true);
            renderDailyTrend();
          });
        });
        document.querySelectorAll('#flowDailyRangeTabs button').forEach(btn => {
          btn.addEventListener('click', () => applyDailyPreset(btn.dataset.drange));
        });
        const baseBtn = document.getElementById('flowDailyBaseBtn');
        const baseModal = document.getElementById('flowBaseCalModal');
        if (baseBtn) baseBtn.addEventListener('click', e => { e.stopPropagation(); openFlowBaseCal(); });
        const baseClose = document.getElementById('flowBaseCalClose');
        if (baseClose) baseClose.addEventListener('click', closeFlowBaseCal);
        if (baseModal) baseModal.addEventListener('click', e => { if (e.target === baseModal) closeFlowBaseCal(); });
        const basePrev = document.getElementById('flowBaseCalPrev');
        const baseNext = document.getElementById('flowBaseCalNext');
        if (basePrev) basePrev.addEventListener('click', () => baseCalStep(-1));
        if (baseNext) baseNext.addEventListener('click', () => baseCalStep(1));
        const baseYearSel = document.getElementById('flowBaseCalYear');
        if (baseYearSel) {
          baseYearSel.addEventListener('change', () => {
            const y = parseInt(baseYearSel.value, 10) || fState.baseCal.y;
            const months = baseCalMonthsOfYear(y);
            let m = fState.baseCal.m;
            if (!months.includes(m)) m = months.reduce((a, b) => Math.abs(b - m) < Math.abs(a - m) ? b : a, months[0] || m);
            fState.baseCal = { y, m };
            renderFlowBaseCal();
          });
        }
        const baseMonthSel = document.getElementById('flowBaseCalMonth');
        if (baseMonthSel) {
          baseMonthSel.addEventListener('change', () => {
            fState.baseCal = { y: fState.baseCal.y, m: parseInt(baseMonthSel.value, 10) || fState.baseCal.m };
            renderFlowBaseCal();
          });
        }
        const baseGrid = document.getElementById('flowBaseCalGrid');
        if (baseGrid) {
          baseGrid.addEventListener('click', e => {
            const cell = e.target.closest ? e.target.closest('.cal-d.ok') : null;
            if (cell) baseCalPick(cell.getAttribute('data-d'));
          });
        }
        document.querySelectorAll('#flowBaseCalQuick .chip').forEach(btn => {
          btn.addEventListener('click', () => applyFlowBaseQuick(btn.dataset.q));
        });
        document.addEventListener('keydown', e => {
          if (e.code !== 'Escape') return;
          const m = document.getElementById('flowBaseCalModal');
          if (m && m.classList.contains('show')) { e.preventDefault(); closeFlowBaseCal(); }
        });

        const dailyCanvas = document.getElementById('canvasFlowDaily');
        const dailyHudEl = document.getElementById('flowDailyHud');
        dailyCanvas.addEventListener('wheel', e => {
          if (fState.dailyChart !== 'deposit' || !fState.eodHist) return;
          e.preventDefault();
          const layout = fState.dailyLayout;
          if (!layout) return;
          const rect = dailyCanvas.getBoundingClientRect();
          const px = e.clientX - rect.left;
          const frac = Math.max(0, Math.min(1, (px - layout.pad.l) / Math.max(1, layout.w - layout.pad.l - layout.pad.r)));
          const factor = e.deltaY > 0 ? 1.16 : 0.86;
          const newSpan = Math.max(5, Math.min(layout.n, layout.span * factor));
          const anchor = layout.lo + frac * (layout.span - 1);
          let newLo = anchor - frac * (newSpan - 1);
          let newHi = newLo + newSpan - 1;
          if (newLo < 0) { newLo = 0; newHi = newSpan - 1; }
          if (newHi > layout.n - 1) { newHi = layout.n - 1; newLo = Math.max(0, newHi - newSpan + 1); }
          fState.dailyView = { lo: newLo, hi: newHi };
          syncDailyRangeTabs(null);
          renderDailyTrend();
        }, { passive: false });

        dailyCanvas.addEventListener('mousedown', e => {
          if (fState.dailyChart !== 'deposit' || !fState.eodHist || !fState.dailyLayout) return;
          const v = fState.dailyView || {};
          fState.dailyDrag = { x: e.clientX, lo: Number(v.lo) || 0, hi: Number(v.hi) || 0 };
          dailyCanvas.style.cursor = 'grabbing';
          e.preventDefault();
        });
        window.addEventListener('mousemove', e => {
          if (!fState.dailyDrag) return;
          const layout = fState.dailyLayout;
          if (!layout) { fState.dailyDrag = null; return; }
          const rect = dailyCanvas.getBoundingClientRect();
          const plotW = Math.max(1, layout.w - layout.pad.l - layout.pad.r);
          const span = fState.dailyDrag.hi - fState.dailyDrag.lo + 1;
          const shift = -((e.clientX - fState.dailyDrag.x) / plotW) * span;
          let lo = fState.dailyDrag.lo + shift;
          let hi = fState.dailyDrag.hi + shift;
          if (lo < 0) { hi -= lo; lo = 0; }
          if (hi > layout.n - 1) { lo -= (hi - (layout.n - 1)); hi = layout.n - 1; }
          fState.dailyView = { lo, hi };
          syncDailyRangeTabs(null);
          renderDailyTrend();
        });
        window.addEventListener('mouseup', () => {
          if (!fState.dailyDrag) return;
          fState.dailyDrag = null;
          dailyCanvas.style.cursor = 'crosshair';
        });
        dailyCanvas.addEventListener('dblclick', () => {
          if (fState.dailyChart === 'deposit') applyDailyPreset('60');
        });
        dailyCanvas.addEventListener('mousemove', e => {
          if (fState.dailyChart === 'deposit' && fState.eodHist) {
            if (fState.dailyDrag) { if (dailyHudEl) dailyHudEl.classList.add('hidden'); return; }
            const idx = dailyIndexFromEvent(e);
            if (idx === null) { if (dailyHudEl) dailyHudEl.classList.add('hidden'); return; }
            showDailyHud(e, idx);
            return;
          }
          if (fState.dailyChart === 'netflow' && fState.netLayout) showNetFlowHud(e);
          else if (dailyHudEl) dailyHudEl.classList.add('hidden');
        });
        dailyCanvas.addEventListener('mouseleave', () => {
          if (dailyHudEl) dailyHudEl.classList.add('hidden');
        });

        const canvas = document.getElementById('canvasFlowHeatmap');
        const hud = document.getElementById('flowHoverHud');
        canvas.addEventListener('mousemove', e => {
          if (!fState.cellLayout || !fState.rowHitMap.length) return;
          const rect = canvas.getBoundingClientRect();
          const mx = e.clientX - rect.left;
          const my = e.clientY - rect.top;
          const row = fState.rowHitMap.find(r => my >= r.y0 && my <= r.y1);
          if (!row) { hud.classList.add('hidden'); fState.lastHover = null; return; }
          const { leftW, colW, colCount, curIdx } = fState.cellLayout;
          if (mx < leftW || mx > leftW + colW * colCount) { hud.classList.add('hidden'); fState.lastHover = null; return; }
          const cIdx = Math.max(0, Math.min(colCount - 1, Math.floor((mx - leftW) / colW)));
          const cell = row.item.cells[cIdx];
          if (!cell || cIdx > curIdx) { hud.classList.add('hidden'); fState.lastHover = null; return; }

          fillFlowHud(row.item, cIdx);
          fState.lastHover = { item: row.item, cIdx };
          hud.style.left = `${Math.min(window.innerWidth - 252, e.clientX + 14)}px`;
          hud.style.top = `${Math.min(window.innerHeight - 155, e.clientY + 14)}px`;
          hud.classList.remove('hidden');
        });
        canvas.addEventListener('mouseleave', () => { hud.classList.add('hidden'); fState.lastHover = null; });
        // 整行可点跳 3D（原仅最右 36px 的 3D 小字可点，命中区域过小）
        canvas.addEventListener('click', e => {
          if (!fState.cellLayout) return;
          const rect = canvas.getBoundingClientRect();
          const my = e.clientY - rect.top;
          const row = fState.rowHitMap.find(r => my >= r.y0 && my <= r.y1);
          if (row) window.QuantApp.AppController.jumpToSurfaceSymbol(row.item.symbol);
        });
        window.QuantApp.onResizeDebounced(() => {
          if (fState.activeModule === 'flow' && fState.data) { renderHeatmap(); renderSectorTrend(); renderDailyTrend(); }
        });
      }

      function refreshTheme() {
        hatchPatternCanvas = null;
        if (!fState.data) return;
        renderHeatmap();
        renderSectorBars();
        renderSectorTrend();
        renderDailyTrend();
      }

      return { init, setActive, fetchFlowData, refreshTheme, getPrefs, setPrefs };
    })();
