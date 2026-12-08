'use strict';

    /* -------------------- 5.76 全球宏观 × 国内库存周期模块 (v2.0 彻底重构) -------------------- */
    window.QuantApp = window.QuantApp || {};
    window.QuantApp.GlobalMacroModule = (() => {
      const $ = id => document.getElementById(id);
      const round2 = v => Math.round(Number(v || 0) * 100) / 100;

      const gState = {
        active: false,
        subView: 'rates',        // 'rates' | 'inventory'
        ratesTab: 'curve',       // 'curve' | 'spread' | 'fisher'
        fedTab: 'fomc',          // 默认展示真实政策利率路径，而非无源隐含概率
        compare: '1M',
        mode: 'real',            // 'real' | 'nominal'
        focusedIndustry: null,   // nbsCode | null
        live8767: false,
        loading: false,
        pollTimer: null,
        overview: null, rates: null, credit: null, fed: null, inventory: null,
        flowData: null, vixData: null,
        hitCredit: [], hitInv: [], invHoverIdx: null, invHitMap: null
      };

      const cfgBase = key => (window.QuantApp.AppController.getConfig()[key] || '').replace(/\/+$/, '');

      /* ---------- 仿真兜底数据（完整支持 1W/1M/3M/1Y 与 实际/名义库存切换） ---------- */
      function buildSimBundle() {
        const mult = { '1W': 0.35, '1M': 1.0, '3M': 2.1, '1Y': 3.4 }[gState.compare] || 1.0;
        const tenors = ['1M', '3M', '6M', '1Y', '2Y', '3Y', '5Y', '7Y', '10Y', '20Y', '30Y'];
        const cur = [4.32, 4.38, 4.41, 4.36, 4.18, 4.12, 4.16, 4.24, 4.34, 4.58, 4.52];
        const baseShift = [-0.04, -0.05, -0.06, -0.08, -0.14, -0.13, -0.10, -0.08, -0.06, -0.03, -0.02];
        const baseline = cur.map((v, i) => round2(v + baseShift[i] * mult));
        const deltaBp = cur.map((v, i) => Math.round((v - baseline[i]) * 100));
        const d10 = cur[8], d2 = cur[4], sp102 = round2(d10 - d2);
        const d10Delta = deltaBp[8], spDelta = deltaBp[8] - deltaBp[4];
        const rateRegime = d10Delta >= 0
          ? (spDelta >= 0 ? 'BEAR_STEEPENER' : 'BEAR_FLATTENER')
          : (spDelta >= 0 ? 'BULL_STEEPENER' : 'BULL_FLATTENER');
        const regimeLabels = {
          BULL_STEEPENER: '牛陡（降息交易·短端下更快）',
          BEAR_STEEPENER: '熊陡（再通胀/财政溢价）',
          BULL_FLATTENER: '牛平（避险/衰退定价）',
          BEAR_FLATTENER: '熊平（鹰派紧缩·短端上更快）'
        };

        const months12 = Array.from({ length: 12 }, (_, i) => {
          const d = new Date(); d.setMonth(d.getMonth() - (11 - i));
          return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}`;
        });

        const rates = {
          source: 'sim_treasury', asOf: new Date().toISOString().slice(0, 10),
          tenors, current: cur, baseline, deltaBp,
          spread10y2y: sp102, spread10y3m: round2(d10 - cur[1]),
          real10y: 2.04, breakeven10y: 2.30,
          history: {
            spread10y2y: months12.map((m, i) => ({ month: m, value: round2(-0.42 + i * 0.055 + Math.sin(i * 0.7) * 0.08) })),
            spread10y3m: months12.map((m, i) => ({ month: m, value: round2(-0.85 + i * 0.075 + Math.cos(i * 0.6) * 0.10) })),
            real10y: months12.map((m, i) => ({ month: m, value: round2(1.85 + Math.sin(i * 0.5) * 0.25) })),
            breakeven10y: months12.map((m, i) => ({ month: m, value: round2(2.22 + Math.cos(i * 0.45) * 0.12) }))
          }
        };

        const rawBuckets = [
          ['AAA', 36, 22], ['AA', 52, 28], ['A', 78, 34], ['BBB', 118, 42],
          ['IG', 92, 36], ['BB', 196, 48], ['B', 318, 56], ['HY', 312, 52], ['CCC', 745, 74]
        ];
        const buckets = rawBuckets.map(([bucket, curBp, pct], idx) => ({
          bucket,
          currentBp: curBp,
          deltaBpVsCompare: Math.round((Math.sin(idx * 1.1) * 14 + (idx > 5 ? 8 : -3)) * mult),
          percentile3y: pct,
          severity: pct >= 70 ? 'stress' : (pct >= 45 ? 'warn' : 'safe')
        }));
        const credit = {
          source: 'sim_fred_oas', asOf: rates.asOf,
          creditState: buckets.some(b => b.severity === 'stress') ? '低评级信用分化' : '信用整体宽松',
          buckets,
          issuers: [
            { name: 'US Treasury Benchmark', rating: 'AAA', oasBp: 0, note: '无风险定价锚' },
            { name: 'Apple / Microsoft Corp', rating: 'AA', oasBp: 48, note: '现金流稳健·紧利差' },
            { name: 'ExxonMobil / Chevron', rating: 'AA-', oasBp: 66, note: '跟随原油盈利周期' },
            { name: 'BHP / Rio Tinto Fin', rating: 'A', oasBp: 89, note: '矿业资本开支克制' },
            { name: 'Ford Motor Credit', rating: 'BBB-', oasBp: 162, note: '堕落天使边缘观察' },
            { name: 'Occidental Petroleum', rating: 'BB+', oasBp: 215, note: '高贝塔能源债' },
            { name: 'US High Yield CCC Basket', rating: 'CCC', oasBp: 745, note: '再融资压力敏感区' }
          ]
        };

        const fed = {
          source: 'sim_fed_dxy', asOf: rates.asOf,
          dxyCurrent: 103.6, dxyChange1W: 0.42, dxyDriver: '美欧利差驱动',
          dxySeries: Array.from({ length: 45 }, (_, i) => ({
            date: new Date(Date.now() - (44 - i) * 86400000).toISOString().slice(5, 10),
            dxy: round2(102.2 + Math.sin(i / 6.5) * 1.6 + i * 0.03)
          })),
          eur2ySpreadSeries: Array.from({ length: 45 }, (_, i) => ({
            date: new Date(Date.now() - (44 - i) * 86400000).toISOString().slice(5, 10),
            spreadPct: round2(1.45 + Math.sin(i / 6.5 - 0.3) * 0.28 + i * 0.005)
          })),
          fomcMeetings: [
            { date: '2026-12-16', daysTo: 12, impliedRateTargetPct: 4.18, cutProbPct: 24, holdProbPct: 72, hikeProbPct: 4 },
            { date: '2027-01-27', daysTo: 54, impliedRateTargetPct: 4.02, cutProbPct: 46, holdProbPct: 51, hikeProbPct: 3 },
            { date: '2027-03-17', daysTo: 103, impliedRateTargetPct: 3.85, cutProbPct: 62, holdProbPct: 36, hikeProbPct: 2 },
            { date: '2027-05-05', daysTo: 152, impliedRateTargetPct: 3.72, cutProbPct: 70, holdProbPct: 28, hikeProbPct: 2 }
          ],
          nextFomcDays: 12,
          econReleases: [
            { name: '非农就业 NFP', unit: '万', previous: 18.4, consensus: 16.0, actual: 17.2, surprise: 1.2, hawkish: true },
            { name: '失业率 UNRATE', unit: '%', previous: 4.2, consensus: 4.2, actual: 4.3, surprise: 0.1, hawkish: false },
            { name: '核心 CPI YoY', unit: '%', previous: 2.7, consensus: 2.6, actual: 2.6, surprise: 0.0, hawkish: false },
            { name: '核心 PCE YoY', unit: '%', previous: 2.6, consensus: 2.5, actual: 2.5, surprise: 0.0, hawkish: false },
            { name: 'ISM 制造业 PMI', unit: '', previous: 48.1, consensus: 48.5, actual: 49.2, surprise: 0.7, hawkish: true },
            { name: '零售销售 MoM', unit: '%', previous: 0.4, consensus: 0.3, actual: 0.5, surprise: 0.2, hawkish: true },
            { name: '初请失业金', unit: '万', previous: 21.8, consensus: 22.0, actual: 22.6, surprise: 0.6, hawkish: false }
          ]
        };

        const rawInds = [
          ['210402', '黑色金属冶炼和压延加工业', '黑色系', ['RB', 'HC', 'I', 'J', 'JM', 'SS', 'SF', 'SM'], 1.4, -2.1],
          ['210403', '有色金属冶炼和压延加工业', '有色金属', ['CU', 'AL', 'ZN', 'NI', 'SN', 'AO', 'BC'], 4.2, 1.8],
          ['210601', '化学原料和化学制品制造业', '能源化工', ['TA', 'MA', 'PP', 'L', 'V', 'EB', 'PX', 'SH', 'UR'], 2.8, 2.5],
          ['210501', '农副食品加工业', '油脂油料', ['P', 'M', 'Y', 'OI', 'RM', 'A', 'B'], -1.2, 2.2],
          ['210701', '食品制造业', '农副软商', ['C', 'CS', 'JD', 'LH', 'AP', 'SR', 'CF'], 1.6, -1.4],
          ['210801', '非金属矿物制品业', '新能源/建材', ['SA', 'FG'], -2.8, -2.4],
          ['210602', '石油煤炭及其他燃料加工业', '能源化工', ['SC', 'FU', 'LU', 'PG', 'BU'], -1.8, -1.6],
          ['211003', '电气机械与锂电新材料', '新能源/建材', ['LC', 'SI', 'PS'], 3.1, -0.9]
        ];
        const industries = rawInds.map(([nbsCode, name, mappedSector, mappedSymbols, endRev, endRealInv], idx) => {
          const trajectory = months12.map((m, i) => {
            const t = i / 11;
            const ang = idx * 0.9 + t * 1.4;
            const revYoY = round2(endRev * (0.4 + 0.6 * t) + Math.sin(ang) * 1.1);
            const ppiYoY = round2(-1.4 + Math.cos(ang * 0.8) * 1.2);
            const realInvYoY = round2(endRealInv * (0.35 + 0.65 * t) + Math.cos(ang) * 0.9);
            const invYoY = round2(realInvYoY + ppiYoY * 0.6);
            return { month: m, revYoY, invYoY, ppiYoY, realInvYoY };
          });
          const last = trajectory[trajectory.length - 1];
          const yVal = gState.mode === 'nominal' ? last.invYoY : last.realInvYoY;
          const phase = last.revYoY >= 0
            ? (yVal >= 0 ? '主动补库' : '被动去库')
            : (yVal >= 0 ? '被动补库' : '主动去库');
          return { nbsCode, name, mappedSector, mappedSymbols, phase, trajectory };
        });

        const overview = {
          source: 'sim_overview',
          asOf: new Date().toTimeString().slice(0, 5),
          kpis: {
            d10Now: d10, d2Now: d2, spread10y2yNow: sp102,
            real10y: rates.real10y, breakeven10y: rates.breakeven10y,
            hyOasBp: 312, igOasBp: 92, hyPercentile3y: 52,
            dxyCurrent: fed.dxyCurrent, dxyChange1W: fed.dxyChange1W,
            rateRegime, rateRegimeLabel: regimeLabels[rateRegime],
            creditState: credit.creditState,
            nextFomcDays: fed.nextFomcDays,
            nextFomcImplied: fed.fomcMeetings[0]
          },
          signals: ['短端贴现锚定·有色与能化看库存弹性', '高收益债利差温和·暂无衰退冲击']
        };

        return { overview, rates, credit, fed, inventory: { source: 'sim_nbs', mode: gState.mode, asOf: rates.asOf, industries } };
      }

      async function fetchJsonSafe(url, ms = 30000) {
        const ctrl = new AbortController();
        const tid = setTimeout(() => ctrl.abort(), ms);
        try {
          const r = await fetch(url, { cache: 'no-store', signal: ctrl.signal });
          return r.ok ? await r.json() : null;
        } catch { return null; } finally { clearTimeout(tid); }
      }

      async function fetchAll(manual = false) {
        if (gState.loading) { if (manual) window.QuantApp.toast('正在同步中，请稍候…', 'info'); return false; }
        gState.loading = true;
        const mBase = cfgBase('macroBase') || 'http://127.0.0.1:8767';
        const fBase = cfgBase('flowBase') || 'http://127.0.0.1:8766';
        const oBase = window.QuantApp.DataEngine.isSameOrigin8765() ? '' : (cfgBase('optBase') || 'http://127.0.0.1:8765');
        try {
          const [ov, fl, vx] = await Promise.all([
            fetchJsonSafe(`${mBase}/api/macro/overview?compare=${gState.compare}`),
            fetchJsonSafe(`${fBase}/api/flow`),
            fetchJsonSafe(`${oBase}/api/vix`)
          ]);

          gState.live8767 = !!(ov && ov.kpis);
          // 宏观页只呈现真实接口；断线保留上一次真实快照，不回填随机仿真值
          if (ov && ov.kpis) {
            gState.overview = ov;
            // 同源宏观快照一次渲染，避免为四张图重复请求同一批外部数据
            if (ov.rates) gState.rates = ov.rates;
            if (ov.credit) gState.credit = ov.credit;
            if (ov.fed) gState.fed = ov.fed;
            if (ov.inventory) gState.inventory = ov.inventory;
          }
          if (!gState.overview && !ov) {
            $('gMacroDiagnosticBar').innerHTML = '<span class="text-amber-300">宏观服务连接中，未获取真实数据前不生成方向信号。</span>';
          }
          gState.flowData = fl;
          gState.vixData = vx;

          updateStatusBadges();
          if (gState.active) requestAnimationFrame(() => render());
          return !!(ov && ov.kpis);
        } finally {
          gState.loading = false;
        }
      }

      function updateStatusBadges() {
        const dot = $('gMacroStatusDot'), txt = $('gMacroStatusText'), clk = $('gMacroClock'), navDot = $('navGlobalMacroDot'), navMini = $('navGlobalMacroMini');
        if (dot && txt) {
          dot.className = gState.live8767 ? 'w-2 h-2 rounded-full bg-emerald-400 dot-emerald shrink-0' : 'w-2 h-2 rounded-full bg-amber-400 dot-amber shrink-0';
          txt.className = gState.live8767 ? 'font-semibold text-emerald-400 truncate' : 'font-semibold text-amber-300 truncate';
          txt.textContent = gState.live8767 ? '真实宏观 · FRED / 东方财富' : (gState.overview ? '连接中断 · 上次真实快照' : '真实宏观连接中');
        }
        if (clk) clk.textContent = new Date().toTimeString().slice(0, 5);
        if (navDot) navDot.className = gState.live8767 ? 'w-1.5 h-1.5 rounded-full bg-emerald-400' : 'w-1.5 h-1.5 rounded-full bg-[#FB7185]';
        if (navMini && gState.overview && gState.overview.kpis) {
          const k = gState.overview.kpis;
          const sp = Number(k.spread10y2yNow || 0);
          const regShort = (k.rateRegimeLabel || '').slice(0, 2) || '--';
          navMini.textContent = `${regShort} ${sp >= 0 ? '+' : ''}${Math.round(sp * 100)}bp`;
        }
      }

      /* ---------- 顶部状态诊断条 & 6 格 KPI ---------- */
      function renderHeaderSummary() {
        const ov = gState.overview;
        if (!ov || !ov.kpis) return;
        const k = ov.kpis;
        const nv = (v) => (v == null || (typeof v === 'number' && isNaN(v))) ? '--' : v;
        const regColor = k.rateRegime === 'BEAR_STEEPENER' ? '#FB7185'
          : k.rateRegime === 'BULL_STEEPENER' ? '#34D399'
          : k.rateRegime === 'BULL_FLATTENER' ? '#4BC5F4' : '#FBBF24';

        const inds = (gState.inventory && gState.inventory.industries) || [];
        const phaseCount = {};
        inds.forEach(x => { phaseCount[x.phase] = (phaseCount[x.phase] || 0) + 1; });
        const dominantPhase = Object.entries(phaseCount).sort((a, b) => b[1] - a[1])[0]?.[0] || '--';

        const bar = $('gMacroDiagnosticBar');
        if (bar) {
          bar.innerHTML = `
            <div class="flex flex-wrap items-center gap-2 font-semibold">
              <span class="px-2 py-0.5 rounded bg-[#141C2E] border border-[#24324B] flex items-center gap-1.5">
                <i class="w-1.5 h-1.5 rounded-full" style="background:${regColor}"></i>
                <span class="text-white">利率: ${k.rateRegimeLabel || k.rateRegime}</span>
              </span>
              <span class="px-2 py-0.5 rounded bg-[#141C2E] border border-[#24324B] text-[#63E3C8]">信用: ${k.creditState || '--'}</span>
              <span class="px-2 py-0.5 rounded bg-[#141C2E] border border-[#24324B] text-[#EA5AA8]">广义美元 ${nv(k.dxyCurrent)}${k.dxyChange1W == null ? '' : ` · 周 ${k.dxyChange1W >= 0 ? '+' : ''}${Number(k.dxyChange1W).toFixed(2)}`}</span>
              <span class="px-2 py-0.5 rounded bg-[#141C2E] border border-[#24324B] text-[#A78BFA]">中国 PMI ${nv(k.chinaPmi)}${k.chinaPmiPrev == null ? '' : ` · 前值 ${nv(k.chinaPmiPrev)}`}</span>
            </div>
            <div class="text-[10.5px] font-mono text-slate-400">
              ${(ov.signals && ov.signals[0]) ? `核心传导: <b class="text-amber-300">${ov.signals[0]}</b>` : ''}
            </div>
          `;
        }

        const grid = $('gMacroKpiGrid');
        if (grid) {
          const card = (t, main, sub, cls, tag) => `
            <div class="bg-[#0A0D14] border border-[#1E273B] rounded-lg px-2.5 py-1.5">
              <div class="flex items-center justify-between text-[9.5px] text-slate-400"><span>${t}</span><span class="font-mono text-[9px] text-slate-500">${tag}</span></div>
              <div class="text-[13.5px] font-bold font-mono tabular-nums mt-0.5 ${cls}">${main}</div>
              <div class="text-[9.5px] font-mono text-slate-400 truncate mt-0.5">${sub}</div>
            </div>`;
          const spBp = Math.round(Number(k.spread10y2yNow || 0) * 100);
          const nf = (v, digits = 2) => v == null ? '--' : Number(v).toFixed(digits);
          const rateNote = gState.rates?.note?.includes('非中国 PPI') ? 'FRED TIPS / BEI' : '真实通胀代理';
          grid.innerHTML = [
            card('美债 10Y / 2Y', `${nf(k.d10Now)}% / ${nf(k.d2Now)}%`, `10Y-2Y: ${spBp >= 0 ? '+' : ''}${spBp}bp · ${gState.compare}变动`, 'text-white', gState.rates?.asOf || '--'),
            card('10Y 费雪拆解', `实际 ${nf(k.real10y)}%`, `盈亏平衡通胀 ${nf(k.breakeven10y)}%`, 'text-[#4BC5F4]', rateNote),
            card('HY / IG 信用利差', `${nv(k.hyOasBp)} / ${nv(k.igOasBp)} bp`, `HY 三年分位 ${nv(k.hyPercentile3y)}%`, (k.hyPercentile3y ?? 0) >= 75 ? 'text-rose-400' : 'text-[#63E3C8]', 'ICE BofA'),
            card('广义美元指数', nf(k.dxyCurrent), `周变动 ${nf(k.dxyChange1W)} 点 · 非 ICE DXY`, 'text-[#EA5AA8]', 'FRED'),
            card('中国需求 × 通胀', `PMI ${nf(k.chinaPmi, 1)}`, `CPI ${nf(k.chinaCpiYoY, 1)}% · PPI ${nf(k.ppiYoY, 1)}%`, 'text-[#A78BFA]', '月度'),
            card('政策利率 / 下次 FOMC', `${nf(k.fedFundsRateLatest)}%`, k.nextFomcDays == null ? 'CME 隐含概率未接入' : `${k.nextFomcDays} 天后 · 不伪造概率`, 'text-amber-300', '已公布')
          ].join('');
        }
      }

      /* ---------- 通用高清 Canvas 初始化（彻底杜绝 0×0 与模糊） ---------- */
      function prepCanvas(canvasId) {
        const c = $(canvasId);
        if (!c) return null;
        const rect = c.getBoundingClientRect();
        if (rect.width < 30 || rect.height < 30) return null;
        const dpr = Math.min(window.devicePixelRatio || 1, 2);
        c.width = Math.round(rect.width * dpr);
        c.height = Math.round(rect.height * dpr);
        const ctx = c.getContext('2d');
        ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
        ctx.clearRect(0, 0, rect.width, rect.height);
        return { ctx, w: rect.width, h: rect.height };
      }

      function drawEmpty(ctx, w, h, title, subtitle = '') {
        const p = window.QuantApp.getThemePalette();
        ctx.textAlign = 'center';
        ctx.fillStyle = p.secondary;
        ctx.font = '600 12px Inter, sans-serif';
        ctx.fillText(title, w / 2, h / 2 - 7);
        if (subtitle) { ctx.fillStyle = p.tick; ctx.font = '10px Inter, sans-serif'; ctx.fillText(subtitle, w / 2, h / 2 + 13); }
      }

      function drawFrame(ctx, w, h, pad, minY, maxY, formatter = v => v.toFixed(1), rows = 4) {
        const p = window.QuantApp.getThemePalette();
        ctx.font = '10px "JetBrains Mono", monospace';
        ctx.lineWidth = 1;
        for (let i = 0; i <= rows; i++) {
          const y = pad.t + (h - pad.t - pad.b) * i / rows;
          const val = maxY - (maxY - minY) * i / rows;
          ctx.strokeStyle = p.grid;
          ctx.beginPath(); ctx.moveTo(pad.l, y); ctx.lineTo(w - pad.r, y); ctx.stroke();
          ctx.fillStyle = p.tick; ctx.textAlign = 'right';
          ctx.fillText(formatter(val), pad.l - 8, y + 3);
        }
        ctx.strokeStyle = p.zeroLine;
        ctx.beginPath(); ctx.moveTo(pad.l, pad.t); ctx.lineTo(pad.l, h - pad.b); ctx.lineTo(w - pad.r, h - pad.b); ctx.stroke();
      }

      function drawSeries(ctx, arr, toX, toY, color, key = 'value', dashed = false) {
        const valid = arr.map((v, i) => ({ v: typeof v === 'number' ? v : v?.[key], i })).filter(x => typeof x.v === 'number' && Number.isFinite(x.v));
        if (!valid.length) return;
        ctx.strokeStyle = color; ctx.lineWidth = 2; ctx.setLineDash(dashed ? [5, 4] : []);
        ctx.beginPath();
        valid.forEach((x, j) => { const px = toX(x.i), py = toY(x.v); if (!j) ctx.moveTo(px, py); else ctx.lineTo(px, py); });
        ctx.stroke(); ctx.setLineDash([]);
        const last = valid[valid.length - 1];
        ctx.fillStyle = color; ctx.beginPath(); ctx.arc(toX(last.i), toY(last.v), 4, 0, Math.PI * 2); ctx.fill();
        ctx.strokeStyle = '#0A0D14'; ctx.lineWidth = 1.5; ctx.stroke();
      }

      function drawLegend(ctx, items, x, y) {
        ctx.font = '10px Inter, sans-serif'; ctx.textAlign = 'left';
        items.forEach(([label, color, dashed]) => {
          ctx.strokeStyle = color; ctx.lineWidth = 2; ctx.setLineDash(dashed ? [4, 3] : []);
          ctx.beginPath(); ctx.moveTo(x, y - 3); ctx.lineTo(x + 18, y - 3); ctx.stroke(); ctx.setLineDash([]);
          ctx.fillStyle = window.QuantApp.getThemePalette().secondary; ctx.fillText(label, x + 24, y);
          x += ctx.measureText(label).width + 52;
        });
      }

      /* ---------- 图 1：美债期限结构(同轴双曲线 + 独立Δbp副图) / 利差 / 费雪拆解 ---------- */
      function renderRates(hoverIdx = -1) {
        const box = prepCanvas('canvasGRates');
        const rd = gState.rates;
        if (!box || !rd) return;
        const { ctx, w, h } = box;
        const p = window.QuantApp.getThemePalette();

        if (gState.ratesTab === 'curve') {
          const tenors = rd.tenors || [];
          const cur = rd.current || [];
          const base = rd.baseline || [];
          const dbp = rd.deltaBp || tenors.map((_, i) => Math.round(((cur[i] || 0) - (base[i] || 0)) * 100));
          const n = tenors.length;
          if (!n) return;

          const pad = { l: 56, r: 20, t: 34, b: 27 };
          const pw = w - pad.l - pad.r;
          const hasBaseline = base.some(v => typeof v === 'number');
          const topH = Math.max(76, (h - pad.t - pad.b) * (hasBaseline ? 0.65 : 0.92));
          const botTop = pad.t + topH + 22;
          const botH = Math.max(30, h - botTop - pad.b);

          const allY = [...cur, ...(hasBaseline ? base : [])].filter(v => typeof v === 'number' && Number.isFinite(v));
          if (!allY.length) { drawEmpty(ctx, w, h, '暂无真实美债收益率'); return; }
          const yTicks = window.QuantApp.ChartKit.niceTicks(Math.min(...allY), Math.max(...allY), 5);
          const minY = yTicks[0], maxY = yTicks[yTicks.length - 1];
          const toX = i => (n <= 1 ? pad.l + pw / 2 : pad.l + (i / (n - 1)) * pw);
          // 顶部主图：让 drawYAxis 的绘图区高度 = topH
          const topPad = { l: pad.l, r: pad.r, t: pad.t, b: h - pad.t - topH };
          const toY = window.QuantApp.ChartKit.drawYAxis(ctx, topPad, w, h, yTicks, v => v.toFixed(2) + '%', p.tick);

          const curPts = cur.map((v, i) => (typeof v === 'number' && Number.isFinite(v)) ? { x: toX(i), y: toY(v), i } : null).filter(Boolean);
          if (curPts.length > 1) window.QuantApp.ChartKit.fillArea(ctx, curPts, pad.t + topH, 'rgba(75,197,244,0.16)', 'rgba(75,197,244,0)');
          if (hasBaseline) {
            const basePts = base.map((v, i) => (typeof v === 'number' && Number.isFinite(v)) ? { x: toX(i), y: toY(v) } : null).filter(Boolean);
            window.QuantApp.ChartKit.strokePath(ctx, basePts, p.baseline, { width: 1.6, dashed: true, dot: false });
          }
          window.QuantApp.ChartKit.strokePath(ctx, curPts, p.cyan, { width: 2.2, dot: false });
          cur.forEach((v, i) => {
            if (typeof v !== 'number' || !Number.isFinite(v)) return;
            ctx.fillStyle = i === hoverIdx ? p.pink : '#0A0D14'; ctx.strokeStyle = p.cyan; ctx.lineWidth = 1.5;
            ctx.beginPath(); ctx.arc(toX(i), toY(v), i === hoverIdx ? 4.5 : 3, 0, Math.PI * 2); ctx.fill(); ctx.stroke();
          });

          if (hasBaseline) {
            const maxAbsBp = Math.max(10, ...dbp.filter(v => typeof v === 'number').map(v => Math.abs(v)));
            const zeroY = botTop + botH * 0.5;
            ctx.strokeStyle = p.zeroLine; ctx.beginPath(); ctx.moveTo(pad.l, zeroY); ctx.lineTo(w - pad.r, zeroY); ctx.stroke();
            ctx.fillStyle = p.tick; ctx.textAlign = 'left'; ctx.font = '10px Inter, sans-serif'; ctx.fillText(`相对${gState.compare}前变动 (bp)`, pad.l, botTop - 7);
            const bw = Math.max(6, Math.min(22, (pw / n) * 0.5));
            dbp.forEach((v, i) => {
              if (typeof v !== 'number') return;
              const cx = toX(i), bh = (Math.abs(v) / maxAbsBp) * (botH * 0.44);
              ctx.fillStyle = v >= 0 ? 'rgba(244,63,94,0.76)' : 'rgba(52,211,153,0.76)';
              ctx.beginPath(); ctx.roundRect(cx - bw / 2, v >= 0 ? zeroY - bh : zeroY, bw, Math.max(1.5, bh), 2); ctx.fill();
            });
          }
          // x 轴期限标签（全部显示，期限短不拥挤）
          ctx.fillStyle = p.secondary; ctx.textAlign = 'center'; ctx.font = '9px "JetBrains Mono", monospace';
          tenors.forEach((t, i) => ctx.fillText(t, toX(i), h - 7));
          if (hoverIdx >= 0 && hoverIdx < n) {
            const hx = toX(hoverIdx); ctx.strokeStyle = p.secondary; ctx.setLineDash([3, 3]);
            ctx.beginPath(); ctx.moveTo(hx, pad.t); ctx.lineTo(hx, h - pad.b); ctx.stroke(); ctx.setLineDash([]);
          }
          drawLegend(ctx, [[`当前 · ${rd.asOf || '--'}`, p.cyan], ...(hasBaseline ? [[`${gState.compare}前`, p.baseline, true]] : [])], pad.l, 14);
        } else {
          const hist = rd.history || {};
          const s1 = gState.ratesTab === 'spread' ? (hist.spread10y2y || []) : (hist.real10y || []);
          const s2 = gState.ratesTab === 'spread' ? (hist.spread10y3m || []) : (hist.breakeven10y || []);
          const lbl1 = gState.ratesTab === 'spread' ? '10Y-2Y 利差' : '10Y 实际利率(TIPS)';
          const lbl2 = gState.ratesTab === 'spread' ? '10Y-3M 利差' : '10Y 通胀预期(BEI)';
          const n = Math.max(s1.length, s2.length);
          if (!n) { drawEmpty(ctx, w, h, '暂无真实历史序列'); return; }

          const pad = { l: 52, r: 18, t: 24, b: 24 };
          const pw = w - pad.l - pad.r;
          const allV = [...s1, ...s2].map(x => x.value).filter(v => typeof v === 'number' && Number.isFinite(v));
          if (gState.ratesTab === 'spread') allV.push(0);
          const yTicks = window.QuantApp.ChartKit.niceTicks(Math.min(...allV), Math.max(...allV), 5);
          const minY = yTicks[0], maxY = yTicks[yTicks.length - 1];
          const toX = i => (n <= 1 ? pad.l + pw / 2 : pad.l + (i / (n - 1)) * pw);
          const toY = window.QuantApp.ChartKit.drawYAxis(ctx, pad, w, h, yTicks, v => v.toFixed(2) + '%', p.tick);

          if (gState.ratesTab === 'spread') {
            const zy = toY(0);
            if (zy >= pad.t && zy <= pad.t + (h - pad.t - pad.b)) {
              ctx.fillStyle = 'rgba(244,63,94,0.08)';
              ctx.fillRect(pad.l, zy, pw, Math.max(0, pad.t + (h - pad.t - pad.b) - zy));
              ctx.strokeStyle = p.rose; ctx.setLineDash([4, 3]);
              ctx.beginPath(); ctx.moveTo(pad.l, zy); ctx.lineTo(w - pad.r, zy); ctx.stroke(); ctx.setLineDash([]);
            }
          }
          const pts1 = s1.map((pt, i) => (typeof pt.value === 'number' && Number.isFinite(pt.value)) ? { x: toX(i), y: toY(pt.value) } : null).filter(Boolean);
          const pts2 = s2.map((pt, i) => (typeof pt.value === 'number' && Number.isFinite(pt.value)) ? { x: toX(i), y: toY(pt.value) } : null).filter(Boolean);
          window.QuantApp.ChartKit.strokePath(ctx, pts1, p.cyan, { width: 2 });
          window.QuantApp.ChartKit.strokePath(ctx, pts2, p.pink, { width: 2 });
          // 末端最新值标签
          if (pts1.length) { const l = pts1[pts1.length - 1]; ctx.fillStyle = p.cyan; ctx.font = '600 9px "JetBrains Mono", monospace'; ctx.textAlign = 'left'; ctx.fillText(s1[s1.length - 1].value.toFixed(2), l.x + 5, l.y + 3); }
          if (pts2.length) { const l = pts2[pts2.length - 1]; ctx.fillStyle = p.pink; ctx.font = '600 9px "JetBrains Mono", monospace'; ctx.textAlign = 'left'; ctx.fillText(s2[s2.length - 1].value.toFixed(2), l.x + 5, l.y - 4); }

          const labels = Array.from({ length: n }, (_, i) => (s1[i] || s2[i] || {}).month ? (s1[i] || s2[i]).month.slice(2) : '');
          window.QuantApp.ChartKit.drawXLabels(ctx, labels, toX, pad, h, 6, p.tick);
          ctx.font = '10px Inter, sans-serif'; ctx.textAlign = 'left';
          ctx.fillStyle = p.cyan; ctx.fillText(`━ ${lbl1}`, pad.l, 13);
          ctx.fillStyle = p.pink; ctx.fillText(`━ ${lbl2}`, pad.l + 140, 13);
        }
      }

      /* ---------- 图 2：信用利差 OAS 阶梯 + 3年分位曲线 + 发行人表 ---------- */
      function renderCredit(hoverIdx = -1) {
        const cr = gState.credit;
        if (!cr) return;
        const stTag = $('gCreditStateTag');
        if (stTag) stTag.textContent = `${cr.creditState || '--'} · 基准对比 ${gState.compare}`;

        const tbody = $('gMacroIssuersBody');
        if (tbody) {
          const ranked = [...(cr.buckets || [])].sort((a, b) => (b.percentile3y ?? -1) - (a.percentile3y ?? -1));
          tbody.innerHTML = ranked.map(x => {
            const cls = (x.percentile3y ?? 0) >= 75 ? 'text-rose-400' : ((x.percentile3y ?? 0) >= 50 ? 'text-amber-300' : 'text-emerald-400');
            return `
              <tr class="hover:bg-[#141C2E]/80">
                <td class="py-1.5 px-2">
                  <div class="text-slate-200 font-semibold truncate">${x.bucket} 公司债指数</div>
                  <div class="text-[9px] text-slate-500 truncate">三年分位 ${x.percentile3y == null ? '--' : x.percentile3y + '%'} · 真实组合非单券</div>
                </td>
                <td class="py-1.5 px-2 text-right whitespace-nowrap">
                  <span class="px-1 py-0.5 rounded bg-slate-800/80 ${cls} font-bold">${x.currentBp == null ? '--' : x.currentBp + ' bp'}</span>
                  <div class="text-slate-300 mt-0.5">${x.deltaBpVsCompare == null ? '--' : (x.deltaBpVsCompare >= 0 ? '+' : '') + x.deltaBpVsCompare + ' bp'}</div>
                </td>
              </tr>`;
          }).join('') || '<tr><td colspan="2" class="py-4 text-center text-slate-500">暂无真实信用利差</td></tr>';
        }

        const box = prepCanvas('canvasGCredit');
        if (!box) return;
        const { ctx, w, h } = box;
        const p = window.QuantApp.getThemePalette();
        const buckets = cr.buckets || [];
        const n = buckets.length;
        if (!n) { drawEmpty(ctx, w, h, '真实信用利差暂不可用', '不生成模拟 OAS 或虚构发行人'); return; }

        const pad = { l: 48, r: 18, t: 35, b: 28 };
        const pw = w - pad.l - pad.r, ph = h - pad.t - pad.b;
        const maxBp = Math.max(150, ...buckets.filter(b => typeof b.currentBp === 'number').map(b => b.currentBp)) * 1.16;
        const bw = Math.max(10, Math.min(30, (pw / n) * 0.58));
        gState.hitCredit = [];
        drawFrame(ctx, w, h, pad, 0, maxBp, v => Math.round(v) + '', 4);
        drawLegend(ctx, [['OAS · bp', '#4BC5F4'], ['三年历史分位 · 底部色带', '#A78BFA']], pad.l, 14);
        buckets.forEach((b, i) => {
          if (typeof b.currentBp !== 'number') return;
          const cx = pad.l + ((i + 0.5) / n) * pw;
          const bh = (b.currentBp / maxBp) * ph;
          const col = b.severity === 'stress' ? '#F43F5E' : (b.severity === 'warn' ? '#F59E0B' : '#10B981');
          const grad = ctx.createLinearGradient(0, pad.t + ph - bh, 0, pad.t + ph);
          grad.addColorStop(0, col); grad.addColorStop(1, col + '60');
          ctx.fillStyle = grad;
          ctx.beginPath(); ctx.roundRect(cx - bw / 2, pad.t + ph - bh, bw, bh, [4, 4, 0, 0]); ctx.fill();
          if (i === hoverIdx) { ctx.strokeStyle = '#FFFFFF'; ctx.lineWidth = 1.2; ctx.stroke(); }
          gState.hitCredit.push({ x0: cx - bw / 2 - 4, x1: cx + bw / 2 + 4, item: b, idx: i });
          ctx.font = '9px "JetBrains Mono", monospace'; ctx.textAlign = 'center';
          ctx.fillStyle = p.primary; ctx.fillText(b.bucket, cx, h - 10);
          ctx.fillStyle = p.secondary; ctx.fillText(`${Math.round(b.currentBp)}`, cx, pad.t + ph - bh - 6);
          if (typeof b.percentile3y === 'number') {
            const pctW = bw * b.percentile3y / 100;
            ctx.fillStyle = 'rgba(167,139,250,0.20)'; ctx.fillRect(cx - bw / 2, pad.t + ph - 4, bw, 3);
            ctx.fillStyle = '#A78BFA'; ctx.fillRect(cx - bw / 2, pad.t + ph - 4, pctW, 3);
          }
        });
      }

      /* ---------- 图 3：美元 DXY 利差归因 / 美联储 FOMC 利率路径 + 经济数据日历 ---------- */
      function sideEconHover(tbody, fd) {
        const hud = $('gEconHud');
        if (!hud) return;
        tbody.querySelectorAll('tr[data-econ]').forEach(tr => {
          tr.addEventListener('mousemove', (e) => {
            const r = (fd.econReleases || [])[Number(tr.dataset.econ)];
            if (!r) { hud.classList.add('hidden'); return; }
            const unit = r.unit || '';
            const sp = r.surprise;
            const spCls = sp == null ? 'text-slate-500' : (sp === 0 ? 'text-slate-400' : (r.hawkish ? 'text-rose-400' : 'text-emerald-400'));
            // 左侧色条随预期差语义：偏鹰=玫红 / 偏鸽=翠绿 / 符合=琥珀 / 未知=默认青
            const accent = sp == null ? '' : (sp === 0 ? 'amber' : (r.hawkish ? 'rose' : 'emerald'));
            if (accent) hud.dataset.accent = accent; else delete hud.dataset.accent;
            hud.innerHTML = `
              <div class="font-bold text-white">${r.name}</div>
              ${r.event ? `<div class="text-slate-400 text-[9px]">${r.event}</div>` : ''}
              <div class="text-slate-300">发布 ${r.lastReleaseDate || '--'}${r.lastReleaseTime ? ' ' + r.lastReleaseTime : ''} · 下期 ${r.nextReleaseDate || '待定'}${r.nextReleaseTime ? ' ' + r.nextReleaseTime : ''}${r.nextConsensus != null ? `（预期 ${r.nextConsensus}${unit}）` : ''}</div>
              <div class="text-slate-400">前值 ${r.previous ?? '--'}${unit} · 预期 ${r.consensus ?? '--'}${unit} · 实际 ${r.actual ?? '--'}${unit}</div>
              <div class="${spCls}">预期差 ${sp == null ? '--' : (sp >= 0 ? '+' : '') + sp.toFixed(2) + unit}</div>
              <div class="text-slate-500">${r.staleDays != null ? `距发布 ${r.staleDays} 天 · ` : ''}来源 ${r.source === 'baidu_econ_calendar' ? '百度经济日历' : (r.source || '--')} · 抓取 ${r.feedFetchedAt ? String(r.feedFetchedAt).replace('T', ' ').slice(5, 16) : (fd.econFeedFetchedAt ? String(fd.econFeedFetchedAt).replace('T', ' ').slice(5, 16) : '--')}</div>`;
            window.QuantApp.placeHudAtCursor(hud, e.clientX, e.clientY);
          });
          tr.addEventListener('mouseleave', () => hud.classList.add('hidden'));
        });
      }

      function renderFedAndEcon(hoverIdx = -1) {
        const fd = gState.fed;
        if (!fd) return;

        // 真实渲染美国核心经济数据预期差表（附发布日 / 下期发布日 / 抓取时间）
        const eBody = $('gMacroEconBody');
        if (eBody) {
          const fmt = (v) => (v == null ? '--' : v);
          eBody.innerHTML = (fd.econReleases || []).map((r, idx) => {
            const unreachable = (r.previous == null && r.consensus == null && r.actual == null);
            const sp = Number(r.surprise ?? 0);
            const spCls = unreachable || r.surprise == null ? 'text-slate-500' : (sp === 0 ? 'text-slate-400' : (r.hawkish ? 'text-rose-400 font-bold' : 'text-emerald-400 font-bold'));
            const badge = unreachable || r.surprise == null ? '--' : (sp === 0 ? '符合' : (r.hawkish ? '偏鹰' : '偏鸽'));
            const stale = r.staleDays != null && r.staleDays > 45;
            const dNow = new Date();
            const todayStr = `${dNow.getFullYear()}-${String(dNow.getMonth() + 1).padStart(2, '0')}-${String(dNow.getDate()).padStart(2, '0')}`;
            const nextStale = !!(r.nextReleaseDate && r.nextReleaseDate < todayStr);
            const relTxt = r.lastReleaseDate ? `发布 ${r.lastReleaseDate}${r.lastReleaseTime ? ' ' + r.lastReleaseTime : ''}` : '发布日未知';
            const nextTxt = r.nextReleaseDate
              ? ` · 下期 <b class="${nextStale ? 'text-amber-300' : 'text-slate-300'}">${r.nextReleaseDate}${r.nextReleaseTime ? ' ' + r.nextReleaseTime : ''}${nextStale ? '(源未更新)' : ''}</b>`
              : ' · 下期 <span class="text-slate-600">待定(日历未发布)</span>';
            const dates = `<span class="text-[8.5px] text-slate-500">${relTxt}${nextTxt}</span>`;
            return `
              <tr data-econ="${idx}" class="hover:bg-[#141C2E]/80 cursor-help ${stale ? 'bg-amber-500/[0.04]' : ''}">
                <td class="py-1.5 px-2 text-left">
                  <div class="text-slate-200 font-semibold">${r.name}${r.note ? ` <span class="text-[9px] text-slate-500">${r.note}</span>` : ''}</div>
                  <div class="font-mono leading-tight">${dates}</div>
                </td>
                <td class="py-1.5 px-1 text-slate-400">${fmt(r.previous)}${r.unit || ''}</td>
                <td class="py-1.5 px-1 text-slate-300">${fmt(r.consensus)}${r.unit || ''}</td>
                <td class="py-1.5 px-1 text-white font-bold">${fmt(r.actual)}${r.unit || ''}</td>
                <td class="py-1.5 px-2 ${spCls}">${r.surprise == null ? '--' : (sp >= 0 ? '+' : '') + sp.toFixed(1)} <span class="text-[9px] opacity-80">${badge}</span></td>
              </tr>`;
          }).join('') || '<tr><td colspan="5" class="py-4 text-center text-slate-500">暂无经济数据</td></tr>';

          sideEconHover(eBody, fd);
        }

        // 顶部数据时间口径
        const metaEl = $('gEconFeedMeta'), staleEl = $('gEconStaleTag');
        if (metaEl) {
          const fts = fd.econFeedFetchedAt;
          const ftsTxt = fts ? String(fts).replace('T', ' ').slice(5, 16) : '--';
          const rel = (fd.econReleases || []).filter(r => r.lastReleaseDate).map(r => r.lastReleaseDate).sort();
          const newest = rel.length ? rel[rel.length - 1] : '--';
          metaEl.textContent = `发布源 百度经济日历 · 抓取 ${ftsTxt} · 最新发布 ${newest}${fd.econNote ? ' · ' + fd.econNote : ''}`;
        }
        if (staleEl) {
          const maxStale = Math.max(0, ...(fd.econReleases || []).map(r => Number(r.staleDays ?? 0)));
          if (maxStale > 45) {
            staleEl.textContent = `⚠ 上游滞后 ${maxStale} 天`;
            staleEl.className = 'shrink-0 text-amber-300';
          } else {
            staleEl.textContent = '';
            staleEl.className = 'shrink-0';
          }
        }

        const box = prepCanvas('canvasGFed');
        if (!box) return;
        const { ctx, w, h } = box;
        const p = window.QuantApp.getThemePalette();

        if (gState.fedTab === 'dxy') {
          const dxyS = fd.dxySeries || [];
          const n = dxyS.length;
          if (!n) { drawEmpty(ctx, w, h, '广义美元指数暂不可用', '不使用利率反推美元走势'); return; }
          const pad = { l: 56, r: 22, t: 34, b: 27 };
          const pw = w - pad.l - pad.r;
          const dVals = dxyS.map(x => x.dxy).filter(v => typeof v === 'number' && Number.isFinite(v));
          const yTicks = window.QuantApp.ChartKit.niceTicks(Math.min(...dVals), Math.max(...dVals), 5);
          const toX = i => (n <= 1 ? pad.l + pw / 2 : pad.l + (i / (n - 1)) * pw);
          const toYd = window.QuantApp.ChartKit.drawYAxis(ctx, pad, w, h, yTicks, v => v.toFixed(1), p.tick);
          const pts = dxyS.map((pt, i) => (typeof pt.dxy === 'number' && Number.isFinite(pt.dxy)) ? { x: toX(i), y: toYd(pt.dxy) } : null).filter(Boolean);
          if (pts.length > 1) window.QuantApp.ChartKit.fillArea(ctx, pts, pad.t + (h - pad.t - pad.b), 'rgba(234,90,168,0.20)', 'rgba(234,90,168,0)');
          window.QuantApp.ChartKit.strokePath(ctx, pts, p.pink, { width: 2.1, dotSize: 3.5 });
          if (pts.length) { const l = pts[pts.length - 1]; ctx.fillStyle = p.pink; ctx.font = '600 10px "JetBrains Mono", monospace'; ctx.textAlign = 'left'; ctx.fillText(dxyS[n - 1].dxy.toFixed(2), l.x + 6, l.y + 3); }
          if (hoverIdx >= 0 && hoverIdx < n) {
            const hx = toX(hoverIdx); ctx.strokeStyle = p.secondary; ctx.setLineDash([3, 3]);
            ctx.beginPath(); ctx.moveTo(hx, pad.t); ctx.lineTo(hx, pad.t + (h - pad.t - pad.b)); ctx.stroke(); ctx.setLineDash([]);
          }
          window.QuantApp.ChartKit.drawXLabels(ctx, dxyS.map(x => x.date ? x.date.slice(5) : ''), toX, pad, h, 6, p.tick);
          drawLegend(ctx, [['FRED 广义美元指数 · 非 ICE DXY', p.pink]], pad.l, 14);
        } else {
          // 真实利率决议历史 + 未来日程；没有 CME FedWatch 就不画概率
          const hist = fd.fedHistory || [];
          if (!hist.length) { drawEmpty(ctx, w, h, '政策利率历史暂不可用'); return; }
          const pad = { l: 56, r: 22, t: 35, b: 28 };
          const pw = w - pad.l - pad.r;
          const vals = hist.map(x => x.rate).filter(v => typeof v === 'number' && Number.isFinite(v));
          const yTicks = window.QuantApp.ChartKit.niceTicks(Math.min(...vals), Math.max(...vals), 5);
          const toX = i => (hist.length <= 1 ? pad.l + pw / 2 : pad.l + i / (hist.length - 1) * pw);
          const toY = window.QuantApp.ChartKit.drawYAxis(ctx, pad, w, h, yTicks, v => v.toFixed(1) + '%', p.tick);
          const pts = hist.map((m, i) => (typeof m.rate === 'number' && Number.isFinite(m.rate)) ? { x: toX(i), y: toY(m.rate) } : null).filter(Boolean);
          if (pts.length > 1) window.QuantApp.ChartKit.fillArea(ctx, pts, pad.t + (h - pad.t - pad.b), 'rgba(167,139,250,0.14)', 'rgba(167,139,250,0)');
          window.QuantApp.ChartKit.strokePath(ctx, pts, p.violet, { width: 2.1, dotSize: 3.5 });
          if (pts.length) { const l = pts[pts.length - 1]; ctx.fillStyle = p.violet; ctx.font = '600 10px "JetBrains Mono", monospace'; ctx.textAlign = 'left'; ctx.fillText(hist[hist.length - 1].rate.toFixed(1) + '%', l.x + 6, l.y - 4); }
          drawLegend(ctx, [['已公布政策利率', p.violet], ['未来会议仅有日程', '#94A3B8', true]], pad.l, 14);
          window.QuantApp.ChartKit.drawXLabels(ctx, hist.map(m => m.date ? m.date.slice(2) : ''), toX, pad, h, 5, p.tick);
          const next = (fd.fomcMeetings || []).find(m => m.daysTo >= 0);
          ctx.textAlign = 'right'; ctx.fillStyle = p.secondary; ctx.font = '10px Inter, sans-serif';
          ctx.fillText(next ? `下次 FOMC ${next.date} · ${next.daysTo} 天后` : '未来日程待更新', w - pad.r, 14);
        }
      }

      /* ---------- 图 4：库存周期四象限相图（彻底修复象限坐标倒置 + 箭头轨迹 + 聚焦高亮） ---------- */
      function renderInventoryClock(hoverInd = null) {
        const box = prepCanvas('canvasGInv');
        const inv = gState.inventory;
        if (!box || !inv) return;
        const { ctx, w, h } = box;
        const p = window.QuantApp.getThemePalette();
        if (inv.chartType === 'warehouse_normalized') { renderWarehouseChart(ctx, w, h, inv, p); return; }
        const inds = inv.industries || [];

        const pad = { l: 46, r: 22, t: 22, b: 32 };
        const pw = w - pad.l - pad.r, ph = h - pad.t - pad.b;

        let maxX = 4.5, maxY = 4.5;
        inds.forEach(ind => (ind.trajectory || []).forEach(pt => {
          const yv = gState.mode === 'nominal' ? pt.invYoY : pt.realInvYoY;
          maxX = Math.max(maxX, Math.abs(pt.revYoY) + 1.0);
          maxY = Math.max(maxY, Math.abs(yv) + 1.0);
        }));
        const toX = v => pad.l + ((v + maxX) / (2 * maxX)) * pw;
        const toY = v => pad.t + ph - ((v + maxY) / (2 * maxY)) * ph;
        const zx = toX(0), zy = toY(0);

        // 正确绘制四象限背景（Canvas 向下为正，top 为 pad.t，bottom 为 pad.t + ph）
        ctx.fillStyle = 'rgba(16,185,129,0.09)';  ctx.fillRect(zx, pad.t, pad.l + pw - zx, zy - pad.t);        // Q1 右上: 主动补库 (X>0, Y>0)
        ctx.fillStyle = 'rgba(245,158,11,0.09)';  ctx.fillRect(pad.l, pad.t, zx - pad.l, zy - pad.t);          // Q2 左上: 被动补库 (X<0, Y>0)
        ctx.fillStyle = 'rgba(56,189,248,0.09)';  ctx.fillRect(pad.l, zy, zx - pad.l, pad.t + ph - zy);        // Q3 左下: 主动去库 (X<0, Y<0)
        ctx.fillStyle = 'rgba(244,63,94,0.09)';   ctx.fillRect(zx, zy, pad.l + pw - zx, pad.t + ph - zy);      // Q4 右下: 被动去库 (X>0, Y<0)

        // 十字坐标轴
        ctx.strokeStyle = p.zeroLine; ctx.lineWidth = 1.2;
        ctx.beginPath(); ctx.moveTo(zx, pad.t); ctx.lineTo(zx, pad.t + ph); ctx.stroke();
        ctx.beginPath(); ctx.moveTo(pad.l, zy); ctx.lineTo(pad.l + pw, zy); ctx.stroke();

        // 象限文字
        ctx.font = '700 11px "Inter", "PingFang SC", sans-serif';
        ctx.textAlign = 'right'; ctx.fillStyle = '#34D399'; ctx.fillText('Q1 主动补库（需求↑ 库存↑）', pad.l + pw - 8, pad.t + 16);
        ctx.textAlign = 'left';  ctx.fillStyle = '#FBBF24'; ctx.fillText('Q2 被动补库（需求↓ 库存↑）', pad.l + 8, pad.t + 16);
        ctx.textAlign = 'left';  ctx.fillStyle = '#38BDF8'; ctx.fillText('Q3 主动去库（需求↓ 库存↓）', pad.l + 8, pad.t + ph - 8);
        ctx.textAlign = 'right'; ctx.fillStyle = '#FB7185'; ctx.fillText('Q4 被动去库（需求↑ 库存↓）', pad.l + pw - 8, pad.t + ph - 8);

        gState.hitInv = [];
        const focusCode = gState.focusedIndustry;
        const phaseCol = phName => phName === '主动补库' ? '#34D399' : (phName === '被动补库' ? '#FBBF24' : (phName === '主动去库' ? '#38BDF8' : '#FB7185'));

        inds.forEach(ind => {
          const traj = ind.trajectory || [];
          if (!traj.length) return;
          const isFocus = !focusCode || focusCode === ind.nbsCode;
          const col = phaseCol(ind.phase);
          ctx.globalAlpha = isFocus ? 1.0 : 0.16;

          // 画 12 个月轨迹线
          ctx.strokeStyle = focusCode === ind.nbsCode ? '#C4B5FD' : col;
          ctx.lineWidth = focusCode === ind.nbsCode ? 2.4 : 1.2;
          ctx.beginPath();
          traj.forEach((pt, i) => {
            const x = toX(pt.revYoY), y = toY(gState.mode === 'nominal' ? pt.invYoY : pt.realInvYoY);
            if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
          });
          ctx.stroke();

          // 聚焦时画逐月节点 + 方向箭头
          if (focusCode === ind.nbsCode && traj.length >= 2) {
            traj.forEach((pt, i) => {
              const x = toX(pt.revYoY), y = toY(gState.mode === 'nominal' ? pt.invYoY : pt.realInvYoY);
              ctx.fillStyle = i === 0 ? p.secondary : '#C4B5FD';
              ctx.beginPath(); ctx.arc(x, y, i === traj.length - 1 ? 5.5 : 2.8, 0, Math.PI * 2); ctx.fill();
              if (i === 0 || i === traj.length - 1) {
                ctx.font = '9.5px "JetBrains Mono", monospace';
                ctx.fillStyle = p.primary; ctx.textAlign = 'left';
                ctx.fillText(pt.month.slice(2), x + 6, y + 3);
              }
            });
          }

          // 最新终点圆点与标签
          const last = traj[traj.length - 1];
          const lx = toX(last.revYoY), ly = toY(gState.mode === 'nominal' ? last.invYoY : last.realInvYoY);
          const isHov = hoverInd && hoverInd.nbsCode === ind.nbsCode;
          ctx.fillStyle = col;
          ctx.beginPath(); ctx.arc(lx, ly, isHov ? 6.5 : 4.8, 0, Math.PI * 2); ctx.fill();
          ctx.strokeStyle = '#0A0D14'; ctx.lineWidth = 1.2; ctx.stroke();

          ctx.font = '600 10px "Inter", "PingFang SC", sans-serif';
          ctx.fillStyle = p.primary; ctx.textAlign = 'left';
          ctx.fillText(ind.name.slice(0, 6), lx + 7, ly + 3);
          gState.hitInv.push({ x: lx, y: ly, ind, last });
        });
        ctx.globalAlpha = 1.0;

        // 坐标轴名称
        ctx.font = '10px "JetBrains Mono", monospace';
        ctx.fillStyle = p.secondary; ctx.textAlign = 'center';
        ctx.fillText('需求动能 · 营业收入同比 (%) →', pad.l + pw / 2, h - 8);
        ctx.save(); ctx.translate(13, pad.t + ph / 2); ctx.rotate(-Math.PI / 2);
        ctx.fillText(gState.mode === 'nominal' ? '名义产成品存货同比 (%) →' : '实际库存同比 (存货−PPI, %) →', 0, 0);
        ctx.restore();
      }

      function renderWarehouseChart(ctx, w, h, inv, p) {
        const inds = inv.industries || [];
        if (!inds.length) { drawEmpty(ctx, w, h, '真实交易所库存暂不可用', '不以模拟工业库存代替'); return; }
        // 右侧留出板块名称 + 最新值标签轨道，宽度随画布自适应
        const railW = Math.round(Math.min(154, Math.max(96, w * 0.15)));
        const pad = { l: 50, r: railW, t: inds.length > 3 ? 56 : 44, b: 30 };
        const pw = w - pad.l - pad.r, ph = h - pad.t - pad.b;

        const all = inds.flatMap(ind => (ind.history || []).map(x => x.value)).filter(v => typeof v === 'number' && Number.isFinite(v));
        if (!all.length) { drawEmpty(ctx, w, h, '库存数据为空'); return; }
        const sorted = [...all].sort((a, b) => a - b);
        const globalMin = sorted[0], globalMax = sorted[sorted.length - 1];
        const p10 = sorted[Math.floor(sorted.length * 0.10)] ?? globalMin;
        const p90 = sorted[Math.min(sorted.length - 1, Math.floor(sorted.length * 0.90))] ?? globalMax;

        // 不静默裁剪：若存在越界极值（临近交割跳变/零值），限定主显示区，越界点以三角标注真值
        const hiOutlier = globalMax > p90 * 1.5;
        const loOutlier = globalMin <= 0 || globalMin < p10 * 0.7;
        let dispMin = loOutlier ? Math.max(1, p10 * 0.85) : globalMin;
        let dispMax = hiOutlier ? p90 * 1.15 : globalMax;
        dispMin = Math.min(dispMin, 95);   // 保证基线 100 落入可见区
        dispMax = Math.max(dispMax, 105);
        const yTicks = window.QuantApp.ChartKit.niceTicks(dispMin, dispMax, 5);
        dispMin = yTicks[0]; dispMax = yTicks[yTicks.length - 1];
        const toY = window.QuantApp.ChartKit.drawYAxis(ctx, pad, w, h, yTicks, v => v.toFixed(0), p.tick);

        const dates = [...new Set(inds.flatMap(ind => (ind.history || []).map(x => x.date)))].sort();
        const dateIndex = Object.fromEntries(dates.map((d, i) => [d, i]));
        const dn = dates.length;
        const toX = i => (dn <= 1 ? pad.l + pw / 2 : pad.l + (i / (dn - 1)) * pw);

        // 纵向网格（与 X 轴标签同频），机构终端式细网格
        const xStep = Math.max(1, Math.ceil(dn / 6));
        ctx.lineWidth = 1;
        for (let i = 0; i < dn; i += xStep) {
          const gx = toX(i);
          ctx.strokeStyle = p.grid;
          ctx.globalAlpha = 0.38;
          ctx.setLineDash([2, 4]);
          ctx.beginPath(); ctx.moveTo(gx, pad.t); ctx.lineTo(gx, pad.t + ph); ctx.stroke();
          ctx.setLineDash([]);
          ctx.globalAlpha = 1;
        }

        // 左/下轴边框
        ctx.strokeStyle = p.axis || p.zeroLine;
        ctx.lineWidth = 1;
        ctx.beginPath(); ctx.moveTo(pad.l, pad.t); ctx.lineTo(pad.l, pad.t + ph); ctx.stroke();
        ctx.beginPath(); ctx.moveTo(pad.l, pad.t + ph); ctx.lineTo(pad.l + pw, pad.t + ph); ctx.stroke();

        // 基线 100 虚线
        const baseY = toY(100);
        if (baseY >= pad.t && baseY <= pad.t + ph) {
          ctx.strokeStyle = p.zeroLine; ctx.setLineDash([4, 4]);
          ctx.beginPath(); ctx.moveTo(pad.l, baseY); ctx.lineTo(w - pad.r, baseY); ctx.stroke(); ctx.setLineDash([]);
          ctx.fillStyle = p.tick; ctx.font = '9px "JetBrains Mono", monospace'; ctx.textAlign = 'left';
          ctx.fillText('100 基线', pad.l + 4, baseY - 4);
        }

        gState.hitInv = [];
        const endLabels = [];
        const topEdge = pad.t, botEdge = pad.t + ph;
        inds.forEach(ind => {
          const col = p.sectorColors[ind.mappedSector] || p.cyan;
          const hist = ind.history || [];
          const faded = gState.focusedIndustry && gState.focusedIndustry !== ind.nbsCode;
          ctx.globalAlpha = faded ? 0.16 : 1;
          const pts = [];
          hist.forEach(x => {
            if (typeof x.value !== 'number' || !Number.isFinite(x.value)) return;
            const cx = toX(dateIndex[x.date]);
            let cy = toY(x.value), off = null;
            if (x.value > dispMax) { cy = topEdge + 1; off = 'up'; }
            else if (x.value < dispMin) { cy = botEdge - 1; off = 'down'; }
            pts.push({ x: cx, y: cy, v: x.value, off });
          });
          window.QuantApp.ChartKit.strokePath(ctx, pts, col, { width: 2, dot: false });
          pts.forEach(pt => { if (pt.off) window.QuantApp.ChartKit.drawOffscaleMarker(ctx, pt.x, pt.off === 'up' ? topEdge : botEdge, pt.v, v => v.toFixed(0), pt.off, col); });
          // 末点：圆 + 真值标签（恒显真实数值，即便越界）
          const last = hist[hist.length - 1];
          if (last && typeof last.value === 'number') {
            const lx = toX(dateIndex[last.date]);
            let ly = toY(last.value);
            if (last.value > dispMax) ly = topEdge + 1;
            else if (last.value < dispMin) ly = botEdge - 1;
            ctx.fillStyle = col; ctx.beginPath(); ctx.arc(lx, ly, 4.5, 0, Math.PI * 2); ctx.fill();
            ctx.strokeStyle = '#0A0D14'; ctx.lineWidth = 1.2; ctx.stroke();
            if (!faded) endLabels.push({ x: lx, y: ly, value: last.value, sector: ind.mappedSector, color: col });
            gState.hitInv.push({ x: lx, y: ly, ind, last });
          }
          ctx.globalAlpha = 1;
        });

        // 右侧最新值轨道：板块名 + 最新值，带防重叠与引导线
        if (endLabels.length) {
          const railX = w - pad.r + 8;
          const gap = 14, top = pad.t + 8, bottom = pad.t + ph - 4;
          const labels = [...endLabels].sort((a, b) => a.y - b.y);
          let cursor = top;
          labels.forEach(l => { l.ly = Math.max(l.y, cursor); cursor = l.ly + gap; });
          const overflow = (labels[labels.length - 1].ly || bottom) - bottom;
          if (overflow > 0) labels.forEach(l => { l.ly = Math.max(top, l.ly - overflow); });
          ctx.font = '600 9.5px "JetBrains Mono", "PingFang SC", monospace';
          ctx.textAlign = 'left';
          labels.forEach(l => {
            ctx.strokeStyle = l.color; ctx.globalAlpha = 0.45; ctx.lineWidth = 0.8;
            ctx.beginPath(); ctx.moveTo(l.x + 5, l.y); ctx.lineTo(railX + 2, l.ly); ctx.stroke();
            ctx.globalAlpha = 1;
            ctx.fillStyle = l.color; ctx.beginPath(); ctx.arc(railX + 4, l.ly, 2.6, 0, Math.PI * 2); ctx.fill();
            const shortMap = {
              '贵金属': '贵金属', '有色金属': '有色', '黑色系': '黑色',
              '能源化工': '化工', '油脂油料': '油脂', '农副软商': '农副', '新能源/建材': '新能'
            };
            const short = shortMap[l.sector] || String(l.sector || '').slice(0, 4);
            ctx.fillStyle = p.primary;
            ctx.fillText(`${short} ${l.value.toFixed(0)}`, railX + 10, l.ly + 3);
          });
          ctx.strokeStyle = p.grid; ctx.globalAlpha = 0.5;
          ctx.beginPath(); ctx.moveTo(w - pad.r, pad.t); ctx.lineTo(w - pad.r, pad.t + ph); ctx.stroke();
          ctx.globalAlpha = 1;
        }

        // 图例（3 列）
        let lx = pad.l;
        inds.forEach((ind, i) => {
          const col = p.sectorColors[ind.mappedSector] || p.cyan;
          if (i && i % 3 === 0) lx = pad.l;
          const ly = 14 + Math.floor(i / 3) * 14;
          drawLegend(ctx, [[`${ind.mappedSector} ${ind.changePct >= 0 ? '+' : ''}${ind.changePct}%`, col]], lx, ly);
          lx += Math.max(120, pw / 3);
        });

        window.QuantApp.ChartKit.drawXLabels(ctx, dates.map(d => d.slice(5)), toX, pad, h, 6, p.tick);
        ctx.textAlign = 'left'; ctx.fillStyle = p.secondary; ctx.font = '10px Inter, sans-serif';
        const note = (hiOutlier || loOutlier) ? ' · 越界极值已标注真值（不静默裁剪）' : '';
        ctx.fillText(`窗口 ${dates[0].slice(5)} → ${dates[dn - 1].slice(5)} · 首日=100${note}`, pad.l, pad.t - 7);

        // 悬浮：按日期定位（整张图任意位置可查，不再只命中末点）
        gState.invHitMap = { dates, x0: pad.l, x1: w - pad.r, toY, toX, dispMin, dispMax, series: inds.map(ind => ({ ind })) };
        if (Number.isInteger(gState.invHoverIdx) && gState.invHoverIdx >= 0 && gState.invHoverIdx < dates.length) {
          const hx = toX(gState.invHoverIdx);
          ctx.strokeStyle = p.secondary; ctx.lineWidth = 1; ctx.setLineDash([3, 3]);
          ctx.beginPath(); ctx.moveTo(hx, pad.t); ctx.lineTo(hx, pad.t + ph); ctx.stroke(); ctx.setLineDash([]);
          inds.forEach(ind => {
            const hit = (ind.history || []).find(x => x.date === dates[gState.invHoverIdx]);
            if (!hit || typeof hit.value !== 'number') return;
            const col = p.sectorColors[ind.mappedSector] || p.cyan;
            const cy = Math.min(pad.t + ph - 1, Math.max(pad.t + 1, toY(hit.value)));
            ctx.fillStyle = col; ctx.beginPath(); ctx.arc(hx, cy, 3, 0, Math.PI * 2); ctx.fill();
            ctx.strokeStyle = '#0A0D14'; ctx.lineWidth = 1; ctx.stroke();
          });
          ctx.fillStyle = p.primary; ctx.font = '600 9.5px "JetBrains Mono", monospace'; ctx.textAlign = 'center';
          ctx.fillText(dates[gState.invHoverIdx], hx, pad.t - 8);
        }
      }

      /* ---------- 行业诊断 × 8766资金流 × 8765VIX 联动表 ---------- */
      function renderIndustryTable() {
        const box = $('gMacroIndustryTable');
        const inv = gState.inventory;
        if (!box || !inv) return;
        const p = window.QuantApp.getThemePalette();

        const fTag = $('gInvFocusTag');
        if (fTag) {
          const hit = (inv.industries || []).find(x => x.nbsCode === gState.focusedIndustry);
          if (!hit) fTag.classList.add('hidden');
          else { fTag.textContent = `聚焦: ${hit.name.slice(0, 8)} ×`; fTag.classList.remove('hidden'); }
        }

        if (inv.chartType === 'warehouse_normalized') {
          box.innerHTML = (inv.industries || []).map(ind => {
            const secFlow = (gState.flowData?.sectors || []).find(s => s.sector === ind.mappedSector);
            const secVix = (gState.vixData?.sectors || []).find(s => s.sector === ind.mappedSector);
            const fVal = secFlow && secFlow.netFlowYi != null ? Number(secFlow.netFlowYi) : null;
            const vVal = secVix && secVix.vix != null ? Number(secVix.vix) : null;
            const destocking = ind.changePct < -2, restocking = ind.changePct > 2;
            const phaseCls = destocking ? 'text-emerald-400 border-emerald-500/40 bg-emerald-500/15' : (restocking ? 'text-amber-300 border-amber-500/40 bg-amber-500/15' : 'text-slate-300 border-slate-500/40 bg-slate-500/15');
            let resonance = '等待资金确认';
            if (fVal != null && ((destocking && fVal > 0.2) || (restocking && fVal < -0.2))) resonance = '库存资金同向';
            else if (fVal != null && Math.abs(fVal) > 0.2) resonance = '库存资金背离';
            const resCls = resonance.includes('同向') ? 'text-[#63E3C8]' : (resonance.includes('背离') ? 'text-amber-300' : 'text-slate-400');
            const isFocus = gState.focusedIndustry === ind.nbsCode;
            const items = (ind.items || []).map(x => `<span class="text-slate-400">${x.symbol}<b class="text-slate-200 ml-1">${x.dailyChangePct == null ? '--' : (x.dailyChangePct >= 0 ? '+' : '') + x.dailyChangePct + '%'}</b></span>`).join('<span class="text-slate-700">·</span>');
            return `<div data-ind="${ind.nbsCode}" class="border-b border-[#1E273B] px-3 py-2.5 cursor-pointer transition ${isFocus ? 'bg-[#172540]' : 'hover:bg-[#111827]/80'}">
              <div class="flex items-center justify-between gap-2"><span class="text-[12px] font-bold text-white">${ind.mappedSector}<span class="text-[9px] font-normal text-slate-500 ml-1.5">${ind.coverage} 个真实品种</span></span><span class="px-1.5 py-0.5 rounded border text-[9.5px] font-bold ${phaseCls}">${ind.phase} ${ind.changePct >= 0 ? '+' : ''}${ind.changePct}%</span></div>
              <div class="mt-1.5 flex flex-wrap gap-1.5 text-[10px] font-mono">${items}</div>
              <div class="mt-1.5 flex items-center justify-between gap-2 text-[10px] font-mono"><span class="${resCls}">${resonance}</span><span><span class="${fVal == null ? 'text-slate-500' : (fVal >= 0 ? 'text-rose-400' : 'text-[#4BC5F4]')}">资金 ${fVal == null ? '--' : (fVal >= 0 ? '+' : '') + fVal.toFixed(2) + '亿'}</span><span class="text-[#EA5AA8] ml-2">VIX ${vVal == null ? '--' : vVal.toFixed(1)}</span></span></div>
              <div class="mt-1.5 flex flex-wrap gap-1">${(ind.mappedSymbols || []).map(s => `<button type="button" data-gjump="${s}" class="px-1.5 py-0.5 rounded bg-[#141C2E] hover:bg-[#2563EB] border border-[#24324B] text-[9.5px] font-mono text-[#60A5FA] hover:text-white cursor-pointer transition">${s} 3D↗</button>`).join('')}</div>
            </div>`;
          }).join('');
          box.querySelectorAll('[data-ind]').forEach(row => row.addEventListener('click', e => {
            if (e.target?.dataset?.gjump) return;
            gState.focusedIndustry = gState.focusedIndustry === row.dataset.ind ? null : row.dataset.ind;
            renderInventoryClock(); renderIndustryTable();
          }));
          box.querySelectorAll('[data-gjump]').forEach(btn => btn.addEventListener('click', e => { e.stopPropagation(); window.QuantApp.AppController.jumpToSurfaceSymbol(btn.dataset.gjump); }));
          return;
        }
        box.innerHTML = (inv.industries || []).map(ind => {
          const last = (ind.trajectory || [])[(ind.trajectory || []).length - 1] || {};
          const yVal = gState.mode === 'nominal' ? last.invYoY : last.realInvYoY;
          const phaseCls = ind.phase === '主动补库' ? 'text-emerald-400 border-emerald-500/40 bg-emerald-500/15'
            : ind.phase === '被动补库' ? 'text-amber-300 border-amber-500/40 bg-amber-500/15'
            : ind.phase === '主动去库' ? 'text-[#4BC5F4] border-[#4BC5F4]/40 bg-[#4BC5F4]/15'
            : 'text-rose-400 border-rose-500/40 bg-rose-500/15';

          const secFlow = (gState.flowData?.sectors || []).find(s => s.sector === ind.mappedSector);
          const secVix = (gState.vixData?.sectors || []).find(s => s.sector === ind.mappedSector);
          const fVal = secFlow ? Number(secFlow.netFlowYi) : null;
          const vVal = secVix ? Number(secVix.vix) : null;

          // 宏微共振判定
          let resonance = '观察';
          if (fVal !== null) {
            if ((ind.phase === '主动补库' || ind.phase === '被动去库') && fVal > 0.2) resonance = '宏微共振多';
            else if ((ind.phase === '主动去库' || ind.phase === '被动补库') && fVal < -0.2) resonance = '宏微共振空';
            else if (Math.abs(fVal) > 0.3) resonance = '盘面预期背离';
          }
          const resCls = resonance.includes('多') ? 'text-rose-400' : (resonance.includes('空') ? 'text-[#4BC5F4]' : 'text-amber-300');
          const secCol = p.sectorColors[ind.mappedSector] || p.cyan;
          const isFocus = gState.focusedIndustry === ind.nbsCode;

          const symBtns = (ind.mappedSymbols || []).map(s =>
            `<button type="button" data-gjump="${s}" class="px-1.5 py-0.5 rounded bg-[#141C2E] hover:bg-[#2563EB] border border-[#24324B] text-[9.5px] font-mono text-[#60A5FA] hover:text-white cursor-pointer transition">${s} 3D↗</button>`
          ).join('');

          return `
            <div data-ind="${ind.nbsCode}" class="border-b border-[#1E273B] px-3 py-2 cursor-pointer transition ${isFocus ? 'bg-[#172540]' : 'hover:bg-[#111827]/80'}">
              <div class="flex items-center justify-between gap-2">
                <div class="flex items-center gap-1.5 min-w-0">
                  <span class="px-1.5 py-0.5 rounded text-[9px] font-bold shrink-0" style="background:${secCol}25;color:${secCol}">${ind.mappedSector}</span>
                  <span class="text-[11.5px] font-bold text-white truncate">${ind.name}</span>
                </div>
                <span class="px-1.5 py-0.5 rounded border text-[9.5px] font-bold shrink-0 ${phaseCls}">${ind.phase}</span>
              </div>
              <div class="mt-1.5 flex flex-wrap items-center justify-between gap-2 text-[10px] font-mono">
                <span class="text-slate-400">营收 <b class="text-slate-200">${last.revYoY >= 0 ? '+' : ''}${last.revYoY ?? '--'}%</b> · ${gState.mode === 'nominal' ? '名义存货' : '实际库存'} <b class="text-slate-200">${yVal >= 0 ? '+' : ''}${yVal ?? '--'}%</b></span>
                <span class="flex items-center gap-2">
                  <span class="${fVal == null ? 'text-slate-500' : (fVal >= 0 ? 'text-rose-400' : 'text-[#4BC5F4]')}">资金 ${fVal == null ? '--' : (fVal >= 0 ? '+' : '') + fVal.toFixed(2) + '亿'}</span>
                  <span class="text-[#EA5AA8]">VIX ${vVal == null ? '--' : vVal.toFixed(1) + '%'}</span>
                  <b class="${resCls}">${resonance}</b>
                </span>
              </div>
              <div class="mt-1.5 flex flex-wrap gap-1">${symBtns}</div>
            </div>`;
        }).join('');

        box.querySelectorAll('[data-ind]').forEach(row => {
          row.addEventListener('click', e => {
            if (e.target && e.target.dataset && e.target.dataset.gjump) return;
            gState.focusedIndustry = gState.focusedIndustry === row.dataset.ind ? null : row.dataset.ind;
            renderInventoryClock();
            renderIndustryTable();
          });
        });
        box.querySelectorAll('[data-gjump]').forEach(btn => {
          btn.addEventListener('click', e => { e.stopPropagation(); window.QuantApp.AppController.jumpToSurfaceSymbol(btn.dataset.gjump); });
        });
      }

      function renderUnsafe() {
        renderHeaderSummary();
        if (gState.subView === 'rates') {
          renderRates();
          renderCredit();
          renderFedAndEcon();
        } else {
          renderInventoryClock();
          renderIndustryTable();
        }
      }

      function render() {
        return window.QuantApp.safeMount('viewGlobalMacro', renderUnsafe, '全球宏观 × 库存');
      }

      function switchSub(sub) {
        gState.subView = sub;
        const rBox = $('gMacroSubBoxRates'), iBox = $('gMacroSubBoxInv');
        if (rBox) { rBox.classList.toggle('hidden', sub !== 'rates'); rBox.classList.toggle('flex', sub === 'rates'); }
        if (iBox) { iBox.classList.toggle('hidden', sub !== 'inventory'); iBox.classList.toggle('flex', sub === 'inventory'); }
        document.querySelectorAll('#gMacroSubTabGroup button').forEach(b => {
          b.className = b.dataset.sub === sub
            ? 'h-full px-2.5 rounded-md bg-[#2563EB] text-white cursor-pointer transition whitespace-nowrap'
            : 'h-full px-2.5 rounded-md text-slate-400 hover:text-white cursor-pointer transition whitespace-nowrap';
        });
        requestAnimationFrame(() => render());
      }

      function setActive(active) {
        gState.active = !!active;
        if (gState.pollTimer) { clearInterval(gState.pollTimer); gState.pollTimer = null; }
        if (gState.active) {
          if (!gState.overview) fetchAll();
          else requestAnimationFrame(() => render());
          gState.pollTimer = setInterval(fetchAll, 300000);
        }
      }

      function bindHoverInteractions() {
        // 美债曲线悬浮 HUD
        const rCvs = $('canvasGRates'), rHud = $('gRatesHud');
        if (rCvs && rHud) {
          let ratesRaf = 0; // 高频 mousemove 下按帧合流，避免每个事件全量重绘画布
          rCvs.addEventListener('mousemove', e => {
            if (gState.ratesTab !== 'curve' || !gState.rates) { rHud.classList.add('hidden'); return; }
            const rect = rCvs.getBoundingClientRect();
            const n = gState.rates.tenors.length;
            const idx = Math.max(0, Math.min(n - 1, Math.round(((e.clientX - rect.left - 42) / Math.max(1, rect.width - 58)) * (n - 1))));
            if (!ratesRaf) ratesRaf = requestAnimationFrame(() => { ratesRaf = 0; renderRates(idx); });
            const cur = gState.rates.current[idx], base = gState.rates.baseline[idx], dbp = gState.rates.deltaBp[idx];
            rHud.innerHTML = `<div class="font-bold text-white">${gState.rates.tenors[idx]} 美债</div>
              <div class="text-[#4BC5F4]">当前: ${cur == null ? '--' : cur.toFixed(2) + '%'}</div>
              <div class="text-amber-300">${gState.compare}前: ${base == null ? '--' : base.toFixed(2) + '%'}</div>
              <div class="${(dbp || 0) >= 0 ? 'text-rose-400' : 'text-emerald-400'}">变化: ${dbp == null ? '--' : (dbp >= 0 ? '+' : '') + dbp + ' bp'}</div>`;
            rHud.classList.remove('hidden');
          });
          rCvs.addEventListener('mouseleave', () => { rHud.classList.add('hidden'); renderRates(-1); });
        }

        // 信用 OAS 悬浮 HUD
        const cCvs = $('canvasGCredit'), cHud = $('gCreditHud');
        if (cCvs && cHud) {
          cCvs.addEventListener('mousemove', e => {
            const rect = cCvs.getBoundingClientRect();
            const mx = e.clientX - rect.left;
            const hit = gState.hitCredit.find(h => mx >= h.x0 && mx <= h.x1);
            if (!hit) { cHud.classList.add('hidden'); renderCredit(-1); return; }
            renderCredit(hit.idx);
            const b = hit.item;
            cHud.innerHTML = `<div class="font-bold text-white">${b.bucket} 信用利差</div>
              <div class="text-[#63E3C8]">OAS: ${b.currentBp} bp</div>
              <div class="${(b.deltaBpVsCompare || 0) >= 0 ? 'text-rose-400' : 'text-emerald-400'}">Δ${gState.compare}: ${b.deltaBpVsCompare == null ? '--' : (b.deltaBpVsCompare >= 0 ? '+' : '') + b.deltaBpVsCompare + ' bp'}</div>
              <div class="text-[#A78BFA]">3年分位: ${b.percentile3y}%</div>`;
            cHud.classList.remove('hidden');
          });
          cCvs.addEventListener('mouseleave', () => { cHud.classList.add('hidden'); renderCredit(-1); });
        }

        // DXY 悬浮 HUD
        const fCvs = $('canvasGFed'), fHud = $('gFedHud');
        if (fCvs && fHud) {
          fCvs.addEventListener('mousemove', e => {
            if (gState.fedTab !== 'dxy' || !gState.fed?.dxySeries?.length) { fHud.classList.add('hidden'); return; }
            const rect = fCvs.getBoundingClientRect();
            const arr = gState.fed.dxySeries, sp = gState.fed.eur2ySpreadSeries || [];
            const idx = Math.max(0, Math.min(arr.length - 1, Math.round(((e.clientX - rect.left - 40) / Math.max(1, rect.width - 80)) * (arr.length - 1))));
            renderFedAndEcon(idx);
            fHud.innerHTML = `<div class="font-bold text-white">${arr[idx].date}</div>
              <div class="text-[#EA5AA8]">DXY: ${arr[idx].dxy}</div>
              <div class="text-slate-400">FRED DTWEXBGS · 非 ICE DXY</div>`;
            fHud.classList.remove('hidden');
          });
          fCvs.addEventListener('mouseleave', () => { fHud.classList.add('hidden'); renderFedAndEcon(-1); });
        }

        // 库存时钟悬浮 + 点击聚焦
        const iCvs = $('canvasGInv'), iHud = $('gInvHud');
        if (iCvs && iHud) {
          const findNearest = e => {
            const rect = iCvs.getBoundingClientRect();
            const mx = e.clientX - rect.left, my = e.clientY - rect.top;
            let best = null, minD = 22;
            gState.hitInv.forEach(h => {
              const d = Math.hypot(h.x - mx, h.y - my);
              if (d < minD) { minD = d; best = h; }
            });
            return best;
          };
          iCvs.addEventListener('mousemove', e => {
            const inv = gState.inventory;
            const rect = iCvs.getBoundingClientRect();
            // 仓单归一化图：按日期整图定位（任一日期可查，不再只命中末点）
            if (inv && inv.chartType === 'warehouse_normalized' && gState.invHitMap) {
              const map = gState.invHitMap, dn = map.dates.length;
              if (!dn) return;
              const mx = e.clientX - rect.left;
              const frac = (mx - map.x0) / Math.max(1, map.x1 - map.x0);
              const idx = Math.max(0, Math.min(dn - 1, Math.round(frac * (dn - 1))));
              gState.invHoverIdx = idx;
              renderInventoryClock();
              const date = map.dates[idx];
              const rows = (inv.industries || []).map(ind => {
                const hit = (ind.history || []).find(x => x.date === date);
                const val = hit && typeof hit.value === 'number' ? hit.value.toFixed(1) : '--';
                return `<div class="flex justify-between gap-3"><span class="text-slate-400">${(ind.mappedSector || ind.name || '').slice(0, 6)}</span><b class="text-slate-200">${val}</b></div>`;
              }).join('');
              iHud.innerHTML = `<div class="font-bold text-white">${date}</div>${rows}<div class="text-[9px] text-slate-500">仓单指数 · 窗口首日=100</div>`;
              iHud.classList.remove('hidden');
              return;
            }
            const hit = findNearest(e);
            if (!hit) { iHud.classList.add('hidden'); renderInventoryClock(null); return; }
            renderInventoryClock(hit.ind);
            const yv = gState.mode === 'nominal' ? hit.last.invYoY : hit.last.realInvYoY;
            iHud.innerHTML = `<div class="font-bold text-white">${hit.ind.mappedSector || hit.ind.name}</div>
              <div class="text-[#A78BFA]">${hit.ind.phase} · ${hit.last.date}</div>
              <div class="text-slate-300">库存指数: ${hit.last.value}</div>
              <div class="text-slate-300">窗口变化: ${hit.ind.changePct >= 0 ? '+' : ''}${hit.ind.changePct}%</div>`;
            iHud.classList.remove('hidden');
          });
          iCvs.addEventListener('mouseleave', () => { iHud.classList.add('hidden'); gState.invHoverIdx = null; renderInventoryClock(null); });
          iCvs.addEventListener('click', e => {
            const inv = gState.inventory;
            if (inv && inv.chartType === 'warehouse_normalized') return; // 仓单图以悬浮查询为主，点击不改变聚焦
            const hit = findNearest(e);
            if (!hit) return;
            gState.focusedIndustry = gState.focusedIndustry === hit.ind.nbsCode ? null : hit.ind.nbsCode;
            renderInventoryClock();
            renderIndustryTable();
          });
        }
      }

      function init() {
        document.querySelectorAll('#gMacroSubTabGroup button').forEach(btn => {
          btn.addEventListener('click', () => switchSub(btn.dataset.sub));
        });
        document.querySelectorAll('#gRatesTabGroup button').forEach(btn => {
          btn.addEventListener('click', () => {
            gState.ratesTab = btn.dataset.rtab;
            document.querySelectorAll('#gRatesTabGroup button').forEach(b => {
              b.className = b.dataset.rtab === gState.ratesTab
                ? 'px-2 py-0.5 rounded bg-[#2563EB] text-white font-semibold cursor-pointer'
                : 'px-2 py-0.5 rounded text-slate-400 hover:text-white cursor-pointer';
            });
            renderRates();
          });
        });
        document.querySelectorAll('#gFedTabGroup button').forEach(btn => {
          btn.addEventListener('click', () => {
            gState.fedTab = btn.dataset.ftab;
            document.querySelectorAll('#gFedTabGroup button').forEach(b => {
              b.className = b.dataset.ftab === gState.fedTab
                ? 'px-2 py-0.5 rounded bg-[#2563EB] text-white font-semibold cursor-pointer'
                : 'px-2 py-0.5 rounded text-slate-400 hover:text-white cursor-pointer';
            });
            renderFedAndEcon();
          });
        });
        const selCmp = $('gMacroCompareSelect');
        if (selCmp) selCmp.addEventListener('change', () => { gState.compare = selCmp.value; fetchAll(); });
        const selMode = $('gMacroModeSelect');
        if (selMode) selMode.addEventListener('change', () => { gState.mode = selMode.value; fetchAll(); });
        const btnRef = $('gMacroRefreshBtn');
        if (btnRef) btnRef.addEventListener('click', async () => {
          const old = btnRef.textContent;
          btnRef.disabled = true; btnRef.textContent = '同步中…';
          try {
            const ok = await fetchAll(true);
            window.QuantApp.toast(ok ? `宏观面板已同步 · ${new Date().toTimeString().slice(0, 8)}` : '宏观服务未返回，已保留上次真实快照', ok ? 'ok' : 'warn');
          } finally { btnRef.disabled = false; btnRef.textContent = old; }
        });
        const fTag = $('gInvFocusTag');
        if (fTag) fTag.addEventListener('click', () => { gState.focusedIndustry = null; renderInventoryClock(); renderIndustryTable(); });

        bindHoverInteractions();
        window.QuantApp.onResizeDebounced(() => { if (gState.active) render(); });
        // 仅在后台轻量拉取一次以填充顶部导航徽章，绝不在隐藏容器中画 0×0 画布
        setTimeout(() => fetchAll(), 2200);
      }

      function refreshTheme() { if (gState.active) render(); }

      return { init, setActive, fetchAll, refreshTheme };
    })();
