/* ==========================================================================
 * 每日收盘数据推送（零构建模块，挂载 window.QuantApp.DailyPushModule）
 * 数据来源：8765 /api/daily-digest/status
 * 功能：顶栏“收盘推送”入口、定时配置、立即生成并推送、推送日志、最近长图
 * 推送内容：仓单 / 交割配对 / 当日资金流向 / 情绪 × VIX / 市场广度四象限
 * ========================================================================== */
(window.QuantApp = window.QuantApp || {});

window.QuantApp.DailyPushModule = (() => {
  'use strict';

  const API = {
    status: '/api/daily-digest/status',
    config: '/api/daily-digest/config',
    run: '/api/daily-digest/run',
    image: '/api/daily-digest/last-image'
  };

  const state = {
    inited: false,
    open: false,
    running: false,
    polling: null,
    pollCount: 0,
    data: null,
    lastError: '',
    dirty: false,
    refreshTimer: null
  };

  const $ = (id) => document.getElementById(id);

  function setDot(el, cls) {
    if (!el) return;
    el.className = 'maint-dot ' + cls;
  }

  function setText(id, text) {
    const el = $(id);
    if (el) el.textContent = text == null ? '--' : String(text);
  }

  function fmtBytes(n) {
    const v = Number(n || 0);
    if (!v) return '--';
    if (v >= 1024 * 1024) return (v / (1024 * 1024)).toFixed(1) + 'MB';
    return Math.round(v / 1024) + 'KB';
  }

  function fmtTrigger(t) {
    return t === 'scheduled' ? '定时' : (t === 'manual' ? '手动' : (t || '--'));
  }

  function fmtAsOf(asOf) {
    if (!asOf || typeof asOf !== 'object') return '数据日 --';
    const parts = [];
    if (asOf.warehouse) parts.push('仓单 ' + asOf.warehouse);
    if (asOf.delivery) parts.push('配对 ' + asOf.delivery);
    if (asOf.flow) parts.push('资金 ' + asOf.flow);
    if (asOf.vix) parts.push('VIX ' + asOf.vix);
    return parts.length ? parts.join(' · ') : '数据日 --';
  }

  function positionPanel() {
    const panel = $('dailyDigestPanel');
    const header = document.querySelector('header');
    if (!panel || !header) return;
    const rect = header.getBoundingClientRect();
    const top = Math.max(8, Math.round(rect.bottom + 8));
    panel.style.top = top + 'px';
    panel.style.maxHeight = Math.max(240, window.innerHeight - top - 12) + 'px';
  }

  function openPanel(skipFetch) {
    const panel = $('dailyDigestPanel');
    if (!panel) return;
    state.open = true;
    panel.classList.remove('hidden');
    positionPanel();
    if (!skipFetch) refreshStatus(false);
    if (state.running) startPoll();
  }

  function closePanel() {
    const panel = $('dailyDigestPanel');
    if (!panel) return;
    state.open = false;
    panel.classList.add('hidden');
    stopPoll();
  }

  function togglePanel() {
    if (state.open) closePanel();
    else openPanel(false);
  }

  function updateBadge(d) {
    let cls = 'maint-dot-idle';
    const last = d && d.lastRun;
    if (state.running || (d && d.running)) cls = 'maint-dot-running';
    else if (state.lastError) cls = 'maint-dot-fail';
    else if (last) cls = last.ok ? 'maint-dot-ok' : 'maint-dot-fail';
    setDot($('dailyDigestBadge'), cls);
    setDot($('ddPanelDot'), cls);
  }

  function renderLogs(d) {
    const box = $('ddLogs');
    if (!box) return;
    box.innerHTML = '';

    if (state.running || (d && d.running)) {
      const el = document.createElement('div');
      el.className = 'maint-empty';
      el.innerHTML = '<span class="maint-spinner"></span>正在生成 / 推送收盘数据长图…';
      box.appendChild(el);
      return;
    }

    if (state.lastError) {
      const el = document.createElement('div');
      el.className = 'maint-empty maint-fail';
      el.textContent = '无法连接推送接口：' + state.lastError;
      box.appendChild(el);
      return;
    }

    const runs = (d && Array.isArray(d.runs)) ? d.runs : [];
    if (!runs.length) {
      const el = document.createElement('div');
      el.className = 'maint-empty';
      el.textContent = '暂无推送日志，点击“立即生成并推送”开始。';
      box.appendChild(el);
      return;
    }

    runs.forEach((r) => {
      const row = document.createElement('div');
      row.className = 'maint-check';

      const icon = document.createElement('span');
      icon.className = 'maint-check-icon ' + (r.ok ? 'maint-ok' : 'maint-fail');
      icon.textContent = r.ok ? '✅' : '❌';

      const body = document.createElement('div');
      body.className = 'maint-check-body';

      const title = document.createElement('div');
      title.className = 'maint-check-title';
      const img = (r.image && r.image.bytes) ? ' · 长图 ' + fmtBytes(r.image.bytes) : '';
      const layoutTxt = (r.image && r.image.layout)
        ? (r.image.layout === 'system' ? ' · 移动端长图' : ' · 旧版排版')
        : '';
      title.textContent = `${r.ts || '--'} · ${fmtTrigger(r.trigger)} · ${r.ok ? '成功' : '失败'}${layoutTxt}${img}`;
      body.appendChild(title);

      const detail = document.createElement('div');
      detail.className = 'maint-check-detail';
      detail.textContent = r.message || '--';
      body.appendChild(detail);

      const meta = document.createElement('div');
      meta.className = 'maint-check-detail';
      const ems = (r.elapsedMs != null) ? ` · 耗时 ${(Number(r.elapsedMs) / 1000).toFixed(1)}s` : '';
      meta.textContent = fmtAsOf(r.asOf) + ems;
      body.appendChild(meta);

      row.appendChild(icon);
      row.appendChild(body);
      box.appendChild(row);
    });
  }

  function render() {
    const d = state.data || {};
    const running = state.running || !!d.running;
    const last = d.lastRun || null;

    if (!state.dirty) {
      const en = $('ddEnabled');
      if (en) en.checked = !!d.enabled;
      const tm = $('ddTime');
      if (tm) tm.value = d.time || '18:45';
    }

    const stateEl = $('ddPanelState');
    if (stateEl) {
      if (running) stateEl.textContent = '生成 / 推送中…';
      else if (state.lastError) stateEl.textContent = '连接失败';
      else if (last) stateEl.textContent = '最近 ' + (last.ts || '--');
      else stateEl.textContent = '未运行';
    }

    const meta = $('ddPanelMeta');
    if (meta) {
      if (running) meta.textContent = '正在汇总数据并渲染长图…';
      else if (state.lastError) meta.textContent = '接口不可达';
      else meta.textContent = `下次 ${d.nextRun || '--'} · 服务 ${d.serverTime || '--'}`;
    }

    const lastChip = $('ddLastChip');
    if (lastChip) {
      if (running) {
        lastChip.textContent = '最近 运行中';
        lastChip.className = 'maint-chip maint-warn';
      } else if (!last) {
        lastChip.textContent = '最近 暂无记录';
        lastChip.className = 'maint-chip maint-info';
      } else {
        lastChip.textContent = `最近 ${last.ok ? '成功' : '失败'} · ${fmtTrigger(last.trigger)}`;
        lastChip.className = 'maint-chip ' + (last.ok ? 'maint-ok' : 'maint-fail');
      }
    }

    const imgChip = $('ddImageChip');
    if (imgChip) {
      const li = d.lastImage || null;
      if (li && li.bytes) {
        imgChip.textContent = `长图 ${fmtBytes(li.bytes)} · ${li.ts || '--'}`;
        imgChip.className = 'maint-chip maint-info';
      } else {
        imgChip.textContent = '长图 --';
        imgChip.className = 'maint-chip maint-info';
      }
    }

    const nextChip = $('ddNextChip');
    if (nextChip) {
      nextChip.textContent = `下次 ${d.enabled ? (d.nextRun || '--') : '未启用'}`;
      nextChip.className = 'maint-chip maint-info';
    }

    const dataChip = $('ddDataChip');
    if (dataChip) {
      dataChip.textContent = last ? fmtAsOf(last.asOf) : '数据日 --';
    }

    renderLogs(d);
    updateBadge(d);

    const runBtn = $('btnDailyDigestRun');
    if (runBtn) runBtn.disabled = running;
    const saveBtn = $('btnDailyDigestSave');
    if (saveBtn) saveBtn.disabled = running;

    const logPath = $('ddLogPath');
    if (logPath) logPath.textContent = d.logFile || '--';
  }

  async function refreshStatus(silent) {
    try {
      const res = await fetch(API.status, { cache: 'no-store' });
      if (!res.ok) throw new Error('HTTP ' + res.status);
      const d = await res.json();
      state.data = d;
      state.running = !!d.running;
      state.lastError = '';
      render();
      if (d.running && state.open && !state.polling) startPoll();
      return d;
    } catch (e) {
      state.lastError = e && e.message ? e.message : String(e);
      if (!silent) {
        state.running = false;
        render();
      }
      return null;
    }
  }

  function stopPoll() {
    if (state.polling) {
      clearInterval(state.polling);
      state.polling = null;
    }
    state.pollCount = 0;
  }

  async function pollOnce() {
    state.pollCount += 1;
    const d = await refreshStatus(true);
    if (d && !d.running) {
      state.running = false;
      stopPoll();
      render();
      return;
    }
    if (state.pollCount > 120) {
      state.lastError = '生成 / 推送超时，请查看日志';
      state.running = false;
      stopPoll();
      render();
    }
  }

  function startPoll() {
    stopPoll();
    state.polling = setInterval(pollOnce, 2000);
    setTimeout(pollOnce, 600);
  }

  async function saveConfig() {
    const enabled = !!($('ddEnabled') && $('ddEnabled').checked);
    const time = ($('ddTime') && $('ddTime').value) || '18:45';
    try {
      const res = await fetch(API.config, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ enabled, time, weekdays_only: true })
      });
      const d = await res.json().catch(() => ({}));
      if (!res.ok || d.ok === false) {
        throw new Error(d.error || ('HTTP ' + res.status));
      }
      state.dirty = false;
      if (d.status) {
        state.data = d.status;
        render();
      } else {
        await refreshStatus(false);
      }
    } catch (e) {
      state.lastError = e && e.message ? e.message : String(e);
      render();
    }
  }

  async function runNow() {
    if (state.running) return;
    state.running = true;
    state.lastError = '';
    openPanel(true);
    render();
    try {
      const res = await fetch(API.run, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ push: true })
      });
      const d = await res.json().catch(() => ({}));
      if (!res.ok || d.ok === false) {
        throw new Error(d.error || ('HTTP ' + res.status));
      }
      state.running = true;
      render();
      startPoll();
    } catch (e) {
      state.running = false;
      state.lastError = e && e.message ? e.message : String(e);
      render();
    }
  }

  function openLastImage() {
    window.open(API.image + '?t=' + Date.now(), '_blank');
  }

  function init() {
    if (state.inited) return;
    state.inited = true;

    const bind = (id, fn) => {
      const el = $(id);
      if (el) el.addEventListener('click', fn);
    };

    bind('btnDailyDigest', togglePanel);
    bind('btnDailyDigestClose', closePanel);
    bind('btnDailyDigestRefresh', () => refreshStatus(false));
    bind('btnDailyDigestSave', saveConfig);
    bind('btnDailyDigestRun', runNow);
    bind('btnDailyDigestImage', openLastImage);

    ['ddEnabled', 'ddTime'].forEach((id) => {
      const el = $(id);
      if (!el) return;
      el.addEventListener('input', () => { state.dirty = true; });
      el.addEventListener('change', () => { state.dirty = true; });
    });

    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && state.open) closePanel();
    });

    window.QuantApp.onResizeDebounced(() => {
      if (state.open) positionPanel();
    }, 60);

    // 首屏后加载一次状态；之后每 60 秒刷新角标，定时推送完成后也能看到
    setTimeout(() => refreshStatus(true), 2200);
    state.refreshTimer = setInterval(() => {
      if (!state.open && !state.running) refreshStatus(true);
    }, 60000);
  }

  return { init, open: openPanel, close: closePanel, refresh: refreshStatus, run: runNow };
})();
