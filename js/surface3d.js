'use strict';

    /* -------------------- 5.4 数据引擎（对齐 options_bridge v6.0） -------------------- */
    window.QuantApp = window.QuantApp || {};
    window.QuantApp.DataEngine = (() => {
      function isSameOrigin8765() {
        return (location.hostname === '127.0.0.1' || location.hostname === 'localhost') && String(location.port) === '8765';
      }

      function buildSimFallback(sym, timeMode) {
        const meta = window.QuantApp.SymbolCatalog.get(sym);
        const dtes = [18, 48, 79, 110, 145];
        const now = new Date();
        const y0 = now.getFullYear() % 100;
        const m0 = now.getMonth() + 1;
        const expiries = [];
        const prevExpiries = [];
        const annual = timeMode === 'calendar' ? 365 : 244;

        dtes.forEach((dte, idx) => {
          const tradingDte = Math.max(1, Math.round(dte * 244 / 365));
          const T = (timeMode === 'calendar' ? dte : tradingDte) / annual;
          const mm = ((m0 + idx) % 12) + 1;
          const yy = y0 + Math.floor((m0 + idx) / 12);
          const contract = `${meta.code}${String(yy).padStart(2, '0')}${String(mm).padStart(2, '0')}`;
          const expDateObj = new Date(now.getTime() + dte * 86400000);
          const expiryDate = expDateObj.toISOString().slice(0, 10);
          const F = Number((meta.spot * (1 + idx * 0.0045)).toFixed(1));
          const Fprev = Number((F * (1 - 0.006 * Math.sin(idx + 1.2))).toFixed(1));
          const baseAtm = meta.baseIv * (1.06 - idx * 0.028);
          const step = meta.spot > 30000 ? 1000 : (meta.spot > 5000 ? 100 : (meta.spot > 1000 ? 50 : 20));
          const center = Math.round(F / step) * step;
          const strikes = [];
          const prevStrikes = [];

          for (let j = -9; j <= 9; j++) {
            const K = Number((center + j * step).toFixed(2));
            if (K <= 0) continue;
            const k = Math.log(K / F);
            const skew = -0.32 * k + 1.35 * k * k;
            const noise = Math.sin(K * 0.017 + idx) * 0.0045;
            const iv = Math.max(0.08, Number((baseAtm + skew * 0.55 + noise).toFixed(4)));
            // 越深虚值盘口点差越宽
            const halfSp = Number((0.003 + Math.abs(k) * 0.065 + idx * 0.0015).toFixed(4));
            const bidIv = Math.max(0.03, Number((iv - halfSp).toFixed(4)));
            const askIv = Number((iv + halfSp).toFixed(4));
            const spreadIv = Number((askIv - bidIv).toFixed(4));
            const prevIv = Math.max(0.08, Number((iv - 0.0085 * Math.cos(k * 5 + idx) + 0.003).toFixed(4)));
            const oiBase = Math.round(Math.exp(-k * k * 28) * 12000 + 800);
            const callOI = j >= 0 ? Math.round(oiBase * (j === 2 ? 2.4 : 1.0)) : Math.round(oiBase * 0.35);
            const putOI = j <= 0 ? Math.round(oiBase * (j === -2 ? 2.5 : 1.0)) : Math.round(oiBase * 0.35);
            const g = window.QuantApp.QuantMath.greeksB76(F, K, T, 0.018, iv);
            strikes.push({
              strike: K, cp: K >= F ? 'C' : 'P', iv, bidIv, askIv, spreadIv,
              vega: Number(g.vega.toFixed(3)), callOI, putOI, vol: Math.round(oiBase * 0.4)
            });
            prevStrikes.push({ strike: K, iv: prevIv, callOI, putOI, vol: Math.round(oiBase * 0.35), confidence: 'sim' });
          }

          expiries.push({
            contract, expiryDate, dte, tradingDte, timeYears: Number(T.toFixed(6)),
            forward: F, forwardSource: 'sim_model', optionStyle: meta.style, strikes
          });
          const pDte = dte + 1, pTrd = tradingDte + 1;
          const pT = (timeMode === 'calendar' ? pDte : pTrd) / annual;
          prevExpiries.push({
            contract, expiryDate, dte: pDte, tradingDte: pTrd, timeYears: Number(pT.toFixed(6)),
            forward: Fprev, forwardSource: 'sim_prev_close', confidence: 'sim', strikes: prevStrikes
          });
        });

        const frontAtmIv = Number((meta.baseIv * 1.06).toFixed(4));
        const hv20 = Number((meta.baseIv * 0.91).toFixed(4));
        const hv10 = Number((meta.baseIv * 0.95).toFixed(4));
        const hv60 = Number((meta.baseIv * 0.87).toFixed(4));

        return {
          symbol: meta.code,
          name: meta.name,
          exchange: meta.exchange,
          optionStyle: meta.style,
          contractMultiplier: meta.mult,
          timeMode,
          annualBasis: annual,
          riskFreeRate: 0.018,
          dataSource: 'sim_fallback',
          akshareVersion: 'Sim-BAW/SVI v6',
          timestamp: now.toTimeString().slice(0, 8),
          fetchTime: now.toTimeString().slice(0, 8),
          quoteDate: null,
          quoteClock: null,
          quoteTime: null,
          quoteSource: null,
          elapsedMs: 1,
          probeMs: 0,
          dirtyFilteredCount: 0,
          hv: { hv10, hv20, hv60, asOf: now.toISOString().slice(0, 10), bars: 60 },
          frontAtmIv,
          vrp: Number((frontAtmIv - hv20).toFixed(4)),
          ivPercentile: null,
          ivHistoryDays: 0,
          simulated: true,
          expiries,
          openBaseline: {
            label: '开盘基准 (仿真数据)',
            source: 'sim_prev_close',
            confidence: 'sim',
            timestamp: '仿真参考',
            expiries: prevExpiries
          }
        };
      }

      async function sync(sym, cfg, nocache, timeMode, archiveDate) {
        const base = isSameOrigin8765() ? '' : (cfg.optBase || 'http://127.0.0.1:8765').replace(/\/+$/, '');
        const tProbe = performance.now();
        let probeMs = 0;
        try {
          const ctrl1 = new AbortController();
          const t1 = setTimeout(() => ctrl1.abort(), 900);
          const hRes = await fetch(`${base}/health`, { cache: 'no-store', signal: ctrl1.signal });
          clearTimeout(t1);
          probeMs = Math.round(performance.now() - tProbe);
          if (!hRes.ok) throw new Error('health_fail');

          fetch(`${base}/api/symbols`).then(r => r.ok ? r.json() : null).then(d => {
            if (d && d.symbols) window.QuantApp.SymbolCatalog.mergeServerSymbols(d.symbols);
          }).catch(() => {});

          const tFetch = performance.now();
          const ctrl2 = new AbortController();
          const t2 = setTimeout(() => ctrl2.abort(), 16000);
          let url = `${base}/api/surface?symbol=${encodeURIComponent(sym)}&nocache=${nocache ? 'true' : 'false'}&timeMode=${encodeURIComponent(timeMode)}`;
          if (archiveDate) url += `&date=${encodeURIComponent(archiveDate)}`;
          const sRes = await fetch(url, { cache: 'no-store', signal: ctrl2.signal });
          clearTimeout(t2);
          if (!sRes.ok) throw new Error(`HTTP ${sRes.status}`);
          const json = await sRes.json();
          if (!json || !Array.isArray(json.expiries) || !json.expiries.length) throw new Error('empty_surface');
          json.probeMs = probeMs;
          json.fetchMs = Math.round(performance.now() - tFetch);
          json.channelMode = isSameOrigin8765() ? 'same_origin' : 'local_bridge';
          return json;
        } catch {
          const sim = buildSimFallback(sym, timeMode);
          sim.probeMs = probeMs || 0;
          sim.fetchMs = 1;
          sim.channelMode = 'sim_fallback';
          return sim;
        }
      }

      /**
       * 严格历史归档拉取：仅读取指定交易日归档，失败直接抛错，绝不回退仿真数据。
       * date 格式 YYYYMMDD；用于历史基准、区间回放预载。
       */
      async function fetchArchiveRaw(sym, date, timeMode, optBase, signal) {
        const base = isSameOrigin8765() ? '' : ((optBase || 'http://127.0.0.1:8765').replace(/\/+$/, ''));
        const url = `${base}/api/surface?symbol=${encodeURIComponent(sym)}&nocache=true&timeMode=${encodeURIComponent(timeMode || 'trading')}&date=${encodeURIComponent(date)}`;
        // 历史归档是本地文件，仍设 15s 上限，避免桥接异常时预载永久挂起
        const ctrl = new AbortController();
        const timer = setTimeout(() => ctrl.abort(), 15000);
        const onAbort = () => ctrl.abort();
        if (signal) signal.addEventListener('abort', onAbort, { once: true });
        try {
          const res = await fetch(url, { cache: 'no-store', signal: ctrl.signal });
          if (!res.ok) throw new Error(`archive_http_${res.status}`);
          const json = await res.json();
          if (!json || !Array.isArray(json.expiries) || !json.expiries.length) throw new Error('archive_empty');
          json.archived = true;
          return json;
        } finally {
          clearTimeout(timer);
          if (signal) signal.removeEventListener('abort', onAbort);
        }
      }

      return { sync, isSameOrigin8765, fetchArchiveRaw };
    })();

    /* -------------------- 5.5 3D 丝绸曲面、等高线、误差棒、无套利告警与策略足迹引擎 -------------------- */
    window.QuantApp = window.QuantApp || {};
    window.QuantApp.Surface3D = (() => {
      let renderer, scene, perspCam, orthoCam, activeCam;
      let rootGroup, surfMesh, wireMesh, baseSurfGroup, baseGroup, dropGroup, sliceGroup, contourGroup, spineGroup, pointGroup, oiGroup, cageGroup, zeroGroup, arbGroup, strategyGroup, beaconMesh;
      let gridMeta = null;
      let isOrtho = false;
      let initialized = false;
      // ===== 自包含常量（不依赖 window.QuantApp.AppController 闭包，避免跨闭包引用 ReferenceError）=====
      const Z_BAR_MAX_H = 4.1 * 0.28;  // OI/GEX 柱最高占 3D 坐标盒高度 28%
      const GAMMA_SCALE = 1e4;
      const raycaster = new THREE.Raycaster();
      const pointerNdc = new THREE.Vector2(-9, -9);

      const camState = {
        target: new THREE.Vector3(0, 1.55, 0),
        curTheta: -0.62, curPhi: 1.06, curRadius: 10.0,
        tgtTheta: -0.62, tgtPhi: 1.06, tgtRadius: 10.0,
        velTheta: 0, velPhi: 0,
        dragging: false, dragBtn: 0, lastX: 0, lastY: 0
      };

      const layers = {
        baseSurf: true, quad: true, walls: true, drops: true, wire: true, slices: true,
        contours: false, spines: false, points: true, oiBars: false, cage: false
      };

      let labelNodes = [];
      let wallAnchors = { put: null, call: null };
      let hoverCallbacks = null;
      let lastFrameTime = performance.now();
      // 按需渲染：仅相机运动 / 动画元素存活 / 场景被修改时渲染，静止时零 GPU 开销
      let needsRender = true;
      // 主题 helper 在本 IIFE 内自持，避免依赖外层作用域（否则 GEX 重建会抛 ReferenceError 中断 Colorbar 更新）
      const isLightTheme = () => document.documentElement.dataset.theme === 'light';

      function clearGroup(g) {
        if (!g) return;
        if (g.children.length) needsRender = true;
        while (g.children.length) {
          const obj = g.children[0];
          g.remove(obj);
          if (obj.geometry) obj.geometry.dispose();
          if (obj.material) {
            const mats = Array.isArray(obj.material) ? obj.material : [obj.material];
            mats.forEach(m => { if (m && m.map) m.map.dispose(); if (m) m.dispose(); });
          }
        }
      }

      function init(container, onHover) {
        hoverCallbacks = onHover;
        const w = Math.max(300, container.clientWidth);
        const h = Math.max(260, container.clientHeight);
        renderer = new THREE.WebGLRenderer({ antialias: true, alpha: true, powerPreference: 'high-performance' });
        renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
        renderer.setSize(w, h, false);
        renderer.domElement.style.width = '100%';
        renderer.domElement.style.height = '100%';
        renderer.domElement.style.display = 'block';
        container.innerHTML = '';
        container.appendChild(renderer.domElement);

        scene = new THREE.Scene();
        perspCam = new THREE.PerspectiveCamera(36, w / h, 0.1, 150);
        const aspect = w / h;
        const frustum = 7.6;
        orthoCam = new THREE.OrthographicCamera(-frustum * aspect, frustum * aspect, frustum, -frustum, 0.1, 150);
        activeCam = perspCam;

        scene.add(new THREE.AmbientLight(0xffffff, 0.62));
        const dir1 = new THREE.DirectionalLight(0xeef6ff, 0.30);
        dir1.position.set(8, 16, 10);
        scene.add(dir1);
        const dir2 = new THREE.DirectionalLight(0xfbcfe8, 0.12);
        dir2.position.set(-10, 8, -8);
        scene.add(dir2);

        rootGroup = new THREE.Group();
        scene.add(rootGroup);
        baseGroup = new THREE.Group();
        baseSurfGroup = new THREE.Group();
        dropGroup = new THREE.Group();
        sliceGroup = new THREE.Group();
        contourGroup = new THREE.Group();
        spineGroup = new THREE.Group();
        pointGroup = new THREE.Group();
        oiGroup = new THREE.Group();
        cageGroup = new THREE.Group();
        zeroGroup = new THREE.Group();
        arbGroup = new THREE.Group();
        strategyGroup = new THREE.Group();
        rootGroup.add(baseGroup, baseSurfGroup, dropGroup, sliceGroup, contourGroup, spineGroup, pointGroup, oiGroup, cageGroup, zeroGroup, arbGroup, strategyGroup);

        beaconMesh = new THREE.Mesh(
          new THREE.SphereGeometry(0.14, 16, 16),
          new THREE.MeshBasicMaterial({ color: 0x38bdf8 })
        );
        beaconMesh.visible = false;
        rootGroup.add(beaconMesh);

        bindPointer(renderer.domElement);
        window.QuantApp.onResizeDebounced(() => handleResize(container), 60);
        initialized = true;
        animate();
      }

      function handleResize(container) {
        if (!renderer || !container) return;
        const w = Math.max(260, container.clientWidth);
        const h = Math.max(220, container.clientHeight);
        renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
        renderer.setSize(w, h, false);
        renderer.domElement.style.width = '100%';
        renderer.domElement.style.height = '100%';
        perspCam.aspect = w / h;
        perspCam.updateProjectionMatrix();
        const aspect = w / h;
        const frustum = camState.curRadius * 0.52;
        orthoCam.left = -frustum * aspect;
        orthoCam.right = frustum * aspect;
        orthoCam.top = frustum;
        orthoCam.bottom = -frustum;
        orthoCam.updateProjectionMatrix();
        needsRender = true;
      }

      function bindPointer(dom) {
        dom.addEventListener('contextmenu', e => e.preventDefault());
        dom.addEventListener('pointerdown', e => {
          dom.setPointerCapture(e.pointerId);
          camState.dragging = true;
          camState.dragBtn = e.button;
          camState.lastX = e.clientX;
          camState.lastY = e.clientY;
          camState.velTheta = 0;
          camState.velPhi = 0;
          if (hoverCallbacks) hoverCallbacks(null);
        });
        dom.addEventListener('pointermove', e => {
          const rect = dom.getBoundingClientRect();
          if (camState.dragging) {
            const dx = e.clientX - camState.lastX;
            const dy = e.clientY - camState.lastY;
            camState.lastX = e.clientX;
            camState.lastY = e.clientY;
            if (camState.dragBtn === 2) {
              const panSpeed = camState.curRadius * 0.0014;
              camState.target.x -= dx * panSpeed;
              camState.target.y += dy * panSpeed;
            } else {
              camState.tgtTheta -= dx * 0.0068;
              camState.tgtPhi = Math.max(0.14, Math.min(Math.PI * 0.48, camState.tgtPhi - dy * 0.0062));
              camState.velTheta = -dx * 0.0022;
              camState.velPhi = -dy * 0.0018;
            }
            return;
          }
          pointerNdc.x = ((e.clientX - rect.left) / rect.width) * 2 - 1;
          pointerNdc.y = -((e.clientY - rect.top) / rect.height) * 2 + 1;
          doHoverPick();
        });
        const endDrag = () => { camState.dragging = false; };
        dom.addEventListener('pointerup', endDrag);
        dom.addEventListener('pointercancel', endDrag);
        dom.addEventListener('pointerleave', () => {
          camState.dragging = false;
          clearGroup(sliceGroup);
          if (hoverCallbacks) hoverCallbacks(null);
        });
        dom.addEventListener('wheel', e => {
          e.preventDefault();
          const factor = Math.exp(e.deltaY * 0.001);
          camState.tgtRadius = Math.max(5.5, Math.min(26, camState.tgtRadius * factor));
        }, { passive: false });
      }

      function doHoverPick() {
        if (!surfMesh || !gridMeta || camState.dragging) return;
        raycaster.setFromCamera(pointerNdc, activeCam);
        const hits = raycaster.intersectObject(surfMesh);
        if (!hits.length) {
          clearGroup(sliceGroup);
          if (hoverCallbacks) hoverCallbacks(null);
          return;
        }
        const pt = hits[0].point;
        const { nx, ny, halfW, halfD, cells } = gridMeta;
        const ix = Math.max(0, Math.min(nx - 1, Math.round(((pt.x + halfW) / (2 * halfW)) * (nx - 1))));
        const iy = Math.max(0, Math.min(ny - 1, Math.round(((halfD - pt.z) / (2 * halfD)) * (ny - 1))));
        const cell = cells[iy][ix];
        if (layers.slices) drawDynamicSlices(ix, iy);
        else clearGroup(sliceGroup);
        if (hoverCallbacks) hoverCallbacks(cell);
      }

      function drawDynamicSlices(ix, iy) {
        clearGroup(sliceGroup);
        if (!gridMeta) return;
        const palette = window.QuantApp.getThemePalette();
        const { nx, ny, cells } = gridMeta;
        const rowPts = [];
        for (let i = 0; i < nx; i++) {
          const c = cells[iy][i];
          rowPts.push(new THREE.Vector3(c.wx, c.wy + 0.03, c.wz));
        }
        const colPts = [];
        for (let j = 0; j < ny; j++) {
          const c = cells[j][ix];
          colPts.push(new THREE.Vector3(c.wx, c.wy + 0.03, c.wz));
        }
        sliceGroup.add(new THREE.Line(
          new THREE.BufferGeometry().setFromPoints(rowPts),
          new THREE.LineBasicMaterial({ color: 0x63e3c8, transparent: true, opacity: 0.95 })
        ));
        sliceGroup.add(new THREE.Line(
          new THREE.BufferGeometry().setFromPoints(colPts),
          new THREE.LineBasicMaterial({ color: 0xea5aa8, transparent: true, opacity: 0.95 })
        ));
        const cur = cells[iy][ix];
        const dropGeo = new THREE.BufferGeometry().setFromPoints([
          new THREE.Vector3(cur.wx, 0.02, cur.wz),
          new THREE.Vector3(cur.wx, cur.wy, cur.wz)
        ]);
        sliceGroup.add(new THREE.Line(dropGeo, new THREE.LineBasicMaterial({ color: palette.surfaceAxis, transparent: true, opacity: 0.65 })));
      }

      function buildQuadrantBase(halfW, halfD) {
        clearGroup(baseGroup);
        const palette = window.QuantApp.getThemePalette();
        const gridMat = new THREE.LineBasicMaterial({ color: palette.surfaceGrid, transparent: true, opacity: 0.72 });
        const segX = 8, segZ = 6;
        const pts = [];
        for (let i = 0; i <= segX; i++) {
          const x = -halfW + (2 * halfW * i) / segX;
          pts.push(x, 0, -halfD, x, 0, halfD);
        }
        for (let j = 0; j <= segZ; j++) {
          const z = -halfD + (2 * halfD * j) / segZ;
          pts.push(-halfW, 0, z, halfW, 0, z);
        }
        const geo = new THREE.BufferGeometry();
        geo.setAttribute('position', new THREE.Float32BufferAttribute(pts, 3));
        baseGroup.add(new THREE.LineSegments(geo, gridMat));

        const crossGeo = new THREE.BufferGeometry();
        crossGeo.setAttribute('position', new THREE.Float32BufferAttribute([
          0, 0.01, -halfD, 0, 0.01, halfD,
          -halfW, 0.01, 0, halfW, 0.01, 0
        ], 3));
        baseGroup.add(new THREE.LineSegments(crossGeo, new THREE.LineBasicMaterial({ color: palette.surfaceAxis, transparent: true, opacity: 0.45 })));

        if (!layers.quad) return;
        const cvs = document.createElement('canvas');
        cvs.width = 1024; cvs.height = 768;
        const ctx = cvs.getContext('2d');
        ctx.clearRect(0, 0, 1024, 768);
        const quads = [
          { x: 0, y: 384, t1: 'Q1 · 近端 Put', t2: '恐慌区' },
          { x: 512, y: 384, t1: 'Q2 · 近端 Call', t2: '追涨区' },
          { x: 0, y: 0, t1: 'Q3 · 远端 Put', t2: '对冲区' },
          { x: 512, y: 0, t1: 'Q4 · 远端 Call', t2: '结构区' }
        ];
        quads.forEach((q, idx) => {
          const colors = palette.quadrants[idx];
          ctx.fillStyle = colors.bg;
          ctx.fillRect(q.x + 12, q.y + 12, 488, 360);
          ctx.fillStyle = colors.fg;
          ctx.font = '700 32px "Inter", "PingFang SC", sans-serif';
          ctx.textAlign = 'center';
          ctx.fillText(q.t1, q.x + 256, q.y + 178);
          ctx.font = '600 28px "Inter", "PingFang SC", sans-serif';
          ctx.fillText(q.t2, q.x + 256, q.y + 224);
        });
        const tex = new THREE.CanvasTexture(cvs);
        tex.anisotropy = renderer.capabilities.getMaxAnisotropy();
        const plane = new THREE.Mesh(
          new THREE.PlaneGeometry(halfW * 2, halfD * 2),
          new THREE.MeshBasicMaterial({ map: tex, transparent: true, depthWrite: false })
        );
        plane.rotation.x = -Math.PI / 2;
        plane.position.y = 0.005;
        baseGroup.add(plane);
      }

      /** 补齐 P1：曲面四角至底座的细腻垂落虚线 */
      function buildCornerDrops(cells, nx, ny) {
        clearGroup(dropGroup);
        if (!layers.drops) return;
        const corners = [
          cells[0][0],
          cells[0][nx - 1],
          cells[ny - 1][0],
          cells[ny - 1][nx - 1]
        ];
        const dashMat = new THREE.LineDashedMaterial({
          color: window.QuantApp.getThemePalette().surfaceDrop,
          dashSize: 0.14,
          gapSize: 0.10,
          transparent: true,
          opacity: 0.78
        });
        const topDotGeo = new THREE.SphereGeometry(0.055, 10, 10);
        const botDotGeo = new THREE.SphereGeometry(0.045, 10, 10);
        const topDotMat = new THREE.MeshBasicMaterial({ color: 0x93c5fd });
        const botDotMat = new THREE.MeshBasicMaterial({ color: 0x475569 });

        corners.forEach(c => {
          const line = new THREE.Line(
            new THREE.BufferGeometry().setFromPoints([
              new THREE.Vector3(c.wx, 0.01, c.wz),
              new THREE.Vector3(c.wx, c.wy, c.wz)
            ]),
            dashMat
          );
          line.computeLineDistances();
          dropGroup.add(line);

          const mTop = new THREE.Mesh(topDotGeo, topDotMat);
          mTop.position.set(c.wx, c.wy, c.wz);
          const mBot = new THREE.Mesh(botDotGeo, botDotMat);
          mBot.position.set(c.wx, 0.02, c.wz);
          dropGroup.add(mTop, mBot);
        });
      }

      /** 补齐 P1：Marching Squares Iso-Vol 等高线（主/次两档，悬浮 0.018 防闪烁） */
      function buildContours(cells, nx, ny, zMin, zMax) {
        clearGroup(contourGroup);
        if (!layers.contours || zMax - zMin < 1e-5) return;

        const levelCount = 9;
        const majorPts = [];
        const minorPts = [];
        const lift = 0.018;

        function interpEdge(a, b, lv) {
          const t = (lv - a.zPlot) / (b.zPlot - a.zPlot);
          return [
            a.wx + (b.wx - a.wx) * t,
            a.wy + (b.wy - a.wy) * t + lift,
            a.wz + (b.wz - a.wz) * t
          ];
        }

        for (let k = 1; k <= levelCount; k++) {
          const lv = zMin + ((zMax - zMin) * k) / (levelCount + 1);
          const targetArr = (k % 2 === 1) ? majorPts : minorPts;

          for (let j = 0; j < ny - 1; j++) {
            for (let i = 0; i < nx - 1; i++) {
              const c0 = cells[j][i];
              const c1 = cells[j][i + 1];
              const c2 = cells[j + 1][i + 1];
              const c3 = cells[j + 1][i];
              const b0 = c0.zPlot >= lv ? 1 : 0;
              const b1 = c1.zPlot >= lv ? 1 : 0;
              const b2 = c2.zPlot >= lv ? 1 : 0;
              const b3 = c3.zPlot >= lv ? 1 : 0;
              const mask = b0 | (b1 << 1) | (b2 << 2) | (b3 << 3);
              if (mask === 0 || mask === 15) continue;

              const edges = [];
              if (b0 !== b1) edges.push(interpEdge(c0, c1, lv));
              if (b1 !== b2) edges.push(interpEdge(c1, c2, lv));
              if (b2 !== b3) edges.push(interpEdge(c2, c3, lv));
              if (b3 !== b0) edges.push(interpEdge(c3, c0, lv));

              if (edges.length === 2) {
                targetArr.push(...edges[0], ...edges[1]);
              } else if (edges.length === 4) {
                const center = 0.25 * (c0.zPlot + c1.zPlot + c2.zPlot + c3.zPlot);
                if ((center >= lv) === (b0 === 1)) {
                  targetArr.push(...edges[0], ...edges[3], ...edges[1], ...edges[2]);
                } else {
                  targetArr.push(...edges[0], ...edges[1], ...edges[2], ...edges[3]);
                }
              }
            }
          }
        }

        if (majorPts.length) {
          const gMaj = new THREE.BufferGeometry();
          gMaj.setAttribute('position', new THREE.Float32BufferAttribute(majorPts, 3));
          contourGroup.add(new THREE.LineSegments(gMaj, new THREE.LineBasicMaterial({
            color: 0xfef08a, transparent: true, opacity: 0.72
          })));
        }
        if (minorPts.length) {
          const gMin = new THREE.BufferGeometry();
          gMin.setAttribute('position', new THREE.Float32BufferAttribute(minorPts, 3));
          contourGroup.add(new THREE.LineSegments(gMin, new THREE.LineBasicMaterial({
            color: 0xffffff, transparent: true, opacity: 0.30
          })));
        }
      }

      /** 3D 盘口 Bid-Ask 垂直误差棒 + 实测残差散点 */
      function buildPointsAndErrorBars(scatterPoints) {
        clearGroup(pointGroup);
        if (!layers.points || !scatterPoints || !scatterPoints.length) return;

        const pPos = [];
        const pCol = [];
        const tightSegs = [], midSegs = [], wideSegs = [];
        const capW = 0.055;

        scatterPoints.forEach(sp => {
          pPos.push(sp.wx, sp.wy, sp.wz);
          const col = sp.residBp > 25 ? [0.96, 0.25, 0.37] : (sp.residBp < -25 ? [0.22, 0.74, 0.97] : [0.95, 0.97, 1.0]);
          pCol.push(col[0], col[1], col[2]);

          if (sp.bidWy !== null && sp.askWy !== null && sp.askWy >= sp.bidWy) {
            const arr = sp.spreadIv < 0.018 ? tightSegs : (sp.spreadIv < 0.045 ? midSegs : wideSegs);
            // 垂直误差棒
            arr.push(sp.wx, sp.bidWy, sp.wz, sp.wx, sp.askWy, sp.wz);
            // 上下横帽
            arr.push(sp.wx - capW, sp.bidWy, sp.wz, sp.wx + capW, sp.bidWy, sp.wz);
            arr.push(sp.wx - capW, sp.askWy, sp.wz, sp.wx + capW, sp.askWy, sp.wz);
          }
        });

        const pg = new THREE.BufferGeometry();
        pg.setAttribute('position', new THREE.Float32BufferAttribute(pPos, 3));
        pg.setAttribute('color', new THREE.Float32BufferAttribute(pCol, 3));
        pointGroup.add(new THREE.Points(pg, new THREE.PointsMaterial({ size: 0.15, vertexColors: true })));

        const addBars = (arr, hex, opacity) => {
          if (!arr.length) return;
          const g = new THREE.BufferGeometry();
          g.setAttribute('position', new THREE.Float32BufferAttribute(arr, 3));
          pointGroup.add(new THREE.LineSegments(g, new THREE.LineBasicMaterial({ color: hex, transparent: true, opacity })));
        };
        addBars(tightSegs, 0x63e3c8, 0.92); // 紧盘口：薄荷青
        addBars(midSegs, 0xfbbf24, 0.72);   // 中点差：琥珀金
        addBars(wideSegs, 0xfb7185, 0.48);  // 宽点差/流动性黑洞：淡玫红
      }

      /** 无套利违背 3D 红色脉冲警示线 */
      function buildArbHighlights(cells, nx, ny) {
        clearGroup(arbGroup);
        const bflySegs = [];
        const calSegs = [];
        for (let j = 0; j < ny; j++) {
          for (let i = 0; i < nx; i++) {
            const c = cells[j][i];
            if (c.arbBfly && i < nx - 1) {
              const n = cells[j][i + 1];
              bflySegs.push(c.wx, c.wy + 0.045, c.wz, n.wx, n.wy + 0.045, n.wz);
            }
            if (c.arbCal && j < ny - 1) {
              const f = cells[j + 1][i];
              calSegs.push(c.wx, c.wy + 0.05, c.wz, f.wx, f.wy + 0.05, f.wz);
            }
          }
        }
        if (bflySegs.length) {
          const g = new THREE.BufferGeometry();
          g.setAttribute('position', new THREE.Float32BufferAttribute(bflySegs, 3));
          arbGroup.add(new THREE.LineSegments(g, new THREE.LineBasicMaterial({ color: 0xff2a55, transparent: true, opacity: 0.95 })));
        }
        if (calSegs.length) {
          const g = new THREE.BufferGeometry();
          g.setAttribute('position', new THREE.Float32BufferAttribute(calSegs, 3));
          arbGroup.add(new THREE.LineSegments(g, new THREE.LineBasicMaterial({ color: 0xf97316, transparent: true, opacity: 0.95 })));
        }
      }

      /** 3D 多腿策略足迹（球体节点 + 垂线 + 跨腿连线） */
      function buildStrategyFootprint(legNodes) {
        clearGroup(strategyGroup);
        if (!legNodes || !legNodes.length) return;

        const pathPts = [];
        legNodes.forEach(node => {
          const isBuy = node.side === 'B';
          const color = isBuy ? 0x10b981 : 0xf43f5e;
          const sphere = new THREE.Mesh(
            new THREE.SphereGeometry(0.16, 18, 18),
            new THREE.MeshBasicMaterial({ color })
          );
          sphere.position.set(node.wx, node.wy + 0.12, node.wz);
          strategyGroup.add(sphere);

          // 光环
          const ring = new THREE.Mesh(
            new THREE.RingGeometry(0.20, 0.25, 24),
            new THREE.MeshBasicMaterial({ color: isBuy ? 0x6ee7b7 : 0xfda4af, side: THREE.DoubleSide, transparent: true, opacity: 0.85 })
          );
          ring.rotation.x = -Math.PI / 2;
          ring.position.set(node.wx, node.wy + 0.06, node.wz);
          strategyGroup.add(ring);

          // 垂直锚定针
          const stem = new THREE.Line(
            new THREE.BufferGeometry().setFromPoints([
              new THREE.Vector3(node.wx, 0.02, node.wz),
              new THREE.Vector3(node.wx, node.wy + 0.12, node.wz)
            ]),
            new THREE.LineBasicMaterial({ color, transparent: true, opacity: 0.72 })
          );
          strategyGroup.add(stem);
          pathPts.push(new THREE.Vector3(node.wx, node.wy + 0.15, node.wz));
        });

        if (pathPts.length >= 2) {
          const line = new THREE.Line(
            new THREE.BufferGeometry().setFromPoints(pathPts),
            new THREE.LineBasicMaterial({ color: 0xfef08a, transparent: true, opacity: 0.92 })
          );
          strategyGroup.add(line);
        }
      }

      function rebuild(model) {
        if (!initialized || !model) return;
        gridMeta = model;
        const { nx, ny, halfW, halfD, cells, zMin, zMax, cMin, cMax, colorMode } = model;
        const palette = window.QuantApp.getThemePalette();

        if (surfMesh) { rootGroup.remove(surfMesh); surfMesh.geometry.dispose(); surfMesh.material.dispose(); }
        if (wireMesh) { rootGroup.remove(wireMesh); wireMesh.geometry.dispose(); wireMesh.material.dispose(); }
        clearGroup(baseSurfGroup);
        clearGroup(spineGroup);
        clearGroup(oiGroup);
        clearGroup(cageGroup);
        clearGroup(zeroGroup);
        clearGroup(sliceGroup);

        buildQuadrantBase(halfW, halfD);

        const positions = new Float32Array(nx * ny * 3);
        const colors = new Float32Array(nx * ny * 3);
        const indices = [];

        for (let j = 0; j < ny; j++) {
          for (let i = 0; i < nx; i++) {
            const idx = j * nx + i;
            const c = cells[j][i];
            positions[idx * 3] = c.wx;
            positions[idx * 3 + 1] = c.wy;
            positions[idx * 3 + 2] = c.wz;

            let rgb;
            if (colorMode === 'gexSign') {
              const absMax = Math.max(1e-5, Math.max(Math.abs(cMin), Math.abs(cMax)));
              rgb = window.QuantApp.ColorScales.sampleGex(c.cVal / absMax);
            } else if (colorMode === 'deltaIv' || colorMode === 'resid' || colorMode === 'vanna') {
              const absMax = Math.max(1e-5, Math.max(Math.abs(cMin), Math.abs(cMax)));
              rgb = window.QuantApp.ColorScales.sampleDiverging(0.5 + (c.cVal / absMax) * 0.5);
            } else {
              const norm = (c.cVal - cMin) / Math.max(1e-5, cMax - cMin);
              rgb = window.QuantApp.ColorScales.sampleSilk(norm);
            }
            colors[idx * 3] = rgb[0];
            colors[idx * 3 + 1] = rgb[1];
            colors[idx * 3 + 2] = rgb[2];

            if (i < nx - 1 && j < ny - 1) {
              const a = idx, b = idx + 1, d = idx + nx, e = idx + nx + 1;
              indices.push(a, d, b, b, d, e);
            }
          }
        }

        const geo = new THREE.BufferGeometry();
        geo.setAttribute('position', new THREE.BufferAttribute(positions, 3));
        geo.setAttribute('color', new THREE.BufferAttribute(colors, 3));
        geo.setIndex(indices);
        geo.attributes.position.needsUpdate = true;
        geo.attributes.color.needsUpdate = true;
        geo.computeVertexNormals();

        surfMesh = new THREE.Mesh(geo, new THREE.MeshLambertMaterial({
          vertexColors: true,
          side: THREE.DoubleSide
        }));
        rootGroup.add(surfMesh);

        const gexWire = colorMode === 'gexSign';
        const wireColor = gexWire ? (isLightTheme() ? 0x64748B : 0xB6C2D9) : palette.surfaceWire;
        const wireOpacity = gexWire ? (isLightTheme() ? 0.18 : 0.14) : palette.surfaceWireOpacity;
        wireMesh = new THREE.Mesh(geo, new THREE.MeshBasicMaterial({
          color: wireColor,
          wireframe: true,
          transparent: true,
          opacity: wireOpacity
        }));
        wireMesh.visible = layers.wire;
        rootGroup.add(wireMesh);

        // GEX 模式：Z=0 半透明参考面 + 细虚线网格边框，明确正负凸凹
        if (colorMode === 'gexSign') {
          const zr = Math.max(1e-6, zMax - zMin);
          const zeroY = 0.65 + ((0 - zMin) / zr) * 3.25;
          const zeroColor = isLightTheme() ? 0x64748B : 0x9CC8F5;
          const plane = new THREE.Mesh(
            new THREE.PlaneGeometry(halfW * 2, halfD * 2),
            new THREE.MeshBasicMaterial({
              color: zeroColor,
              transparent: true,
              opacity: 0.15,
              depthWrite: false,
              side: THREE.DoubleSide
            })
          );
          plane.rotation.x = -Math.PI / 2;
          plane.position.y = zeroY;
          plane.renderOrder = 1;
          zeroGroup.add(plane);

          const y = zeroY + 0.004;
          const gridPts = [];
          gridPts.push(
            -halfW, y, -halfD, halfW, y, -halfD,
            halfW, y, -halfD, halfW, y, halfD,
            halfW, y, halfD, -halfW, y, halfD,
            -halfW, y, halfD, -halfW, y, -halfD
          );
          for (let k = 1; k < 4; k++) {
            const x = -halfW + (2 * halfW * k) / 4;
            const z = -halfD + (2 * halfD * k) / 4;
            gridPts.push(x, y, -halfD, x, y, halfD);
            gridPts.push(-halfW, y, z, halfW, y, z);
          }
          const gridGeo = new THREE.BufferGeometry();
          gridGeo.setAttribute('position', new THREE.Float32BufferAttribute(gridPts, 3));
          const grid = new THREE.LineSegments(gridGeo, new THREE.LineDashedMaterial({
            color: zeroColor,
            transparent: true,
            opacity: 0.34,
            dashSize: 0.18,
            gapSize: 0.16,
            depthWrite: false
          }));
          grid.computeLineDistances();
          zeroGroup.add(grid);
        }

        // 3D 基准虚线面（仅 IV 高度模式有效；非 IV 模式自动隐藏）
        if (layers.baseSurf && model.hasBaseline && model.zMetric === 'iv') {
          const isApproxBase = model.baselineConfidence === 'approx_fallback';
          const bPos = new Float32Array(nx * ny * 3);
          for (let j = 0; j < ny; j++) {
            for (let i = 0; i < nx; i++) {
              const idx = j * nx + i;
              const c = cells[j][i];
              bPos[idx * 3] = c.wx;
              bPos[idx * 3 + 1] = c.baseWy;
              bPos[idx * 3 + 2] = c.wz;
            }
          }
          const bGeo = new THREE.BufferGeometry();
          bGeo.setAttribute('position', new THREE.BufferAttribute(bPos, 3));
          bGeo.setIndex(indices);
          bGeo.computeVertexNormals();

          baseSurfGroup.add(new THREE.Mesh(bGeo, new THREE.MeshBasicMaterial({
            color: isApproxBase ? palette.baselineApprox3d : palette.baseline3d,
            transparent: true,
            opacity: isApproxBase ? 0.04 : 0.075,
            side: THREE.DoubleSide,
            depthWrite: false
          })));

          const dashedSmileMat = new THREE.LineDashedMaterial({
            color: isApproxBase ? palette.baselineApprox3d : palette.baseline3d,
            dashSize: isApproxBase ? 0.10 : 0.17,
            gapSize: isApproxBase ? 0.18 : 0.11,
            transparent: true,
            opacity: isApproxBase ? 0.42 : 0.74
          });
          for (let j = 0; j < ny; j++) {
            const pts = [];
            for (let i = 0; i < nx; i++) {
              const c = cells[j][i];
              pts.push(new THREE.Vector3(c.wx, c.baseWy + 0.01, c.wz));
            }
            const l = new THREE.Line(new THREE.BufferGeometry().setFromPoints(pts), dashedSmileMat);
            l.computeLineDistances();
            baseSurfGroup.add(l);
          }

          const dashedTermMat = new THREE.LineDashedMaterial({
            color: isApproxBase ? palette.baselineApprox3d : palette.baselineTerm3d,
            dashSize: 0.14,
            gapSize: 0.14,
            transparent: true,
            opacity: isApproxBase ? 0.28 : 0.48
          });
          const colStep = Math.max(1, Math.floor((nx - 1) / 6));
          for (let i = 0; i < nx; i += colStep) {
            const pts = [];
            for (let j = 0; j < ny; j++) {
              const c = cells[j][i];
              pts.push(new THREE.Vector3(c.wx, c.baseWy + 0.01, c.wz));
            }
            const l = new THREE.Line(new THREE.BufferGeometry().setFromPoints(pts), dashedTermMat);
            l.computeLineDistances();
            baseSurfGroup.add(l);
          }

          if (!isApproxBase) {
            const upPts = [], dnPts = [];
            const keyCols = [0, Math.round((nx - 1) * 0.25), Math.round((nx - 1) * 0.5), Math.round((nx - 1) * 0.75), nx - 1];
            for (let j = 0; j < ny; j++) {
              keyCols.forEach(i => {
                const c = cells[j][i];
                if (Math.abs(c.wy - c.baseWy) < 0.04) return;
                const arr = c.wy >= c.baseWy ? upPts : dnPts;
                arr.push(c.wx, c.baseWy, c.wz, c.wx, c.wy, c.wz);
              });
            }
            if (upPts.length) {
              const ug = new THREE.BufferGeometry();
              ug.setAttribute('position', new THREE.Float32BufferAttribute(upPts, 3));
              baseSurfGroup.add(new THREE.LineSegments(ug, new THREE.LineBasicMaterial({ color: 0xf43f5e, transparent: true, opacity: 0.55 })));
            }
            if (dnPts.length) {
              const dg = new THREE.BufferGeometry();
              dg.setAttribute('position', new THREE.Float32BufferAttribute(dnPts, 3));
              baseSurfGroup.add(new THREE.LineSegments(dg, new THREE.LineBasicMaterial({ color: 0x38bdf8, transparent: true, opacity: 0.55 })));
            }
          }
        }

        // 四角垂落虚线 & 等高线 & 盘口误差棒 & 无套利警示 & 策略足迹
        buildCornerDrops(cells, nx, ny);
        buildContours(cells, nx, ny, zMin, zMax);
        // 盘口误差棒仅属于 IV 坐标系；非 IV 高度模式强制隐藏
        if (model.zMetric === 'iv') buildPointsAndErrorBars(model.scatterPoints);
        else clearGroup(pointGroup);
        buildArbHighlights(cells, nx, ny);
        buildStrategyFootprint(model.strategyNodes);

        if (layers.spines && model.spines) {
          [{ key: 'p25', color: 0xf43f5e }, { key: 'atm', color: palette.atmSpine }, { key: 'c25', color: 0x10b981 }].forEach(d => {
            const pts = model.spines[d.key];
            if (pts && pts.length >= 2) {
              spineGroup.add(new THREE.Line(
                new THREE.BufferGeometry().setFromPoints(pts),
                new THREE.LineBasicMaterial({ color: d.color, linewidth: 2 })
              ));
            }
          });
        }

        // 基底 3D OI / GEX 柱
        if (layers.oiBars && model.oiBars && model.oiBars.length) {
          model.oiBars.forEach(bar => {
            const h = Math.max(0.05, bar.normH * Z_BAR_MAX_H);
            const mesh = new THREE.Mesh(
              new THREE.BoxGeometry(bar.width || 0.11, h, 0.11),
              new THREE.MeshBasicMaterial({ color: bar.color, transparent: true, opacity: 0.76 })
            );
            mesh.position.set(bar.wx, h / 2, bar.wz);
            oiGroup.add(mesh);
          });
        }

        if (layers.cage) {
          const boxPts = [
            -halfW, 0, -halfD, -halfW, 4.1, -halfD,
            halfW, 0, -halfD, halfW, 4.1, -halfD,
            -halfW, 4.1, -halfD, halfW, 4.1, -halfD,
            -halfW, 2.05, -halfD, halfW, 2.05, -halfD
          ];
          const cg = new THREE.BufferGeometry();
          cg.setAttribute('position', new THREE.Float32BufferAttribute(boxPts, 3));
          cageGroup.add(new THREE.LineSegments(cg, new THREE.LineBasicMaterial({ color: palette.surfaceCage, transparent: true, opacity: 0.45 })));
        }

        buildProjectedLabels(model);
      }

      function buildProjectedLabels(model) {
        const overlay = document.getElementById('labelOverlay');
        if (!overlay) return;
        overlay.innerHTML = '';
        labelNodes = [];
        const { halfW, halfD, xTicks, expiries, walls, timeMode, oiMode } = model;

        xTicks.forEach(tk => {
          const el = document.createElement('div');
          el.className = 'proj-label text-[11px] font-mono text-slate-300/90';
          el.textContent = tk.label;
          overlay.appendChild(el);
          labelNodes.push({ el, pos: new THREE.Vector3(tk.wx, -0.08, halfD + 0.46), anchor: 'center' });
        });

        expiries.forEach((ex, idx) => {
          const wz = halfD - (2 * halfD * idx) / Math.max(1, expiries.length - 1);
          const el = document.createElement('div');
          const isNear = idx === 0;
          const isMain = !!ex.is_main;
          let prefix = '';
          if (isNear && isMain) prefix = '近月/主力 ';
          else if (isNear) prefix = '近月 ';
          else if (isMain) prefix = '主力 ';
          const dVal = timeMode === 'trading' ? `${ex.tradingDte}T` : `${ex.dte}d`;
          el.className = (isNear || isMain)
            ? 'proj-label text-[11px] font-mono font-semibold text-slate-200'
            : 'proj-label text-[10.5px] font-mono text-slate-400/80';
          el.textContent = `${prefix}${ex.contract.slice(-4)} (${dVal})`;
          overlay.appendChild(el);
          labelNodes.push({ el, pos: new THREE.Vector3(-halfW - 0.55, 0.05, wz), anchor: 'right' });
        });

        wallAnchors = { put: null, call: null };
        if (layers.walls && walls) {
          const pPrefix = oiMode === 'gex' ? '-GEX 墙' : 'Put Wall';
          const cPrefix = oiMode === 'gex' ? '+GEX 墙' : 'Call Wall';
          if (walls.put) {
            const pill = document.createElement('div');
            pill.className = 'proj-label wall-pill wall-pill-put';
            pill.textContent = `${pPrefix} ${Math.round(walls.put.strike)}`;
            pill.title = `${pPrefix} ${walls.put.strike.toLocaleString()} (${walls.put.contract})`;
            const dot = document.createElement('div');
            dot.className = 'wall-dot bg-[#FB7185] shadow-[0_0_10px_#FB7185]';
            const leader = document.createElement('div');
            leader.className = 'wall-leader';
            leader.style.background = '#FB7185';
            overlay.appendChild(pill);
            overlay.appendChild(dot);
            overlay.appendChild(leader);
            wallAnchors.put = {
              pill, dot, leader,
              pos: new THREE.Vector3(walls.put.wx, walls.put.wy + 0.25, walls.put.wz),
              dotPos: new THREE.Vector3(walls.put.wx, walls.put.wy + 0.04, walls.put.wz)
            };
          }
          if (walls.call) {
            const pill = document.createElement('div');
            pill.className = 'proj-label wall-pill wall-pill-call';
            pill.textContent = `${cPrefix} ${Math.round(walls.call.strike)}`;
            pill.title = `${cPrefix} ${walls.call.strike.toLocaleString()} (${walls.call.contract})`;
            const dot = document.createElement('div');
            dot.className = 'wall-dot bg-[#FBBF24] shadow-[0_0_10px_#FBBF24]';
            const leader = document.createElement('div');
            leader.className = 'wall-leader';
            leader.style.background = '#FBBF24';
            overlay.appendChild(pill);
            overlay.appendChild(dot);
            overlay.appendChild(leader);
            wallAnchors.call = {
              pill, dot, leader,
              pos: new THREE.Vector3(walls.call.wx, walls.call.wy + 0.25, walls.call.wz),
              dotPos: new THREE.Vector3(walls.call.wx, walls.call.wy + 0.04, walls.call.wz)
            };
          }
        }
      }

      const tmpVec = new THREE.Vector3();
      function projectToScreen(vec, w, h) {
        tmpVec.copy(vec).project(activeCam);
        return {
          x: (tmpVec.x * 0.5 + 0.5) * w,
          y: (-tmpVec.y * 0.5 + 0.5) * h,
          visible: tmpVec.z < 1 && tmpVec.z > -1
        };
      }

      function updateProjectedLabels() {
        if (!renderer) return;
        const w = renderer.domElement.clientWidth;
        const h = renderer.domElement.clientHeight;
        if (!w || !h) return;

        // ===== 第一遍：算所有 label 基础屏幕坐标 =====
        const screenYs = [];  // 累积防碰撞偏移量
        const expiryYs = [];  // anchor='right' 的 expiry 标签屏幕 Y 列表（防碰撞用）

        for (let i = 0; i < labelNodes.length; i++) {
          const n = labelNodes[i];
          const p = projectToScreen(n.pos, w, h);
          if (!p.visible) { n.el.style.opacity = '0'; continue; }
          n.el.style.opacity = '1';
          // 尺寸惰性缓存（隐藏时宽度为 0 不缓存，避免锁定错误值），消除每帧强制布局
          if (!n.w) n.w = n.el.offsetWidth;
          const ox = n.anchor === 'right' ? -n.w : -n.w * 0.5;
          const tx = Math.max(2, Math.min(w - n.w - 2, p.x + ox));
          screenYs[i] = p.y - 8;
          if (n.anchor === 'right') expiryYs.push({ i, y: p.y - 8 });
          const t = `translate3d(${tx.toFixed(1)}px, ${screenYs[i].toFixed(1)}px, 0)`;
          if (n._lastT !== t) { n.el.style.transform = t; n._lastT = t; }
        }

        // ===== 左侧 expiry 标签防碰撞（屏幕相邻间距 < 14px 时微调推开）=====
        if (expiryYs.length >= 2) {
          expiryYs.sort((a, b) => a.y - b.y);  // 从上到下排序
          const MIN_GAP = 14;
          const DODGE = 7;  // 每次推开距离
          let totalOffset = 0;
          for (let k = 1; k < expiryYs.length; k++) {
            const above = expiryYs[k - 1];
            const cur = expiryYs[k];
            // 当前标签的屏幕 Y（含累计偏移）
            const curYWithOffset = cur.y + totalOffset;
            const aboveBottom = above.y + totalOffset + 11;  // 上方标签高度约 11px
            if (curYWithOffset - aboveBottom < MIN_GAP) {
              // 碰撞 — 推开当前标签及其后所有标签
              totalOffset += DODGE;
              curYWithOffset + 0;  // 仅让 totalOffset 增加，后面自然推
            }
            // 更新累计偏移
            expiryYs[k]._offset = totalOffset;
          }
          // 应用偏移到 DOM
          if (totalOffset > 0) {
            for (const item of expiryYs) {
              if (item._offset) {
                const n = labelNodes[item.i];
                const p = projectToScreen(n.pos, w, h);
                if (!p.visible) continue;
                if (!n.w) n.w = n.el.offsetWidth;
                const ox = n.anchor === 'right' ? -n.w : -n.w * 0.5;
                const tx = Math.max(2, Math.min(w - n.w - 2, p.x + ox));
                const t = `translate3d(${tx.toFixed(1)}px, ${(p.y - 8 + item._offset).toFixed(1)}px, 0)`;
                if (n._lastT !== t) { n.el.style.transform = t; n._lastT = t; }
              }
            }
          }
        }

        const pInfo = wallAnchors.put ? projectToScreen(wallAnchors.put.pos, w, h) : null;
        const cInfo = wallAnchors.call ? projectToScreen(wallAnchors.call.pos, w, h) : null;
        let putOffY = -28, callOffY = -28;
        if (pInfo && cInfo && pInfo.visible && cInfo.visible && Math.abs(pInfo.x - cInfo.x) < 175 && Math.abs(pInfo.y - cInfo.y) < 34) {
          putOffY = -44;
          callOffY = 12;
        }
        if (wallAnchors.put && pInfo) {
          const pa = wallAnchors.put;
          if (!pa.pw) { pa.pw = pa.pill.offsetWidth; pa.ph = pa.pill.offsetHeight; }
          const dp = projectToScreen(wallAnchors.put.dotPos, w, h);
          pa.pill.style.opacity = pInfo.visible ? '1' : '0';
          pa.dot.style.opacity = dp.visible ? '1' : '0';
          const pillTop = pInfo.y + putOffY;
          pa.pill.style.transform = `translate3d(${(pInfo.x - pa.pw * 0.5).toFixed(1)}px, ${pillTop.toFixed(1)}px, 0)`;
          pa.dot.style.transform = `translate3d(${(dp.x - 3.5).toFixed(1)}px, ${(dp.y - 3.5).toFixed(1)}px, 0)`;
          if (pa.leader) {
            const pillBottom = pillTop + pa.ph;
            pa.leader.style.height = `${Math.max(3, dp.y - pillBottom).toFixed(1)}px`;
            pa.leader.style.opacity = dp.visible ? '0.52' : '0';
            pa.leader.style.transform = `translate3d(${dp.x.toFixed(1)}px, ${pillBottom.toFixed(1)}px, 0)`;
          }
        }
        if (wallAnchors.call && cInfo) {
          const ca = wallAnchors.call;
          if (!ca.pw) { ca.pw = ca.pill.offsetWidth; ca.ph = ca.pill.offsetHeight; }
          const dp = projectToScreen(wallAnchors.call.dotPos, w, h);
          ca.pill.style.opacity = cInfo.visible ? '1' : '0';
          ca.dot.style.opacity = dp.visible ? '1' : '0';
          const pillTop = cInfo.y + callOffY;
          ca.pill.style.transform = `translate3d(${(cInfo.x - ca.pw * 0.5).toFixed(1)}px, ${pillTop.toFixed(1)}px, 0)`;
          ca.dot.style.transform = `translate3d(${(dp.x - 3.5).toFixed(1)}px, ${(dp.y - 3.5).toFixed(1)}px, 0)`;
          if (ca.leader) {
            const pillBottom = pillTop + ca.ph;
            ca.leader.style.height = `${Math.max(3, dp.y - pillBottom).toFixed(1)}px`;
            ca.leader.style.opacity = dp.visible ? '0.52' : '0';
            ca.leader.style.transform = `translate3d(${dp.x.toFixed(1)}px, ${pillBottom.toFixed(1)}px, 0)`;
          }
        }
      }

      function animate() {
        requestAnimationFrame(animate);
        // 隐藏模块 / 后台标签页：跳过全部相机计算与 GPU 渲染（rAF 仅保留轻量调度）
        const dom = renderer && renderer.domElement;
        if (!dom || document.hidden || !dom.clientWidth || !dom.clientHeight) {
          lastFrameTime = performance.now();
          return;
        }
        const now = performance.now();
        const dt = Math.min(0.05, (now - lastFrameTime) / 1000);
        lastFrameTime = now;

        if (!camState.dragging) {
          camState.tgtTheta += camState.velTheta;
          camState.tgtPhi = Math.max(0.14, Math.min(Math.PI * 0.48, camState.tgtPhi + camState.velPhi));
          const decay = Math.exp(-7.5 * dt);
          camState.velTheta *= decay;
          camState.velPhi *= decay;
        }
        const smooth = 1 - Math.exp(-11.5 * dt);
        camState.curTheta += (camState.tgtTheta - camState.curTheta) * smooth;
        camState.curPhi += (camState.tgtPhi - camState.curPhi) * smooth;
        camState.curRadius += (camState.tgtRadius - camState.curRadius) * smooth;

        const r = camState.curRadius;
        const sinP = Math.sin(camState.curPhi);
        const cx = camState.target.x + r * sinP * Math.sin(camState.curTheta);
        const cy = camState.target.y + r * Math.cos(camState.curPhi);
        const cz = camState.target.z + r * sinP * Math.cos(camState.curTheta);

        perspCam.position.set(cx, cy, cz);
        perspCam.lookAt(camState.target);

        const aspect = renderer.domElement.clientWidth / Math.max(1, renderer.domElement.clientHeight);
        const frustum = r * 0.52;
        orthoCam.left = -frustum * aspect;
        orthoCam.right = frustum * aspect;
        orthoCam.top = frustum;
        orthoCam.bottom = -frustum;
        orthoCam.position.set(cx, cy, cz);
        orthoCam.lookAt(camState.target);
        orthoCam.updateProjectionMatrix();

        if (beaconMesh && beaconMesh.visible) {
          const s = 1 + 0.35 * Math.sin(now * 0.008);
          beaconMesh.scale.set(s, s, s);
        }
        // 无套利违背脉冲高亮动画
        if (arbGroup && arbGroup.children.length) {
          const pulse = 0.45 + 0.55 * (0.5 + 0.5 * Math.sin(now * 0.009));
          for (let i = 0; i < arbGroup.children.length; i++) {
            const m = arbGroup.children[i].material;
            if (m) m.opacity = pulse;
          }
        }

        // 相机仍在缓动/拖拽，或存在脉冲动画元素，或场景被修改 → 才渲染；静止时完全跳过
        const camMoving = camState.dragging
          || Math.abs(camState.tgtTheta - camState.curTheta) > 1e-4
          || Math.abs(camState.tgtPhi - camState.curPhi) > 1e-4
          || Math.abs(camState.tgtRadius - camState.curRadius) > 1e-4
          || Math.abs(camState.velTheta) > 1e-5 || Math.abs(camState.velPhi) > 1e-5;
        const animated = (beaconMesh && beaconMesh.visible) || (arbGroup && arbGroup.children.length > 0);
        if (needsRender || camMoving || animated) {
          renderer.render(scene, activeCam);
          updateProjectedLabels();
          needsRender = false;
        }
      }

      function setProjection(ortho) {
        isOrtho = !!ortho;
        activeCam = isOrtho ? orthoCam : perspCam;
        needsRender = true;
        return isOrtho;
      }

      function setViewPreset(num) {
        camState.velTheta = 0; camState.velPhi = 0;
        camState.target.set(0, 1.55, 0);
        if (num === 1) { camState.tgtTheta = -0.62; camState.tgtPhi = 1.06; camState.tgtRadius = 10.0; }
        else if (num === 2) { camState.tgtTheta = 0.0; camState.tgtPhi = 0.14; camState.tgtRadius = 9.6; setProjection(true); }
        else if (num === 3) { camState.tgtTheta = 0.0; camState.tgtPhi = 1.48; camState.tgtRadius = 9.4; setProjection(true); }
        else if (num === 4) { camState.tgtTheta = -Math.PI / 2; camState.tgtPhi = 1.48; camState.tgtRadius = 9.4; setProjection(true); }
      }

      function setLayer(key, val) {
        layers[key] = val;
        if (key === 'wire' && wireMesh) wireMesh.visible = val;
        if (key === 'baseSurf' && baseSurfGroup) baseSurfGroup.visible = val;
        needsRender = true;
      }
      function getLayer(key) { return !!layers[key]; }

      function showBeacon(wx, wy, wz) {
        if (!beaconMesh) return;
        beaconMesh.position.set(wx, wy + 0.08, wz);
        beaconMesh.visible = true;
        needsRender = true;
      }

      return { init, handleResize, rebuild, setProjection, isOrtho: () => isOrtho, setViewPreset, setLayer, getLayer, showBeacon };
    })();

    /* -------------------- 5.6 2D 切片图（Bid/Ask误差须 + HV20基准线 + OI/GEX墙） -------------------- */
    window.QuantApp = window.QuantApp || {};
    window.QuantApp.Charts2D = (() => {
      function getT(ex, timeMode) {
        if (!ex) return 30 / 244;
        if (timeMode === 'calendar') return Math.max(1, ex.dte || 1) / 365.0;
        const td = ex.tradingDte || Math.max(1, Math.round((ex.dte || 1) * 244 / 365));
        return Math.max(1, td) / 244.0;
      }

      function draw2D(mode, target, baseTarget, opts) {
        const canvas = document.getElementById('canvas2dChart');
        if (!canvas || !target) return;
        const { r = 0.018, timeMode = 'trading', hv20 = null, oiMode = 'oi', mult = 10, isApproxBase = false, showBidAsk = true } = opts || {};
        const palette = window.QuantApp.getThemePalette();
        const rect = canvas.getBoundingClientRect();
        const w = Math.max(200, rect.width || 320), h = Math.max(120, rect.height || 152);
        const dpr = Math.min(window.devicePixelRatio || 1, 2);
        canvas.width = Math.round(w * dpr);
        canvas.height = Math.round(h * dpr);
        const ctx = canvas.getContext('2d');
        ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
        ctx.clearRect(0, 0, w, h);

        const pad = { l: 42, r: 12, t: 10, b: 20 };
        const pw = w - pad.l - pad.r, ph = h - pad.t - pad.b;
        canvas._smileGeom = null; // 非 smile 模式清空 hover 几何

        if (mode === 'smile') {
          const expiry = target;
          const baseExpiry = baseTarget;
          const T = getT(expiry, timeMode);
          const F = expiry.forward;
          const ks = [];
          for (let i = 0; i <= 44; i++) ks.push(-0.18 + (0.36 * i) / 44);
          const sviVals = ks.map(k => window.QuantApp.QuantMath.sviIv(k, T, expiry.svi) * 100);
          const baseVals = baseExpiry ? ks.map(k => window.QuantApp.QuantMath.sviIv(k, getT(baseExpiry, timeMode), baseExpiry.svi) * 100) : [];
          const mktPts = (expiry.strikes || []).map(s => ({
            k: Math.log(s.strike / F),
            strike: s.strike,
            iv: s.iv * 100,
            // 历史归档/回放没有盘中盘口，剔除 Bid/Ask 须线
            bidIv: showBidAsk && typeof s.bidIv === 'number' ? s.bidIv * 100 : null,
            askIv: showBidAsk && typeof s.askIv === 'number' ? s.askIv * 100 : null,
            spreadIv: showBidAsk && typeof s.spreadIv === 'number' ? s.spreadIv : null
          })).filter(p => p.k >= -0.19 && p.k <= 0.19);

          // Y 轴量程只由 SVI / 基准 / 实测 IV 决定；Bid-Ask 极端盘口不参与量程，
          // 越界盘口改为裁剪 + 真值三角标注，避免单条坏报价压扁整条微笑
          const allY = sviVals.concat(baseVals);
          mktPts.forEach(p => allY.push(p.iv));
          const yTicks = window.QuantApp.ChartKit.niceTicks(Math.min(...allY), Math.max(...allY), 4);
          const minY = yTicks[0], maxY = yTicks[yTicks.length - 1];
          const toX = k => pad.l + ((k + 0.18) / 0.36) * pw;
          const toY = v => pad.t + ph - ((v - minY) / Math.max(1e-4, maxY - minY)) * ph;
          const clampY = v => Math.max(pad.t, Math.min(pad.t + ph, toY(v)));

          // ATM 竖线 + 横向淡网格（5 档 niceTicks，替代原 min/max 两刻度）
          ctx.strokeStyle = palette.grid;
          ctx.beginPath();
          ctx.moveTo(toX(0), pad.t); ctx.lineTo(toX(0), pad.t + ph);
          ctx.stroke();
          yTicks.forEach(v => {
            const y = toY(v);
            ctx.beginPath(); ctx.moveTo(pad.l, y); ctx.lineTo(pad.l + pw, y); ctx.stroke();
          });

          // 基准虚线（低置信兜底虚化）
          if (baseVals.length) {
            ctx.strokeStyle = isApproxBase ? palette.baselineApprox : palette.baseline;
            ctx.setLineDash(isApproxBase ? [2, 4] : [4, 3]);
            ctx.lineWidth = 1.4;
            ctx.beginPath();
            ks.forEach((k, i) => {
              const x = toX(k), y = toY(baseVals[i]);
              if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
            });
            ctx.stroke();
            ctx.setLineDash([]);
          }

          // Bid-Ask 垂直误差须线（越界裁剪到绘图区边缘）
          mktPts.forEach(p => {
            if (p.bidIv === null || p.askIv === null || p.askIv < p.bidIv) return;
            const x = toX(p.k), yb = clampY(p.bidIv), ya = clampY(p.askIv);
            const sp = p.spreadIv || 0.02;
            ctx.strokeStyle = sp < 0.018 ? palette.mint : (sp < 0.045 ? palette.baseline : palette.rose);
            ctx.lineWidth = 1.1;
            ctx.beginPath();
            ctx.moveTo(x, yb); ctx.lineTo(x, ya);
            ctx.moveTo(x - 2.5, yb); ctx.lineTo(x + 2.5, yb);
            ctx.moveTo(x - 2.5, ya); ctx.lineTo(x + 2.5, ya);
            ctx.stroke();
            // 越界盘口显式标注真值，不静默截断
            if (p.askIv > maxY) window.QuantApp.ChartKit.drawOffscaleMarker(ctx, x, pad.t, p.askIv, v => v.toFixed(1) + '%', 'up', palette.rose);
            if (p.bidIv < minY) window.QuantApp.ChartKit.drawOffscaleMarker(ctx, x, pad.t + ph, p.bidIv, v => v.toFixed(1) + '%', 'down', palette.mint);
          });

          // 流动性加权 SVI 曲线
          ctx.strokeStyle = palette.cyan;
          ctx.lineWidth = 2;
          ctx.beginPath();
          ks.forEach((k, i) => {
            const x = toX(k), y = toY(sviVals[i]);
            if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
          });
          ctx.stroke();

          // 蝶式无套利违背段红色高亮
          ctx.strokeStyle = '#FF2A55';
          ctx.lineWidth = 2.6;
          for (let i = 0; i < ks.length - 1; i++) {
            if (window.QuantApp.QuantMath.sviButterflyG(ks[i], expiry.svi) < -1e-4) {
              ctx.beginPath();
              ctx.moveTo(toX(ks[i]), toY(sviVals[i]));
              ctx.lineTo(toX(ks[i + 1]), toY(sviVals[i + 1]));
              ctx.stroke();
            }
          }

          // 实测散点
          ctx.fillStyle = palette.pink;
          mktPts.forEach(p => {
            ctx.beginPath();
            ctx.arc(toX(p.k), toY(p.iv), 2.3, 0, Math.PI * 2);
            ctx.fill();
          });

          ctx.font = '10px "JetBrains Mono", monospace';
          ctx.fillStyle = palette.tick;
          ctx.textAlign = 'right';
          yTicks.forEach(v => ctx.fillText(v.toFixed(1) + '%', pad.l - 4, toY(v) + 3));
          ctx.textAlign = 'center';
          ctx.fillText('-15%', toX(-0.15), h - 4);
          ctx.fillText('ATM', toX(0), h - 4);
          ctx.fillText('+15%', toX(0.15), h - 4);

          // 记录 hover 几何，供十字读数 HUD 使用
          canvas._smileGeom = {
            pad, pw, ph, w, h, T, svi: expiry.svi,
            baseT: baseExpiry ? getT(baseExpiry, timeMode) : null,
            baseSvi: baseExpiry ? baseExpiry.svi : null,
            mktPts, minY, maxY
          };
        } else if (mode === 'term') {
          const list = Array.isArray(target) ? target : [target];
          const baseList = Array.isArray(baseTarget) ? baseTarget : [];
          const vals = list.map(e => window.QuantApp.QuantMath.sviIv(0, getT(e, timeMode), e.svi) * 100);
          const bVals = list.map(e => {
            const m = baseList.find(b => b.contract === e.contract);
            return m ? window.QuantApp.QuantMath.sviIv(0, getT(m, timeMode), m.svi) * 100 : null;
          });
          const allY = vals.concat(bVals.filter(v => v !== null));
          const hv20Pct = (typeof hv20 === 'number' && hv20 > 0) ? hv20 * 100 : null;
          if (hv20Pct !== null) allY.push(hv20Pct);
          const minY = Math.min(...allY) - 1.4, maxY = Math.max(...allY) + 1.4;
          const toX = i => list.length === 1 ? pad.l + pw / 2 : pad.l + (i / (list.length - 1)) * pw;
          const toY = v => pad.t + ph - ((v - minY) / Math.max(1e-4, maxY - minY)) * ph;

          // HV20 水平参考虚线（直观识别卖方收割区 vs 买方低估区）
          if (hv20Pct !== null) {
            const hy = toY(hv20Pct);
            ctx.save();
            ctx.strokeStyle = palette.violet;
            ctx.setLineDash([5, 3]);
            ctx.lineWidth = 1.4;
            ctx.beginPath();
            ctx.moveTo(pad.l, hy); ctx.lineTo(w - pad.r, hy);
            ctx.stroke();
            ctx.setLineDash([]);
            ctx.font = '600 9.5px "JetBrains Mono", monospace';
            ctx.fillStyle = palette.violet;
            ctx.textAlign = 'right';
            ctx.fillText(`HV20 ${hv20Pct.toFixed(1)}%`, w - pad.r - 2, Math.max(pad.t + 9, hy - 3));
            ctx.restore();
          }

          if (bVals.some(v => v !== null)) {
            ctx.strokeStyle = isApproxBase ? palette.baselineApprox : palette.baseline;
            ctx.setLineDash([4, 3]);
            ctx.lineWidth = 1.4;
            ctx.beginPath();
            let started = false;
            bVals.forEach((v, i) => {
              if (v === null) return;
              const x = toX(i), y = toY(v);
              if (!started) { ctx.moveTo(x, y); started = true; } else ctx.lineTo(x, y);
            });
            ctx.stroke();
            ctx.setLineDash([]);
          }

          ctx.strokeStyle = palette.mint;
          ctx.lineWidth = 2;
          ctx.beginPath();
          vals.forEach((v, i) => {
            const x = toX(i), y = toY(v);
            if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
          });
          ctx.stroke();

          ctx.font = '10px "JetBrains Mono", monospace';
          vals.forEach((v, i) => {
            const x = toX(i), y = toY(v);
            ctx.fillStyle = palette.pink;
            ctx.beginPath(); ctx.arc(x, y, 3, 0, Math.PI * 2); ctx.fill();
            ctx.fillStyle = palette.secondary;
            ctx.textAlign = 'center';
            const lbl = timeMode === 'trading' ? `${list[i].tradingDte || list[i].dte}T` : `${list[i].dte}d`;
            ctx.fillText(lbl, x, h - 4);
          });
          ctx.textAlign = 'right';
          ctx.fillStyle = palette.tick;
          ctx.fillText(maxY.toFixed(1) + '%', pad.l - 4, pad.t + 8);
          ctx.fillText(minY.toFixed(1) + '%', pad.l - 4, pad.t + ph);
        } else {
          // OI 持仓墙 / 理论 GEX 暴露墙
          const expiry = target;
          const pts = (expiry.strikes || []).slice().sort((a, b) => a.strike - b.strike);
          if (!pts.length) return;
          const F = expiry.forward;
          const T = getT(expiry, timeMode);

          if (oiMode === 'gex') {
            const gexItems = pts.map(p => {
              const fitIv = window.QuantApp.QuantMath.sviIv(Math.log(p.strike / F), T, expiry.svi);
              const g = window.QuantApp.QuantMath.greeksB76(F, p.strike, T, r, fitIv);
              const cGex = (p.callOI || 0) * g.gamma * mult * F * F * 0.01 / 1e4;
              const pGex = -(p.putOI || 0) * g.gamma * mult * F * F * 0.01 / 1e4;
              return { strike: p.strike, net: cGex + pGex };
            });
            const maxAbs = Math.max(1, ...gexItems.map(x => Math.abs(x.net)));
            const zeroY = pad.t + ph * 0.5;
            ctx.strokeStyle = palette.gridSoft;
            ctx.beginPath(); ctx.moveTo(pad.l, zeroY); ctx.lineTo(w - pad.r, zeroY); ctx.stroke();

            const barW = Math.max(2.5, (pw / gexItems.length) * 0.68);
            gexItems.forEach((item, i) => {
              const cx = pad.l + ((i + 0.5) / gexItems.length) * pw;
              const bh = (Math.abs(item.net) / maxAbs) * (ph * 0.46);
              if (item.net >= 0) {
                ctx.fillStyle = 'rgba(52, 211, 153, 0.86)';
                ctx.fillRect(cx - barW / 2, zeroY - bh, barW, bh);
              } else {
                ctx.fillStyle = 'rgba(244, 63, 94, 0.86)';
                ctx.fillRect(cx - barW / 2, zeroY, barW, bh);
              }
            });
            ctx.font = '10px "JetBrains Mono", monospace';
            ctx.fillStyle = palette.secondary;
            ctx.textAlign = 'left';
            ctx.fillText(`理论净 GEX (+绿压波 / -红放大, 万元/1%)`, pad.l, pad.t + 10);
            ctx.textAlign = 'right';
            ctx.fillStyle = palette.tick;
            ctx.fillText(`+${maxAbs.toFixed(0)}`, pad.l - 4, pad.t + 8);
            ctx.fillText(`-${maxAbs.toFixed(0)}`, pad.l - 4, pad.t + ph);
          } else {
            const maxOi = Math.max(10, ...pts.map(p => Math.max(p.callOI || 0, p.putOI || 0)));
            const barW = Math.max(2, (pw / pts.length) * 0.42);
            pts.forEach((p, i) => {
              const cx = pad.l + ((i + 0.5) / pts.length) * pw;
              const phPut = ((p.putOI || 0) / maxOi) * ph;
              const phCall = ((p.callOI || 0) / maxOi) * ph;
              ctx.fillStyle = 'rgba(235, 87, 114, 0.85)';
              ctx.fillRect(cx - barW, pad.t + ph - phPut, barW - 0.5, phPut);
              ctx.fillStyle = 'rgba(226, 159, 53, 0.88)';
              ctx.fillRect(cx + 0.5, pad.t + ph - phCall, barW - 0.5, phCall);
            });
            ctx.font = '10px "JetBrains Mono", monospace';
            ctx.fillStyle = palette.tick;
            ctx.textAlign = 'left';
            ctx.fillText(`Put红 / Call金 (Max ${maxOi.toLocaleString()})`, pad.l, pad.t + 10);
          }

          // 标尺 F 竖线
          const minK = pts[0].strike, maxK = pts[pts.length - 1].strike;
          if (maxK > minK) {
            // 按行权价在 pts 中的位置插值，与柱心 (i+0.5)/n 对齐
            let idxF = 0;
            if (F >= maxK) idxF = pts.length - 1;
            else if (F > minK) {
              for (let i = 1; i < pts.length; i++) {
                if (pts[i].strike >= F) {
                  const a = pts[i - 1].strike, b = pts[i].strike;
                  idxF = (i - 1) + (b > a ? (F - a) / (b - a) : 0);
                  break;
                }
              }
            }
            const fx = pad.l + ((idxF + 0.5) / pts.length) * pw;
            ctx.strokeStyle = palette.cyan;
            ctx.setLineDash([3, 3]);
            ctx.beginPath(); ctx.moveTo(fx, pad.t); ctx.lineTo(fx, pad.t + ph); ctx.stroke();
            ctx.setLineDash([]);
            ctx.font = '9.5px "JetBrains Mono", monospace';
            ctx.fillStyle = palette.cyan;
            ctx.textAlign = 'center';
            ctx.fillText(`F=${Math.round(F)}`, fx, h - 4);
          }
        }
      }

      function drawDeltaSpark(arr) {
        const canvas = document.getElementById('canvasDeltaSpark');
        if (!canvas) return;
        const palette = window.QuantApp.getThemePalette();
        const ctx = canvas.getContext('2d');
        const w = canvas.width, h = canvas.height;
        ctx.clearRect(0, 0, w, h);
        if (!arr || arr.length < 2) {
          ctx.strokeStyle = palette.grid;
          ctx.beginPath(); ctx.moveTo(2, h / 2); ctx.lineTo(w - 2, h / 2); ctx.stroke();
          return;
        }
        const maxAbs = Math.max(10, ...arr.map(v => Math.abs(v)));
        ctx.strokeStyle = palette.gridSoft;
        ctx.beginPath(); ctx.moveTo(0, h / 2); ctx.lineTo(w, h / 2); ctx.stroke();
        const last = arr[arr.length - 1];
        ctx.strokeStyle = last >= 0 ? palette.rose : palette.cyan;
        ctx.lineWidth = 1.5;
        ctx.beginPath();
        arr.forEach((v, i) => {
          const x = (i / (arr.length - 1)) * (w - 4) + 2;
          const y = h / 2 - (v / maxAbs) * (h * 0.42);
          if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
        });
        ctx.stroke();
      }

      /* -------------------- 2D 微笑图十字读数 HUD（只读展示，不改任何数值） -------------------- */
      (function bindSmileHover() {
        const canvas = document.getElementById('canvas2dChart');
        if (!canvas || !canvas.parentElement) return;
        const hud = document.createElement('div');
        hud.style.cssText = 'position:absolute;z-index:30;display:none;pointer-events:none;padding:5px 8px;border-radius:6px;font:10px/1.6 "JetBrains Mono",monospace;background:var(--bg-panel);color:var(--text-primary);border:1px solid var(--border-strong);box-shadow:0 6px 18px rgba(0,0,0,.35);white-space:nowrap;';
        canvas.parentElement.appendChild(hud);
        canvas.addEventListener('pointermove', e => {
          const g = canvas._smileGeom;
          if (!g) { hud.style.display = 'none'; return; }
          const rect = canvas.getBoundingClientRect();
          const x = e.clientX - rect.left, y = e.clientY - rect.top;
          if (x < g.pad.l || x > g.pad.l + g.pw || y < g.pad.t || y > g.pad.t + g.ph) { hud.style.display = 'none'; return; }
          const k = (x - g.pad.l) / g.pw * 0.36 - 0.18;
          const QM = window.QuantApp.QuantMath;
          const sviV = QM.sviIv(k, g.T, g.svi) * 100;
          const lines = [`k ${(k * 100).toFixed(1)}% · SVI ${sviV.toFixed(2)}%`];
          if (g.baseSvi && g.baseT) lines.push(`基准 ${(QM.sviIv(k, g.baseT, g.baseSvi) * 100).toFixed(2)}%`);
          // 最近实测行权价（距离阈值内才显示，避免误导）
          let best = null, bd = Infinity;
          g.mktPts.forEach(p => { const d = Math.abs(p.k - k); if (d < bd) { bd = d; best = p; } });
          if (best && bd < 0.012) {
            let s = `K=${Math.round(best.strike)} 实测 ${best.iv.toFixed(2)}%`;
            if (best.bidIv !== null && best.askIv !== null) s += ` 盘口 ${best.bidIv.toFixed(1)}~${best.askIv.toFixed(1)}`;
            lines.push(s);
          }
          hud.innerHTML = lines.join('<br>');
          hud.style.display = 'block';
          const pw2 = canvas.parentElement.clientWidth;
          const hw = hud.offsetWidth || 180;
          const px = Math.max(2, Math.min(pw2 - hw - 2, x + 12));
          hud.style.left = px + 'px';
          hud.style.top = Math.max(2, y - 12 - lines.length * 16) + 'px';
        });
        canvas.addEventListener('pointerleave', () => { hud.style.display = 'none'; });
      })();

      return { draw2D, drawDeltaSpark, getT };
    })();
