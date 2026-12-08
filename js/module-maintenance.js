/* ==========================================================================
 * 维护巡检日志（零构建模块，挂载 window.QuantApp.MaintenanceModule）
 * 数据来源：8765 /api/maintenance/doctor/status
 * 功能：右上角一键巡检、最新巡检日志、收盘自动巡检结果查看
 * ========================================================================== */
(window.QuantApp = window.QuantApp || {});

window.QuantApp.MaintenanceModule = (() => {
  'use strict';

  const API = {
    status: '/api/maintenance/doctor/status',
    run: '/api/maintenance/doctor/run'
  };

  const state = {
    inited: false,
    open: false,
    running: false,
    polling: null,
    pollCount: 0,
    data: null,
    lastError: '',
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

  function levelIcon(level) {
    return level === 'OK' ? '✅' : level === 'WARN' ? '⚠️' : level === 'FAIL' ? '❌' : 'ℹ️';
  }

  function levelClass(level) {
    return level === 'OK' ? 'maint-ok' : level === 'WARN' ? 'maint-warn' : level === 'FAIL' ? 'maint-fail' : 'maint-info';
  }

  function summaryCounts(d) {
    const s = (d && d.summary) || {};
    return {
      ok: Number(s.ok || 0),
      warn: Number(s.warn || 0),
      fail: Number(s.fail || 0),
      info: Number(s.info || 0)
    };
  }

  function positionPanel() {
    const panel = $('doctorPanel');
    const header = document.querySelector('header');
    if (!panel || !header) return;
    const rect = header.getBoundingClientRect();
    const top = Math.max(8, Math.round(rect.bottom + 8));
    panel.style.top = top + 'px';
    panel.style.maxHeight = Math.max(240, window.innerHeight - top - 12) + 'px';
  }

  function openPanel(skipFetch) {
    const panel = $('doctorPanel');
    if (!panel) return;
    state.open = true;
    panel.classList.remove('hidden');
    positionPanel();
    if (!skipFetch) refreshStatus(false);
  }

  function closePanel() {
    const panel = $('doctorPanel');
    if (!panel) return;
    state.open = false;
    panel.classList.add('hidden');
    stopFastPoll();
  }

  function togglePanel() {
    if (state.open) closePanel();
    else openPanel(false);
  }

  function updateBadge(d, running) {
    const counts = summaryCounts(d);
    let cls = 'maint-dot-idle';
    if (running) cls = 'maint-dot-running';
    else if (state.lastError) cls = 'maint-dot-fail';
    else if (d && d.lastRun) {
      if (counts.fail > 0) cls = 'maint-dot-fail';
      else if (counts.warn > 0) cls = 'maint-dot-warn';
      else cls = 'maint-dot-ok';
    }
    setDot($('doctorBadge'), cls);
    setDot($('doctorPanelDot'), cls);
  }

  function renderChecks(d, running) {
    const box = $('doctorChecks');
    if (!box) return;
    box.innerHTML = '';

    if (running) {
      const el = document.createElement('div');
      el.className = 'maint-empty';
      el.innerHTML = '<span class="maint-spinner"></span>巡检进行中，请稍候…';
      box.appendChild(el);
      return;
    }

    if (state.lastError) {
      const el = document.createElement('div');
      el.className = 'maint-empty maint-fail';
      el.textContent = '无法连接巡检接口：' + state.lastError;
      box.appendChild(el);
      return;
    }

    const checks = (d && Array.isArray(d.checks)) ? d.checks : [];
    if (d && d.error) {
      const row = document.createElement('div');
      row.className = 'maint-check';
      const icon = document.createElement('span');
      icon.className = 'maint-check-icon maint-fail';
      icon.textContent = '❌';
      const body = document.createElement('div');
      body.className = 'maint-check-body';
      const title = document.createElement('div');
      title.className = 'maint-check-title';
      title.textContent = '巡检运行失败';
      const detail = document.createElement('div');
      detail.className = 'maint-check-detail';
      detail.textContent = String(d.error);
      body.appendChild(title);
      body.appendChild(detail);
      row.appendChild(icon);
      row.appendChild(body);
      box.appendChild(row);
    }

    if (!checks.length && !(d && d.error)) {
      const el = document.createElement('div');
      el.className = 'maint-empty';
      el.textContent = '暂无巡检记录，点击“立即巡检”开始。';
      box.appendChild(el);
      return;
    }

    checks.forEach((c) => {
      const row = document.createElement('div');
      row.className = 'maint-check';

      const icon = document.createElement('span');
      icon.className = 'maint-check-icon ' + levelClass(c.level);
      icon.textContent = levelIcon(c.level);

      const body = document.createElement('div');
      body.className = 'maint-check-body';
      const title = document.createElement('div');
      title.className = 'maint-check-title';
      title.textContent = c.title || '--';
      body.appendChild(title);
      if (c.detail) {
        const detail = document.createElement('div');
        detail.className = 'maint-check-detail';
        detail.textContent = String(c.detail);
        body.appendChild(detail);
      }

      row.appendChild(icon);
      row.appendChild(body);
      box.appendChild(row);
    });
  }

  function render() {
    const d = state.data || {};
    const running = state.running || !!d.running;
    const counts = summaryCounts(d);

    setText('doctorSumOk', counts.ok);
    setText('doctorSumWarn', counts.warn);
    setText('doctorSumFail', counts.fail);
    setText('doctorSumInfo', counts.info);

    const stateEl = $('doctorPanelState');
    if (stateEl) {
      if (running) stateEl.textContent = '巡检中…';
      else if (state.lastError) stateEl.textContent = '连接失败';
      else if (d.lastRun) stateEl.textContent = '最近 ' + d.lastRun;
      else stateEl.textContent = '未运行';
    }

    const meta = $('doctorPanelMeta');
    if (meta) {
      if (running) {
        meta.textContent = '正在执行全量检查…';
      } else {
        const trigger = d.trigger === 'eod' ? '收盘自动' : (d.trigger === 'manual' ? '手动' : '--');
        const secs = d.elapsedSec != null ? d.elapsedSec + 's' : '--';
        meta.textContent = d.lastRun ? '触发 ' + trigger + ' · 耗时 ' + secs : '--';
      }
    }

    const summaryText = $('doctorSummaryText');
    if (summaryText) {
      if (running) summaryText.textContent = '运行中';
      else if (state.lastError) summaryText.textContent = '接口不可达';
      else if (!d.lastRun) summaryText.textContent = '暂无记录';
      else if (counts.fail > 0) summaryText.textContent = '存在致命问题';
      else if (counts.warn > 0) summaryText.textContent = '存在告警';
      else summaryText.textContent = '全部通过';
    }

    renderChecks(d, running);
    updateBadge(d, running);

    const raw = $('doctorRawLog');
    if (raw) raw.textContent = (d && d.logText) ? d.logText : '--';

    const logPath = $('doctorLogPath');
    if (logPath) logPath.textContent = (d && d.logFile) ? d.logFile : '--';

    const runBtn = $('btnDoctorRun');
    const runBtn2 = $('btnDoctorRunPanel');
    if (runBtn) runBtn.disabled = running;
    if (runBtn2) runBtn2.disabled = running;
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
      if (d.running && state.open && !state.polling) startFastPoll();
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

  function stopFastPoll() {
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
      stopFastPoll();
      render();
      return;
    }
    if (state.pollCount > 80) {
      state.lastError = '巡检超时，请查看原始日志';
      state.running = false;
      stopFastPoll();
      render();
    }
  }

  function startFastPoll() {
    stopFastPoll();
    state.polling = setInterval(pollOnce, 1500);
    setTimeout(pollOnce, 600);
  }

  async function runDoctor() {
    if (state.running) return;
    state.running = true;
    state.lastError = '';
    state.data = state.data || null;
    openPanel(true);
    render();
    try {
      const res = await fetch(API.run, { method: 'POST', cache: 'no-store' });
      const d = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(d.detail || ('HTTP ' + res.status));
      state.running = true;
      render();
      startFastPoll();
    } catch (e) {
      state.running = false;
      state.lastError = e && e.message ? e.message : String(e);
      render();
    }
  }

  function init() {
    if (state.inited) return;
    state.inited = true;

    const bind = (id, fn) => {
      const el = $(id);
      if (el) el.addEventListener('click', fn);
    };

    bind('btnDoctorRun', runDoctor);
    bind('btnDoctorRunPanel', runDoctor);
    bind('btnDoctorLog', togglePanel);
    bind('btnDoctorClose', closePanel);
    bind('btnDoctorRefresh', () => refreshStatus(false));

    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && state.open) closePanel();
    });

    window.QuantApp.onResizeDebounced(() => {
      if (state.open) positionPanel();
    }, 60);

    // 首屏后加载一次状态；之后每 60 秒刷新角标，EOD 自动巡检完成后也能看到
    setTimeout(() => refreshStatus(true), 2000);
    state.refreshTimer = setInterval(() => {
      if (!state.open && !state.running) refreshStatus(true);
    }, 60000);
  }

  return { init, open: openPanel, close: closePanel, run: runDoctor, refresh: refreshStatus };
})();
