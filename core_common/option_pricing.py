# -*- coding: utf-8 -*-
"""期权定价核心（离线历史构建专用，与 options_bridge 同源同口径）。

严禁修改任何公式/边界：
- 美式（DCE/CZCE/GFEX/INE SC）：Barone-Adesi & Whaley (1987) 期货期权解析近似
- 欧式（SHFE/INE BC/NR/LU）：Black-76
- IV 反推区间 [0.02, 2.50]，低于内在价值或超出区间返回 None

为什么要复制一份而不是 import options_bridge：
options_bridge 在 import 时会创建 FastAPI 应用、启动投顾调度线程并读取飞书配置，
维护脚本（下载/构建）不应产生任何交易提醒或后台线程副作用，因此把纯定价函数
下沉到本模块。maintenance/verify_opt_hist.py 会用同一价格网格逐点比对两边的
定价与 IV 输出，确保口径零漂移。
"""

from __future__ import annotations

import math
from typing import Optional

from scipy.optimize import brentq

IV_LOWER = 0.02
IV_UPPER = 2.50
SOLVE_LOWER = 0.015
SOLVE_UPPER = 2.60

_SQRT2 = math.sqrt(2.0)
_INV_SQRT_2PI = 1.0 / math.sqrt(2.0 * math.pi)


def _ncdf(x: float) -> float:
    """标准正态 CDF：与 scipy.stats.norm.cdf 数学等价（0.5*erfc(-x/sqrt2)）。"""
    return 0.5 * math.erfc(-x / _SQRT2)


def _npdf(x: float) -> float:
    """标准正态 PDF：与 scipy.stats.norm.pdf 数学等价。"""
    return _INV_SQRT_2PI * math.exp(-0.5 * x * x)


def black76_price(F: float, K: float, T: float, r: float, sigma: float, cp: str) -> float:
    if T <= 0 or sigma <= 0:
        return max(0.0, (F - K) if cp == "C" else (K - F)) * math.exp(-r * max(T, 0.0))
    sqrt_T = math.sqrt(T)
    d1 = (math.log(F / K) + 0.5 * sigma * sigma * T) / (sigma * sqrt_T)
    d2 = d1 - sigma * sqrt_T
    df = math.exp(-r * T)
    if cp == "C":
        return df * (F * _ncdf(d1) - K * _ncdf(d2))
    return df * (K * _ncdf(-d2) - F * _ncdf(-d1))


def baw_futures_price(F: float, K: float, T: float, r: float, sigma: float, cp: str) -> float:
    eu_px = black76_price(F, K, T, r, sigma, cp)
    if T <= 1e-5 or sigma <= 1e-5 or r <= 1e-7:
        return max(eu_px, max(0.0, (F - K) if cp == "C" else (K - F)))

    sqrt_T = math.sqrt(T)
    df = math.exp(-r * T)
    h = 1.0 - df
    if h <= 1e-9:
        return eu_px

    M = 2.0 * r / (sigma * sigma)
    K_baw = M / h

    if cp == "C":
        q2 = 0.5 * (1.0 + math.sqrt(1.0 + 4.0 * K_baw))
        q2_inf = 0.5 * (1.0 + math.sqrt(1.0 + 4.0 * M))
        S_inf = K / (1.0 - 1.0 / q2_inf)
        h2 = -(2.0 * sigma * sqrt_T) * (K / max(1e-9, S_inf - K))
        S_star = K + (S_inf - K) * (1.0 - math.exp(h2))
        S_star = max(K * 1.0001, S_star)

        for _ in range(25):
            d1 = (math.log(S_star / K) + 0.5 * sigma * sigma * T) / (sigma * sqrt_T)
            nd1 = _ncdf(d1)
            pdf_d1 = _npdf(d1)
            c_eu = black76_price(S_star, K, T, r, sigma, "C")
            rhs = c_eu + (S_star / q2) * (1.0 - df * nd1)
            g = (S_star - K) - rhs
            if abs(g) < 1e-6 * K:
                break
            g_prime = (1.0 - 1.0 / q2) * (1.0 - df * nd1) + (df * pdf_d1) / (q2 * sigma * sqrt_T)
            if abs(g_prime) < 1e-12:
                break
            S_star = max(K * 1.00001, S_star - g / g_prime)

        if F >= S_star:
            return F - K
        d1_star = (math.log(S_star / K) + 0.5 * sigma * sigma * T) / (sigma * sqrt_T)
        A2 = (S_star / q2) * (1.0 - df * _ncdf(d1_star))
        return max(eu_px, eu_px + A2 * ((F / S_star) ** q2))

    q1 = 0.5 * (1.0 - math.sqrt(1.0 + 4.0 * K_baw))
    q1_inf = 0.5 * (1.0 - math.sqrt(1.0 + 4.0 * M))
    S_inf = K / (1.0 - 1.0 / q1_inf)
    h1 = -(2.0 * sigma * sqrt_T) * (K / max(1e-9, K - S_inf))
    S_star = S_inf + (K - S_inf) * math.exp(h1)
    S_star = min(K * 0.9999, max(K * 1e-5, S_star))

    for _ in range(25):
        d1 = (math.log(S_star / K) + 0.5 * sigma * sigma * T) / (sigma * sqrt_T)
        n_neg_d1 = _ncdf(-d1)
        pdf_d1 = _npdf(d1)
        p_eu = black76_price(S_star, K, T, r, sigma, "P")
        rhs = p_eu - (S_star / q1) * (1.0 - df * n_neg_d1)
        g = (K - S_star) - rhs
        if abs(g) < 1e-6 * K:
            break
        g_prime = -(1.0 - 1.0 / q1) * (1.0 - df * n_neg_d1) + (df * pdf_d1) / (q1 * sigma * sqrt_T)
        if abs(g_prime) < 1e-12:
            break
        S_star = min(K * 0.99999, max(K * 1e-6, S_star - g / g_prime))

    if F <= S_star:
        return K - F
    d1_star = (math.log(S_star / K) + 0.5 * sigma * sigma * T) / (sigma * sqrt_T)
    A1 = -(S_star / q1) * (1.0 - df * _ncdf(-d1_star))
    return max(eu_px, eu_px + A1 * ((F / S_star) ** q1))


def option_price(F: float, K: float, T: float, r: float, sigma: float, cp: str, style: str) -> float:
    if style == "AMERICAN":
        return baw_futures_price(F, K, T, r, sigma, cp)
    return black76_price(F, K, T, r, sigma, cp)


def implied_vol(price: float, F: float, K: float, T: float, r: float, cp: str,
                style: str = "EUROPEAN") -> Optional[float]:
    """反推隐含波动率并强制执行 [0.02, 2.50] 机构级异常值守卫。"""
    if price is None or price <= 0 or F <= 0 or K <= 0 or T <= 1e-5:
        return None
    df = math.exp(-r * T)
    raw_intrinsic = max(0.0, (F - K) if cp == "C" else (K - F))
    floor_px = raw_intrinsic if style == "AMERICAN" else raw_intrinsic * df
    if price <= floor_px + 1e-6:
        return None

    try:
        lo_px = option_price(F, K, T, r, SOLVE_LOWER, cp, style)
        hi_px = option_price(F, K, T, r, SOLVE_UPPER, cp, style)
        if price <= lo_px or price >= hi_px:
            return None
        iv = brentq(
            lambda s: option_price(F, K, T, r, s, cp, style) - price,
            SOLVE_LOWER, SOLVE_UPPER, xtol=1e-5, maxiter=90,
        )
        if iv < IV_LOWER or iv > IV_UPPER:
            return None
        return round(float(iv), 6)
    except Exception:
        return None


def compute_vega_b76(F: float, K: float, T: float, r: float, sigma: float) -> float:
    if T <= 1e-5 or sigma <= 1e-5:
        return 0.0
    sqrt_T = math.sqrt(T)
    d1 = (math.log(F / K) + 0.5 * sigma * sigma * T) / (sigma * sqrt_T)
    return round(float(math.exp(-r * T) * F * _npdf(d1) * sqrt_T / 100.0), 4)
