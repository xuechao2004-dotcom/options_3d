'use strict';


    window.QuantApp = window.QuantApp || {};
    window.QuantApp.MacroModule = (() => {
      const mState = {
        active: false,
        vixWeightMode: 'weighted',
        sectorFilter: 'ALL',
        vixSearch: '',
        vixSort: 'vix',
        sentiment: null,
        vix: null,
        prevSub: null,        // 上一次真实情绪三因子快照（用于边际变化）
        factorHist: [],        // 兼容旧内存采样（仅作归档序列缺失时的兜底）
        lastSyncAt: null,
        dualPoints: [],
        hoverIdx: -1,
        onlyIntraday: true,    // 默认仅看盘中：隐藏盘后/异常点
        pollTimer: null,
        // ---- 右侧三胶囊 & 单品种两年历史 ----
        rightTab: 'sector',    // sector | vix | hist
        histScope: 'symbol',   // symbol | sector | market
        histSector: '贵金属',
        histSymbol: 'AU',
        histRange: '2Y',       // 3M | 6M | 1Y | 2Y
        histCache: {},         // symbol -> API payload
        histData: null,
        histSeries: [],
        histLoading: false,
        histLoadingKey: '',
        histError: '',
        histSeq: 0,
        histAbort: null,
        histHoverIdx: -1,
        histRangeStart: 0,
        histRangeEnd: 0,
        histViewStart: 0,
        histViewEnd: 0,
        histDrag: null,
        histSymSearch: '',
        histShowRaw: false
      };

      const HIST_RANGE_MONTHS = { '3M': 3, '6M': 6, '1Y': 12, '2Y': 24 };
      const HIST_LS_TAB = 'opt3d_macro_right_tab_v1';
      const HIST_LS_SCOPE = 'opt3d_macro_hist_scope_v1';
      const HIST_LS_SECTOR = 'opt3d_macro_hist_sector_v1';
      const HIST_LS_SYMBOL = 'opt3d_macro_hist_symbol_v1';
      // 区间 key 升级到 v2：忽略旧的 1Y 记忆，首次进入默认完整 2Y
      const HIST_LS_RANGE = 'opt3d_macro_hist_range_v2';
      const HIST_LS_RAW = 'opt3d_macro_hist_raw_v1';

      const $ = id => document.getElementById(id);

      // 有效交易会话顺序（夜盘→上午一→上午二→下午→可选盘后）
      const SESSION_ORDER = ['night', 'am1', 'am2', 'pm', 'off'];
      const SESSION_LABEL = { night: '夜盘', am1: '上午', am2: '上午', pm: '下午', off: '盘后', close: '收盘' };

      function clockMinutes(ts) {
        if (!ts || typeof ts !== 'string' || ts.length < 5) return NaN;
        const h = parseInt(ts.slice(0, 2), 10), m = parseInt(ts.slice(3, 5), 10);
        if (!Number.isFinite(h) || !Number.isFinite(m)) return NaN;
        return h * 60 + m;
      }

      function classifySessionTs(ts) {
        const t = clockMinutes(ts);
        if (!Number.isFinite(t)) return 'off';
        if (t >= 21 * 60 || t <= 2 * 60 + 30) return 'night';
        if (t >= 9 * 60 && t <= 10 * 60 + 15) return 'am1';
        if (t >= 10 * 60 + 30 && t <= 11 * 60 + 30) return 'am2';
        if (t >= 13 * 60 + 30 && t <= 15 * 60) return 'pm';
        return 'off';
      }

      function resolvePointSession(pt) {
        if (!pt) return 'off';
        let sess = pt.session;
        if (!['night', 'am1', 'am2', 'pm', 'off'].includes(sess)) sess = classifySessionTs(pt.ts);
        // 收盘定格点可能落在 15:01 / 02:31，归属最近的已收盘会话，避免被误判为盘后异常点
        if (sess === 'off' && (pt.kind === 'close' || pt.session === 'close')) {
          const t = clockMinutes(pt.ts);
          if (Number.isFinite(t)) {
            if (t > 2 * 60 + 30 && t < 9 * 60) return 'night';
            if (t > 15 * 60 && t < 21 * 60) return 'pm';
          }
        }
        return sess;
      }

      function offPseudoOffset(ts) {
        // 盘后点单独成段：按钟表时间单调排序，避免 20:5x 被 sessionOffset 映射为负值导致倒序
        const t = clockMinutes(ts);
        if (!Number.isFinite(t)) return 0;
        if (t >= 15 * 60) return 1020 + (t - 15 * 60);
        if (t > 2 * 60 + 30 && t < 9 * 60) return 330 + (t - (2 * 60 + 31));
        return t;
      }

      function normalizeSeries(arr, getter) {
        return (Array.isArray(arr) ? arr : []).map(pt => {
          if (!pt || !pt.ts) return null;
          const val = Number(getter(pt));
          if (!Number.isFinite(val)) return null;
          const sess = resolvePointSession(pt);
          const offRaw = window.QuantApp.ChartKit.sessionOffset(pt.ts);
          const off = sess === 'off'
            ? offPseudoOffset(pt.ts)
            : (Number.isFinite(offRaw) ? offRaw : offPseudoOffset(pt.ts));
          return { ...pt, off, session: sess, inSess: sess !== 'off', value: val };
        }).filter(Boolean).sort((a, b) => a.off - b.off);
      }

      function transitionLabel(prev, cur) {
        if (cur === 'off') return '盘后';
        if (prev === 'night') return '日盘';
        if (prev === 'am1' && cur === 'am2') return '10:15休';
        if (cur === 'pm') return '午休';
        return '休盘';
      }

      function roundRectPath(c, x, y, ww, hh, r) {
        const rr = Math.min(r, ww / 2, hh / 2);
        c.beginPath();
        c.moveTo(x + rr, y);
        c.lineTo(x + ww - rr, y);
        c.quadraticCurveTo(x + ww, y, x + ww, y + rr);
        c.lineTo(x + ww, y + hh - rr);
        c.quadraticCurveTo(x + ww, y + hh, x + ww - rr, y + hh);
        c.lineTo(x + rr, y + hh);
        c.quadraticCurveTo(x, y + hh, x, y + hh - rr);
        c.lineTo(x, y + rr);
        c.quadraticCurveTo(x, y, x + rr, y);
        c.closePath();
      }

      function snapSub(s) {
        if (!s || !s.subScores) return null;
        return {
          ts: s.timestamp || '',
          score: Number(s.score),
          price: Number(s.subScores.priceMomentum),
          behav: Number(s.subScores.capitalBehavior),
          breadth: Number(s.subScores.marketBreadth)
        };
      }

      async function fetchAll(manual = false) {
        const cfg = window.QuantApp.AppController.getConfig();
        const optBase = window.QuantApp.DataEngine.isSameOrigin8765() ? '' : (cfg.optBase || 'http://127.0.0.1:8765').replace(/\/+$/, '');
        const flowBase = (cfg.flowBase || 'http://127.0.0.1:8766').replace(/\/+$/, '');

        const fetchJson = async (url, ms) => {
          const ctrl = new AbortController();
          const tid = setTimeout(() => ctrl.abort(), ms);
          try {
            const r = await fetch(url, { cache: 'no-store', signal: ctrl.signal });
            return r.ok ? await r.json() : null;
          } catch { return null; } finally { clearTimeout(tid); }
        };

        const [sentRes, vixRes] = await Promise.all([
          fetchJson(`${flowBase}/api/sentiment`, 12000),
          fetchJson(`${optBase}/api/vix`, 12000)
        ]);

        const liveSent = !!(sentRes && sentRes.ready);
        const liveVix = !!(vixRes && vixRes.ready);
        // 边际变化：优先使用后端持久化序列的最后两个有效点，页面刷新后仍可对比
        if (liveSent) {
          const series = Array.isArray(sentRes.intradaySeries) ? sentRes.intradaySeries : [];
          const last = series[series.length - 1];
          const prev = series[series.length - 2];
          const subOf = q => {
            if (!q || !q.subScores) return null;
            const price = q.subScores.priceMomentum;
            const behav = q.subScores.capitalBehavior;
            const breadth = q.subScores.marketBreadth;
            if (price == null || behav == null || breadth == null) return null;
            return {
              ts: q.ts || '',
              score: Number(q.sentiment != null ? q.sentiment : q.score),
              price: Number(price),
              behav: Number(behav),
              breadth: Number(breadth)
            };
          };
          const prevSub = prev ? subOf(prev) : null;
          if (last && subOf(last) && prevSub) {
            mState.prevSub = prevSub;
          } else {
            const old = snapSub(mState.sentiment);
            const cur = snapSub(sentRes);
            if (cur && (!old || old.ts !== cur.ts)) {
              if (old) mState.prevSub = old;
              mState.factorHist.push({ t: Date.now(), ...cur });
              if (mState.factorHist.length > 120) mState.factorHist = mState.factorHist.slice(-120);
            }
          }
        }
        // 诚实口径：断线保留上次真实快照，绝不回填仿真情绪/VIX（含伪造分时曲线）
        mState.sentiment = liveSent ? sentRes : (mState.sentiment || null);
        mState.vix = liveVix ? vixRes : (mState.vix || null);
        mState.lastSyncAt = new Date();
        const liveCount = [liveSent, liveVix].filter(Boolean).length;

        const bothReady = liveSent && liveVix;
        const fallback = !!((sentRes && sentRes.fallback) || (vixRes && vixRes.fallback));
        const afterHours = !!(sentRes && sentRes.isTrading === false);
        const hasLast = !!(mState.sentiment || mState.vix);
        const dot = $('macroStatusDot'), txt = $('macroStatusText'), prog = $('macroVixScanProg'), navDot = $('navMacroDot');
        if (dot && txt) {
          dot.className = bothReady ? 'w-2 h-2 rounded-full bg-emerald-400 dot-emerald shrink-0' : 'w-2 h-2 rounded-full bg-amber-400 dot-amber shrink-0';
          txt.className = bothReady ? 'font-semibold text-emerald-400 truncate' : 'font-semibold text-amber-300 truncate';
          const clock = mState.lastSyncAt ? mState.lastSyncAt.toTimeString().slice(0, 8) : '--:--:--';
          const snapDate = (sentRes && (sentRes.snapshotDate || sentRes.seriesDate)) || (vixRes && (vixRes.snapshotDate || vixRes.seriesDate)) || '';
          let msg;
          if (bothReady && !fallback && !afterHours) {
            msg = `8766情绪 × 8765VIX 在线 · 同步 ${clock}`;
          } else if (bothReady) {
            msg = `${afterHours ? '盘后' : '非实时'}归档快照${snapDate ? ' · ' + snapDate : ''} · 刷新 ${clock}`;
          } else if (hasLast) {
            const down = [];
            if (!liveSent) down.push('8766情绪');
            if (!liveVix) down.push('8765VIX');
            msg = `${down.join('+')} 断线 · 保留上次真实快照 (${clock})`;
          } else {
            msg = `服务未启 · 等待真实数据 (${clock})`;
          }
          txt.textContent = msg;
          txt.title = msg;
        }
        if (navDot) navDot.className = bothReady && !fallback ? 'w-1.5 h-1.5 rounded-full bg-emerald-400' : 'w-1.5 h-1.5 rounded-full bg-[#A78BFA]';
        if (prog && mState.vix && mState.vix.scanner) {
          const sc = mState.vix.scanner;
          prog.textContent = sc.scanning ? `扫 ${sc.progressDone}/${sc.progressTotal}` : (mState.vix.coverage || '--/--');
        }

        const mini = $('navMacroMini');
        if (mini && mState.sentiment && mState.vix) {
          const vShow = mState.vix.cvix != null ? Number(mState.vix.cvix).toFixed(1) : '--';
          const sShow = mState.sentiment.score != null ? Number(mState.sentiment.score).toFixed(0) : '--';
          mini.textContent = `${sShow}/${vShow}`;
        }

        if (mState.active) requestAnimationFrame(() => renderAll());
        return liveCount > 0;
      }

      function setTxt(id, val) { const el = $(id); if (el) el.textContent = val; }

      function renderQuadList(elId, items, toneCls) {
        const el = $(elId);
        if (!el) return;
        if (!items || !items.length) {
          el.innerHTML = '<span class="text-slate-500">暂无显著品种</span>';
          return;
        }
        el.innerHTML = items.map(x => `
          <button type="button" data-jumpsym="${x.symbol}" class="px-1.5 py-0.5 rounded bg-[#0A0D14] hover:bg-[#172540] border border-[#1E273B] cursor-pointer transition flex items-center gap-1">
            <b class="text-white">${x.symbol}</b>
            <span class="text-slate-400">${(x.name || '').slice(0, 3)}</span>
            <span class="${toneCls}">${x.chgPct >= 0 ? '+' : ''}${Number(x.chgPct).toFixed(1)}%</span>
          </button>
        `).join('');
        el.querySelectorAll('button[data-jumpsym]').forEach(btn => {
          btn.addEventListener('click', () => window.QuantApp.AppController.jumpToSurfaceSymbol(btn.dataset.jumpsym));
        });
      }

      function renderDualChart(hoverIdx = -1) {
        const canvas = $('canvasMacroDualTrend');
        if (!canvas) return;
        const rect = canvas.getBoundingClientRect();
        if (rect.width < 20 || rect.height < 20) return;
        const p = window.QuantApp.getThemePalette();
        const isLight = document.documentElement.dataset.theme === 'light';
        const w = rect.width, h = rect.height;
        const dpr = Math.min(window.devicePixelRatio || 1, 2);
        canvas.width = Math.round(w * dpr); canvas.height = Math.round(h * dpr);
        const ctx = canvas.getContext('2d');
        ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
        ctx.clearRect(0, 0, w, h);

        const metaEl = $('macroDualMeta');
        const toggleEl = $('macroDualOnlyIntraday');
        if (toggleEl) {
          toggleEl.dataset.active = mState.onlyIntraday ? '1' : '0';
          toggleEl.className = mState.onlyIntraday
            ? 'shrink-0 px-1.5 py-0.5 rounded border border-[#3B82F6]/60 bg-[#2563EB]/20 text-[#60A5FA] cursor-pointer transition'
            : 'shrink-0 px-1.5 py-0.5 rounded border border-[#24324B] bg-[#0A0D14] text-slate-400 hover:text-white cursor-pointer transition';
        }
        const legendS = $('macroDualLegendSent');
        const legendV = $('macroDualLegendVix');
        if (legendS) legendS.style.background = p.cyan;
        if (legendV) legendV.style.background = p.rose;

        const s = mState.sentiment || {};
        const v = mState.vix || {};
        const vKey = mState.vixWeightMode === 'equal' ? 'equalVix' : 'cvix';
        const sAll = normalizeSeries(s.intradaySeries, x => (x.sentiment != null ? x.sentiment : x.score));
        const vAll = normalizeSeries(v.intradaySeries, x => {
          if (vKey === 'equalVix') return (x.equalVix != null ? x.equalVix : x.cvix);
          return (x.cvix != null ? x.cvix : x.equalVix);
        });
        const isClosePt = x => (x.kind === 'close' || x.session === 'close');
        const keep = x => mState.onlyIntraday ? (x.inSess || isClosePt(x)) : true;

        // 数据完整性守卫：两侧归档日期不一致时，只绘制当前/较新交易日，绝不把不同交易日曲线混在一张图
        const sDay = String(s.seriesDate || '').slice(0, 10);
        const vDay = String(v.seriesDate || '').slice(0, 10);
        let sChart = sAll, vChart = vAll, dayConflict = '';
        if (sDay && vDay && sDay !== vDay) {
          let prefer = sDay >= vDay ? sDay : vDay;
          if (!s.fallback && v.fallback) prefer = sDay;
          else if (s.fallback && !v.fallback) prefer = vDay;
          if (prefer === sDay) { vChart = []; dayConflict = `VIX 回退 ${vDay}`; }
          else { sChart = []; dayConflict = `情绪 回退 ${sDay}`; }
        }
        const sPts = sChart.filter(keep);
        const vPts = vChart.filter(keep);

        const sInN = sChart.filter(x => x.inSess).length;
        const vInN = vChart.filter(x => x.inSess).length;
        const hiddenN = (sChart.length - sChart.filter(x => x.inSess || isClosePt(x)).length)
          + (vChart.length - vChart.filter(x => x.inSess || isClosePt(x)).length);

        if (!sPts.length && !vPts.length) {
          ctx.textAlign = 'center'; ctx.fillStyle = p.secondary; ctx.font = '600 12px Inter, sans-serif';
          ctx.fillText('暂无有效盘中采样', w / 2, h / 2 - 6);
          ctx.fillStyle = p.tick; ctx.font = '10px Inter, sans-serif';
          ctx.fillText('等待 8766 情绪 / 8765 VIX 返回真实数据，不生成仿真曲线', w / 2, h / 2 + 12);
          mState.dualPoints = [];
          if (metaEl) {
            metaEl.textContent = hiddenN > 0
              ? `采样 情绪 0 点 / VIX 0 点 · 已隐藏盘后 ${hiddenN} 点（关闭「仅看盘中」可查看）`
              : '采样 情绪 0 点 / VIX 0 点 · 等待后端真实采样';
            metaEl.title = metaEl.textContent;
          }
          return;
        }

        const pad = { l: 46, r: 62, t: 22, b: 24 };
        const pw = w - pad.l - pad.r, ph = h - pad.t - pad.b;
        if (pw <= 10 || ph <= 10) return;
        const baseY = pad.t + ph;

        // 1) 离散交易轴：仅保留存在数据的会话，会话内部按真实分钟比例展开，休盘段直接剔除
        const present = SESSION_ORDER.filter(k => sPts.some(x => x.session === k) || vPts.some(x => x.session === k));
        const geom = {};
        present.forEach(k => {
          const arr = [...sPts, ...vPts].filter(x => x.session === k);
          let lo = Math.min(...arr.map(x => x.off));
          let hi = Math.max(...arr.map(x => x.off));
          if (hi - lo <= 1) { lo -= 7; hi = lo + 14; }
          geom[k] = { key: k, label: SESSION_LABEL[k], t0: lo, t1: hi, x0: 0, x1: 0 };
        });
        const gapPx = present.length > 1 ? 9 : 0;
        const usable = Math.max(20, pw - gapPx * (present.length - 1));
        const durs = present.map(k => Math.max(15, geom[k].t1 - geom[k].t0));
        const sumD = durs.reduce((a, b) => a + b, 0) || 1;
        let cursor = pad.l;
        present.forEach((k, i) => {
          const g = geom[k];
          g.x0 = cursor;
          g.x1 = cursor + usable * durs[i] / sumD;
          cursor = g.x1 + gapPx;
        });
        const xOf = pt => {
          const g = geom[pt.session];
          if (!g) return pad.l;
          const span = Math.max(1, g.t1 - g.t0);
          return g.x0 + ((pt.off - g.t0) / span) * Math.max(0, g.x1 - g.x0);
        };
        sPts.forEach(pt => { pt.x = xOf(pt); });
        vPts.forEach(pt => { pt.x = xOf(pt); });

        // 2) 左轴固定 0-100；20/80 淡色参考虚线
        const sy = window.QuantApp.ChartKit.drawYAxis(ctx, pad, w, h, [0, 20, 40, 60, 80, 100], val => String(val), p.cyan);
        ctx.save();
        ctx.strokeStyle = p.cyan; ctx.globalAlpha = 0.50; ctx.lineWidth = 1; ctx.setLineDash([4, 4]);
        [20, 80].forEach(val => {
          const y = sy(val);
          ctx.beginPath(); ctx.moveTo(pad.l, y); ctx.lineTo(w - pad.r, y); ctx.stroke();
        });
        ctx.restore();

        // 3) 右轴按当日 [min-0.5, max+0.5] 自适应
        let vLo, vHi;
        if (vPts.length) {
          const vals = vPts.map(x => x.value);
          vLo = Math.min(...vals) - 0.5;
          vHi = Math.max(...vals) + 0.5;
          if (!(vHi > vLo)) vHi = vLo + 1;
        } else {
          const lastV = (v.cvix != null ? Number(v.cvix) : 20);
          vLo = lastV - 1; vHi = lastV + 1;
        }
        const vTicks = [0, 0.25, 0.5, 0.75, 1].map(f => vLo + (vHi - vLo) * f);
        const vy = window.QuantApp.ChartKit.drawRightAxisLabels(ctx, pad, w, h, vTicks, val => Number(val).toFixed(1), p.rose);

        // 4) 逐会话分段：跨会话绝不连线；同会话内超出采样间隔才断线
        const buildSegments = (pts, maxGap) => {
          const bySess = {};
          pts.forEach(pt => { (bySess[pt.session] = bySess[pt.session] || []).push(pt); });
          const segs = [];
          Object.keys(bySess).forEach(k => {
            const arr = bySess[k].sort((a, b) => a.off - b.off);
            let cur = [];
            arr.forEach((pt, i) => {
              const prev = arr[i - 1];
              if (prev && (pt.off - prev.off) > maxGap) {
                if (cur.length) segs.push(cur);
                cur = [pt];
              } else {
                cur.push(pt);
              }
            });
            if (cur.length) segs.push(cur);
          });
          return segs;
        };
        const sSegs = buildSegments(sPts, 15);
        const vSegs = buildSegments(vPts, 35);
        const sAreaTop = isLight ? 'rgba(3,105,161,0.13)' : 'rgba(75,197,244,0.16)';
        const sAreaBottom = isLight ? 'rgba(3,105,161,0)' : 'rgba(75,197,244,0)';
        sSegs.forEach(seg => {
          if (seg.length > 1) window.QuantApp.ChartKit.fillArea(ctx, seg.map(q => ({ x: q.x, y: sy(q.value) })), baseY, sAreaTop, sAreaBottom);
        });
        sSegs.forEach(seg => {
          if (seg.length > 1) window.QuantApp.ChartKit.strokePath(ctx, seg.map(q => ({ x: q.x, y: sy(q.value) })), p.cyan, { width: 2.1, dot: false });
          else if (seg.length === 1) {
            ctx.fillStyle = p.cyan;
            ctx.beginPath(); ctx.arc(seg[0].x, sy(seg[0].value), 2.4, 0, Math.PI * 2); ctx.fill();
          }
        });
        vSegs.forEach(seg => {
          if (seg.length > 1) window.QuantApp.ChartKit.strokePath(ctx, seg.map(q => ({ x: q.x, y: vy(q.value) })), p.rose, { width: 2.1, dot: false });
          else if (seg.length === 1) {
            ctx.fillStyle = p.rose;
            ctx.beginPath(); ctx.arc(seg[0].x, vy(seg[0].value), 2.4, 0, Math.PI * 2); ctx.fill();
          }
        });

        // 5) 最新点右侧留白标注当前值，避免与折线重叠
        const drawLatestLabel = (pts, yOf, color, fmt, dy) => {
          const arr = pts.slice().sort((a, b) => a.x - b.x);
          const last = arr[arr.length - 1];
          if (!last) return;
          const x = last.x, y = yOf(last.value);
          ctx.save();
          ctx.fillStyle = color;
          ctx.beginPath(); ctx.arc(x, y, 3.8, 0, Math.PI * 2); ctx.fill();
          ctx.strokeStyle = isLight ? '#FFFFFF' : '#0A0D14'; ctx.lineWidth = 1.3; ctx.stroke();
          ctx.font = '600 10px "JetBrains Mono", monospace';
          const txt = fmt(last.value);
          const tw = ctx.measureText(txt).width;
          // 标签只允许落在绘图区内，禁止侵入右侧 Y 轴标签栏（否则会遮盖轴刻度，如 45.5 盖住 36.6）
          const rightBound = w - pad.r - 4;
          let tx = x + 7;
          if (tx + tw > rightBound) tx = x - 7 - tw;
          tx = Math.max(pad.l + 2, Math.min(tx, rightBound - tw));
          const ty = Math.max(pad.t + 12, Math.min(baseY, y + dy));
          ctx.fillStyle = isLight ? 'rgba(255,255,255,0.88)' : 'rgba(8,11,18,0.80)';
          roundRectPath(ctx, tx - 3, ty - 10, tw + 6, 13, 3);
          ctx.fill();
          ctx.fillStyle = color; ctx.textAlign = 'left';
          ctx.fillText(txt, tx, ty);
          ctx.restore();
        };
        drawLatestLabel(sPts, sy, p.cyan, val => Number(val).toFixed(1), -4);
        drawLatestLabel(vPts, vy, p.rose, val => Number(val).toFixed(2) + '%', 13);

        // 6) 会话切换分隔：极细竖虚线 + 顶部小标签
        if (geom.night) {
          ctx.save();
          ctx.fillStyle = p.futureTick || p.tick; ctx.globalAlpha = 0.75;
          ctx.font = '8.5px "JetBrains Mono", monospace'; ctx.textAlign = 'left';
          ctx.fillText('夜盘', geom.night.x0 + 2, pad.t - 5);
          ctx.restore();
        }
        for (let i = 1; i < present.length; i++) {
          const prev = geom[present[i - 1]], cur = geom[present[i]];
          const x = (prev.x1 + cur.x0) / 2;
          ctx.save();
          ctx.strokeStyle = p.futureTick || p.grid; ctx.globalAlpha = 0.55;
          ctx.lineWidth = 1; ctx.setLineDash([2, 5]);
          ctx.beginPath(); ctx.moveTo(x, pad.t); ctx.lineTo(x, baseY); ctx.stroke();
          ctx.setLineDash([]);
          ctx.fillStyle = p.tick; ctx.font = '8.5px "JetBrains Mono", monospace'; ctx.textAlign = 'center';
          ctx.fillText(transitionLabel(prev.key, cur.key), x, pad.t - 5);
          ctx.restore();
        }

        // 7) X 轴：首尾 + 会话端点 + 均匀抽稀，保证不重叠
        const allSorted = [...sPts, ...vPts].sort((a, b) => a.x - b.x);
        const candidates = [];
        present.forEach(k => {
          const arr = allSorted.filter(pt => pt.session === k);
          if (arr.length) { candidates.push(arr[0], arr[arr.length - 1]); }
        });
        const sampleStep = Math.max(1, Math.floor(allSorted.length / 8));
        for (let i = 0; i < allSorted.length; i += sampleStep) candidates.push(allSorted[i]);
        if (allSorted.length) candidates.push(allSorted[allSorted.length - 1]);
        const picked = [];
        candidates.sort((a, b) => a.x - b.x).forEach(pt => {
          if (pt.x < pad.l - 1 || pt.x > w - pad.r + 1) return;
          if (picked.length && pt.x - picked[picked.length - 1].x < 52) return;
          picked.push(pt);
        });
        ctx.fillStyle = p.tick; ctx.textAlign = 'center'; ctx.font = '9px "JetBrains Mono", monospace';
        picked.forEach(pt => ctx.fillText(pt.ts, Math.min(w - pad.r, Math.max(pad.l, pt.x)), h - 6));

        // 8) 对齐双序列：同一时间戳合并；缺失一侧用最近已知值并保留真实采样时间
        const byTs = new Map();
        sPts.forEach(pt => {
          const u = byTs.get(pt.ts) || { ts: pt.ts, x: pt.x };
          u.x = pt.x; u.session = pt.session;
          u.score = pt.value; u.scoreTs = pt.ts; u.weightedChgPct = pt.weightedChgPct; u.regime = pt.regime;
          byTs.set(pt.ts, u);
        });
        vPts.forEach(pt => {
          const u = byTs.get(pt.ts) || { ts: pt.ts, x: pt.x };
          u.x = pt.x; u.session = u.session || pt.session;
          u.vix = pt.value; u.vixTs = pt.ts;
          byTs.set(pt.ts, u);
        });
        const union = [...byTs.values()].sort((a, b) => a.x - b.x);
        let asS = null, asV = null;
        union.forEach(u => {
          if (typeof u.score === 'number') asS = { value: u.score, ts: u.scoreTs, weightedChgPct: u.weightedChgPct, regime: u.regime };
          if (typeof u.vix === 'number') asV = { value: u.vix, ts: u.vixTs };
          u.asOfScore = asS;
          u.asOfVix = asV;
        });
        mState.dualPoints = union;

        // 9) 十字准星：竖线 + 两条横线 + 两条曲线最近点高亮
        if (hoverIdx >= 0 && hoverIdx < union.length) {
          const hover = union[hoverIdx];
          const nearest = arr => {
            let best = null, bd = Infinity;
            arr.forEach(pt => { const d = Math.abs(pt.x - hover.x); if (d < bd) { bd = d; best = pt; } });
            return best;
          };
          const sN = nearest(sPts), vN = nearest(vPts);
          ctx.save();
          ctx.lineWidth = 1; ctx.setLineDash([3, 3]);
          ctx.strokeStyle = p.secondary; ctx.globalAlpha = 0.55;
          ctx.beginPath(); ctx.moveTo(hover.x, pad.t); ctx.lineTo(hover.x, baseY); ctx.stroke();
          if (sN) {
            ctx.strokeStyle = p.cyan; ctx.globalAlpha = 0.38;
            const y = sy(sN.value);
            ctx.beginPath(); ctx.moveTo(pad.l, y); ctx.lineTo(hover.x, y); ctx.stroke();
          }
          if (vN) {
            ctx.strokeStyle = p.rose; ctx.globalAlpha = 0.38;
            const y = vy(vN.value);
            ctx.beginPath(); ctx.moveTo(hover.x, y); ctx.lineTo(w - pad.r, y); ctx.stroke();
          }
          ctx.setLineDash([]); ctx.globalAlpha = 1;
          [sN && { pt: sN, y: sy(sN.value), color: p.cyan }, vN && { pt: vN, y: vy(vN.value), color: p.rose }]
            .filter(Boolean).forEach(item => {
              ctx.fillStyle = item.color;
              ctx.beginPath(); ctx.arc(item.pt.x, item.y, 4.2, 0, Math.PI * 2); ctx.fill();
              ctx.strokeStyle = isLight ? '#FFFFFF' : '#0A0D14'; ctx.lineWidth = 1.4; ctx.stroke();
            });
          ctx.restore();
        }

        // 10) 统计全部收纳到底部 footer，图表内部不再绘制任何口径文本
        if (metaEl) {
          const sInt = Math.max(1, Math.round((s.sampleIntervalSec || 120) / 60));
          const vInt = Math.max(1, Math.round(((v.scanner && v.scanner.intervalSec) || 600) / 60));
          const fbDates = [];
          if (s.fallback) fbDates.push(s.snapshotDate || s.seriesDate);
          if (v.fallback) fbDates.push(v.snapshotDate || v.seriesDate);
          const fallbackDate = [...new Set(fbDates.filter(Boolean))].join(' / ');
          const parts = [
            `采样 情绪 ${sInN} 点 / VIX ${vInN} 点`,
            `间隔 ${sInt}m / ${vInt}m`,
            fallbackDate ? `最近有效快照 ${fallbackDate}` : `快照 ${s.timestamp || v.timestamp || '--'}`,
            dayConflict,
            mState.onlyIntraday && hiddenN > 0 ? `已隐藏盘后 ${hiddenN} 点` : ''
          ].filter(Boolean);
          metaEl.textContent = parts.join(' · ');
          metaEl.title = parts.join(' · ');
        }
      }

      function renderVixRankTable() {
        const tbody = $('macroVixRankBody');
        const v = mState.vix;
        if (!tbody || !v) return;
        const q = mState.vixSearch.trim().toUpperCase();
        let list = (v.components || []).filter(c => {
          if (mState.sectorFilter !== 'ALL' && c.sector !== mState.sectorFilter) return false;
          if (q && !String(c.symbol).toUpperCase().includes(q) && !String(c.name || '').includes(q)) return false;
          return true;
        });
        if (mState.vixSort === 'delta') list.sort((a, b) => (b.deltaVix || 0) - (a.deltaVix || 0));
        else if (mState.vixSort === 'weight') list.sort((a, b) => (b.weightPct || 0) - (a.weightPct || 0));
        else list.sort((a, b) => (b.vix || 0) - (a.vix || 0));

        tbody.innerHTML = list.slice(0, 40).map(c => `
          <tr class="hover:bg-[#141C2E]/80 transition cursor-pointer" data-mhsym="${c.symbol}" title="点击查看 ${c.symbol} 两年历史">
            <td class="py-1 px-2 text-left"><b class="text-white">${c.symbol}</b> <span class="text-slate-400">${(c.name || '').slice(0, 4)}</span></td>
            <td class="py-1 px-1 font-bold text-[#EA5AA8]">${Number(c.vix || 0).toFixed(2)}</td>
            <td class="py-1 px-1 ${(c.deltaVix || 0) >= 0 ? 'text-rose-400' : 'text-[#4BC5F4]'}">${(c.deltaVix || 0) >= 0 ? '+' : ''}${Number(c.deltaVix || 0).toFixed(2)}</td>
            <td class="py-1 px-1 text-slate-300">${c.weightPct != null ? Number(c.weightPct).toFixed(1) + '%' : '--'}</td>
            <td class="py-1 px-1 text-[9.5px] text-slate-400">${String(c.method || '').replace('cboe_', '')}</td>
            <td class="py-1 px-1 text-center whitespace-nowrap">
              <button type="button" data-jumpvix="${c.symbol}" title="在 3D 曲面打开 ${c.symbol}" class="px-1 py-0.5 rounded bg-[#2563EB]/25 hover:bg-[#2563EB] text-[#60A5FA] hover:text-white text-[9.5px] cursor-pointer transition">3D↗</button>
              <button type="button" data-histsym="${c.symbol}" title="查看 ${c.symbol} 两年历史" class="ml-0.5 px-1 py-0.5 rounded bg-[#EA5AA8]/20 hover:bg-[#EA5AA8] text-[#F472B6] hover:text-white text-[9.5px] cursor-pointer transition">史</button>
            </td>
          </tr>
        `).join('') || '<tr><td colspan="6" class="py-4 text-center text-slate-500">无匹配品种</td></tr>';

        tbody.querySelectorAll('button[data-jumpvix]').forEach(btn => {
          btn.addEventListener('click', ev => {
            ev.stopPropagation();
            window.QuantApp.AppController.jumpToSurfaceSymbol(btn.dataset.jumpvix);
          });
        });
        tbody.querySelectorAll('button[data-histsym]').forEach(btn => {
          btn.addEventListener('click', ev => {
            ev.stopPropagation();
            selectHistSymbol(btn.dataset.histsym);
            setRightTab('hist');
          });
        });
        tbody.querySelectorAll('tr[data-mhsym]').forEach(tr => {
          tr.addEventListener('click', () => {
            selectHistSymbol(tr.dataset.mhsym);
            setRightTab('hist');
          });
        });

        // 底部进度/覆盖说明：避免扫描未满时表格下方出现无意义留白
        const foot = $('macroVixRankFoot');
        const prog = $('macroVixRankProg');
        const shown = Math.min(list.length, 40);
        if (foot) foot.textContent = list.length
          ? `展示 ${shown} / 匹配 ${list.length} · 覆盖 ${v.coverage || '--/--'}`
          : '无匹配品种';
        if (prog) {
          const sc = v.scanner || {};
          prog.textContent = sc.scanning
            ? `扫描中 ${sc.progressDone || 0}/${sc.progressTotal || 63}`
            : `${(v.components || []).length}/63`;
        }
      }

      /* ==================== 右侧三胶囊：板块 / 单品种 VIX 榜 / 单品种历史 ==================== */
      const HIST_SECTORS = ['贵金属', '有色金属', '黑色系', '能源化工', '油脂油料', '农副软商', '新能源/建材'];

      function histCurrentKey() {
        if (mState.histScope === 'market') return 'ALL';
        if (mState.histScope === 'sector') return mState.histSector;
        return mState.histSymbol;
      }

      function histCacheKey(scope, key) { return `${scope}:${key}`; }

      function histDataMatches(payload, scope, key) {
        if (!payload) return false;
        const pScope = payload.scope || 'symbol';
        if (pScope !== scope) return false;
        if (scope === 'market') return true;
        if (scope === 'sector') return String(payload.sector || payload.key || '') === String(key);
        return String(payload.symbol || '').toUpperCase() === String(key).toUpperCase();
      }

      function histCatalog() {
        try {
          const list = (window.QuantApp.SymbolCatalog.listAll() || []).slice();
          return list.sort((a, b) => {
            const ia = HIST_SECTORS.indexOf(a.sector), ib = HIST_SECTORS.indexOf(b.sector);
            if (ia !== ib) return ia - ib;
            return String(a.code).localeCompare(String(b.code));
          });
        } catch { return []; }
      }

      function histSymbolMeta(code) {
        const list = histCatalog();
        return list.find(x => x.code === code) || null;
      }

      function histApiBase() {
        const cfg = window.QuantApp.AppController.getConfig();
        return window.QuantApp.DataEngine.isSameOrigin8765() ? '' : (cfg.optBase || 'http://127.0.0.1:8765').replace(/\/+$/, '');
      }

      function histClamp(v, lo, hi) { return Math.max(lo, Math.min(hi, v)); }

      function isoShiftMonths(iso, delta) {
        const [y, m, d] = String(iso || '').split('-').map(Number);
        if (!y || !m || !d) return iso;
        const dt = new Date(Date.UTC(y, m - 1 + delta, d));
        return dt.toISOString().slice(0, 10);
      }

      function histRegime(score) {
        if (score == null || !Number.isFinite(Number(score))) return '--';
        const s = Number(score);
        if (s >= 80) return '极度亢奋';
        if (s >= 62) return '偏多进攻';
        if (s >= 38) return '震荡分歧';
        if (s >= 20) return '偏空防守';
        return '极度恐慌';
      }

      function histPercentile(arr, value) {
        const vals = (arr || []).filter(Number.isFinite).sort((a, b) => a - b);
        if (!vals.length || !Number.isFinite(value)) return null;
        let cnt = 0;
        for (const v of vals) if (v <= value) cnt += 1;
        return Math.round(cnt / vals.length * 100);
      }

      function histCorr(pairs) {
        const xs = [], ys = [];
        (pairs || []).forEach(([x, y]) => {
          if (Number.isFinite(x) && Number.isFinite(y)) { xs.push(x); ys.push(y); }
        });
        const n = xs.length;
        if (n < 5) return null;
        const mx = xs.reduce((a, b) => a + b, 0) / n;
        const my = ys.reduce((a, b) => a + b, 0) / n;
        let num = 0, dx = 0, dy = 0;
        for (let i = 0; i < n; i++) {
          const a = xs[i] - mx, b = ys[i] - my;
          num += a * b; dx += a * a; dy += b * b;
        }
        const den = Math.sqrt(dx * dy);
        return den > 1e-12 ? num / den : null;
      }

      function updateHistHeader() {
        const scope = mState.histScope;
        const key = histCurrentKey();
        const d = histDataMatches(mState.histData, scope, key) ? mState.histData : null;
        const meta = scope === 'symbol' ? (histSymbolMeta(mState.histSymbol) || {}) : {};
        let code, name, ex, badge, badgeTitle;
        if (scope === 'sector') {
          code = 'SEC';
          name = `${mState.histSector}板块`;
          ex = '板块';
          badge = d ? `${d.memberCount || '--'}品种` : '板块';
          badgeTitle = `${mState.histSector}成分品种`;
        } else if (scope === 'market') {
          code = 'ALL';
          name = '商品大盘';
          ex = '全市场';
          badge = d ? `${d.memberCount || 63}品种` : '全市场';
          badgeTitle = '全市场 63 个商品期权品种';
        } else {
          code = mState.histSymbol;
          name = (d && d.name) || meta.name || code;
          ex = (d && d.exchange) || meta.exchange || '--';
          badge = (d && d.sector) || meta.sector || '--';
          badgeTitle = `${code} 所属板块`;
        }
        setTxt('mhSymCode', code);
        setTxt('mhSymName', name);
        setTxt('mhSymEx', ex);
        setTxt('mhSectorBadge', badge);
        const badgeEl = $('mhSectorBadge'); if (badgeEl) badgeEl.title = badgeTitle;
        const btn = $('mhSymBtn');
        if (btn) btn.title = `${code} ${name} · ${ex}（点击切换品种）`;

        const rows = { symbol: 'mhSymbolRow', sector: 'mhSectorRow', market: 'mhMarketRow' };
        Object.entries(rows).forEach(([k, id]) => {
          const el = $(id); if (!el) return;
          el.classList.toggle('hidden', k !== scope);
          el.classList.toggle('flex', k === scope);
        });
        const marketRow = $('mhMarketRow');
        const marketSpan = marketRow && marketRow.querySelector('span');
        if (marketSpan) marketSpan.textContent = `全市场 ${d ? (d.memberCount || 63) : 63} 品种 · 持仓×价格加权`;

        document.querySelectorAll('#mhScopeGroup button[data-mhscope]').forEach(b => {
          const active = b.dataset.mhscope === scope;
          b.className = active
            ? 'h-full px-1.5 rounded bg-[#1D4ED8] text-white cursor-pointer transition'
            : 'h-full px-1.5 rounded text-slate-400 hover:text-white cursor-pointer transition';
        });
        const sel = $('mhSectorSelect');
        if (sel && sel.value !== mState.histSector) sel.value = mState.histSector;

        setTxt('mhVixLabel', scope === 'market' ? '大盘30D VIX' : scope === 'sector' ? '板块30D VIX' : '30D VIX · EOD');
        setTxt('mhSentLabel', scope === 'market' ? '大盘情绪×5EMA' : scope === 'sector' ? '板块情绪×5EMA' : '情绪×5EMA');
        const vixKpi = $('mhVixKpi'), sentKpi = $('mhSentKpi');
        if (vixKpi) {
          let vixTip = scope === 'symbol'
            ? 'CBOE 30D 恒定期限方差 · 官方结算价 OTM · 与实时盘中 VIX 同公式'
            : '成分品种 30D VIX 按持仓×价格×合约乘数加权（10%封顶）；历史端为官方结算价，实时端为盘中 bid/ask';
          if (scope === 'symbol' && d && d.vix && d.vix.length && d.quality && d.quality.vixDays < d.days) {
            vixTip += `；该品种期权 EOD 自 ${d.vix[0].d} 起（期权上市/EOD归档起点），之前无期权，无法计算30D VIX`;
            const lastVixDate = String(d.vix[d.vix.length - 1].d || '');
            if (d.lastDate && lastVixDate && lastVixDate < d.lastDate) {
              vixTip += '；近期个别交易日因近月盘口/结算价无法形成有效30D方差而缺失，不做外推';
            }
          }
          vixKpi.title = vixTip;
        }
        if (sentKpi) sentKpi.title = scope === 'sector'
          ? '板块公式：50 + 30×tanh(加权涨跌/1.5) + 20×持仓行为；与实时 7 大板块情绪表同公式；历史权重=持仓×价格×乘数'
          : scope === 'market'
            ? '大盘三因子：加权涨跌40% + 持仓行为35% + 市场广度25%；历史权重=持仓×价格×乘数（12%封顶）'
            : '单品种三因子日频回算：加权涨跌40% + 持仓行为35% + 板块广度25%；此处为5日EMA快线，主图默认显示20日EMA趋势，开启「细节线」可查看5日EMA与原始值';
      }

      function applyHistData(payload) {
        mState.histData = payload;
        mState.histSeries = buildHistSeries();
        updateHistHeader();
        hideHistPlaceholders();
        applyHistRange(true);
      }

      function setHistScope(scope, opts = {}) {
        const next = ['symbol', 'sector', 'market'].includes(scope) ? scope : 'symbol';
        const changed = next !== mState.histScope;
        mState.histScope = next;
        try { localStorage.setItem(HIST_LS_SCOPE, next); } catch {}
        updateHistHeader();
        if (opts.skipLoad) return;
        if (!changed && !opts.force && histDataMatches(mState.histData, next, histCurrentKey())) return;
        const key = histCurrentKey();
        const cached = mState.histCache[histCacheKey(next, key)];
        mState.histHoverIdx = -1;
        const hud = $('mhHud'); if (hud) hud.classList.add('hidden');
        openHistSymbolDrop(false);
        if (cached) applyHistData(cached);
        else loadHistory(next, key);
      }

      function selectHistSector(sector) {
        const sec = HIST_SECTORS.includes(sector) ? sector : HIST_SECTORS[0];
        mState.histSector = sec;
        try { localStorage.setItem(HIST_LS_SECTOR, sec); } catch {}
        setHistScope('sector', { skipLoad: true });
        updateHistHeader();
        mState.histHoverIdx = -1;
        const hud = $('mhHud'); if (hud) hud.classList.add('hidden');
        loadHistory('sector', sec);
      }

      function setRightTab(tab, opts = {}) {
        const next = ['sector', 'vix', 'hist'].includes(tab) ? tab : 'sector';
        mState.rightTab = next;
        try { localStorage.setItem(HIST_LS_TAB, next); } catch {}
        document.querySelectorAll('#macroRightTabs button[data-mtab]').forEach(btn => {
          const active = btn.dataset.mtab === next;
          btn.className = active
            ? 'flex-1 h-full px-2 rounded-md bg-[#1D4ED8] text-white cursor-pointer transition whitespace-nowrap'
            : 'flex-1 h-full px-2 rounded-md text-slate-400 hover:text-white cursor-pointer transition whitespace-nowrap';
        });
        const views = { sector: 'macroRightSectorView', vix: 'macroRightVixView', hist: 'macroRightHistView' };
        Object.entries(views).forEach(([key, id]) => {
          const el = $(id);
          if (!el) return;
          el.classList.toggle('hidden', key !== next);
          el.classList.toggle('flex', key === next);
        });
        if (next === 'vix') renderVixRankTable();
        if (next === 'hist') {
          updateHistHeader();
          const scope = mState.histScope;
          const key = histCurrentKey();
          if (histDataMatches(mState.histData, scope, key)) {
            requestAnimationFrame(() => { drawHistoryChart(mState.histHoverIdx); updateHistKpis(); });
          } else {
            const cached = mState.histCache[histCacheKey(scope, key)];
            if (cached) applyHistData(cached);
            else if (mState.active && !opts.skipLoad && mState.histLoadingKey !== histCacheKey(scope, key)) {
              loadHistory(scope, key);
            }
          }
        }
      }

      function buildHistSeries() {
        const p = mState.histData;
        if (!p) return [];
        const map = new Map();
        (p.vix || []).forEach(x => {
          if (!x || !x.d) return;
          const o = map.get(x.d) || { d: x.d };
          o.vix = Number(x.v);
          o.nc = x.nc; o.nd = x.nd;
          o.nVix = Number.isFinite(Number(x.n)) ? Number(x.n) : null;
          o.share = Number.isFinite(Number(x.share)) ? Number(x.share) : null;
          map.set(x.d, o);
        });
        (p.sent || []).forEach(x => {
          if (!x || !x.d) return;
          const o = map.get(x.d) || { d: x.d };
          o.sentRaw = Number(x.s);
          o.sentEma = Number(x.e);
          o.priceF = Number(x.p);
          o.behavF = Number(x.b);
          o.breadthF = Number(x.br);
          o.chg = Number(x.chg);
          o.doi = Number(x.doi);
          o.nat = x.nat || '--';
          o.px = Number(x.px);
          o.main = x.main || '--';
          o.rst = !!x.rst;
          o.nSent = Number.isFinite(Number(x.n)) ? Number(x.n) : null;
          o.cov = Number.isFinite(Number(x.cov)) ? Number(x.cov) : null;
          map.set(x.d, o);
        });
        return attachHistTrend([...map.values()].sort((a, b) => String(a.d).localeCompare(String(b.d))));
      }

      function attachHistTrend(series) {
        // 20日EMA 仅用于展示趋势（不改变三因子原始口径与5日EMA指标）
        const alpha = 2 / 21;
        let trend = null;
        series.forEach(o => {
          if (!Number.isFinite(o.sentRaw)) { o.sentTrend = null; return; }
          trend = trend == null ? o.sentRaw : alpha * o.sentRaw + (1 - alpha) * trend;
          o.sentTrend = trend;
        });
        return series;
      }

      function applyHistRange(resetZoom = false) {
        const series = mState.histSeries;
        const n = series.length;
        if (!n) {
          mState.histRangeStart = mState.histRangeEnd = 0;
          mState.histViewStart = mState.histViewEnd = 0;
          updateHistKpis();
          drawHistoryChart(-1);
          return;
        }
        const months = HIST_RANGE_MONTHS[mState.histRange] || 24;
        const cutoff = isoShiftMonths(series[n - 1].d, -months);
        let start = series.findIndex(x => String(x.d) >= cutoff);
        if (start < 0) start = 0;
        mState.histRangeStart = start;
        mState.histRangeEnd = n - 1;
        if (resetZoom || mState.histViewEnd <= mState.histViewStart) {
          mState.histViewStart = start;
          mState.histViewEnd = n - 1;
        }
        // 保证视图落在新区间内
        const baseSpan = mState.histRangeEnd - mState.histRangeStart + 1;
        let span = mState.histViewEnd - mState.histViewStart + 1;
        if (!Number.isFinite(span) || span < 20 || span > baseSpan) span = baseSpan;
        let vs = histClamp(mState.histViewStart, mState.histRangeStart, mState.histRangeEnd - span + 1);
        mState.histViewStart = vs;
        mState.histViewEnd = vs + span - 1;
        mState.histHoverIdx = -1;
        const hud = $('mhHud'); if (hud) hud.classList.add('hidden');
        updateHistRangeButtons();
        updateHistKpis();
        updateResetZoomBtn();
        drawHistoryChart(-1);
      }

      function updateHistRangeButtons() {
        document.querySelectorAll('#mhRangeGroup button[data-mhr]').forEach(btn => {
          const active = btn.dataset.mhr === mState.histRange;
          btn.className = active
            ? 'h-full px-1.5 rounded bg-[#1D4ED8] text-white cursor-pointer transition'
            : 'h-full px-1.5 rounded text-slate-400 hover:text-white cursor-pointer transition';
        });
      }

      function updateHistRawToggle() {
        const btn = $('mhRawToggle');
        if (btn) {
          btn.dataset.active = mState.histShowRaw ? '1' : '0';
          btn.className = mState.histShowRaw
            ? 'h-[18px] px-1 rounded border border-[#3B82F6]/60 bg-[#2563EB]/20 text-[8.5px] font-mono text-[#60A5FA] cursor-pointer transition'
            : 'h-[18px] px-1 rounded border border-[#24324B] bg-[#0A0D14] text-[8.5px] font-mono text-slate-500 hover:text-white cursor-pointer transition';
        }
        const rawLegend = $('mhLegendRaw');
        if (rawLegend) rawLegend.style.opacity = mState.histShowRaw ? '0.5' : '0.15';
      }

      function updateHistKpis() {
        const series = mState.histSeries;
        const a = mState.histViewStart, b = mState.histViewEnd;
        const pts = series.slice(a, b + 1);
        const vixVals = [], vixPairs = [];
        let lastVix = null, prevVix = null, lastSent = null, prev5Sent = null;
        const sentVals = [];
        pts.forEach(x => {
          if (Number.isFinite(x.vix)) {
            vixVals.push(x.vix);
            if (lastVix != null) prevVix = lastVix;
            lastVix = x.vix;
          }
          if (Number.isFinite(x.sentEma)) {
            sentVals.push(x.sentEma);
            lastSent = x.sentEma;
          }
          if (Number.isFinite(x.vix) && Number.isFinite(x.sentRaw)) vixPairs.push([x.vix, x.sentRaw]);
        });
        if (sentVals.length >= 6) prev5Sent = sentVals[sentVals.length - 6];
        const pct = histPercentile(vixVals, lastVix);
        const dv = (lastVix != null && prevVix != null) ? lastVix - prevVix : null;
        const ds = (lastSent != null && prev5Sent != null) ? lastSent - prev5Sent : null;
        const corr = histCorr(vixPairs);

        setTxt('mhVixVal', lastVix != null ? Number(lastVix).toFixed(2) : '--');
        const dEl = $('mhVixDelta');
        if (dEl) {
          dEl.textContent = dv == null ? '--' : `${dv >= 0 ? '+' : ''}${dv.toFixed(2)}`;
          dEl.className = `text-[9px] font-mono ${dv == null ? 'text-slate-500' : (dv >= 0 ? 'text-rose-400' : 'text-[#4BC5F4]')}`;
        }
        setTxt('mhVixPct', pct == null ? '--' : `${pct}分位`);
        setTxt('mhSentVal', lastSent != null ? Number(lastSent).toFixed(1) : '--');
        setTxt('mhSentRegime', histRegime(lastSent));
        const dsEl = $('mhSentDelta');
        if (dsEl) {
          dsEl.textContent = ds == null ? '--' : `${ds >= 0 ? '+' : ''}${ds.toFixed(1)}/5D`;
          dsEl.className = `text-[9px] font-mono ${ds == null ? 'text-slate-500' : (ds >= 0 ? 'text-rose-400' : 'text-[#4BC5F4]')}`;
        }
        setTxt('mhCorr', corr == null ? '--' : corr.toFixed(2));
        setTxt('mhCorrTag', corr == null ? '--' : (Math.abs(corr) < 0.2 ? '弱相关' : (corr < 0 ? '负相关' : '正相关')));
        const cEl = $('mhCorr');
        if (cEl) cEl.className = `text-[13px] font-bold font-mono tabular-nums ${corr == null ? 'text-slate-500' : (corr < 0 ? 'text-[#4BC5F4]' : 'text-rose-400')}`;

        const d0 = pts.length ? pts[0].d : '';
        const d1 = pts.length ? pts[pts.length - 1].d : '';
        const p = mState.histData || {};
        const q = p.quality || {};
        const scope = p.scope || mState.histScope;
        const meta = $('mhMeta');
        if (meta) {
          const fullRange = (p.firstDate && p.lastDate) ? `${p.firstDate} ~ ${p.lastDate}` : '--';
          const rangeShort = (p.firstDate && p.lastDate) ? `${String(p.firstDate).slice(2)}~${String(p.lastDate).slice(2)}` : '--';
          const days = p.days || 0;
          const fullCoverage = q.vixDays === days && q.sentDays === days;
          const memberTotal = q.memberCount || p.memberCount || 0;
          const vixStart = (scope === 'symbol' && p.vix && p.vix.length) ? String(p.vix[0].d || '') : '';
          const covTxt = scope === 'symbol'
            ? (fullCoverage
              ? 'VIX✓ 情绪✓'
              : `VIX ${q.vixDays != null ? q.vixDays : '--'}/${days}${vixStart ? `（${vixStart.slice(2)}起）` : ''} · 情绪 ${q.sentDays != null ? q.sentDays : '--'}/${days}`)
            : `VIX ${q.latestVixMembers != null ? q.latestVixMembers : '--'}/${memberTotal || '--'} · 情绪 ${q.latestSentMembers != null ? q.latestSentMembers : '--'}/${memberTotal || '--'}`;
          const zoomed = mState.histViewStart > mState.histRangeStart || mState.histViewEnd < mState.histRangeEnd;
          const visTxt = zoomed ? ` · 可视 ${String(d0).slice(2)}~${String(d1).slice(2)}` : '';
          const head = scope === 'market'
            ? '全市场'
            : (scope === 'sector' ? `${p.sector || mState.histSector}` : '');
          meta.textContent = days ? `${head ? head + ' · ' : ''}${rangeShort} · ${days}日 · ${covTxt}${visTxt}` : '--';
          const vixNote = scope === 'symbol'
            ? '历史VIX=官方结算价CBOE 30D（实时端为盘中bid/ask中间价，允许小幅差异）'
            : '历史VIX=成分品种30D VIX按持仓×价格×乘数加权（10%封顶；实时端为资金沉淀权重）';
          const sentNote = scope === 'sector'
            ? '板块情绪=50+30×tanh(加权涨跌/1.5)+20×持仓行为（与实时板块表同公式）'
            : scope === 'market'
              ? '大盘情绪=加权涨跌40%+持仓行为35%+市场广度25%'
              : '单品种情绪=加权涨跌40%+持仓行为35%+板块广度25%';
          const covNote = scope === 'symbol' ? '' : '；底部覆盖为最新交易日成分贡献数，逐日贡献见悬浮HUD';
          meta.title = `${fullRange} · ${vixNote}；${sentNote}；主图20EMA趋势，细节线含5EMA/原始值；VIX缺失日期不插值；历史为收盘EOD归档，随每日收盘数据更新${covNote}`;
        }
      }

      function updateResetZoomBtn() {
        const btn = $('mhResetZoom');
        if (!btn) return;
        const zoomed = mState.histViewStart > mState.histRangeStart || mState.histViewEnd < mState.histRangeEnd;
        btn.classList.toggle('hidden', !zoomed);
      }

      function histVisible() {
        const series = mState.histSeries;
        const a = mState.histViewStart, b = mState.histViewEnd;
        if (!series.length || b < a) return [];
        return series.slice(a, b + 1);
      }

      function drawHistoryChart(hoverIdx = -1) {
        const canvas = $('canvasMacroHistory');
        const wrap = $('mhChartWrap');
        if (!canvas || !wrap) return;
        const rect = wrap.getBoundingClientRect();
        if (rect.width < 40 || rect.height < 80) return;
        const p = window.QuantApp.getThemePalette();
        const isLight = document.documentElement.dataset.theme === 'light';
        const w = rect.width, h = rect.height;
        const dpr = Math.min(window.devicePixelRatio || 1, 2);
        canvas.width = Math.round(w * dpr);
        canvas.height = Math.round(h * dpr);
        const ctx = canvas.getContext('2d');
        ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
        ctx.clearRect(0, 0, w, h);

        const pts = histVisible();
        const n = pts.length;
        if (!n) {
          ctx.fillStyle = p.tick;
          ctx.font = '10px "JetBrains Mono", monospace';
          ctx.textAlign = 'center';
          ctx.fillText('等待单品种历史数据', w / 2, h / 2);
          return;
        }
        const pad = { l: 38, r: 12, t: 14, b: 18 };
        const gap = 12;
        const innerH = h - pad.t - pad.b - gap;
        if (innerH < 80) return;
        const vixH = innerH * 0.52;
        const sentH = innerH - vixH;
        const vixTop = pad.t;
        const sentTop = vixTop + vixH + gap;
        const pw = w - pad.l - pad.r;
        const xOf = i => pad.l + (n <= 1 ? pw / 2 : (i / (n - 1)) * pw);

        const fmtTick = v => Number(v).toFixed(v >= 100 ? 0 : 1);
        const drawGrid = (ticks, top, bottom, yOf) => {
          ctx.font = '9px "JetBrains Mono", monospace';
          ctx.textAlign = 'right';
          ticks.forEach(v => {
            const y = yOf(v);
            ctx.strokeStyle = p.gridSoft;
            ctx.lineWidth = 1;
            ctx.beginPath(); ctx.moveTo(pad.l, y); ctx.lineTo(pad.l + pw, y); ctx.stroke();
            ctx.fillStyle = p.tick;
            ctx.fillText(fmtTick(v), pad.l - 5, y + 3);
          });
        };

        // 时间轴（两图共享）
        const tickPos = [0, 0.25, 0.5, 0.75, 1].map(r => Math.round(r * (n - 1)));
        const uniqTicks = [...new Set(tickPos)];
        const spanDays = n;
        const fmtDate = d => spanDays > 220 ? String(d).slice(2, 7) : String(d).slice(5, 10);
        uniqTicks.forEach(i => {
          ctx.strokeStyle = p.gridSoft;
          ctx.lineWidth = 1;
          ctx.beginPath(); ctx.moveTo(xOf(i), pad.t); ctx.lineTo(xOf(i), h - pad.b); ctx.stroke();
          ctx.fillStyle = p.tick;
          ctx.font = '9px "JetBrains Mono", monospace';
          ctx.textAlign = i === 0 ? 'left' : (i === n - 1 ? 'right' : 'center');
          ctx.fillText(fmtDate(pts[i].d), xOf(i), h - 5);
        });

        // ===== 上方：30D VIX =====
        const vixVals = pts.map(x => x.vix).filter(Number.isFinite);
        ctx.fillStyle = p.secondary;
        ctx.font = '9px "JetBrains Mono", monospace';
        ctx.textAlign = 'left';
        const vixTitle = mState.histScope === 'market'
          ? '大盘30D VIX · 成分加权'
          : (mState.histScope === 'sector' ? '板块30D VIX · 成分加权' : '30D VIX · CBOE结算价');
        ctx.fillText(`${vixTitle} · 分位带=可视区间`, pad.l + 2, vixTop + 8);
        let vixYOf = null;
        if (vixVals.length) {
          let vMin = Math.min(...vixVals), vMax = Math.max(...vixVals);
          const padV = Math.max(0.5, (vMax - vMin) * 0.08);
          vMin = Math.max(0, vMin - padV); vMax = vMax + padV;
          const ticks = window.QuantApp.ChartKit.niceTicks(vMin, vMax, 4);
          const lo = ticks[0], hi = ticks[ticks.length - 1];
          const yOf = v => vixTop + vixH - ((v - lo) / Math.max(1e-9, hi - lo)) * vixH;
          vixYOf = yOf;
          drawGrid(ticks, vixTop, vixTop + vixH, yOf);

          // 可视区间分位带
          const sorted = vixVals.slice().sort((a, b) => a - b);
          const qtl = q => sorted[Math.min(sorted.length - 1, Math.max(0, Math.round(q * (sorted.length - 1))))];
          const p10 = qtl(0.10), p25 = qtl(0.25), p50 = qtl(0.50), p75 = qtl(0.75), p90 = qtl(0.90);
          const bandColor = isLight ? 'rgba(190,18,60,0.055)' : 'rgba(244,63,94,0.065)';
          const bandColor2 = isLight ? 'rgba(190,18,60,0.09)' : 'rgba(244,63,94,0.11)';
          ctx.fillStyle = bandColor;
          ctx.fillRect(pad.l, yOf(p90), pw, Math.max(0, yOf(p10) - yOf(p90)));
          ctx.fillStyle = bandColor2;
          ctx.fillRect(pad.l, yOf(p75), pw, Math.max(0, yOf(p25) - yOf(p75)));
          ctx.save();
          ctx.setLineDash([4, 3]);
          ctx.strokeStyle = isLight ? 'rgba(190,18,60,0.45)' : 'rgba(244,63,94,0.5)';
          ctx.lineWidth = 1;
          ctx.beginPath(); ctx.moveTo(pad.l, yOf(p50)); ctx.lineTo(pad.l + pw, yOf(p50)); ctx.stroke();
          ctx.restore();
          ctx.fillStyle = isLight ? 'rgba(190,18,60,0.75)' : 'rgba(253,164,175,0.8)';
          ctx.font = '8.5px "JetBrains Mono", monospace';
          ctx.textAlign = 'right';
          ctx.fillText(`P50 ${p50.toFixed(1)}`, pad.l + pw - 2, yOf(p50) - 3);

          // VIX 折线（缺失日断开，不插值）
          ctx.strokeStyle = p.rose;
          ctx.lineWidth = 1.8;
          ctx.lineJoin = 'round'; ctx.lineCap = 'round';
          let started = false;
          ctx.beginPath();
          pts.forEach((pt, i) => {
            if (!Number.isFinite(pt.vix)) { started = false; return; }
            const y = yOf(pt.vix);
            if (!started) { ctx.moveTo(xOf(i), y); started = true; }
            else ctx.lineTo(xOf(i), y);
          });
          ctx.stroke();

          // 最新可视点标签
          let lastI = -1;
          for (let i = n - 1; i >= 0; i--) if (Number.isFinite(pts[i].vix)) { lastI = i; break; }
          if (lastI >= 0) {
            const lv = pts[lastI].vix;
            const lx = xOf(lastI), ly = yOf(lv);
            ctx.fillStyle = p.rose;
            ctx.beginPath(); ctx.arc(lx, ly, 3, 0, Math.PI * 2); ctx.fill();
            const tag = `${lv.toFixed(2)}`;
            ctx.font = 'bold 9px "JetBrains Mono", monospace';
            const tw = ctx.measureText(tag).width + 8;
            const tx = Math.min(pad.l + pw - tw, lx + 6);
            const ty = Math.max(vixTop + 2, Math.min(vixTop + vixH - 12, ly - 6));
            ctx.fillStyle = isLight ? 'rgba(255,255,255,0.92)' : 'rgba(10,13,20,0.9)';
            ctx.strokeStyle = p.rose;
            ctx.lineWidth = 1;
            ctx.beginPath();
            ctx.roundRect ? ctx.roundRect(tx, ty, tw, 11, 3) : ctx.rect(tx, ty, tw, 11);
            ctx.fill(); ctx.stroke();
            ctx.fillStyle = p.rose;
            ctx.textAlign = 'center';
            ctx.fillText(tag, tx + tw / 2, ty + 8.5);
          }
          // 期权 EOD 覆盖起点标注：VIX 历史短于情绪历史时明确提示，避免误读为空值
          const firstVixIdx = pts.findIndex(x => Number.isFinite(x.vix));
          if (firstVixIdx > 0) {
            const fx = xOf(firstVixIdx);
            ctx.save();
            ctx.setLineDash([3, 3]);
            ctx.strokeStyle = isLight ? 'rgba(180,83,9,0.55)' : 'rgba(251,191,36,0.55)';
            ctx.lineWidth = 1;
            ctx.beginPath(); ctx.moveTo(fx, vixTop + 10); ctx.lineTo(fx, vixTop + vixH); ctx.stroke();
            ctx.restore();
            const label = mState.histScope === 'symbol'
              ? `期权EOD ${pts[firstVixIdx].d} 起`
              : `VIX成分 ${pts[firstVixIdx].d} 起`;
            ctx.fillStyle = isLight ? '#B45309' : '#FBBF24';
            ctx.font = '8.5px "JetBrains Mono", monospace';
            ctx.textAlign = fx > pad.l + pw * 0.7 ? 'right' : 'left';
            ctx.fillText(label, fx + (fx > pad.l + pw * 0.7 ? -4 : 4), vixTop + 10);
          }
        } else {
          ctx.fillStyle = p.tick;
          ctx.font = '9.5px "JetBrains Mono", monospace';
          ctx.textAlign = 'center';
          ctx.fillText('该区间无可用期权 EOD，VIX 不回算', pad.l + pw / 2, vixTop + vixH / 2);
        }

        // ===== 下方：历史情绪（固定 0-100） =====
        ctx.fillStyle = p.secondary;
        ctx.font = '9px "JetBrains Mono", monospace';
        ctx.textAlign = 'left';
        const sentTitle = mState.histScope === 'market'
          ? '大盘情绪 · 三因子'
          : (mState.histScope === 'sector' ? '板块情绪 · 板块公式' : '历史情绪 · 三因子');
        ctx.fillText(`${sentTitle} · 20EMA趋势`, pad.l + 2, sentTop + 8);
        const sLo = 0, sHi = 100;
        const syOf = v => sentTop + sentH - ((v - sLo) / (sHi - sLo)) * sentH;
        // 极值区
        ctx.fillStyle = isLight ? 'rgba(190,18,60,0.05)' : 'rgba(244,63,94,0.06)';
        ctx.fillRect(pad.l, syOf(100), pw, syOf(80) - syOf(100));
        ctx.fillStyle = isLight ? 'rgba(3,105,161,0.05)' : 'rgba(75,197,244,0.06)';
        ctx.fillRect(pad.l, syOf(20), pw, syOf(0) - syOf(20));
        [0, 20, 50, 80, 100].forEach(v => {
          const y = syOf(v);
          ctx.strokeStyle = v === 50 ? (isLight ? 'rgba(71,85,105,0.5)' : 'rgba(148,163,184,0.35)') : p.gridSoft;
          ctx.setLineDash(v === 50 ? [4, 3] : []);
          ctx.beginPath(); ctx.moveTo(pad.l, y); ctx.lineTo(pad.l + pw, y); ctx.stroke();
          ctx.setLineDash([]);
          ctx.fillStyle = p.tick;
          ctx.font = '9px "JetBrains Mono", monospace';
          ctx.textAlign = 'right';
          ctx.fillText(String(v), pad.l - 5, y + 3);
        });

        const drawSentLine = (key, color, width, alpha) => {
          ctx.save();
          ctx.globalAlpha = alpha;
          ctx.strokeStyle = color;
          ctx.lineWidth = width;
          ctx.lineJoin = 'round'; ctx.lineCap = 'round';
          let started = false;
          ctx.beginPath();
          pts.forEach((pt, i) => {
            const v = pt[key];
            if (!Number.isFinite(v)) { started = false; return; }
            const y = syOf(v);
            if (!started) { ctx.moveTo(xOf(i), y); started = true; }
            else ctx.lineTo(xOf(i), y);
          });
          ctx.stroke();
          ctx.restore();
        };
        drawSentLine('sentTrend', p.cyan, 2, 1);
        if (mState.histShowRaw) {
          drawSentLine('sentEma', p.cyan, 0.8, 0.35);
          drawSentLine('sentRaw', p.cyan, 0.7, 0.22);
        }

        let lastS = -1;
        for (let i = n - 1; i >= 0; i--) if (Number.isFinite(pts[i].sentTrend)) { lastS = i; break; }
        if (lastS >= 0) {
          const lv = pts[lastS].sentTrend;
          const lx = xOf(lastS), ly = syOf(lv);
          ctx.fillStyle = p.cyan;
          ctx.beginPath(); ctx.arc(lx, ly, 3, 0, Math.PI * 2); ctx.fill();
          const tag = lv.toFixed(1);
          ctx.font = 'bold 9px "JetBrains Mono", monospace';
          const tw = ctx.measureText(tag).width + 8;
          const tx = Math.min(pad.l + pw - tw, lx + 6);
          const ty = Math.max(sentTop + 2, Math.min(sentTop + sentH - 12, ly - 6));
          ctx.fillStyle = isLight ? 'rgba(255,255,255,0.92)' : 'rgba(10,13,20,0.9)';
          ctx.strokeStyle = p.cyan;
          ctx.lineWidth = 1;
          ctx.beginPath();
          ctx.roundRect ? ctx.roundRect(tx, ty, tw, 11, 3) : ctx.rect(tx, ty, tw, 11);
          ctx.fill(); ctx.stroke();
          ctx.fillStyle = p.cyan;
          ctx.textAlign = 'center';
          ctx.fillText(tag, tx + tw / 2, ty + 8.5);
        }

        // ===== 十字光标 =====
        const hv = hoverIdx - mState.histViewStart;
        if (hoverIdx >= 0 && hv >= 0 && hv < n) {
          const x = xOf(hv);
          ctx.save();
          ctx.strokeStyle = isLight ? 'rgba(71,85,105,0.55)' : 'rgba(148,163,184,0.45)';
          ctx.setLineDash([3, 3]);
          ctx.lineWidth = 1;
          ctx.beginPath(); ctx.moveTo(x, pad.t); ctx.lineTo(x, h - pad.b); ctx.stroke();
          ctx.restore();
          const pt = pts[hv];
          if (Number.isFinite(pt.vix) && vixYOf) {
            ctx.fillStyle = p.rose;
            ctx.beginPath(); ctx.arc(x, vixYOf(pt.vix), 3, 0, Math.PI * 2); ctx.fill();
          }
          if (Number.isFinite(pt.sentEma)) {
            const y = syOf(pt.sentEma);
            ctx.fillStyle = p.cyan;
            ctx.beginPath(); ctx.arc(x, y, 3, 0, Math.PI * 2); ctx.fill();
          }
        }
      }

      function updateHistHud(clientX, clientY, idx) {
        const hud = $('mhHud');
        const wrap = $('mhChartWrap');
        const series = mState.histSeries;
        if (!hud || !wrap || idx < 0 || idx >= series.length) {
          if (hud) hud.classList.add('hidden');
          return;
        }
        const pt = series[idx];
        const p = window.QuantApp.getThemePalette();
        const a = mState.histViewStart, b = mState.histViewEnd;
        const vis = series.slice(a, b + 1);
        const vixVals = vis.map(x => x.vix).filter(Number.isFinite);
        const pct = histPercentile(vixVals, pt.vix);
        let prevVix = null;
        for (let i = idx - 1; i >= a; i--) {
          if (Number.isFinite(series[i].vix)) { prevVix = series[i].vix; break; }
        }
        const dv = (Number.isFinite(pt.vix) && prevVix != null) ? pt.vix - prevVix : null;
        const vixTxt = Number.isFinite(pt.vix) ? `${pt.vix.toFixed(2)}%` : '--';
        const dvTxt = dv == null ? '' : ` <span class="text-slate-500">Δ${dv >= 0 ? '+' : ''}${dv.toFixed(2)}</span>`;
        const pctTxt = pct == null ? '' : ` <span class="text-slate-500">${pct}分位</span>`;
        const sentTxt = Number.isFinite(pt.sentEma) ? pt.sentEma.toFixed(1) : '--';
        const rawTxt = Number.isFinite(pt.sentRaw) ? pt.sentRaw.toFixed(1) : '--';
        const regime = histRegime(pt.sentEma);
        const trendTxt = Number.isFinite(pt.sentTrend) ? pt.sentTrend.toFixed(1) : '--';
        const chgTxt = Number.isFinite(pt.chg) ? `${pt.chg >= 0 ? '+' : ''}${pt.chg.toFixed(2)}%` : '--';
        const doiTxt = Number.isFinite(pt.doi) ? `${pt.doi >= 0 ? '+' : ''}${pt.doi.toFixed(2)}%` : '--';
        const nat = pt.nat || '--';
        const natColor = nat === '多增' ? p.rose : (nat === '空增' ? p.cyan : (nat === '空平' ? '#FBBF24' : (nat === '多平' ? p.mint : p.secondary)));
        const factorTxt = (Number.isFinite(pt.priceF) ? pt.priceF.toFixed(0) : '--') + ' / ' +
          (Number.isFinite(pt.behavF) ? pt.behavF.toFixed(0) : '--') + ' / ' +
          (Number.isFinite(pt.breadthF) ? pt.breadthF.toFixed(0) : '--');
        const scope = mState.histScope;
        const memberCount = Number((mState.histData && mState.histData.memberCount) || 0);
        const vixLabel = scope === 'market' ? '大盘VIX' : (scope === 'sector' ? '板块VIX' : '30D VIX');
        const contribTxt = Number.isFinite(pt.nVix)
          ? ` <span class="text-slate-500">贡献 ${pt.nVix}${memberCount ? `/${memberCount}` : ''}</span>`
          : '';
        const shareTxt = (scope === 'sector' && Number.isFinite(pt.share))
          ? ` <span class="text-slate-500">权重占比 ${pt.share}%</span>`
          : '';
        const factorLine = scope === 'sector'
          ? `板块: 涨跌贡献 ${Number.isFinite(pt.priceF) ? pt.priceF.toFixed(0) : '--'} · 持仓行为 ${Number.isFinite(pt.behavF) ? pt.behavF.toFixed(0) : '--'} · 广度 ${Number.isFinite(pt.breadthF) ? pt.breadthF.toFixed(0) : '--'}（参考）`
          : `${scope === 'market' ? '大盘三因子' : '三因子'}: 价 ${factorTxt}`;
        const footLine = scope === 'symbol'
          ? `加权价 ${Number.isFinite(pt.px) ? pt.px.toFixed(2) : '--'} · 主力 ${pt.main || '--'}${pt.nc ? ` · VIX月 ${pt.nc}/${pt.nd}d` : ''}`
          : `样本 ${pt.nSent != null ? pt.nSent : '--'}${memberCount ? `/${memberCount}` : ''} · VIX贡献 ${pt.nVix != null ? pt.nVix : '--'} · 情绪覆盖 ${pt.cov != null ? (pt.cov * 100).toFixed(0) + '%' : '--'}`;
        hud.innerHTML = `<div class="text-white font-bold">${pt.d}${pt.rst ? ' <span class="text-amber-300">· 基准重置</span>' : ''}</div>
          <div style="color:${p.rose}">${vixLabel}: ${vixTxt}${dvTxt}${pctTxt}${contribTxt}${shareTxt}</div>
          <div style="color:${p.cyan}">情绪: 20EMA ${trendTxt} · 5EMA ${sentTxt} · 原始 ${rawTxt} · ${regime}</div>
          <div class="text-slate-300">${factorLine}</div>
          <div class="text-slate-300">加权涨跌 ${chgTxt} · ΔOI ${doiTxt} · <span style="color:${natColor}">${nat}</span></div>
          <div class="text-slate-400">${footLine}</div>`;
        const parentRect = wrap.getBoundingClientRect();
        hud.classList.remove('hidden');
        const hw = hud.offsetWidth, hh = hud.offsetHeight;
        let left = clientX - parentRect.left + 14;
        let top = clientY - parentRect.top + 12;
        if (left + hw > parentRect.width - 6) left = clientX - parentRect.left - hw - 14;
        if (top + hh > parentRect.height - 6) top = parentRect.height - hh - 8;
        hud.style.left = `${Math.max(6, left)}px`;
        hud.style.top = `${Math.max(6, top)}px`;
      }

      function histIndexFromX(clientX) {
        const wrap = $('mhChartWrap');
        if (!wrap) return -1;
        const rect = wrap.getBoundingClientRect();
        const n = mState.histViewEnd - mState.histViewStart + 1;
        if (n <= 0) return -1;
        const padL = 38, padR = 12;
        const pw = Math.max(1, rect.width - padL - padR);
        const mx = clientX - rect.left;
        const i = Math.round(((mx - padL) / pw) * (n - 1));
        return mState.histViewStart + histClamp(i, 0, n - 1);
      }

      function loadHistory(scope, key, force = false) {
        const sc = ['symbol', 'sector', 'market'].includes(scope) ? scope : 'symbol';
        const k = String(key || '').trim();
        if (sc !== 'market' && !k) return Promise.resolve(false);
        const cacheKey = histCacheKey(sc, sc === 'market' ? 'ALL' : k);
        const cached = mState.histCache[cacheKey];
        if (!force && cached) {
          // 命中缓存也要作废在途请求，避免慢响应覆盖新选择
          mState.histSeq += 1;
          if (mState.histAbort) {
            try { mState.histAbort.abort(); } catch {}
            mState.histAbort = null;
          }
          mState.histLoading = false;
          mState.histLoadingKey = '';
          mState.histError = '';
          applyHistData(cached);
          return Promise.resolve(true);
        }
        const seq = ++mState.histSeq;
        if (mState.histAbort) {
          try { mState.histAbort.abort(); } catch {}
        }
        const ctrl = new AbortController();
        mState.histAbort = ctrl;
        mState.histLoading = true;
        mState.histLoadingKey = cacheKey;
        mState.histError = '';
        // 切换范围/品种时先清空旧 KPI/曲线，避免加载期间新旧数据混显
        if (!histDataMatches(mState.histData, sc, sc === 'market' ? 'ALL' : k)) {
          mState.histData = null;
          mState.histSeries = [];
          mState.histRangeStart = mState.histRangeEnd = 0;
          mState.histViewStart = mState.histViewEnd = 0;
          mState.histHoverIdx = -1;
          updateHistKpis();
          drawHistoryChart(-1);
        }
        const loading = $('mhLoading');
        const empty = $('mhEmpty');
        if (loading) loading.classList.remove('hidden');
        if (empty) empty.classList.add('hidden');
        const base = `${histApiBase()}/api/history/commodity`;
        const url = sc === 'market'
          ? `${base}?scope=market${force ? '&refresh=true' : ''}`
          : (sc === 'sector'
            ? `${base}?scope=sector&sector=${encodeURIComponent(k)}${force ? '&refresh=true' : ''}`
            : `${base}?symbol=${encodeURIComponent(k)}${force ? '&refresh=true' : ''}`);
        return fetch(url, { cache: 'no-store', signal: ctrl.signal })
          .then(r => r.json())
          .then(d => {
            if (seq !== mState.histSeq) return false;
            if (!d || d.ok !== true) {
              const tip = (d && (d.tip || d.error)) || '8765 历史接口未返回有效数据';
              throw new Error(tip);
            }
            mState.histCache[cacheKey] = d;
            applyHistData(d);
            return true;
          })
          .catch(err => {
            if (seq !== mState.histSeq) return false;
            if (err && err.name === 'AbortError') return false;
            mState.histError = String((err && err.message) || err || '历史加载失败');
            mState.histData = null;
            mState.histSeries = [];
            updateHistKpis();
            const msg = $('mhEmpty');
            const title = sc === 'market' ? '商品大盘历史暂不可用' : (sc === 'sector' ? '板块历史暂不可用' : '单品种历史暂不可用');
            if (msg) {
              msg.classList.remove('hidden');
              msg.innerHTML = `<div class="text-amber-300 font-semibold">${title}</div>
                <div class="text-slate-500 leading-relaxed max-w-[320px]">${mState.histError}</div>
                <button type="button" id="mhRetryBtn" class="mt-1 px-2 py-0.5 rounded border border-[#24324B] bg-[#0A0D14] text-slate-300 hover:text-white cursor-pointer transition">重试</button>`;
              const retry = msg.querySelector('#mhRetryBtn');
              if (retry) retry.addEventListener('click', () => loadHistory(sc, k, true));
            }
            drawHistoryChart(-1);
            return false;
          })
          .finally(() => {
            if (seq === mState.histSeq) {
              mState.histLoading = false;
              mState.histLoadingKey = '';
              const ld = $('mhLoading');
              if (ld) ld.classList.add('hidden');
            }
          });
      }

      function hideHistPlaceholders() {
        const loading = $('mhLoading');
        const empty = $('mhEmpty');
        if (loading) loading.classList.add('hidden');
        if (empty) empty.classList.add('hidden');
      }

      function selectHistSymbol(symbol, opts = {}) {
        const code = String(symbol || '').toUpperCase();
        if (!code) return;
        const changed = code !== mState.histSymbol || mState.histScope !== 'symbol';
        mState.histSymbol = code;
        try { localStorage.setItem(HIST_LS_SYMBOL, code); } catch {}
        setHistScope('symbol', { skipLoad: true });
        updateHistHeader();
        if (changed) {
          mState.histHoverIdx = -1;
          const hud = $('mhHud'); if (hud) hud.classList.add('hidden');
        }
        loadHistory('symbol', code, !!opts.force);
      }

      function openHistSymbolDrop(open) {
        const drop = $('mhSymDrop');
        if (!drop) return;
        const show = open == null ? drop.classList.contains('hidden') : !!open;
        drop.classList.toggle('hidden', !show);
        if (show) {
          mState.histSymSearch = '';
          renderHistSymbolList();
          const inp = $('mhSymSearch');
          if (inp) { inp.value = ''; setTimeout(() => inp.focus(), 0); }
        }
      }

      function renderHistSymbolList() {
        const box = $('mhSymList');
        if (!box) return;
        const q = mState.histSymSearch.trim().toUpperCase();
        const list = histCatalog().filter(x => {
          if (!q) return true;
          return String(x.code).toUpperCase().includes(q)
            || String(x.name || '').includes(mState.histSymSearch.trim())
            || String(x.sector || '').includes(mState.histSymSearch.trim());
        });
        box.innerHTML = list.map(x => `
          <button type="button" data-mhsym="${x.code}" class="w-full px-2 py-1 flex items-center gap-1.5 text-left hover:bg-[#141C2E] transition cursor-pointer ${x.code === mState.histSymbol ? 'bg-[#172540]' : ''}">
            <b class="font-mono text-[10px] text-white w-8 shrink-0">${x.code}</b>
            <span class="text-[10px] text-slate-300 truncate flex-1">${x.name || x.code}</span>
            <span class="text-[8.5px] font-mono text-slate-500 shrink-0">${x.exchange || ''}</span>
            <span class="text-[8.5px] font-mono text-slate-500 shrink-0">${x.sector || ''}</span>
          </button>
        `).join('') || '<div class="px-2 py-2 text-[10px] text-slate-500">无匹配品种</div>';
      }

      function stepHistSymbol(delta) {
        const list = histCatalog();
        if (!list.length) return;
        let i = list.findIndex(x => x.code === mState.histSymbol);
        if (i < 0) i = 0;
        const next = list[(i + delta + list.length) % list.length];
        selectHistSymbol(next.code);
      }

      function bindHistSymbolEvents() {
        const btn = $('mhSymBtn');
        if (btn) btn.addEventListener('click', ev => {
          ev.stopPropagation();
          openHistSymbolDrop();
        });
        const prev = $('mhSymPrev');
        if (prev) prev.addEventListener('click', () => stepHistSymbol(-1));
        const next = $('mhSymNext');
        if (next) next.addEventListener('click', () => stepHistSymbol(1));
        const search = $('mhSymSearch');
        if (search) search.addEventListener('input', e => {
          mState.histSymSearch = e.target.value || '';
          renderHistSymbolList();
        });
        const list = $('mhSymList');
        if (list) list.addEventListener('click', ev => {
          const el = ev.target.closest('button[data-mhsym]');
          if (!el) return;
          selectHistSymbol(el.dataset.mhsym);
          openHistSymbolDrop(false);
        });
        document.addEventListener('click', ev => {
          const drop = $('mhSymDrop');
          const btnEl = $('mhSymBtn');
          if (!drop || drop.classList.contains('hidden')) return;
          if (drop.contains(ev.target) || (btnEl && btnEl.contains(ev.target))) return;
          openHistSymbolDrop(false);
        });
        document.addEventListener('keydown', ev => {
          if (ev.key === 'Escape') openHistSymbolDrop(false);
        });
      }

      function bindHistChartEvents() {
        const canvas = $('canvasMacroHistory');
        const wrap = $('mhChartWrap');
        if (!canvas || !wrap) return;
        let hoverRaf = 0;
        let pending = null;
        const paintHover = () => {
          hoverRaf = 0;
          if (!pending) return;
          const idx = histIndexFromX(pending.clientX);
          if (idx < 0) { mState.histHoverIdx = -1; drawHistoryChart(-1); return; }
          mState.histHoverIdx = idx;
          drawHistoryChart(idx);
          updateHistHud(pending.clientX, pending.clientY, idx);
        };
        canvas.addEventListener('mousemove', ev => {
          if (mState.histDrag) return;
          pending = { clientX: ev.clientX, clientY: ev.clientY };
          if (!hoverRaf) hoverRaf = requestAnimationFrame(paintHover);
        });
        canvas.addEventListener('mouseleave', () => {
          pending = null;
          if (hoverRaf) { cancelAnimationFrame(hoverRaf); hoverRaf = 0; }
          mState.histHoverIdx = -1;
          const hud = $('mhHud'); if (hud) hud.classList.add('hidden');
          drawHistoryChart(-1);
        });

        canvas.addEventListener('mousedown', ev => {
          if (ev.button !== 0) return;
          const span = mState.histViewEnd - mState.histViewStart + 1;
          if (span <= 1) return;
          mState.histDrag = {
            x0: ev.clientX,
            start: mState.histViewStart,
            end: mState.histViewEnd,
          };
          canvas.style.cursor = 'grabbing';
        });
        window.addEventListener('mousemove', ev => {
          const drag = mState.histDrag;
          if (!drag) return;
          const span = drag.end - drag.start + 1;
          const baseSpan = mState.histRangeEnd - mState.histRangeStart + 1;
          if (span >= baseSpan) return;
          const rect = wrap.getBoundingClientRect();
          const pw = Math.max(1, rect.width - 50);
          const shift = Math.round((drag.x0 - ev.clientX) / pw * span);
          let ns = histClamp(drag.start + shift, mState.histRangeStart, mState.histRangeEnd - span + 1);
          if (ns === mState.histViewStart) return;
          mState.histViewStart = ns;
          mState.histViewEnd = ns + span - 1;
          mState.histHoverIdx = -1;
          const hud = $('mhHud'); if (hud) hud.classList.add('hidden');
          drawHistoryChart(-1);
          updateResetZoomBtn();
        });
        window.addEventListener('mouseup', () => {
          if (!mState.histDrag) return;
          mState.histDrag = null;
          canvas.style.cursor = 'crosshair';
          updateHistKpis();
        });

        canvas.addEventListener('wheel', ev => {
          const series = mState.histSeries;
          if (!series.length) return;
          ev.preventDefault();
          const baseSpan = mState.histRangeEnd - mState.histRangeStart + 1;
          const span = mState.histViewEnd - mState.histViewStart + 1;
          if (baseSpan <= 1) return;
          const factor = ev.deltaY > 0 ? 1.2 : 1 / 1.2;
          const newSpan = histClamp(Math.round(span * factor), Math.min(20, baseSpan), baseSpan);
          if (newSpan === span) return;
          const idx = histIndexFromX(ev.clientX);
          const rel = (idx - mState.histViewStart) / Math.max(1, span - 1);
          let ns = Math.round(mState.histViewStart + rel * span - rel * newSpan);
          ns = histClamp(ns, mState.histRangeStart, mState.histRangeEnd - newSpan + 1);
          mState.histViewStart = ns;
          mState.histViewEnd = ns + newSpan - 1;
          mState.histHoverIdx = -1;
          const hud = $('mhHud'); if (hud) hud.classList.add('hidden');
          drawHistoryChart(-1);
          updateHistKpis();
          updateResetZoomBtn();
        }, { passive: false });

        const reset = () => {
          mState.histViewStart = mState.histRangeStart;
          mState.histViewEnd = mState.histRangeEnd;
          mState.histHoverIdx = -1;
          const hud = $('mhHud'); if (hud) hud.classList.add('hidden');
          updateHistKpis();
          updateResetZoomBtn();
          drawHistoryChart(-1);
        };
        canvas.addEventListener('dblclick', reset);
        const resetBtn = $('mhResetZoom');
        if (resetBtn) resetBtn.addEventListener('click', reset);

        if (window.ResizeObserver) {
          mState.histRO = new ResizeObserver(() => {
            if (mState.active && mState.rightTab === 'hist' && mState.histData) {
              drawHistoryChart(mState.histHoverIdx);
            }
          });
          mState.histRO.observe(wrap);
        }
      }

      function initHistControls() {
        try {
          const tab = localStorage.getItem(HIST_LS_TAB);
          if (['sector', 'vix', 'hist'].includes(tab)) mState.rightTab = tab;
          const scope = localStorage.getItem(HIST_LS_SCOPE);
          if (['symbol', 'sector', 'market'].includes(scope)) mState.histScope = scope;
          const sec = localStorage.getItem(HIST_LS_SECTOR);
          if (HIST_SECTORS.includes(sec)) mState.histSector = sec;
          const sym = localStorage.getItem(HIST_LS_SYMBOL);
          if (sym && histSymbolMeta(sym)) mState.histSymbol = sym;
          const rng = localStorage.getItem(HIST_LS_RANGE);
          if (HIST_RANGE_MONTHS[rng]) mState.histRange = rng;
          mState.histShowRaw = localStorage.getItem(HIST_LS_RAW) === '1';
        } catch {}
        document.querySelectorAll('#macroRightTabs button[data-mtab]').forEach(btn => {
          btn.addEventListener('click', () => setRightTab(btn.dataset.mtab));
        });
        document.querySelectorAll('#mhScopeGroup button[data-mhscope]').forEach(btn => {
          btn.addEventListener('click', () => setHistScope(btn.dataset.mhscope));
        });
        const secSel = $('mhSectorSelect');
        if (secSel) {
          secSel.innerHTML = HIST_SECTORS.map(s => `<option value="${s}">${s}</option>`).join('');
          secSel.value = mState.histSector;
          secSel.addEventListener('change', e => selectHistSector(e.target.value));
        }
        document.querySelectorAll('#mhRangeGroup button[data-mhr]').forEach(btn => {
          btn.addEventListener('click', () => {
            mState.histRange = btn.dataset.mhr;
            try { localStorage.setItem(HIST_LS_RANGE, mState.histRange); } catch {}
            applyHistRange(true);
          });
        });
        const rawBtn = $('mhRawToggle');
        if (rawBtn) rawBtn.addEventListener('click', () => {
          mState.histShowRaw = !mState.histShowRaw;
          try { localStorage.setItem(HIST_LS_RAW, mState.histShowRaw ? '1' : '0'); } catch {}
          updateHistRawToggle();
          drawHistoryChart(mState.histHoverIdx);
        });
        updateHistRangeButtons();
        updateHistRawToggle();
        updateHistHeader();
        bindHistSymbolEvents();
        bindHistChartEvents();
        setRightTab(mState.rightTab, { skipLoad: true });
      }

      function renderAllUnsafe() {
        const s = mState.sentiment || {}, v = mState.vix || {};
        if (!$('kpiSentScore')) return;

        setTxt('kpiSentScore', s.score != null ? Number(s.score).toFixed(1) : '--');
        setTxt('kpiSentRegime', s.regime || '--');
        const chgEl = $('kpiSentWeightedChg');
        if (chgEl) {
          if (s.weightedChgPct == null) { chgEl.textContent = '--%'; }
          else {
            const wChg = Number(s.weightedChgPct);
            chgEl.textContent = `${wChg >= 0 ? '+' : ''}${wChg.toFixed(2)}%`;
            chgEl.className = `text-base font-bold font-mono tabular-nums mt-0.5 ${wChg >= 0 ? 'text-rose-400' : 'text-emerald-400'}`;
          }
        }
        setTxt('kpiSentUpDown', s.upCount != null ? `涨${s.upCount}/跌${s.downCount || 0}` : '--/--');
        const sDate = s.snapshotDate || s.seriesDate || '';
        const sClock = s.capturedAt || (s.timestamp ? `${sDate ? sDate + ' ' : ''}${s.timestamp}` : '');
        setTxt('macroSentClock', sClock
          ? `${sClock}${s.fallback ? ' · 最近有效快照' : ''}`
          : `同步 ${mState.lastSyncAt ? mState.lastSyncAt.toTimeString().slice(0, 8) : '--'}`);

        const vixVal = mState.vixWeightMode === 'equal' ? v.equalVix : v.cvix;
        setTxt('kpiCvixVal', vixVal != null ? Number(vixVal).toFixed(2) : '--');
        setTxt('kpiCvixRegime', v.regime || '--');
        const dvEl = $('kpiCvixDelta');
        if (dvEl) {
          if (v.deltaCvix == null) { dvEl.textContent = '--'; }
          else {
            const dv = Number(v.deltaCvix);
            dvEl.textContent = `${dv >= 0 ? '+' : ''}${dv.toFixed(2)}`;
            dvEl.className = `text-[10px] font-mono tabular-nums ${dv >= 0 ? 'text-rose-400' : 'text-[#4BC5F4]'}`;
          }
        }
        setTxt('kpiCvixCoverage', v.coverage || '--/--');
        setTxt('kpiCvixInterval', v.scanner ? `${Math.round((v.scanner.intervalSec || 600) / 60)}m/轮` : '10m/轮');

        const la = (s.quadrants && s.quadrants.long_add) ? s.quadrants.long_add.count : 0;
        const sa = (s.quadrants && s.quadrants.short_add) ? s.quadrants.short_add.count : 0;
        setTxt('kpiBullBearRatio', s.quadrants ? `${la} 多 / ${sa} 空` : '-- / --');

        let sig = '中性观察 · 等待确认';
        if (s.score == null) sig = '--';
        else if (s.score <= 38 && (vixVal || 0) >= 24) sig = '弱情绪+升波 · 尾部保护';
        else if (s.score >= 62 && (vixVal || 0) >= 24) sig = '强情绪+升波 · 严控追涨';
        else if (s.score >= 62 && (vixVal || 0) < 24) sig = '强情绪+低波 · 顺势观察';
        else if (s.score <= 38 && (vixVal || 0) < 24) sig = '弱情绪+低波 · 防波动扩张';
        setTxt('kpiDivergenceTag', sig);

        const sub = s.subScores || {};
        const prevSub = mState.prevSub;
        const setBar = (txtId, barId, val) => {
          const n = Number(val ?? 50);
          setTxt(txtId, val == null ? '--' : n.toFixed(1));
          const b = $(barId); if (b) b.style.width = `${val == null ? 2 : Math.max(2, Math.min(100, n))}%`;
        };
        setBar('sentSubPrice', 'sentBarPrice', sub.priceMomentum);
        setBar('sentSubBehav', 'sentBarBehav', sub.capitalBehavior);
        setBar('sentSubBreadth', 'sentBarBreadth', sub.marketBreadth);

        // 边际变化（Δ 对比上一次真实快照）+ 加权贡献
        const setDelta = (id, curV, prevV) => {
          const el = $(id); if (!el) return;
          if (curV == null || prevV == null) { el.textContent = 'Δ--'; el.className = 'not-italic text-[9.5px] text-slate-500'; return; }
          const d = curV - prevV;
          el.textContent = `Δ${d >= 0 ? '+' : ''}${d.toFixed(1)}`;
          el.className = `not-italic text-[9.5px] ${Math.abs(d) < 0.05 ? 'text-slate-500' : (d > 0 ? 'text-rose-400' : 'text-emerald-400')}`;
        };
        setDelta('sentSubPriceDelta', sub.priceMomentum, prevSub ? prevSub.price : null);
        setDelta('sentSubBehavDelta', sub.capitalBehavior, prevSub ? prevSub.behav : null);
        setDelta('sentSubBreadthDelta', sub.marketBreadth, prevSub ? prevSub.breadth : null);

        const contrib = (w, val) => (val == null ? null : w * Number(val));
        const cP = contrib(0.40, sub.priceMomentum), cB = contrib(0.35, sub.capitalBehavior), cBr = contrib(0.25, sub.marketBreadth);
        setTxt('sentContribPrice', cP == null ? '贡献 -- 分' : `贡献 ${cP.toFixed(1)} 分`);
        setTxt('sentContribBehav', cB == null ? '贡献 -- 分' : `贡献 ${cB.toFixed(1)} 分`);
        setTxt('sentContribBreadth', cBr == null ? '贡献 -- 分' : `贡献 ${cBr.toFixed(1)} 分`);
        const sumV = (cP == null || cB == null || cBr == null) ? null : cP + cB + cBr;
        setTxt('sentFactorSum', sumV == null ? '合并 -- / 100' : `合并贡献 ${sumV.toFixed(1)} / 100`);

        // 三因子迷你走势：优先使用后端按交易日归档的持久化序列
        const sentSeries = Array.isArray(s.intradaySeries) ? s.intradaySeries : [];
        const spark = (id, seriesKey, memKey, color) => {
          const el = $(id); if (!el) return;
          let arr = sentSeries.map(q => q.subScores && q.subScores[seriesKey]).filter(x => Number.isFinite(x)).slice(-30);
          if (arr.length < 2) arr = mState.factorHist.map(h => h[memKey]).filter(x => Number.isFinite(x)).slice(-30);
          if (arr.length < 2) { el.innerHTML = '<span class="text-slate-600">·</span>'; return; }
          const min = Math.min(...arr), max = Math.max(...arr);
          const span = Math.max(1e-6, max - min);
          const W = 56, H = 12;
          const pts = arr.map((val, i) => `${(i / (arr.length - 1) * W).toFixed(1)},${(H - (val - min) / span * H).toFixed(1)}`).join(' ');
          el.innerHTML = `<svg viewBox="0 0 ${W} ${H}" width="56" height="12" preserveAspectRatio="none"><polyline points="${pts}" fill="none" stroke="${color}" stroke-width="1.2" stroke-linejoin="round" stroke-linecap="round"/></svg>`;
        };
        spark('sentSparkPrice', 'priceMomentum', 'price', '#4BC5F4');
        spark('sentSparkBehav', 'capitalBehavior', 'behav', '#EA5AA8');
        spark('sentSparkBreadth', 'marketBreadth', 'breadth', '#63E3C8');

        const foot = $('sentFactorFoot');
        if (foot) {
          const n = sentSeries.length;
          const tag = s.fallback ? '最近归档' : '今日归档';
          if (prevSub && s.score != null) {
            const ds = Number(s.score) - prevSub.score;
            foot.textContent = `边际: 较上次采样(${prevSub.ts || '--'}) Δ情绪 ${ds >= 0 ? '+' : ''}${ds.toFixed(1)} · ${tag} ${n} 点`;
          } else {
            foot.textContent = `边际: 等待下一次归档采样形成对比 · ${tag} ${n} 点`;
          }
        }

        const q = s.quadrants || {};
        [['long_add', 'quadLongAdd', 'text-rose-400'], ['short_add', 'quadShortAdd', 'text-[#4BC5F4]'],
         ['short_cover', 'quadShortCov', 'text-amber-300'], ['long_cover', 'quadLongCov', 'text-emerald-400']
        ].forEach(([key, pref, cls]) => {
          if (!q[key]) return;
          setTxt(`${pref}Count`, q[key].count);
          setTxt(`${pref}Flow`, `${q[key].flowYi >= 0 ? '+' : ''}${Number(q[key].flowYi || 0).toFixed(1)}亿`);
          renderQuadList(`${pref}List`, q[key].items, cls);
        });

        const sc = v.scanner || {};
        setTxt('macroVixWeightBadge', `权重: ${v.weightSource || '--'}`);
        setTxt('mvScanState', sc.scanning ? `后台扫描中 (${sc.progressDone}/${sc.progressTotal})` : '空闲待命');
        setTxt('mvLastDone', sc.lastFinished || v.timestamp || '--');
        const ms = v.methodStats || {};
        const hasMethodStats = ms.cboe_raw != null || ms.cboe_synth != null || ms.atm_fallback != null;
        setTxt('mvMethodStat', hasMethodStats
          ? `原盘${ms.cboe_raw || 0} / 合成${ms.cboe_synth || 0} / 兜底${ms.atm_fallback || 0}`
          : '--');
        setTxt('mvEqualRef', v.equalVix != null ? `${Number(v.equalVix).toFixed(2)}%` : '--');

        const fTag = $('macroSectorFilterTag');
        if (fTag) {
          if (mState.sectorFilter === 'ALL') fTag.classList.add('hidden');
          else { fTag.textContent = `已筛: ${mState.sectorFilter} ×`; fTag.classList.remove('hidden'); }
        }
        const vTag = $('macroVixFilterBadge');
        if (vTag) {
          if (mState.sectorFilter === 'ALL') vTag.classList.add('hidden');
          else { vTag.textContent = `板块 ${mState.sectorFilter} ×`; vTag.classList.remove('hidden'); }
        }

        const secVixMap = {};
        (v.sectors || []).forEach(x => { secVixMap[x.sector] = x.vix; });
        const secBody = $('macroSectorTableBody');
        if (secBody) {
          secBody.innerHTML = (s.sectors || []).map(x => {
            const sv = secVixMap[x.sector];
            const active = mState.sectorFilter === x.sector;
            return `
              <tr data-msec="${x.sector}" class="cursor-pointer transition ${active ? 'bg-[#172540]' : 'hover:bg-[#141C2E]/80'}">
                <td class="py-1.5 px-2 text-left font-semibold text-slate-200">${x.sector}</td>
                <td class="py-1.5 px-1 font-bold ${x.score >= 55 ? 'text-rose-400' : (x.score <= 45 ? 'text-[#4BC5F4]' : 'text-slate-300')}">${Number(x.score).toFixed(1)}</td>
                <td class="py-1.5 px-1 ${x.weightedChgPct >= 0 ? 'text-rose-400' : 'text-emerald-400'}">${x.weightedChgPct >= 0 ? '+' : ''}${Number(x.weightedChgPct).toFixed(2)}%</td>
                <td class="py-1.5 px-1 text-slate-300">${x.longAdd} / ${x.shortAdd}</td>
                <td class="py-1.5 px-2 font-bold text-[#EA5AA8]">${sv != null ? Number(sv).toFixed(2) : '--'}</td>
              </tr>
            `;
          }).join('');
          secBody.querySelectorAll('tr[data-msec]').forEach(tr => {
            tr.addEventListener('click', () => {
              mState.sectorFilter = mState.sectorFilter === tr.dataset.msec ? 'ALL' : tr.dataset.msec;
              renderAll();
              setRightTab('vix');
              window.QuantApp.toast(
                mState.sectorFilter === 'ALL' ? '已清除板块筛选 · 单品种 VIX 榜显示全部品种' : `已筛选板块：${mState.sectorFilter} · 单品种 VIX 榜`,
                'ok'
              );
            });
          });
        }

        renderVixRankTable();
        renderDualChart(mState.hoverIdx >= 0 ? mState.hoverIdx : -1);
      }

      function renderAll() {
        return window.QuantApp.safeMount('viewMacro', renderAllUnsafe, '情绪 × 商品VIX');
      }

      function setActive(isMacro) {
        mState.active = !!isMacro;
        if (mState.active) {
          fetchAll();
          if (!mState.pollTimer) mState.pollTimer = setInterval(() => { if (mState.active) fetchAll(); }, 10000);
          if (mState.rightTab === 'hist') {
            const scope = mState.histScope;
            const key = histCurrentKey();
            if (histDataMatches(mState.histData, scope, key)) {
              requestAnimationFrame(() => { drawHistoryChart(mState.histHoverIdx); updateHistKpis(); });
            } else {
              const cached = mState.histCache[histCacheKey(scope, key)];
              if (cached) applyHistData(cached);
              else if (!mState.histLoading && mState.histLoadingKey !== histCacheKey(scope, key)) loadHistory(scope, key);
            }
          } else if (mState.rightTab === 'vix') {
            renderVixRankTable();
          }
        }
      }

      function init() {
        const wSel = $('macroVixWeightSelect');
        if (wSel) wSel.addEventListener('change', e => { mState.vixWeightMode = e.target.value; renderAll(); });
        const bRef = $('btnMacroRefresh');
        if (bRef) bRef.addEventListener('click', async () => {
          const old = bRef.textContent;
          bRef.disabled = true; bRef.textContent = '同步中…';
          try {
            const ok = await fetchAll(true);
            let histOk = true;
            if (mState.rightTab === 'hist') {
              bRef.textContent = '回算中…';
              histOk = await loadHistory(mState.histScope, histCurrentKey(), true);
            }
            const allOk = ok && histOk;
            window.QuantApp.toast(
              allOk ? `宏观面板与历史视图已同步 · ${new Date().toTimeString().slice(0, 8)}` : '同步失败：8766/8765 未返回，已保留上次真实快照',
              allOk ? 'ok' : 'warn'
            );
          } finally { bRef.disabled = false; bRef.textContent = old; }
        });
        const bScan = $('btnTriggerVixScan');
        if (bScan) bScan.addEventListener('click', async () => {
          const cfg = window.QuantApp.AppController.getConfig();
          const optBase = window.QuantApp.DataEngine.isSameOrigin8765() ? '' : (cfg.optBase || 'http://127.0.0.1:8765').replace(/\/+$/, '');
          await fetch(`${optBase}/api/vix/scan`, { method: 'POST' }).catch(() => {});
          fetchAll();
        });
        const fTag = $('macroSectorFilterTag');
        if (fTag) fTag.addEventListener('click', () => { mState.sectorFilter = 'ALL'; renderAll(); });
        const vTag = $('macroVixFilterBadge');
        if (vTag) vTag.addEventListener('click', () => { mState.sectorFilter = 'ALL'; renderAll(); });
        const vSearch = $('macroVixSearch');
        if (vSearch) vSearch.addEventListener('input', e => { mState.vixSearch = e.target.value; renderVixRankTable(); });
        const vSort = $('macroVixSort');
        if (vSort) vSort.addEventListener('change', e => { mState.vixSort = e.target.value; renderVixRankTable(); });

        const dualToggle = $('macroDualOnlyIntraday');
        if (dualToggle) {
          dualToggle.addEventListener('click', () => {
            mState.onlyIntraday = !mState.onlyIntraday;
            mState.hoverIdx = -1;
            const hud = $('macroDualHoverHud');
            if (hud) hud.classList.add('hidden');
            renderDualChart(-1);
          });
        }

        const dualCanvas = $('canvasMacroDualTrend');
        const dualHud = $('macroDualHoverHud');
        if (dualCanvas && dualHud) {
          let hoverRaf = 0;
          let pendingEvent = null;
          const paintHover = () => {
            hoverRaf = 0;
            const ev = pendingEvent;
            if (!ev) return;
            const pts = mState.dualPoints || [];
            if (!pts.length) { dualHud.classList.add('hidden'); return; }
            const rect = dualCanvas.getBoundingClientRect();
            const mx = ev.clientX - rect.left;
            let best = 0, bestD = Infinity;
            pts.forEach((q, i) => {
              if (typeof q.x !== 'number') return;
              const d = Math.abs(q.x - mx);
              if (d < bestD) { bestD = d; best = i; }
            });
            mState.hoverIdx = best;
            renderDualChart(best);
            const hit = pts[best];
            const pal = window.QuantApp.getThemePalette();
            const sVal = hit.asOfScore;
            const vVal = hit.asOfVix;
            const scoreTxt = sVal ? Number(sVal.value).toFixed(1) : '--';
            const vixTxt = vVal ? Number(vVal.value).toFixed(2) + '%' : '--';
            const sTsTag = sVal && sVal.ts && sVal.ts !== hit.ts ? ` <span class="text-slate-500">(${sVal.ts})</span>` : '';
            const vTsTag = vVal && vVal.ts && vVal.ts !== hit.ts ? ` <span class="text-slate-500">(${vVal.ts})</span>` : '';
            const chgTxt = sVal && sVal.weightedChgPct != null
              ? `${Number(sVal.weightedChgPct) >= 0 ? '+' : ''}${Number(sVal.weightedChgPct).toFixed(2)}%`
              : '--';
            const regime = sVal && sVal.regime ? sVal.regime : '--';
            const offTag = hit.session === 'off' ? ' <span class="text-amber-300">· 盘后</span>' : '';
            dualHud.innerHTML = `<div class="text-white font-bold">${hit.ts}${offTag}</div>
              <div style="color:${pal.cyan}">市场情绪指数: ${scoreTxt}${sTsTag}</div>
              <div style="color:${pal.rose}">商品 VIX: ${vixTxt}${vTsTag}</div>
              <div class="text-slate-300">资金加权涨跌: ${chgTxt} · 状态: ${regime}</div>`;
            dualHud.classList.remove('hidden');
            const parentRect = dualCanvas.parentElement.getBoundingClientRect();
            const hw = dualHud.offsetWidth;
            const hh = dualHud.offsetHeight;
            let left = ev.clientX - parentRect.left + 14;
            let top = ev.clientY - parentRect.top + 12;
            if (left + hw > parentRect.width - 6) left = ev.clientX - parentRect.left - hw - 14;
            if (top + hh > parentRect.height - 6) top = parentRect.height - hh - 8;
            dualHud.style.left = `${Math.max(6, left)}px`;
            dualHud.style.top = `${Math.max(6, top)}px`;
          };
          dualCanvas.addEventListener('mousemove', ev => {
            pendingEvent = { clientX: ev.clientX, clientY: ev.clientY };
            if (!hoverRaf) hoverRaf = requestAnimationFrame(paintHover);
          });
          dualCanvas.addEventListener('mouseleave', () => {
            pendingEvent = null;
            if (hoverRaf) { cancelAnimationFrame(hoverRaf); hoverRaf = 0; }
            mState.hoverIdx = -1;
            dualHud.classList.add('hidden');
            renderDualChart(-1);
          });
        }

        window.QuantApp.onResizeDebounced(() => {
          if (!mState.active) return;
          renderDualChart(mState.hoverIdx >= 0 ? mState.hoverIdx : -1);
          if (mState.rightTab === 'hist' && mState.histData) drawHistoryChart(mState.histHoverIdx);
        });
        initHistControls();
        setTimeout(() => fetchAll(), 1800);
      }

      function refreshTheme() {
        if (!mState.active) return;
        renderDualChart(mState.hoverIdx >= 0 ? mState.hoverIdx : -1);
        if (mState.rightTab === 'hist' && mState.histData) drawHistoryChart(mState.histHoverIdx);
      }

      // 轮询/手动刷新防重叠：慢请求未返回时跳过新请求，杜绝乱序覆盖与重复渲染
      const _rawFetchAll = fetchAll;
      let macroInflight = false;
      fetchAll = async function (manual) {
        if (macroInflight) return;
        macroInflight = true;
        try { await _rawFetchAll(manual); } finally { macroInflight = false; }
      };

      return { init, setActive, fetchAll, refreshTheme };
    })();
