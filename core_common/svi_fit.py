# -*- coding: utf-8 -*-
"""统一 SVI 拟合（Python 版，与前端 js/core.js QuantMath 严格一致）。

存在的意义（审计 P0-2）：投顾质量门禁此前用 scipy least_squares 在标准方差空间拟合，
与前端展示用的年化空间 + Pattern Search + 蝶式/m² 惩罚不是同一条曲线，导致
RMSE 系统性偏低 20%~46%，门禁测的不是用户看到的曲线。本模块逐行复现 core.js
fitSviSlice（含权重截断、参数边界、5 组初值、ρ-σ 粗扫、精修、蝶式惩罚），
使后端门禁 RMSE 与前端展示 RMSE 完全一致。

两端均只扰动当前目标参数，非目标参数保持原值，避免候选构造时参数被意外自加。
"""
import math
from typing import Any, Dict, List, Optional

import numpy as np


def norm_pdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)


def greeks_b76(F: float, K: float, T: float, r: float, sigma: float) -> Dict[str, float]:
    t = max(T, 1e-4)
    s = max(sigma, 1e-4)
    sq_t = math.sqrt(t)
    df = math.exp(-r * t)
    d1 = (math.log(F / K) + 0.5 * s * s * t) / (s * sq_t)
    d2 = d1 - s * sq_t
    nd1 = norm_pdf(d1)
    gamma = (df * nd1) / (F * s * sq_t)
    vega = (df * F * nd1 * sq_t) / 100.0
    return {"gamma": gamma, "vega": vega, "d1": d1, "d2": d2}


def svi_total_var(k: float, p: Dict[str, float]) -> float:
    dk = k - p["m"]
    return max(1e-6, p["a"] + p["b"] * (p["rho"] * dk + math.sqrt(dk * dk + p["sigma"] * p["sigma"])))


def svi_iv(k: float, T: float, p: Dict[str, float]) -> float:
    return math.sqrt(svi_total_var(k, p) / max(T, 1e-4))


def svi_butterfly_g(k: float, p: Dict[str, float]) -> float:
    dk = k - p["m"]
    rad = math.sqrt(dk * dk + p["sigma"] * p["sigma"])
    w = p["a"] + p["b"] * (p["rho"] * dk + rad)
    if w <= 1e-6:
        return -1.0
    wp = p["b"] * (p["rho"] + dk / rad)
    wpp = (p["b"] * p["sigma"] * p["sigma"]) / (rad * rad * rad)
    term1 = (1.0 - (k * wp) / (2.0 * w)) ** 2
    term2 = 0.25 * wp * wp * (1.0 / w + 0.25)
    return term1 - term2 + 0.5 * wpp


def _f(v: Any) -> Optional[float]:
    try:
        if v is None:
            return None
        x = float(v)
        return x if math.isfinite(x) else None
    except (TypeError, ValueError):
        return None


def fit_svi_slice(strikes: List[dict], F: float, T: float) -> Dict[str, Any]:
    """与 core.js fitSviSlice 完全一致的 SVI 拟合，返回标准参数 + rmseBp + weighted。"""
    pts = [s for s in (strikes or [])
           if s and (_f(s.get("strike")) or 0) > 0
           and (_f(s.get("iv")) is not None) and 0.02 <= _f(s.get("iv")) <= 2.5]
    if not pts:
        return {"a": 0.01, "b": 0.04, "rho": -0.2, "m": 0.0, "sigma": 0.12, "rmseBp": 0, "weighted": False}

    has_spread = False
    raw_k, raw_iv, raw_w = [], [], []
    for s in pts:
        K = _f(s.get("strike"))
        iv = _f(s.get("iv"))
        k = math.log(K / F)
        bid = _f(s.get("bidIv"))
        ask = _f(s.get("askIv"))
        has_ba = bid is not None and ask is not None and ask >= bid and bid > 0
        if has_ba:
            has_spread = True
        sp = max(0.0025, ask - bid) if has_ba else 0.035
        liq_inv = 1.0 / (sp * sp + 0.00012)
        vega = _f(s.get("vega"))
        vega_w = math.sqrt(vega) if (vega is not None and vega > 0) else 1.0
        atm_prox = 0.30 + 0.70 * math.exp(-k * k * 8.0)
        raw_k.append(k)
        raw_iv.append(iv)
        raw_w.append(liq_inv * vega_w * atm_prox)

    n = len(raw_w)
    avg_w = sum(raw_w) / n
    norm = [w / max(1e-9, avg_w) for w in raw_w]
    sorted_w = sorted(norm)
    n10 = max(1, int(math.floor(n * 0.1)))
    bottom = sorted_w[:n10]
    top = sorted_w[-n10:]
    min_w = max(0.05, (sum(bottom) / len(bottom)) / 3.0)
    max_w = min(25.0, (sum(top) / len(top)) * 5.0, min_w * 20)
    weight = [max(min_w, min(max_w, nw)) for nw in norm]
    sum_weight = sum(weight)

    k_arr = np.asarray(raw_k, dtype=np.float64)
    iv_arr = np.asarray(raw_iv, dtype=np.float64)
    w_arr = np.asarray(weight, dtype=np.float64)

    ks = sorted(raw_k)
    k_min, k_max = ks[0], ks[-1]
    k_span = k_max - k_min
    atm_iv = sorted(zip(raw_k, raw_iv), key=lambda x: abs(x[0]))[0][1]
    left_iv = [iv for k, iv in zip(raw_k, raw_iv) if k < -0.02]
    right_iv = [iv for k, iv in zip(raw_k, raw_iv) if k > 0.02]
    atm_ann_w = atm_iv * atm_iv
    avg_l = sum(v * v for v in left_iv) / len(left_iv) if left_iv else atm_ann_w * 1.1
    avg_r = sum(v * v for v in right_iv) / len(right_iv) if right_iv else atm_ann_w * 1.08

    is_near = T < 15.0 / 244.0
    k_span_eff = max(k_span, 0.12)
    sigma_lo = max(0.005, 0.05 * k_span_eff) if is_near else max(0.015, 0.08 * k_span_eff)
    sigma_hi = min(0.60, max(0.25 * k_span_eff, 0.10))
    b_lo = 0.003
    b_hi = min(2.5, 1.8 / max(T, 1e-4))

    def clamp_annual(p: Dict[str, float]) -> Dict[str, float]:
        b = max(b_lo, min(b_hi, p["b"]))
        sigma = max(sigma_lo, min(sigma_hi, p["sigma"]))
        rho_max_abs = max(0.0, min(0.90, 1.8 / max(T, 1e-4) / max(b, 0.001) - 1.0))
        rho = max(-rho_max_abs, min(rho_max_abs, p["rho"]))
        a = max(-b * sigma * math.sqrt(max(0.0, 1.0 - rho * rho)) + 1e-5, p["a"])
        m_lo = max(-k_span_eff * 0.2, k_min)
        m_hi = min(k_span_eff * 0.2, k_max)
        m = max(m_lo, min(m_hi, p["m"]))
        return {"a": a, "b": b, "rho": rho, "m": m, "sigma": sigma}

    def annual_to_std(p: Dict[str, float]) -> Dict[str, float]:
        return {"a": p["a"] * T, "b": p["b"] * T, "rho": p["rho"], "m": p["m"], "sigma": p["sigma"]}

    def loss_annual(pa: Dict[str, float]) -> float:
        dk = k_arr - pa["m"]
        v = pa["a"] + pa["b"] * (pa["rho"] * dk + np.sqrt(dk * dk + pa["sigma"] * pa["sigma"]))
        pred = np.sqrt(np.maximum(1e-8, v))
        diff = pred - iv_arr
        err = float(np.sum(w_arr * diff * diff))
        std = annual_to_std(pa)
        pen = 0.0
        pen_k_max = max(0.25, k_span * 0.5)
        for i in range(-6, 7):
            kv = i * pen_k_max / 6.0
            g = svi_butterfly_g(kv, std)
            if g < 0:
                pen += g * g * 0.05
        pen += 0.05 * pa["m"] * pa["m"] / max(k_span_eff * k_span_eff, 0.01)
        return err / sum_weight + pen

    rho_guess = (avg_r - avg_l) / max(1e-6, avg_r + avg_l) * 2.0
    wings_ann_w = abs(avg_l + avg_r - 2.0 * atm_ann_w)
    base_b = max(0.05, min(b_hi, wings_ann_w * 2.2 + 0.25))
    seed_a = max(1e-4, atm_ann_w * 0.6)
    tight_sigma = max(sigma_lo, 0.07 * k_span_eff)
    wide_sigma = max(sigma_lo * 1.8, 0.18 * k_span_eff)

    seeds = [
        {"a": seed_a, "b": base_b, "rho": max(-0.75, min(0.75, rho_guess)), "m": 0.0, "sigma": tight_sigma},
        {"a": seed_a, "b": base_b * 0.8, "rho": 0.0, "m": 0.0, "sigma": wide_sigma},
        {"a": seed_a * 0.7, "b": min(b_hi, base_b * 1.25), "rho": max(-0.8, min(0.8, rho_guess * 0.6)), "m": 0.0, "sigma": sigma_lo},
        {"a": seed_a * 0.8, "b": base_b * 1.1, "rho": max(-0.85, min(-0.25, -abs(rho_guess) - 0.25)), "m": -0.02 * k_span_eff, "sigma": tight_sigma},
        {"a": seed_a * 0.8, "b": base_b * 1.1, "rho": min(0.85, max(0.25, abs(rho_guess) + 0.25)), "m": 0.02 * k_span_eff, "sigma": tight_sigma},
    ]

    rho_grid = [-0.85, -0.6, -0.4, -0.2, -0.05, 0.05, 0.2, 0.4, 0.6, 0.85]
    sigma_grid_for_rho = [sigma_lo, max(sigma_lo * 1.5, 0.012), tight_sigma, wide_sigma]

    def refine_fixed_rho_sigma(fpa: Dict[str, float], fixed_rho: float, fixed_sigma: float):
        cur = {"a": fpa["a"], "b": fpa["b"], "rho": fixed_rho, "m": 0.0, "sigma": fixed_sigma}
        cur_loss = loss_annual(cur)
        for frac in (0.2, 0.05, 0.01):
            for _ in range(6):
                for key in ("a", "b", "m"):
                    for d in (-1, 1):
                        a_v = cur["a"] + max(1e-4, frac * cur["a"]) * d if key == "a" else cur["a"]
                        b_v = cur["b"] + max(1e-3, frac * cur["b"]) * d if key == "b" else cur["b"]
                        m_v = cur["m"] + max(1e-4, frac * (abs(cur["m"]) + 0.05)) * d if key == "m" else cur["m"]
                        c = clamp_annual({"a": a_v, "b": b_v, "rho": fixed_rho, "m": m_v, "sigma": fixed_sigma})
                        l = loss_annual(c)
                        if l < cur_loss:
                            cur_loss = l
                            cur = c
        return cur, cur_loss

    global_best = None
    global_best_loss = float("inf")
    for seed in seeds:
        pre_best = None
        pre_best_loss = float("inf")
        for rho_f in rho_grid:
            for sigma_f in sigma_grid_for_rho:
                r_pa, r_loss = refine_fixed_rho_sigma(
                    {"a": seed["a"], "b": seed["b"], "m": seed["m"], "sigma": sigma_f}, rho_f, sigma_f)
                if r_loss < pre_best_loss:
                    pre_best = r_pa
                    pre_best_loss = r_loss

        pa = clamp_annual(pre_best if pre_best else seed)
        best_loss = loss_annual(pa)
        for frac in (0.25, 0.08, 0.015):
            for _ in range(8):
                step = {
                    "a": max(1e-4, frac * pa["a"]),
                    "b": max(1e-3, frac * pa["b"]),
                    "rho": max(0.005, frac * (1.0 - min(0.9, abs(pa["rho"])))),
                    "m": max(1e-4, frac * (abs(pa["m"]) + k_span_eff * 0.1)),
                    "sigma": max(2e-4, frac * (pa["sigma"] + sigma_lo)),
                }
                for key in ("a", "b", "rho", "m", "sigma"):
                    for d in (-1, 1):
                        cand = dict(pa)
                        cand[key] = pa[key] + d * step[key]
                        cand = clamp_annual(cand)
                        l = loss_annual(cand)
                        if l < best_loss:
                            best_loss = l
                            pa = cand
        if best_loss < global_best_loss:
            global_best = pa
            global_best_loss = best_loss

    best_std = annual_to_std(global_best)
    dk = k_arr - best_std["m"]
    tv = np.maximum(1e-6, best_std["a"] + best_std["b"] * (best_std["rho"] * dk + np.sqrt(dk * dk + best_std["sigma"] ** 2)))
    fit_iv = np.sqrt(tv / max(T, 1e-4))
    w_err_sq = float(np.sum(w_arr * (fit_iv - iv_arr) ** 2))

    return {
        "a": best_std["a"], "b": best_std["b"], "rho": best_std["rho"],
        "m": best_std["m"], "sigma": best_std["sigma"],
        "rmseBp": int(round(math.sqrt(w_err_sq / sum_weight) * 10000.0)),
        "weighted": has_spread,
    }
