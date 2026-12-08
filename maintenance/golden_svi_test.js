/**
 * 前端 SVI Golden Test（Node 环境）
 *
 * 由 maintenance/golden_tests.py 调用：
 *   node maintenance/golden_svi_test.js
 *
 * 校验：
 * 1. js/core.js 可加载，QuantMath.fitSviSlice 能拟合合成微笑；
 * 2. 拟合结果 sviButterflyG >= 0（蝶式无套利）；
 * 3. checkArbitrage 对正常日历返回 ok，对人为倒挂返回 calViolations；
 * 4. 输出 JSON 供 Python 医生脚本解析。
 */
'use strict';

const path = require('path');

global.window = {};
global.localStorage = { getItem: () => null, setItem: () => {} };
global.document = {
  documentElement: { dataset: { theme: 'dark' }, classList: { contains: () => false } },
  getElementById: () => null,
  querySelectorAll: () => [],
  addEventListener: () => {},
};
global.fetch = async () => ({ ok: false, json: async () => ({}) });

function fail(reason) {
  console.log(JSON.stringify({ ok: false, error: reason }));
  process.exit(0);
}

try {
  require(path.resolve(__dirname, '..', 'js', 'core.js'));
} catch (e) {
  fail('core_load_failed: ' + (e && e.message));
}

const Q = global.window && global.window.QuantApp && global.window.QuantApp.QuantMath;
if (!Q || typeof Q.fitSviSlice !== 'function' || typeof Q.sviButterflyG !== 'function') {
  fail('quantmath_missing');
}

const F = 100;
const strikes = [];
for (let K = 80; K <= 120; K += 2.5) {
  const k = Math.log(K / F);
  const iv = 0.20 + 0.06 * k * k + 0.03 * k;
  strikes.push({
    strike: K, iv, callIv: iv, putIv: iv,
    bidIv: iv - 0.005, askIv: iv + 0.005,
    vega: 10, callOI: 100, putOI: 100, vol: 10,
  });
}

const T1 = 20 / 244;
const T2 = 40 / 244;
let fit;
try {
  fit = Q.fitSviSlice(strikes, F, T1);
} catch (e) {
  fail('fit_threw: ' + (e && e.message));
}
if (!fit || typeof fit.a !== 'number' || typeof fit.rmseBp !== 'number') {
  fail('fit_shape_invalid');
}

let gmin = Infinity;
for (let k = -0.50; k <= 0.50 + 1e-9; k += 0.005) {
  gmin = Math.min(gmin, Q.sviButterflyG(k, fit));
}

const ann = { a: fit.a, b: fit.b, rho: fit.rho, m: fit.m, sigma: fit.sigma };
const nearSvi = Object.assign({}, ann, { a: ann.a * T1, b: ann.b * T1 });
const farSvi = Object.assign({}, ann, { a: ann.a * T2, b: ann.b * T2 });
const valid = Q.checkArbitrage([
  { contract: 'near', forward: F, svi: nearSvi },
  { contract: 'far', forward: F, svi: farSvi },
]);
const badFar = Object.assign({}, farSvi, { a: nearSvi.a * 0.5, b: nearSvi.b * 0.5 });
const bad = Q.checkArbitrage([
  { contract: 'near', forward: F, svi: nearSvi },
  { contract: 'far', forward: F, svi: badFar },
]);

const result = {
  ok: true,
  rmseBp: fit.rmseBp,
  gmin,
  butterflyOk: Array.isArray(valid.bflyViolations) && valid.bflyViolations.length === 0,
  calendarOk: Array.isArray(valid.calViolations) && valid.calViolations.length === 0,
  badCalendarDetected: Array.isArray(bad.calViolations) && bad.calViolations.length > 0,
  checks: {
    rmseUnder200bp: fit.rmseBp < 200,
    gNonNegative: gmin >= -1e-6,
    validNoViolation: valid.ok === true,
    badDetected: bad.ok === false,
  },
};
result.ok = Object.values(result.checks).every(Boolean);
console.log(JSON.stringify(result));
