'use strict';

    /* -------------------- 5.1 全市场 63 品种目录（含行权方式与乘数） -------------------- */
    window.QuantApp = window.QuantApp || {};
    window.QuantApp.SymbolCatalog = (() => {
      // [代码, 名称, 交易所, 板块, 参考价, 参考IV, 合约乘数, 行权方式]
      const RAW = [
        // 大商所 DCE (20) - 美式
        ['P','棕榈油','DCE','油脂油料',8950,0.22,10,'AMERICAN'],['M','豆粕','DCE','油脂油料',3050,0.19,10,'AMERICAN'],
        ['Y','豆油','DCE','油脂油料',8120,0.18,10,'AMERICAN'],['C','玉米','DCE','农副软商',2280,0.12,10,'AMERICAN'],
        ['I','铁矿石','DCE','黑色系',785,0.28,100,'AMERICAN'],['L','塑料','DCE','能源化工',8260,0.15,5,'AMERICAN'],
        ['V','PVC','DCE','能源化工',5380,0.18,5,'AMERICAN'],['PP','聚丙烯','DCE','能源化工',7450,0.15,5,'AMERICAN'],
        ['PG','液化气','DCE','能源化工',4620,0.24,20,'AMERICAN'],['EB','苯乙烯','DCE','能源化工',8850,0.25,5,'AMERICAN'],
        ['EG','乙二醇','DCE','能源化工',4680,0.21,10,'AMERICAN'],['A','豆一','DCE','油脂油料',4020,0.15,10,'AMERICAN'],
        ['B','豆二','DCE','油脂油料',3680,0.17,10,'AMERICAN'],['JD','鸡蛋','DCE','农副软商',3580,0.23,10,'AMERICAN'],
        ['LH','生猪','DCE','农副软商',15400,0.25,16,'AMERICAN'],['JM','焦煤','DCE','黑色系',1380,0.34,60,'AMERICAN'],
        ['J','焦炭','DCE','黑色系',2010,0.29,100,'AMERICAN'],['CS','玉米淀粉','DCE','农副软商',2650,0.13,10,'AMERICAN'],
        ['LG','原木','DCE','农副软商',820,0.21,90,'AMERICAN'],['BZ','纯苯','DCE','能源化工',7400,0.22,30,'AMERICAN'],
        // 郑商所 CZCE (18) - 美式
        ['SR','白糖','CZCE','农副软商',5980,0.16,10,'AMERICAN'],['CF','棉花','CZCE','农副软商',14120,0.17,5,'AMERICAN'],
        ['TA','PTA','CZCE','能源化工',5120,0.21,5,'AMERICAN'],['MA','甲醇','CZCE','能源化工',2520,0.22,10,'AMERICAN'],
        ['RM','菜粕','CZCE','油脂油料',2420,0.26,10,'AMERICAN'],['OI','菜油','CZCE','油脂油料',9180,0.23,10,'AMERICAN'],
        ['PF','短纤','CZCE','能源化工',7120,0.19,5,'AMERICAN'],['PK','花生','CZCE','农副软商',8150,0.18,5,'AMERICAN'],
        ['PX','对二甲苯','CZCE','能源化工',7450,0.21,5,'AMERICAN'],['SH','烧碱','CZCE','能源化工',2680,0.29,30,'AMERICAN'],
        ['SA','纯碱','CZCE','新能源/建材',1540,0.35,20,'AMERICAN'],['FG','玻璃','CZCE','新能源/建材',1290,0.33,20,'AMERICAN'],
        ['UR','尿素','CZCE','能源化工',1840,0.26,20,'AMERICAN'],['AP','苹果','CZCE','农副软商',7420,0.28,10,'AMERICAN'],
        ['SM','锰硅','CZCE','黑色系',6380,0.27,5,'AMERICAN'],['SF','硅铁','CZCE','黑色系',6420,0.24,5,'AMERICAN'],
        ['PR','瓶片','CZCE','能源化工',6350,0.18,15,'AMERICAN'],['CJ','红枣','CZCE','农副软商',10150,0.26,5,'AMERICAN'],
        // 上期所 SHFE (18) - 欧式
        ['CU','沪铜','SHFE','有色金属',75200,0.18,5,'EUROPEAN'],['AL','沪铝','SHFE','有色金属',20650,0.16,5,'EUROPEAN'],
        ['ZN','沪锌','SHFE','有色金属',24800,0.20,5,'EUROPEAN'],['AU','沪金','SHFE','贵金属',628,0.17,1000,'EUROPEAN'],
        ['AG','沪银','SHFE','贵金属',7920,0.31,15,'EUROPEAN'],['RU','天然橡胶','SHFE','能源化工',17650,0.27,10,'EUROPEAN'],
        ['RB','螺纹钢','SHFE','黑色系',3360,0.21,10,'EUROPEAN'],['BU','沥青','SHFE','能源化工',3480,0.22,10,'EUROPEAN'],
        ['PB','沪铅','SHFE','有色金属',16850,0.17,5,'EUROPEAN'],['NI','沪镍','SHFE','有色金属',126800,0.29,1,'EUROPEAN'],
        ['SN','沪锡','SHFE','有色金属',256000,0.28,1,'EUROPEAN'],['AO','氧化铝','SHFE','有色金属',4820,0.32,20,'EUROPEAN'],
        ['BR','合成橡胶','SHFE','能源化工',14100,0.28,5,'EUROPEAN'],['FU','燃料油','SHFE','能源化工',3120,0.26,10,'EUROPEAN'],
        ['HC','热轧卷板','SHFE','黑色系',3520,0.21,10,'EUROPEAN'],['SP','纸浆','SHFE','能源化工',5890,0.20,10,'EUROPEAN'],
        ['SS','不锈钢','SHFE','黑色系',13580,0.18,5,'EUROPEAN'],['AD','铸造铝合金','SHFE','有色金属',19600,0.17,10,'EUROPEAN'],
        // 能源中心 INE (4)
        ['SC','原油','INE','能源化工',545,0.29,1000,'AMERICAN'],['BC','国际铜','INE','有色金属',66800,0.18,5,'EUROPEAN'],
        ['NR','20号胶','INE','能源化工',14450,0.26,10,'EUROPEAN'],['LU','低硫燃油','INE','能源化工',4050,0.25,10,'EUROPEAN'],
        // 广期所 GFEX (3) - 美式
        ['SI','工业硅','GFEX','新能源/建材',12600,0.28,5,'AMERICAN'],['LC','碳酸锂','GFEX','新能源/建材',78500,0.38,1,'AMERICAN'],
        ['PS','多晶硅','GFEX','新能源/建材',42500,0.32,3,'AMERICAN']
      ];
      const map = {};
      RAW.forEach(([code, name, exchange, sector, spot, baseIv, mult, style]) => {
        map[code] = { code, name, exchange, sector, spot, baseIv, mult, style };
      });
      const FAV_KEY = 'opt3d_fav_symbols_v1';
      let favs = ['P', 'M', 'AU', 'AG', 'CU', 'SC', 'LC', 'SA', 'FG'];
      try {
        const saved = JSON.parse(localStorage.getItem(FAV_KEY) || 'null');
        if (Array.isArray(saved) && saved.length) favs = saved;
      } catch {}

      return {
        listAll: () => Object.values(map),
        get: (code) => {
          const u = String(code || 'P').toUpperCase();
          return map[u] || { code: u, name: u, exchange: 'AUTO', sector: '能源化工', spot: 5000, baseIv: 0.24, mult: 10, style: 'AMERICAN' };
        },
        mergeServerSymbols: (arr) => {
          if (!Array.isArray(arr)) return;
          arr.forEach(item => {
            const c = String(item.symbol || '').toUpperCase();
            if (!c) return;
            if (!map[c]) {
              map[c] = {
                code: c, name: item.name || c, exchange: item.exchange || 'AUTO',
                sector: '能源化工', spot: 5000, baseIv: 0.24,
                mult: item.mult || 10, style: item.style || 'AMERICAN'
              };
            } else {
              if (item.mult) map[c].mult = item.mult;
              if (item.style) map[c].style = item.style;
            }
          });
        },
        isFav: (code) => favs.includes(String(code).toUpperCase()),
        toggleFav: (code) => {
          const u = String(code).toUpperCase();
          if (favs.includes(u)) favs = favs.filter(x => x !== u);
          else favs.push(u);
          try { localStorage.setItem(FAV_KEY, JSON.stringify(favs)); } catch {}
          return favs.includes(u);
        },
        getFavs: () => favs
      };
    })();

    /* -------------------- 5.2 Black-76、流动性加权 SVI 与 Gatheral 无套利核心 -------------------- */
    window.QuantApp = window.QuantApp || {};
    window.QuantApp.QuantMath = (() => {
      function normCdf(x) {
        const a1 = 0.254829592, a2 = -0.284496736, a3 = 1.421413741, a4 = -1.453152027, a5 = 1.061405429, p = 0.3275911;
        const sign = x < 0 ? -1 : 1;
        const ax = Math.abs(x) / Math.SQRT2;
        const t = 1.0 / (1.0 + p * ax);
        const y = 1.0 - (((((a5 * t + a4) * t) + a3) * t + a2) * t + a1) * t * Math.exp(-ax * ax);
        return 0.5 * (1.0 + sign * y);
      }
      function normPdf(x) {
        return Math.exp(-0.5 * x * x) / Math.sqrt(2 * Math.PI);
      }
      function greeksB76(F, K, T, r, sigma) {
        const t = Math.max(T, 1e-4);
        const s = Math.max(sigma, 1e-4);
        const sqT = Math.sqrt(t);
        const df = Math.exp(-r * t);
        const d1 = (Math.log(F / K) + 0.5 * s * s * t) / (s * sqT);
        const d2 = d1 - s * sqT;
        const nd1 = normPdf(d1);
        const callDelta = df * normCdf(d1);
        const gamma = (df * nd1) / (F * s * sqT);
        const vega = (df * F * nd1 * sqT) / 100.0;
        const theta = (-(df * F * nd1 * s) / (2 * sqT)) / 365.0;
        const vanna = -(df * nd1 * d2) / s;
        const volga = vega * (d1 * d2) / s;
        return { callDelta, putDelta: callDelta - df, gamma, vega, theta, vanna, volga, d1, d2 };
      }
      function sviTotalVar(k, p) {
        const dk = k - p.m;
        return Math.max(1e-6, p.a + p.b * (p.rho * dk + Math.sqrt(dk * dk + p.sigma * p.sigma)));
      }
      function sviIv(k, T, p) {
        return Math.sqrt(sviTotalVar(k, p) / Math.max(T, 1e-4));
      }
      /** Gatheral 风险中性密度函数 g(k)，g(k) >= 0 代表蝶式无套利 */
      function sviButterflyG(k, p) {
        const dk = k - p.m;
        const rad = Math.sqrt(dk * dk + p.sigma * p.sigma);
        const w = p.a + p.b * (p.rho * dk + rad);
        if (w <= 1e-6) return -1.0;
        const wp = p.b * (p.rho + dk / rad);
        const wpp = (p.b * p.sigma * p.sigma) / (rad * rad * rad);
        const term1 = Math.pow(1 - (k * wp) / (2 * w), 2);
        const term2 = 0.25 * wp * wp * (1 / w + 0.25);
        return term1 - term2 + 0.5 * wpp;
      }

      /** 流动性加权 SVI 拟合（年化参数空间优化）
       *
       * 内部使用年化参数 pA = {ã, b̃, ρ, m, σ̃}：
       *   v(k) = ã + b̃·(ρ·(k-m) + √((k-m)² + σ̃²))       // 年化总方差
       *   a = ã·T,  b = b̃·T,  m=m,  σ=σ̃                   // 标准 Raw SVI
       * 优化完成后转换回标准参数，保证与 sviIv / applySviShift / 无套利检验 / 情景推演 全部兼容。
       *
       * 多重启（3 组初值）+ 权重 [clip_min, clip_max] + 动态 σ 下界 杜绝近月弯不动。
       */
      function fitSviSlice(strikes, F, T) {
        const pts = (strikes || []).filter(s => s && s.strike > 0 && s.iv >= 0.02 && s.iv <= 2.5);
        if (!pts.length) return { a: 0.01, b: 0.04, rho: -0.2, m: 0, sigma: 0.12, rmseBp: 0, weighted: false };

        let hasSpread = false;
        const rawData = pts.map(s => {
          const k = Math.log(s.strike / F);
          const hasBA = (typeof s.bidIv === 'number' && typeof s.askIv === 'number' && s.askIv >= s.bidIv && s.bidIv > 0);
          if (hasBA) hasSpread = true;
          const sp = hasBA ? Math.max(0.0025, s.askIv - s.bidIv) : 0.035;
          const liqInv = 1.0 / (sp * sp + 0.00012);
          const vegaW = (typeof s.vega === 'number' && s.vega > 0) ? Math.sqrt(s.vega) : 1.0;
          const atmProx = 0.30 + 0.70 * Math.exp(-k * k * 8.0);
          return { k, iv: s.iv, rawWeight: liqInv * vegaW * atmProx };
        });

        // 权重归一化 + 防 ATM 垄断截断：top 3 / bottom 3 ≤ 15:1
        const avgW = rawData.reduce((a, d) => a + d.rawWeight, 0) / rawData.length;
        let norm = rawData.map(d => d.rawWeight / Math.max(1e-9, avgW));
        const sortedW = norm.slice().sort((a, b) => a - b);
        const bottom3 = sortedW.slice(0, Math.max(1, Math.floor(sortedW.length * 0.1)));
        const top3 = sortedW.slice(-Math.max(1, Math.floor(sortedW.length * 0.1)));
        const minW = Math.max(0.05, bottom3.reduce((a, b) => a + b, 0) / bottom3.length / 3.0);
        const maxW = Math.min(25.0, top3.reduce((a, b) => a + b, 0) / top3.length * 5.0, minW * 20);
        const data = rawData.map((d, i) => ({
          k: d.k,
          iv: d.iv,
          weight: Math.max(minW, Math.min(maxW, norm[i]))
        }));
        const sumWeight = data.reduce((a, d) => a + d.weight, 0);

        // k 跨度 & 位置统计
        const ks = data.map(d => d.k).sort((a, b) => a - b);
        const kMin = ks[0], kMax = ks[ks.length - 1];
        const kSpan = kMax - kMin;
        const atmK = (Math.abs(kMin) > Math.abs(kMax)) ? kMin : kMax;
        const byAtm = data.slice().sort((x, y) => Math.abs(x.k) - Math.abs(y.k));
        const atmIv = byAtm[0].iv;
        const left = data.filter(d => d.k < -0.02);
        const right = data.filter(d => d.k > 0.02);
        const atmAnnW = atmIv * atmIv;
        const avgL = left.length ? left.reduce((a, b) => a + b.iv * b.iv, 0) / left.length : atmAnnW * 1.1;
        const avgR = right.length ? right.reduce((a, b) => a + b.iv * b.iv, 0) / right.length : atmAnnW * 1.08;

        // ====== 年化 SVI 参数规格 (spec) ======
        const isNear = T < 15 / 244;   // 剩余 ≤ 15 交易日视为近月
        const kSpanEff = Math.max(kSpan, 0.12);
        const sigmaLo = isNear ? Math.max(0.005, 0.05 * kSpanEff) : Math.max(0.015, 0.08 * kSpanEff);
        const sigmaHi = Math.min(0.60, Math.max(0.25 * kSpanEff, 0.10));
        const bLo = 0.003;
        // Roger Lee: b·T·(1+|ρ|) ≤ 2  →  b̃ ≤ 2 / (T·(1+|ρ|))  → 用 1.8 / T 做宽松上界
        const bHi = Math.min(2.5, 1.8 / Math.max(T, 1e-4));

        function clampAnnual(p) {
          let b = Math.max(bLo, Math.min(bHi, p.b));
          let sigma = Math.max(sigmaLo, Math.min(sigmaHi, p.sigma));
          // Roger Lee 约束：b̃·T·(1+|ρ|) ≤ 1.8  → |ρ| ≤ 1.8/(b̃·T) - 1
          const rhoMaxAbs = Math.max(0.0, Math.min(0.90, 1.8 / Math.max(T, 1e-4) / Math.max(b, 0.001) - 1.0));
          let rho = Math.max(-rhoMaxAbs, Math.min(rhoMaxAbs, p.rho));
          let a = Math.max(-b * sigma * Math.sqrt(Math.max(0, 1 - rho * rho)) + 1e-5, p.a);
          // m 严格限制在 ATM 附近 ±(kSpan·0.2)，避免 m 与 ρ 协变
          const mLo = Math.max(-kSpanEff * 0.2, kMin);
          const mHi = Math.min(kSpanEff * 0.2, kMax);
          let m = Math.max(mLo, Math.min(mHi, p.m));
          return { a, b, rho, m, sigma };
        }

        function annualToStd(p) { return { a: p.a * T, b: p.b * T, rho: p.rho, m: p.m, sigma: p.sigma }; }

        function predIvAnnual(k, pa) {
          const dk = k - pa.m;
          const v = pa.a + pa.b * (pa.rho * dk + Math.sqrt(dk * dk + pa.sigma * pa.sigma));
          return Math.sqrt(Math.max(1e-8, v));
        }

        function lossAnnual(pa) {
          let err = 0;
          for (let i = 0; i < data.length; i++) {
            const diff = predIvAnnual(data[i].k, pa) - data[i].iv;
            err += data[i].weight * diff * diff;
          }
          // 蝶式无套利正则 + m² 软惩罚（m 过大被视为模型劣化信号）
          const std = annualToStd(pa);
          let pen = 0;
          const penKMax = Math.max(0.25, kSpan * 0.5);
          for (let kv = -penKMax; kv <= penKMax + 1e-9; kv += penKMax / 6) {
            const g = sviButterflyG(kv, std);
            if (g < 0) pen += g * g * 0.05;
          }
          pen += 0.05 * pa.m * pa.m / Math.max(kSpanEff * kSpanEff, 0.01);
          return err / sumWeight + pen;
        }

        // ====== 多组初值（5 个，覆盖 U / 偏斜 / 宽肩 / 左翘 / 右翘 五种形态）======
        const rhoGuess = (avgR - avgL) / Math.max(1e-6, avgR + avgL) * 2.0; // wing-slope 反推 ρ
        const wingsAnnW = Math.abs(avgL + avgR - 2 * atmAnnW);
        const baseB = Math.max(0.05, Math.min(bHi, wingsAnnW * 2.2 + 0.25));
        const seedA = Math.max(1e-4, atmAnnW * 0.6);
        const tightSigma = Math.max(sigmaLo, 0.07 * kSpanEff);   // 近月强弯
        const wideSigma = Math.max(sigmaLo * 1.8, 0.18 * kSpanEff); // 宽肩

        const seeds = [
          // Seed 0: 数据反推 ρ，小 σ（基础 U 型）
          { a: seedA,              b: baseB,           rho: Math.max(-0.75, Math.min(0.75, rhoGuess)),           m: 0, sigma: tightSigma },
          // Seed 1: ρ ≈ 0 对称，中等 σ
          { a: seedA,              b: baseB * 0.8,    rho: 0,                                                    m: 0, sigma: wideSigma },
          // Seed 2: σ 极小，b 较大（近月极端弯曲）
          { a: seedA * 0.7,        b: Math.min(bHi, baseB * 1.25), rho: Math.max(-0.8, Math.min(0.8, rhoGuess * 0.6)), m: 0, sigma: sigmaLo },
          // Seed 3: 左翘（put wing 高）—— 负 ρ，中等 b
          { a: seedA * 0.8,        b: baseB * 1.1,    rho: Math.max(-0.85, Math.min(-0.25, -Math.abs(rhoGuess)-0.25)), m: -0.02*kSpanEff, sigma: tightSigma },
          // Seed 4: 右翘（call wing 高）—— 正 ρ，中等 b
          { a: seedA * 0.8,        b: baseB * 1.1,    rho: Math.min(0.85, Math.max(0.25, Math.abs(rhoGuess)+0.25)),  m:  0.02*kSpanEff, sigma: tightSigma },
        ];

        // ====== 自适应 Pattern Search：步长 = 初值 × 比例 ======
        // 每个 seed 先对 ρ 做 1D 粗扫（10 个固定 ρ）+ σ 细扫，选最低 loss 作为该 seed 起点，
        // 避免 5 参数同时探索时错过对称 U / 左翘 / 右翘 盆地
        const rhoGrid = [-0.85, -0.6, -0.4, -0.2, -0.05, 0.05, 0.2, 0.4, 0.6, 0.85];
        const sigmaGridForRho = [sigmaLo, Math.max(sigmaLo*1.5, 0.012), tightSigma, wideSigma];

        function refineFixedRhoSigma(fpa, fixedRho, fixedSigma) {
          // a,b,m 3 参数小范围 pattern search，rho/sigma 固定
          // 固定 m=0 作为起点，让 ρ 扫描不被初值 m 污染
          let cur = { a: fpa.a, b: fpa.b, rho: fixedRho, m: 0, sigma: fixedSigma };
          let curLoss = lossAnnual(cur);
          const gs = [0.2, 0.05, 0.01];
          gs.forEach(frac => {
            for (let iter = 0; iter < 6; iter++) {
              ['a', 'b', 'm'].forEach(k => {
                for (const dir of [-1, 1]) {
                  const c = clampAnnual({
                    a: k==='a' ? cur.a + Math.max(1e-4, frac*cur.a) * dir : cur.a,
                    b: k==='b' ? cur.b + Math.max(1e-3, frac*cur.b) * dir : cur.b,
                    rho: fixedRho, m: k==='m' ? cur.m + Math.max(1e-4, frac*(Math.abs(cur.m)+0.05)) * dir : cur.m,
                    sigma: fixedSigma,
                  });
                  const l = lossAnnual(c);
                  if (l < curLoss) { curLoss = l; cur = c; }
                }
              });
            }
          });
          return { pa: cur, loss: curLoss };
        }

        let globalBest = null, globalBestLoss = Infinity;
        seeds.forEach(seed => {
          // Step 1: ρ-σ 粗扫
          let preBest = null, preBestLoss = Infinity;
          rhoGrid.forEach(rhoF => {
            sigmaGridForRho.forEach(sigmaF => {
              const r = refineFixedRhoSigma({ a: seed.a, b: seed.b, m: seed.m, sigma: sigmaF }, rhoF, sigmaF);
              if (r.loss < preBestLoss) { preBest = r.pa; preBestLoss = r.loss; }
            });
          });

          // Step 2: 在粗扫最优点附近做 5 参数精修（完整 pattern search）
          let pa = clampAnnual(preBest || seed);
          let bestLoss = lossAnnual(pa);

          const grids = [
            { frac: 0.25 },
            { frac: 0.08 },
            { frac: 0.015 },
          ];
          grids.forEach(g => {
            for (let iter = 0; iter < 8; iter++) {
              const stepS = {
                a: Math.max(1e-4, g.frac * pa.a),
                b: Math.max(1e-3, g.frac * pa.b),
                rho: Math.max(0.005, g.frac * (1.0 - Math.min(0.9, Math.abs(pa.rho)))),
                m: Math.max(1e-4, g.frac * (Math.abs(pa.m) + kSpanEff * 0.1)),
                sigma: Math.max(2e-4, g.frac * (pa.sigma + sigmaLo)),
              };
              ['a', 'b', 'rho', 'm', 'sigma'].forEach(key => {
                for (const dir of [-1, 1]) {
                  const cand = clampAnnual(Object.assign({}, pa, { [key]: pa[key] + dir * stepS[key] }));
                  const l = lossAnnual(cand);
                  if (l < bestLoss) { bestLoss = l; pa = cand; }
                }
              });
            }
          });

          if (bestLoss < globalBestLoss) { globalBest = pa; globalBestLoss = bestLoss; }
        });

        const bestStd = annualToStd(globalBest);

        let wErrSq = 0;
        for (let i = 0; i < data.length; i++) {
          const diff = sviIv(data[i].k, T, bestStd) - data[i].iv;
          wErrSq += data[i].weight * diff * diff;
        }
        return Object.assign({}, bestStd, {
          rmseBp: Math.round(Math.sqrt(wErrSq / sumWeight) * 10000),
          weighted: hasSpread
        });
      }

      function solveStrikeForCallDelta(targetDelta, F, T, r, p) {
        let lo = -0.55, hi = 0.55;
        for (let i = 0; i < 24; i++) {
          const mid = 0.5 * (lo + hi);
          const K = F * Math.exp(mid);
          const iv = sviIv(mid, T, p);
          const d = greeksB76(F, K, T, r, iv).callDelta;
          if (d > targetDelta) lo = mid; else hi = mid;
        }
        return F * Math.exp(0.5 * (lo + hi));
      }

      /** 机构级双项无套利检验：蝶式 g(k) >= 0 与日历 w(k, T_far) >= w(k, T_near) */
      function checkArbitrage(expiries) {
        const bflyViolations = [];
        const calViolations = [];

        expiries.forEach((ex, j) => {
          let worstG = Infinity, worstK = 0;
          for (let s = 0; s <= 48; s++) {
            const k = -0.30 + (0.60 * s) / 48;
            const g = sviButterflyG(k, ex.svi);
            if (g < worstG) { worstG = g; worstK = k; }
          }
          if (worstG < -1e-4) {
            bflyViolations.push({
              expiryIdx: j,
              contract: ex.contract,
              k: worstK,
              K: Math.round(ex.forward * Math.exp(worstK)),
              minG: worstG
            });
          }
        });

        for (let j = 0; j < expiries.length - 1; j++) {
          const near = expiries[j];
          const far = expiries[j + 1];
          let worstDiff = Infinity, worstK = 0;
          for (let s = 0; s <= 40; s++) {
            const k = -0.25 + (0.50 * s) / 40;
            const wN = sviTotalVar(k, near.svi);
            const wF = sviTotalVar(k, far.svi);
            const diff = wF - wN;
            if (diff < worstDiff) { worstDiff = diff; worstK = k; }
          }
          if (worstDiff < -1e-5) {
            calViolations.push({
              nearIdx: j,
              farIdx: j + 1,
              nearContract: near.contract,
              farContract: far.contract,
              k: worstK,
              K: Math.round(near.forward * Math.exp(worstK)),
              diff: worstDiff
            });
          }
        }

        return {
          ok: bflyViolations.length === 0 && calViolations.length === 0,
          bflyViolations,
          calViolations
        };
      }

      return { normCdf, greeksB76, sviTotalVar, sviIv, sviButterflyG, fitSviSlice, solveStrikeForCallDelta, checkArbitrage };
    })();

    /* -------------------- 5.3 丝绸粉彩与机构级色带 -------------------- */
    window.QuantApp = window.QuantApp || {};
    window.QuantApp.ColorScales = (() => {
      function lerpRgb(c1, c2, t) {
        const u = Math.max(0, Math.min(1, t));
        return [
          (c1[0] + (c2[0] - c1[0]) * u) / 255,
          (c1[1] + (c2[1] - c1[1]) * u) / 255,
          (c1[2] + (c2[2] - c1[2]) * u) / 255
        ];
      }
      const SILK = [
        [75, 197, 244],   // 冰川蓝
        [99, 227, 200],   // 薄荷青
        [233, 218, 120],  // 柔柠檬黄
        [239, 135, 107],  // 珊瑚暖橙
        [234, 90, 168]    // 樱花玫粉
      ];
      function sampleSilk(t) {
        const u = Math.max(0, Math.min(1, t)) * (SILK.length - 1);
        const i = Math.min(SILK.length - 2, Math.floor(u));
        return lerpRgb(SILK[i], SILK[i + 1], u - i);
      }
      function sampleDiverging(t) {
        const u = Math.max(0, Math.min(1, t));
        if (u < 0.5) return lerpRgb([56, 189, 248], [30, 41, 59], u * 2);
        return lerpRgb([30, 41, 59], [244, 63, 94], (u - 0.5) * 2);
      }
      // GEX 专属发散色带：负值深红→珊瑚，0 附近冷灰，正值薄荷→深绿
      // 顶点色按 sRGB→linear 转换，保证 3D 曲面显示与 Colorbar 十六进制色一致
      const s2l = v => {
        const c = v / 255;
        return (c <= 0.04045 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4)) * 255;
      };
      const gexRgb = (r, g, b) => [s2l(r), s2l(g), s2l(b)];
      const GEX_NEG = [
        gexRgb(203, 213, 225), gexRgb(252, 165, 165), gexRgb(239, 68, 68), gexRgb(185, 28, 28)
      ];
      const GEX_POS = [
        gexRgb(203, 213, 225), gexRgb(134, 239, 172), gexRgb(16, 185, 129), gexRgb(4, 120, 87)
      ];
      const GEX_STOPS = [0, 0.45, 0.75, 1];
      function sampleGex(t) {
        const u = Math.max(-1, Math.min(1, t));
        const a = Math.abs(u);
        const ramp = u >= 0 ? GEX_POS : GEX_NEG;
        let i = 0;
        while (i < GEX_STOPS.length - 2 && a > GEX_STOPS[i + 1]) i++;
        const t0 = GEX_STOPS[i], t1 = GEX_STOPS[i + 1];
        return lerpRgb(ramp[i], ramp[i + 1], (a - t0) / Math.max(1e-6, t1 - t0));
      }
      return { sampleSilk, sampleDiverging, sampleGex };
    })();


    window.QuantApp = window.QuantApp || {};
    window.QuantApp.THEME_PALETTES = {
      dark: {
        surfaceGrid: 0x263147, surfaceAxis: 0x94a3b8, surfaceWire: 0xffffff, surfaceWireOpacity: 0.09,
        surfaceDrop: 0x64748b, surfaceCage: 0x334155, atmSpine: 0xe0f2fe,
        baseline: '#FBBF24', baseline3d: 0xfbbf24, baselineTerm3d: 0xfde68a, baselineApprox: '#94A3B8', baselineApprox3d: 0x94a3b8,
        quadrants: [
          { bg: 'rgba(136, 40, 62, 0.24)', fg: '#FDA4AF' },
          { bg: 'rgba(146, 102, 28, 0.24)', fg: '#FCD34D' },
          { bg: 'rgba(42, 62, 108, 0.22)', fg: '#93C5FD' },
          { bg: 'rgba(22, 92, 82, 0.24)', fg: '#6EE7B7' }
        ],
        grid: 'rgba(51,65,85,0.45)', gridSoft: 'rgba(148,163,184,0.25)', zeroLine: 'rgba(148,163,184,0.32)',
        primary: '#F8FAFC', secondary: '#94A3B8', tick: '#64748B', futureTick: '#475569',
        cyan: '#4BC5F4', mint: '#63E3C8', pink: '#EA5AA8', rose: '#F43F5E', violet: '#A78BFA', positive: '#FDA4AF', negative: '#7DD3FC', neutral: '#64748B',
        headerBg: '#0E131F', sectionBg: 'rgba(20,27,45,0.88)', divider: 'rgba(30,39,59,0.5)',
        emptyCell: 'rgba(15,23,42,0.42)', emptyStroke: 'rgba(51,65,85,0.24)', zeroCell: 'rgba(30,41,59,0.55)', approxZeroCell: 'rgba(30,41,59,0.35)',
        hatch: 'rgba(10,13,20,0.55)', futureMask: 'rgba(15,23,42,0.45)',
        sectorColors: { '贵金属': '#FBBF24', '有色金属': '#38BDF8', '黑色系': '#94A3B8', '能源化工': '#EA5AA8', '油脂油料': '#34D399', '农副软商': '#A78BFA', '新能源/建材': '#FB7185' }
      },
      light: {
        surfaceGrid: 0x94a3b8, surfaceAxis: 0x475569, surfaceWire: 0x334155, surfaceWireOpacity: 0.17,
        surfaceDrop: 0x64748b, surfaceCage: 0x94a3b8, atmSpine: 0x0369a1,
        baseline: '#B45309', baseline3d: 0xb45309, baselineTerm3d: 0x92400e, baselineApprox: '#64748B', baselineApprox3d: 0x64748b,
        quadrants: [
          { bg: 'rgba(244,63,94,0.10)', fg: '#BE123C' },
          { bg: 'rgba(245,158,11,0.12)', fg: '#92400E' },
          { bg: 'rgba(59,130,246,0.10)', fg: '#1D4ED8' },
          { bg: 'rgba(16,185,129,0.10)', fg: '#047857' }
        ],
        grid: 'rgba(100,116,139,0.42)', gridSoft: 'rgba(100,116,139,0.30)', zeroLine: 'rgba(71,85,105,0.45)',
        primary: '#0F172A', secondary: '#475569', tick: '#475569', futureTick: '#94A3B8',
        cyan: '#0369A1', mint: '#0F766E', pink: '#BE185D', rose: '#BE123C', violet: '#6D28D9', positive: '#BE123C', negative: '#0369A1', neutral: '#64748B',
        headerBg: '#F1F5F9', sectionBg: 'rgba(226,232,240,0.88)', divider: 'rgba(148,163,184,0.38)',
        emptyCell: 'rgba(226,232,240,0.70)', emptyStroke: 'rgba(100,116,139,0.30)', zeroCell: 'rgba(226,232,240,0.72)', approxZeroCell: 'rgba(203,213,225,0.62)',
        hatch: 'rgba(71,85,105,0.58)', futureMask: 'rgba(226,232,240,0.72)',
        sectorColors: { '贵金属': '#A16207', '有色金属': '#0369A1', '黑色系': '#475569', '能源化工': '#BE185D', '油脂油料': '#047857', '农副软商': '#6D28D9', '新能源/建材': '#BE123C' }
      }
    };
    window.QuantApp = window.QuantApp || {};
    window.QuantApp.getThemePalette = function() {
      return document.documentElement.dataset.theme === 'light' ? window.QuantApp.THEME_PALETTES.light : window.QuantApp.THEME_PALETTES.dark;
    }

    /* ==================== 机构级折线图绘图工具（window.QuantApp.ChartKit） ====================
       统一风格：nice 刻度、清淡网格、圆角折线、渐变面积、越界极值显式标注真值、

       分时按交易会话排序。铁律：绝不静默裁剪或伪造数据，越界点必须标注真实数值。 */
    window.QuantApp = window.QuantApp || {};
    window.QuantApp.ChartKit = (() => {
      // "漂亮"刻度：保证起止为整刻度，网格均匀
      function niceTicks(min, max, count = 5) {
        if (!Number.isFinite(min) || !Number.isFinite(max)) return [0, 1, 2];
        if (min === max) {
          const c = min || 0, half = c === 0 ? 1 : Math.abs(c) * 0.1;
          return [c - half, c, c + half];
        }
        const span = max - min;
        const rawStep = span / Math.max(1, count);
        const mag = Math.pow(10, Math.floor(Math.log10(rawStep)));
        const norm = rawStep / mag;
        let step = norm < 1.5 ? 1 : (norm < 3 ? 2 : (norm < 7 ? 5 : 10));
        step *= mag;
        // 刻度区间向外外延整格，保证数据完整落入 [首刻度, 末刻度]
        const start = Math.floor(min / step) * step;
        const end = Math.ceil(max / step) * step;
        const out = [];
        for (let v = start; v <= end + step * 0.0001; v += step) out.push(Number(v.toFixed(10)));
        if (!out.length) out.push(min, max);
        return out;
      }

      // 分时 "HH:MM" → 交易时序偏移（镜像 flow_bridge.session_minute_offset）
      // 21:00→0 … 23:59→179，00:00→180 … 02:30→330，09:00→720 … 15:00→1080
      function sessionOffset(ts) {
        if (!ts || typeof ts !== 'string' || ts.length < 5) return 0;
        const h = parseInt(ts.slice(0, 2), 10), m = parseInt(ts.slice(3, 5), 10);
        const total = (Number.isFinite(h) ? h : 0) * 60 + (Number.isFinite(m) ? m : 0);
        return total >= 20 * 60 + 50 ? total - 21 * 60 : (24 - 21) * 60 + total;
      }

      // 按交易时序排序（不修改原数组）
      function sortBySession(arr, tsKey = 'ts') {
        return [...arr].sort((a, b) => sessionOffset(a?.[tsKey]) - sessionOffset(b?.[tsKey]));
      }

      // 是否处于国内商品期货主要交易时段（按主流品种并集约：夜盘 21:00–02:30，日盘 09:00–10:15 / 10:30–11:30 / 13:30–15:00）
      // 仅用于区分"盘中采样/盘后快照"，不参与任何数值计算。
      function inTradingSession(ts) {
        if (!ts || typeof ts !== 'string' || ts.length < 5) return false;
        const h = parseInt(ts.slice(0, 2), 10), m = parseInt(ts.slice(3, 5), 10);
        if (!Number.isFinite(h) || !Number.isFinite(m)) return false;
        const t = h * 60 + m;
        return (t >= 21 * 60) || (t <= 2 * 60 + 30)
          || (t >= 9 * 60 && t <= 10 * 60 + 15)
          || (t >= 10 * 60 + 30 && t <= 11 * 60 + 30)
          || (t >= 13 * 60 + 30 && t <= 15 * 60);
      }

      // 水平网格 + 左轴刻度；返回 y 映射（基于 ticks 区间）
      function drawYAxis(ctx, pad, w, h, ticks, fmt, color) {
        const p = window.QuantApp.getThemePalette();
        const pw = w - pad.l - pad.r, ph = h - pad.t - pad.b;
        const minT = ticks[0], maxT = ticks[ticks.length - 1];
        const yOf = v => pad.t + ph - ((v - minT) / Math.max(1e-9, maxT - minT)) * ph;
        ctx.lineWidth = 1;
        ticks.forEach(v => {
          const y = yOf(v);
          ctx.strokeStyle = (v === 0) ? p.zeroLine : p.grid;
          ctx.setLineDash(v === 0 ? [4, 3] : []);
          ctx.beginPath(); ctx.moveTo(pad.l, y); ctx.lineTo(pad.l + pw, y); ctx.stroke();
          ctx.setLineDash([]);
          ctx.fillStyle = color || p.tick; ctx.textAlign = 'right';
          ctx.font = '10px "JetBrains Mono", monospace';
          ctx.fillText(fmt(v), pad.l - 7, y + 3);
        });
        return yOf;
      }

      // 右轴刻度标签（双轴），颜色跟随对应曲线
      function drawRightAxisLabels(ctx, pad, w, h, ticks, fmt, color) {
        const p = window.QuantApp.getThemePalette();
        const ph = h - pad.t - pad.b;
        const minT = ticks[0], maxT = ticks[ticks.length - 1];
        const yOf = v => pad.t + ph - ((v - minT) / Math.max(1e-9, maxT - minT)) * ph;
        ctx.fillStyle = color || p.tick; ctx.textAlign = 'left';
        ctx.font = '10px "JetBrains Mono", monospace';
        ticks.forEach(v => { ctx.fillText(fmt(v), w - pad.r + 7, yOf(v) + 3); });
        return yOf;
      }

      // 圆角折线；pts=[{x,y}] 已是像素坐标；默认终点画圆点
      function strokePath(ctx, pts, color, opts = {}) {
        if (!pts || pts.length < 1) return;
        ctx.save();
        ctx.strokeStyle = color; ctx.lineWidth = opts.width || 2;
        ctx.lineJoin = 'round'; ctx.lineCap = 'round';
        ctx.setLineDash(opts.dashed ? [5, 3] : []);
        ctx.beginPath();
        pts.forEach((pt, i) => { if (i === 0) ctx.moveTo(pt.x, pt.y); else ctx.lineTo(pt.x, pt.y); });
        ctx.stroke();
        ctx.setLineDash([]);
        if (opts.dot !== false && pts.length) {
          const last = pts[pts.length - 1];
          ctx.fillStyle = color; ctx.beginPath(); ctx.arc(last.x, last.y, opts.dotSize || 3.5, 0, Math.PI * 2); ctx.fill();
          ctx.strokeStyle = '#0A0D14'; ctx.lineWidth = 1.4; ctx.stroke();
        }
        ctx.restore();
      }

      // 渐变面积填充到基线 baseY
      function fillArea(ctx, pts, baseY, colorTop, colorBottom) {
        if (!pts || pts.length < 2) return;
        const grad = ctx.createLinearGradient(0, pts[0].y, 0, baseY);
        grad.addColorStop(0, colorTop); grad.addColorStop(1, colorBottom);
        ctx.fillStyle = grad; ctx.beginPath();
        pts.forEach((pt, i) => { if (i === 0) ctx.moveTo(pt.x, pt.y); else ctx.lineTo(pt.x, pt.y); });
        ctx.lineTo(pts[pts.length - 1].x, baseY); ctx.lineTo(pts[0].x, baseY); ctx.closePath(); ctx.fill();
      }

      // x 轴标签均匀抽稀，首尾必现
      function drawXLabels(ctx, labels, xOf, pad, h, count = 6, color) {
        if (!labels.length) return;
        const p = window.QuantApp.getThemePalette();
        ctx.fillStyle = color || p.tick; ctx.textAlign = 'center';
        ctx.font = '9px "JetBrains Mono", monospace';
        const n = labels.length;
        const step = Math.max(1, Math.ceil(n / count));
        for (let i = 0; i < n; i += step) ctx.fillText(labels[i], xOf(i), h - 6);
        if ((n - 1) % step !== 0) ctx.fillText(labels[n - 1], xOf(n - 1), h - 6);
      }

      // 越界点标注：在裁剪边缘画三角 + 真值文字（不伪造、不隐藏）
      function drawOffscaleMarker(ctx, x, edgeY, value, fmt, dir, color) {
        ctx.save();
        ctx.fillStyle = color; ctx.strokeStyle = '#0A0D14'; ctx.lineWidth = 1;
        const s = 5;
        ctx.beginPath();
        if (dir === 'up') { ctx.moveTo(x, edgeY + s); ctx.lineTo(x - s, edgeY); ctx.lineTo(x + s, edgeY); }
        else { ctx.moveTo(x, edgeY - s); ctx.lineTo(x - s, edgeY); ctx.lineTo(x + s, edgeY); }
        ctx.closePath(); ctx.fill(); ctx.stroke();
        ctx.fillStyle = color; ctx.font = '9px "JetBrains Mono", monospace'; ctx.textAlign = 'center';
        ctx.fillText(fmt(value), x, dir === 'up' ? edgeY + s + 10 : edgeY - s - 5);
        ctx.restore();
      }

      return { niceTicks, sessionOffset, sortBySession, inTradingSession, drawYAxis, drawRightAxisLabels, strokePath, fillArea, drawXLabels, drawOffscaleMarker };
    })();

    /* -------------------- 5.75 市场情绪 × 商品 VIX 宏观模块 (v7 优化版) -------------------- */
    window.QuantApp = window.QuantApp || {};
    window.QuantApp.toast = function(msg, tone = 'ok') {
      let el = document.getElementById('appToast');
      if (!el) {
        el = document.createElement('div');
        el.id = 'appToast';
        document.body.appendChild(el);
      }
      el.className = `fixed left-1/2 -translate-x-1/2 bottom-6 z-[80] px-3.5 py-2 rounded-lg text-[12px] font-semibold shadow-2xl border transition-all duration-200 pointer-events-none ${tone === 'ok' ? 'bg-emerald-500/15 border-emerald-500/45 text-emerald-300' : (tone === 'warn' ? 'bg-amber-500/15 border-amber-500/45 text-amber-300' : 'bg-slate-800 border-slate-600 text-slate-200')}`;
      el.textContent = msg;
      el.style.opacity = '1';
      clearTimeout(el._t);
      el._t = setTimeout(() => { el.style.opacity = '0'; }, 2600);
    }

    /* ==================== 5.76 前端图表防崩护盾（safeMount） ====================
       仅包裹指定模块容器的渲染函数：渲染失败时只在该容器内显示错误提示，
       不抛出到全局、不阻塞其他 Tab 切换。错误面板复用现有主题 CSS 变量。 */
    window.QuantApp = window.QuantApp || {};
    window.QuantApp.safeMount = (function () {
      const STYLE_ID = 'quantSafeMountStyle';

      function ensureStyle() {
        if (document.getElementById(STYLE_ID)) return;
        const style = document.createElement('style');
        style.id = STYLE_ID;
        style.textContent = [
          '.safe-mount-error{position:absolute;inset:0;z-index:65;display:flex;align-items:center;justify-content:center;padding:18px;background:var(--bg-void);}',
          '.safe-mount-card{width:100%;max-width:520px;max-height:calc(100% - 12px);overflow:auto;border:1px solid var(--border-strong);background:var(--bg-panel);border-radius:12px;padding:18px 20px;box-shadow:0 18px 50px rgba(0,0,0,.35);}',
          '.safe-mount-title{display:flex;align-items:center;gap:8px;font-size:13px;font-weight:700;color:var(--text-primary);}',
          '.safe-mount-dot{width:8px;height:8px;border-radius:50%;background:#F87171;box-shadow:0 0 0 3px rgba(248,113,113,.16);flex:0 0 auto;}',
          '.safe-mount-desc{margin-top:8px;font-size:11.5px;line-height:1.65;color:var(--text-secondary);}',
          '.safe-mount-msg{margin-top:10px;max-height:110px;overflow:auto;padding:8px 10px;border-radius:8px;border:1px solid var(--border-subtle);background:var(--bg-soft);color:var(--text-muted);font:10.5px/1.5 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;white-space:pre-wrap;word-break:break-word;}',
          '.safe-mount-retry{margin-top:12px;height:30px;padding:0 14px;border-radius:8px;border:1px solid var(--border-strong);background:var(--bg-accent);color:#fff;font-size:11.5px;font-weight:600;cursor:pointer;}',
          '.safe-mount-retry:hover{filter:brightness(1.08);}',
          '.safe-mount-retry:disabled{opacity:.6;cursor:wait;}'
        ].join('');
        document.head.appendChild(style);
      }

      function findOverlay(container) {
        return container.querySelector('[data-safe-mount-error]');
      }

      function clearError(container) {
        const overlay = findOverlay(container);
        if (overlay) overlay.remove();
      }

      function showError(container, moduleName, err) {
        ensureStyle();
        let overlay = findOverlay(container);
        if (!overlay) {
          overlay = document.createElement('div');
          overlay.className = 'safe-mount-error';
          overlay.setAttribute('data-safe-mount-error', '1');
          overlay.innerHTML =
            '<div class="safe-mount-card" role="alert">' +
              '<div class="safe-mount-title"><span class="safe-mount-dot"></span><span data-safe-title>渲染失败</span></div>' +
              '<div class="safe-mount-desc">该模块数据异常或渲染出错。错误已被隔离，其他模块与 Tab 切换不受影响。可点击“重试”重新渲染。</div>' +
              '<pre class="safe-mount-msg" data-safe-msg></pre>' +
              '<button type="button" class="safe-mount-retry" data-safe-retry>重试</button>' +
            '</div>';
          container.appendChild(overlay);
        }

        const titleEl = overlay.querySelector('[data-safe-title]');
        const msgEl = overlay.querySelector('[data-safe-msg]');
        const retryEl = overlay.querySelector('[data-safe-retry]');
        if (titleEl) titleEl.textContent = (moduleName || '模块') + ' · 渲染失败';
        if (msgEl) {
          const text = err && (err.stack || err.message) ? String(err.stack || err.message) : String(err);
          msgEl.textContent = text.slice(0, 1600);
        }
        if (retryEl) {
          retryEl.disabled = false;
          retryEl.textContent = '重试';
          retryEl.onclick = function (ev) {
            if (ev) { ev.stopPropagation(); ev.preventDefault(); }
            retryEl.disabled = true;
            retryEl.textContent = '重试中…';
            mount(container, container.__safeMountFn || null, container.__safeMountLabel || moduleName);
          };
        }
      }

      function mount(containerId, renderFn, moduleName) {
        if (typeof renderFn !== 'function') return undefined;
        const container = typeof containerId === 'string'
          ? document.getElementById(containerId)
          : containerId;
        const label = moduleName || (typeof containerId === 'string' ? containerId : '模块');

        if (!container) {
          try { return renderFn(); }
          catch (err) { console.error('[safeMount][' + label + ']', err); return undefined; }
        }

        // 容器需要定位上下文，overlay 才能精准限制在模块内部
        const pos = window.getComputedStyle(container).position;
        if (!pos || pos === 'static') container.style.position = 'relative';

        // 保存原始渲染闭包，供错误面板的“重试”按钮复用
        if (typeof renderFn === 'function') {
          container.__safeMountFn = renderFn;
          container.__safeMountLabel = label;
        }

        clearError(container);

        try {
          const out = renderFn();
          if (out && typeof out.then === 'function') {
            return out.catch(function (err) {
              console.error('[safeMount][' + label + '] async render failed:', err);
              showError(container, label, err);
              return undefined;
            });
          }
          return out;
        } catch (err) {
          console.error('[safeMount][' + label + '] render failed:', err);
          showError(container, label, err);
          return undefined;
        }
      }

      return mount;
    })();

    /* 将 fixed 定位的悬浮信息面板放到光标附近，并自动翻转/钳制到视口内，绝不越界遮挡。 */
    window.QuantApp = window.QuantApp || {};
    window.QuantApp.placeHudAtCursor = function(hud, clientX, clientY, gap = 14) {
      if (!hud) return;
      hud.classList.remove('hidden');
      const rw = hud.offsetWidth || 260;
      const rh = hud.offsetHeight || 90;
      const vw = window.innerWidth, vh = window.innerHeight;
      let x = clientX + gap, y = clientY + gap;
      if (x + rw > vw - 6) x = clientX - rw - gap;   // 右侧放不下 → 翻到光标左侧
      if (y + rh > vh - 6) y = clientY - rh - gap;   // 下方放不下 → 翻到光标上方
      x = Math.max(6, Math.min(x, vw - rw - 6));
      y = Math.max(6, Math.min(y, vh - rh - 6));
      hud.style.left = x + 'px';
      hud.style.top = y + 'px';
    }

    /* -------------------- 共享：resize 统一防抖（rAF + 延时），避免拖动窗口连续全量重绘 -------------------- */
    window.QuantApp = window.QuantApp || {};
    window.QuantApp.onResizeDebounced = function (fn, wait) {
      const ms = typeof wait === 'number' ? wait : 120;
      let t = null, raf = 0;
      window.addEventListener('resize', () => {
        if (raf) cancelAnimationFrame(raf);
        raf = requestAnimationFrame(() => {
          clearTimeout(t);
          t = setTimeout(fn, ms);
        });
      });
    };
