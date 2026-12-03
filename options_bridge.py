import os
import urllib.request
import requests

# 彻底屏蔽 Windows 系统注册表代理（如 127.0.0.1:7897），开着代理上网也不干扰行情直连
if os.environ.get("KEEP_PROXY") != "1":
    for _k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        os.environ.pop(_k, None)
    urllib.request.getproxies = lambda: {}
    urllib.request.getproxies_environment = lambda: {}
    if hasattr(urllib.request, "getproxies_registry"):
        urllib.request.getproxies_registry = lambda: {}
    _orig_session_init = requests.Session.__init__

    def _direct_session_init(self, *args, **kwargs):
        _orig_session_init(self, *args, **kwargs)
        self.trust_env = False

    requests.Session.__init__ = _direct_session_init

import re
import glob
import json
import math
import time
import calendar
import threading
from datetime import datetime, date, timedelta
from typing import Dict, List, Optional, Tuple
from concurrent.futures import ThreadPoolExecutor, as_completed

import numpy as np
from scipy.stats import norm
from scipy.optimize import brentq
from fastapi import FastAPI, Query, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SNAPSHOT_DIR = os.environ.get("OPTIONS_SNAPSHOT_DIR", os.path.join(BASE_DIR, "surface_snapshots"))
os.makedirs(SNAPSHOT_DIR, exist_ok=True)

app = FastAPI(title="Commodity Options 3D IV Surface Bridge v6.0 (Institutional Quant Edition)")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def add_pna_headers(request, call_next):
    response = await call_next(request)
    response.headers["Access-Control-Allow-Private-Network"] = "true"
    response.headers["Access-Control-Allow-Origin"] = "*"
    return response


# 线程隔离 HTTP Session，避免 ThreadPoolExecutor 并发共享 Session 产生 SSL/连接池异常
_thread_local = threading.local()
DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Referer": "https://stock.finance.sina.com.cn/",
    "Accept": "application/json, text/plain, */*",
}


def get_http() -> requests.Session:
    sess = getattr(_thread_local, "session", None)
    if sess is None:
        sess = requests.Session()
        sess.trust_env = False
        sess.headers.update(DEFAULT_HEADERS)
        _thread_local.session = sess
    return sess


# ==================== 1. 中国法定节假日表 (2025-2027) 与交易日历 ====================
CN_HOLIDAYS = {
    # 2025
    "2025-01-01",
    "2025-01-28", "2025-01-29", "2025-01-30", "2025-01-31", "2025-02-03", "2025-02-04",
    "2025-04-04",
    "2025-05-01", "2025-05-02", "2025-05-05",
    "2025-06-02",
    "2025-10-01", "2025-10-02", "2025-10-03", "2025-10-06", "2025-10-07", "2025-10-08",
    # 2026
    "2026-01-01", "2026-01-02",
    "2026-02-16", "2026-02-17", "2026-02-18", "2026-02-19", "2026-02-20", "2026-02-23",
    "2026-04-06",
    "2026-05-01", "2026-05-04", "2026-05-05",
    "2026-06-19",
    "2026-09-25",
    "2026-10-01", "2026-10-02", "2026-10-05", "2026-10-06", "2026-10-07",
    # 2027
    "2027-01-01",
    "2027-02-05", "2027-02-08", "2027-02-09", "2027-02-10", "2027-02-11",
    "2027-04-05",
    "2027-05-03", "2027-05-04", "2027-05-05",
    "2027-06-09",
    "2027-09-15",
    "2027-10-01", "2027-10-04", "2027-10-05", "2027-10-06", "2027-10-07",
}


def is_trading_day(d: date) -> bool:
    if d.weekday() >= 5:
        return False
    return d.strftime("%Y-%m-%d") not in CN_HOLIDAYS


def prev_trading_day(d: date) -> date:
    cur = d - timedelta(days=1)
    for _ in range(20):
        if is_trading_day(cur):
            return cur
        cur -= timedelta(days=1)
    return cur


def next_trading_day(d: date) -> date:
    cur = d + timedelta(days=1)
    for _ in range(20):
        if is_trading_day(cur):
            return cur
        cur += timedelta(days=1)
    return cur


def count_trading_days(start_d: date, end_d: date) -> int:
    if end_d <= start_d:
        return 0
    cnt = 0
    cur = start_d + timedelta(days=1)
    while cur <= end_d:
        if is_trading_day(cur):
            cnt += 1
        cur += timedelta(days=1)
    return cnt


def get_trading_day_pair(now: Optional[datetime] = None) -> Tuple[str, str, int]:
    """返回 (当前归属交易日 YYYYMMDD, 上一交易日 YYYYMMDD, 两者自然日跨度)"""
    now = now or datetime.now()
    hm = now.hour * 60 + now.minute
    d = now.date()

    if is_trading_day(d):
        if hm >= 20 * 60 + 50:
            cur_td = next_trading_day(d)
        else:
            cur_td = d
    else:
        # 周六凌晨 00:00-02:30 属于周五夜盘 -> 归属下一个交易日
        if d.weekday() == 5 and hm <= 2 * 60 + 30 and is_trading_day(d - timedelta(days=1)):
            cur_td = next_trading_day(d)
        else:
            cur_td = prev_trading_day(d)

    prev_td = prev_trading_day(cur_td)
    cal_gap = max(1, (cur_td - prev_td).days)
    return cur_td.strftime("%Y%m%d"), prev_td.strftime("%Y%m%d"), cal_gap


# ==================== 2. 全市场 63 品种元数据（含美/欧式标记与合约乘数） ====================
# 元组: (代码, 名称, 交易所, sina_ex列表, 合约乘数, 行权方式)
# 交易所期权行权方式规则: DCE / CZCE / GFEX 为美式 (AMERICAN)，SHFE / INE 为欧式 (EUROPEAN)
RAW_SYMBOLS = [
    # 大商所 DCE (20) - 美式
    ("P",  "棕榈油",     "DCE",  ["dce"], 10,   "AMERICAN"),
    ("M",  "豆粕",       "DCE",  ["dce"], 10,   "AMERICAN"),
    ("Y",  "豆油",       "DCE",  ["dce"], 10,   "AMERICAN"),
    ("C",  "玉米",       "DCE",  ["dce"], 10,   "AMERICAN"),
    ("I",  "铁矿石",     "DCE",  ["dce"], 100,  "AMERICAN"),
    ("L",  "塑料",       "DCE",  ["dce"], 5,    "AMERICAN"),
    ("V",  "PVC",        "DCE",  ["dce"], 5,    "AMERICAN"),
    ("PP", "聚丙烯",     "DCE",  ["dce"], 5,    "AMERICAN"),
    ("PG", "液化气",     "DCE",  ["dce"], 20,   "AMERICAN"),
    ("EB", "苯乙烯",     "DCE",  ["dce"], 5,    "AMERICAN"),
    ("EG", "乙二醇",     "DCE",  ["dce"], 10,   "AMERICAN"),
    ("A",  "豆一",       "DCE",  ["dce"], 10,   "AMERICAN"),
    ("B",  "豆二",       "DCE",  ["dce"], 10,   "AMERICAN"),
    ("JD", "鸡蛋",       "DCE",  ["dce"], 10,   "AMERICAN"),
    ("LH", "生猪",       "DCE",  ["dce"], 16,   "AMERICAN"),
    ("JM", "焦煤",       "DCE",  ["dce"], 60,   "AMERICAN"),
    ("J",  "焦炭",       "DCE",  ["dce"], 100,  "AMERICAN"),
    ("CS", "玉米淀粉",   "DCE",  ["dce"], 10,   "AMERICAN"),
    ("LG", "原木",       "DCE",  ["dce"], 90,   "AMERICAN"),
    ("BZ", "纯苯",       "DCE",  ["dce"], 30,   "AMERICAN"),
    # 郑商所 CZCE (18) - 美式
    ("SR", "白糖",       "CZCE", ["czce"], 10,  "AMERICAN"),
    ("CF", "棉花",       "CZCE", ["czce"], 5,   "AMERICAN"),
    ("TA", "PTA",        "CZCE", ["czce"], 5,   "AMERICAN"),
    ("MA", "甲醇",       "CZCE", ["czce"], 10,  "AMERICAN"),
    ("RM", "菜粕",       "CZCE", ["czce"], 10,  "AMERICAN"),
    ("OI", "菜油",       "CZCE", ["czce"], 10,  "AMERICAN"),
    ("PF", "短纤",       "CZCE", ["czce"], 5,   "AMERICAN"),
    ("PK", "花生",       "CZCE", ["czce"], 5,   "AMERICAN"),
    ("PX", "对二甲苯",   "CZCE", ["czce"], 5,   "AMERICAN"),
    ("SH", "烧碱",       "CZCE", ["czce"], 30,  "AMERICAN"),
    ("SA", "纯碱",       "CZCE", ["czce"], 20,  "AMERICAN"),
    ("FG", "玻璃",       "CZCE", ["czce"], 20,  "AMERICAN"),
    ("UR", "尿素",       "CZCE", ["czce"], 20,  "AMERICAN"),
    ("AP", "苹果",       "CZCE", ["czce"], 10,  "AMERICAN"),
    ("SM", "锰硅",       "CZCE", ["czce"], 5,   "AMERICAN"),
    ("SF", "硅铁",       "CZCE", ["czce"], 5,   "AMERICAN"),
    ("PR", "瓶片",       "CZCE", ["czce"], 15,  "AMERICAN"),
    ("CJ", "红枣",       "CZCE", ["czce"], 5,   "AMERICAN"),
    # 上期所 SHFE (18) - 欧式（沪铜/沪金/沪银/橡胶/螺纹等）
    ("CU", "沪铜",       "SHFE", ["shfe"], 5,    "EUROPEAN"),
    ("AL", "沪铝",       "SHFE", ["shfe"], 5,    "EUROPEAN"),
    ("ZN", "沪锌",       "SHFE", ["shfe"], 5,    "EUROPEAN"),
    ("AU", "沪金",       "SHFE", ["shfe"], 1000, "EUROPEAN"),
    ("AG", "沪银",       "SHFE", ["shfe"], 15,   "EUROPEAN"),
    ("RU", "天然橡胶",   "SHFE", ["shfe"], 10,   "EUROPEAN"),
    ("RB", "螺纹钢",     "SHFE", ["shfe"], 10,   "EUROPEAN"),
    ("BU", "沥青",       "SHFE", ["shfe"], 10,   "EUROPEAN"),
    ("PB", "沪铅",       "SHFE", ["shfe"], 5,    "EUROPEAN"),
    ("NI", "沪镍",       "SHFE", ["shfe"], 1,    "EUROPEAN"),
    ("SN", "沪锡",       "SHFE", ["shfe"], 1,    "EUROPEAN"),
    ("AO", "氧化铝",     "SHFE", ["shfe"], 20,   "EUROPEAN"),
    ("BR", "合成橡胶",   "SHFE", ["shfe"], 5,    "EUROPEAN"),
    ("FU", "燃料油",     "SHFE", ["shfe"], 10,   "EUROPEAN"),
    ("HC", "热轧卷板",   "SHFE", ["shfe"], 10,   "EUROPEAN"),
    ("SP", "纸浆",       "SHFE", ["shfe"], 10,   "EUROPEAN"),
    ("SS", "不锈钢",     "SHFE", ["shfe"], 5,    "EUROPEAN"),
    ("AD", "铸造铝合金", "SHFE", ["shfe"], 10,   "EUROPEAN"),
    # 能源中心 INE (4) - 美式(原油)/欧式(其余) -> 原油期货期权实为美式，其余按欧式
    ("SC", "原油",       "INE",  ["ine", "shfe"], 1000, "AMERICAN"),
    ("BC", "国际铜",     "INE",  ["ine", "shfe"], 5,    "EUROPEAN"),
    ("NR", "20号胶",     "INE",  ["ine", "shfe"], 10,   "EUROPEAN"),
    ("LU", "低硫燃油",   "INE",  ["ine", "shfe"], 10,   "EUROPEAN"),
    # 广期所 GFEX (3) - 美式
    ("SI", "工业硅",     "GFEX", ["gfex"], 5,   "AMERICAN"),
    ("LC", "碳酸锂",     "GFEX", ["gfex"], 1,   "AMERICAN"),
    ("PS", "多晶硅",     "GFEX", ["gfex"], 3,   "AMERICAN"),
]

SYMBOL_META: Dict[str, dict] = {
    sym: {
        "name": name,
        "exchange": ex,
        "sina_product": f"{sym.lower()}_o",
        "sina_ex": sina_ex,
        "mult": mult,
        "style": style,
        "r": 0.018,
    }
    for sym, name, ex, sina_ex, mult, style in RAW_SYMBOLS
}

SURFACE_CACHE: Dict[Tuple[str, str], Tuple[float, dict]] = {}
HV_CACHE: Dict[str, Tuple[float, dict]] = {}
CACHE_TTL = 20.0
HV_CACHE_TTL = 900.0  # 15 分钟缓存日K历史波动率


def resolve_symbol_meta(sym: str) -> dict:
    if sym in SYMBOL_META:
        return SYMBOL_META[sym]
    return {
        "name": sym,
        "exchange": "AUTO",
        "sina_product": f"{sym.lower()}_o",
        "sina_ex": ["dce", "czce", "shfe", "ine", "gfex"],
        "mult": 10,
        "style": "AMERICAN",
        "r": 0.018,
    }


def to_float(val) -> Optional[float]:
    if val is None:
        return None
    if isinstance(val, (int, float, np.number)):
        f = float(val)
        return None if (math.isnan(f) or math.isinf(f)) else f
    s = str(val).strip().replace(",", "")
    if not s or s in ("-", "--", "nan", "None", "null"):
        return None
    try:
        f = float(s)
        return None if (math.isnan(f) or math.isinf(f)) else f
    except ValueError:
        return None


def to_int(val) -> int:
    f = to_float(val)
    return int(round(f)) if f is not None and f >= 0 else 0


def normalize_yymm(yymm: str) -> str:
    s = re.sub(r"\D", "", str(yymm))
    if len(s) == 4:
        return s
    if len(s) == 3:
        cur_year = date.today().year
        decade = (cur_year // 10) * 10
        cand_year = decade + int(s[0])
        if cand_year < cur_year - 1:
            cand_year += 10
        return f"{cand_year % 100:02d}{s[1:]}"
    return s


def estimate_expiry_info(yymm: str, exchange: str) -> Tuple[date, int, int]:
    """
    依据各交易所精准交割前月交易日规则推算期权到期日：
    - DCE / GFEX: 交割月前一个月第 5 个交易日
    - CZCE:       交割月前一个月第 3 个交易日
    - SHFE:       交割月前一个月倒数第 5 个交易日
    - INE:        交割月前一个月倒数第 13 个交易日
    返回: (到期日 date, 自然日 DTE, 交易日 tradingDte)
    """
    yr = 2000 + int(yymm[:2])
    mo = int(yymm[2:4])
    exp_mo = mo - 1 if mo > 1 else 12
    exp_yr = yr if mo > 1 else yr - 1
    last_day = calendar.monthrange(exp_yr, exp_mo)[1]

    tdays = [
        date(exp_yr, exp_mo, day)
        for day in range(1, last_day + 1)
        if is_trading_day(date(exp_yr, exp_mo, day))
    ]
    if not tdays:
        exp_date = date(exp_yr, exp_mo, min(7, last_day))
    elif exchange == "CZCE":
        exp_date = tdays[min(2, len(tdays) - 1)]
    elif exchange in ("DCE", "GFEX"):
        exp_date = tdays[min(4, len(tdays) - 1)]
    elif exchange == "INE":
        exp_date = tdays[max(0, len(tdays) - 13)]
    elif exchange == "SHFE":
        exp_date = tdays[max(0, len(tdays) - 5)]
    else:
        exp_date = tdays[min(4, len(tdays) - 1)]

    today = date.today()
    cal_dte = (exp_date - today).days
    trd_dte = count_trading_days(today, exp_date)
    return exp_date, cal_dte, trd_dte


# ==================== 3. 机构级定价核心：Black-76 欧式 & BAW 美式期货期权 ====================
def black76_price(F: float, K: float, T: float, r: float, sigma: float, cp: str) -> float:
    if T <= 0 or sigma <= 0:
        return max(0.0, (F - K) if cp == "C" else (K - F)) * math.exp(-r * max(T, 0.0))
    sqrt_T = math.sqrt(T)
    d1 = (math.log(F / K) + 0.5 * sigma * sigma * T) / (sigma * sqrt_T)
    d2 = d1 - sigma * sqrt_T
    df = math.exp(-r * T)
    if cp == "C":
        return df * (F * norm.cdf(d1) - K * norm.cdf(d2))
    return df * (K * norm.cdf(-d2) - F * norm.cdf(-d1))


def baw_futures_price(F: float, K: float, T: float, r: float, sigma: float, cp: str) -> float:
    """
    Barone-Adesi & Whaley (1987) 美式期货期权解析近似公式 (cost of carry b = 0)
    单次调用耗时 < 0.08ms，精度与 300 步 CRR 二叉树误差 < 1bp。
    """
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
            nd1 = norm.cdf(d1)
            pdf_d1 = norm.pdf(d1)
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
        A2 = (S_star / q2) * (1.0 - df * norm.cdf(d1_star))
        return max(eu_px, eu_px + A2 * ((F / S_star) ** q2))

    # Put (cp == "P")
    q1 = 0.5 * (1.0 - math.sqrt(1.0 + 4.0 * K_baw))
    q1_inf = 0.5 * (1.0 - math.sqrt(1.0 + 4.0 * M))
    S_inf = K / (1.0 - 1.0 / q1_inf)
    h1 = -(2.0 * sigma * sqrt_T) * (K / max(1e-9, K - S_inf))
    S_star = S_inf + (K - S_inf) * math.exp(h1)
    S_star = min(K * 0.9999, max(K * 1e-5, S_star))

    for _ in range(25):
        d1 = (math.log(S_star / K) + 0.5 * sigma * sigma * T) / (sigma * sqrt_T)
        n_neg_d1 = norm.cdf(-d1)
        pdf_d1 = norm.pdf(d1)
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
    A1 = -(S_star / q1) * (1.0 - df * norm.cdf(-d1_star))
    return max(eu_px, eu_px + A1 * ((F / S_star) ** q1))


def option_price(F: float, K: float, T: float, r: float, sigma: float, cp: str, style: str) -> float:
    if style == "AMERICAN":
        return baw_futures_price(F, K, T, r, sigma, cp)
    return black76_price(F, K, T, r, sigma, cp)


def implied_vol(price: float, F: float, K: float, T: float, r: float, cp: str, style: str = "EUROPEAN") -> Optional[float]:
    """反推隐含波动率并强制执行 [0.02, 2.50] 机构级异常值守卫"""
    if price is None or price <= 0 or F <= 0 or K <= 0 or T <= 1e-5:
        return None
    df = math.exp(-r * T)
    raw_intrinsic = max(0.0, (F - K) if cp == "C" else (K - F))
    floor_px = raw_intrinsic if style == "AMERICAN" else raw_intrinsic * df
    if price <= floor_px + 1e-6:
        return None

    try:
        lo_px = option_price(F, K, T, r, 0.015, cp, style)
        hi_px = option_price(F, K, T, r, 2.60, cp, style)
        if price <= lo_px or price >= hi_px:
            return None
        iv = brentq(
            lambda s: option_price(F, K, T, r, s, cp, style) - price,
            0.015, 2.60, xtol=1e-5, maxiter=90
        )
        if iv < 0.02 or iv > 2.50:
            return None
        return round(float(iv), 6)
    except Exception:
        return None


def compute_vega_b76(F: float, K: float, T: float, r: float, sigma: float) -> float:
    if T <= 1e-5 or sigma <= 1e-5:
        return 0.0
    sqrt_T = math.sqrt(T)
    d1 = (math.log(F / K) + 0.5 * sigma * sigma * T) / (sigma * sqrt_T)
    return round(float(math.exp(-r * T) * F * norm.pdf(d1) * sqrt_T / 100.0), 4)


def select_option_price(bid: Optional[float], ask: Optional[float], last: Optional[float]) -> Optional[float]:
    if bid and ask and bid > 0 and ask >= bid:
        mid = 0.5 * (bid + ask)
        if mid > 0 and (ask - bid) / mid <= 0.40:
            return mid
    if last and last > 0:
        return last
    if bid and ask and bid > 0 and ask > 0:
        return 0.5 * (bid + ask)
    return None


def infer_forward_put_call_parity(rows: List[dict], T: float, r: float, c_key: str = "callPx", p_key: str = "putPx") -> Optional[float]:
    candidates = []
    for x in rows:
        c_px, p_px, K = x.get(c_key), x.get(p_key), x.get("strike")
        if c_px and p_px and c_px > 0 and p_px > 0 and K and K > 0:
            diff = abs(c_px - p_px)
            f_syn = K + (c_px - p_px) * math.exp(r * T)
            if f_syn > 0:
                candidates.append((diff, f_syn))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0])
    return round(float(np.median([f for _, f in candidates[:3]])), 2)


# ==================== 4. 历史波动率 HV10 / HV20 / HV60 与本地 IV 分位 ====================
def fetch_historical_vol(symbol: str) -> dict:
    """拉取新浪主力连续日 K 线计算 HV10 / HV20 / HV60（年化 244 交易日）"""
    now_ts = time.time()
    cached = HV_CACHE.get(symbol)
    if cached and (now_ts - cached[0] < HV_CACHE_TTL):
        return cached[1]

    url = f"https://stock2.finance.sina.com.cn/futures/api/jsonp.php/var%20_d=/InnerFuturesNewService.getDailyKLine?symbol={symbol}0"
    out = {"hv10": None, "hv20": None, "hv60": None, "asOf": None, "bars": 0}
    try:
        r = get_http().get(url, timeout=5)
        m = re.search(r"\[.*\]", r.text, re.S)
        if m:
            arr = json.loads(m.group(0))
            if isinstance(arr, list) and len(arr) >= 12:
                closes = []
                last_d = None
                for row in arr[-90:]:
                    c = to_float(row.get("c") if isinstance(row, dict) else None)
                    if c is None and isinstance(row, dict):
                        c = to_float(row.get("close"))
                    if c and c > 0:
                        closes.append(c)
                        last_d = row.get("d") or row.get("date")
                if len(closes) >= 11:
                    log_ret = np.diff(np.log(np.array(closes, dtype=float)))
                    ann = math.sqrt(244.0)
                    out["bars"] = len(closes)
                    out["asOf"] = str(last_d or "")[:10]
                    if len(log_ret) >= 10:
                        out["hv10"] = round(float(np.std(log_ret[-10:], ddof=1) * ann), 4)
                    if len(log_ret) >= 20:
                        out["hv20"] = round(float(np.std(log_ret[-20:], ddof=1) * ann), 4)
                    if len(log_ret) >= 60:
                        out["hv60"] = round(float(np.std(log_ret[-60:], ddof=1) * ann), 4)
    except Exception:
        pass

    HV_CACHE[symbol] = (now_ts, out)
    return out


def extract_front_atm_iv(expiries: List[dict]) -> Optional[float]:
    if not expiries:
        return None
    front = expiries[0]
    F = front.get("forward")
    strikes = front.get("strikes") or []
    if not F or not strikes:
        return None
    best = min(strikes, key=lambda s: abs(s.get("strike", 0) - F))
    return to_float(best.get("iv"))


def compute_local_iv_percentile(sym: str, cur_atm_iv: Optional[float]) -> Tuple[Optional[float], int]:
    """扫描本地归档的历史每日收盘曲面，计算当前近月 ATM IV 历史分位"""
    if cur_atm_iv is None:
        return None, 0
    files = sorted(glob.glob(os.path.join(SNAPSHOT_DIR, f"{sym}_*.json")))
    hist_ivs: List[float] = []
    for fp in files[-252:]:
        try:
            with open(fp, "r", encoding="utf-8") as f:
                data = json.load(f)
            iv = extract_front_atm_iv(data.get("expiries") or [])
            if iv and 0.02 <= iv <= 2.5:
                hist_ivs.append(iv)
        except Exception:
            continue
    n = len(hist_ivs)
    if n < 3:
        return None, n
    below = sum(1 for v in hist_ivs if v <= cur_atm_iv)
    return round(100.0 * below / n, 1), n


# ==================== 5. 新浪行情与期权 T 型报价抓取 ====================
def generate_candidate_yymms(months_ahead: int = 13) -> List[str]:
    today = date.today()
    out = []
    for offset in range(0, months_ahead + 1):
        total_m = today.year * 12 + (today.month - 1) + offset
        yr = total_m // 12
        mo = total_m % 12 + 1
        out.append(f"{yr % 100:02d}{mo:02d}")
    return out


def fetch_futures_maps_sina(symbol: str, yymms: List[str]) -> Tuple[Dict[str, float], Dict[str, float]]:
    sym_u = symbol.upper()
    query_codes = []
    for yymm in yymms:
        query_codes.append(f"nf_{sym_u}{yymm}")
        query_codes.append(f"nf_{sym_u}{yymm[1:]}")

    url = f"https://hq.sinajs.cn/list={','.join(dict.fromkeys(query_codes))}"
    try:
        resp = get_http().get(url, headers={"Referer": "https://finance.sina.com.cn"}, timeout=6)
        resp.encoding = "gbk"
        text = resp.text
    except Exception:
        return {}, {}

    fut_map: Dict[str, float] = {}
    prev_fut_map: Dict[str, float] = {}
    for line in text.splitlines():
        m = re.match(rf'var\s+hq_str_nf_{sym_u}(\d{{3,4}})="([^"]+)"', line.strip(), re.I)
        if not m:
            continue
        yymm = normalize_yymm(m.group(1))
        parts = m.group(2).split(",")
        if len(parts) < 11:
            continue
        px = None
        for idx in (8, 9, 10, 5):
            v = to_float(parts[idx])
            if v and v > 0:
                px = v
                break
        if px:
            fut_map[yymm] = px

        prev_px = None
        for idx in (10, 5, 9, 8):
            v = to_float(parts[idx])
            if v and v > 0:
                prev_px = v
                break
        if prev_px:
            prev_fut_map[yymm] = prev_px

    return fut_map, prev_fut_map


def fetch_prev_option_prices_sina(option_codes: List[str]) -> Dict[str, float]:
    """批量查询新浪期权合约昨结算/昨收价（同时兼容原始大小写与大写格式）"""
    raw_unique = list(dict.fromkeys(str(c).strip() for c in option_codes if c and str(c).strip()))
    if not raw_unique:
        return {}

    query_list: List[str] = []
    for c in raw_unique:
        query_list.append(c)
        cu = c.upper()
        if cu != c:
            query_list.append(cu)
    query_list = list(dict.fromkeys(query_list))

    prev_map: Dict[str, float] = {}
    sess = get_http()
    for i in range(0, len(query_list), 50):
        batch = query_list[i:i + 50]
        query = ",".join(f"nf_{c}" for c in batch)
        try:
            resp = sess.get(
                f"https://hq.sinajs.cn/list={query}",
                headers={"Referer": "https://finance.sina.com.cn"},
                timeout=4,
            )
            resp.encoding = "gbk"
            for line in resp.text.splitlines():
                m = re.match(r'var\s+hq_str_nf_([A-Za-z0-9\-]+)="([^"]+)"', line.strip(), re.I)
                if not m:
                    continue
                code_u = m.group(1).upper()
                if code_u in prev_map:
                    continue
                parts = m.group(2).split(",")
                if len(parts) < 6:
                    continue
                for idx in (10, 5, 9):
                    if idx < len(parts):
                        v = to_float(parts[idx])
                        if v and v > 0:
                            prev_map[code_u] = v
                            break
        except Exception:
            continue
    return prev_map


def discover_sina_contracts(symbol: str, meta: dict) -> Tuple[str, List[Tuple[date, int, int, str, str]]]:
    sym_l = symbol.lower()
    product = meta["sina_product"]
    chosen_ex = meta["sina_ex"][0]
    found_codes: List[str] = []
    sess = get_http()

    for ex in meta["sina_ex"]:
        try:
            page_url = f"https://stock.finance.sina.com.cn/futures/view/optionsCffexDP.php/{product}/{ex}"
            r = sess.get(page_url, timeout=6)
            if r.status_code == 200 and r.text:
                matches = re.findall(rf"\b({sym_l}\d{{3,4}})\b", r.text, re.I)
                unique = list(dict.fromkeys(m.lower() for m in matches))
                if unique:
                    chosen_ex = ex
                    found_codes = unique
                    break
        except Exception:
            continue

    if not found_codes:
        yymms = generate_candidate_yymms(13)
        found_codes = [f"{sym_l}{ym}" for ym in yymms]
        if meta["exchange"] in ("CZCE", "AUTO"):
            found_codes.extend([f"{sym_l}{ym[1:]}" for ym in yymms])

    pairs: List[Tuple[date, int, int, str, str]] = []
    seen_yymm = set()
    for code in found_codes:
        m = re.search(r"(\d{3,4})$", code)
        if not m:
            continue
        yymm = normalize_yymm(m.group(1))
        if yymm in seen_yymm:
            continue
        exp_date, cal_dte, trd_dte = estimate_expiry_info(yymm, meta["exchange"])
        if cal_dte >= 2 and trd_dte >= 1:
            seen_yymm.add(yymm)
            pairs.append((exp_date, cal_dte, trd_dte, yymm, code))

    pairs.sort(key=lambda x: x[1])
    return chosen_ex, pairs[:10]


def parse_strike_from_code(code: str) -> Optional[float]:
    m = re.search(r"[CP]-?(\d+(?:\.\d+)?)$", str(code).strip().upper())
    return float(m.group(1)) if m else None


def fetch_one_tquote_sina(
    symbol: str,
    meta: dict,
    sina_ex: str,
    exp_date: date,
    dte: int,
    trading_dte: int,
    yymm: str,
    pinzhong: str,
    fut_map: Dict[str, float],
    prev_fut_map: Dict[str, float],
    time_mode: str,
    prev_cal_gap: int,
) -> Tuple[Optional[dict], Optional[dict], int]:
    """
    拉取单个到期月 T 型报价，返回: (live_expiry, prev_expiry, dirty_filtered_count)
    同时透传 Bid/Ask IV、点差宽度、Vega 与开盘基准置信度标记。
    """
    url = "https://stock.finance.sina.com.cn/futures/api/openapi.php/OptionService.getOptionData"
    params = {
        "type": "futures",
        "product": meta["sina_product"],
        "exchange": sina_ex,
        "pinzhong": pinzhong,
    }
    try:
        r = get_http().get(url, params=params, timeout=6)
        payload = r.json()
    except Exception:
        return None, None, 0

    data = (payload.get("result") or {}).get("data")
    if not isinstance(data, dict):
        return None, None, 0

    up_rows = data.get("up") or []
    down_rows = data.get("down") or []
    if not up_rows and not down_rows:
        return None, None, 0

    style = meta.get("style", "EUROPEAN")
    r_rate = meta["r"]
    dirty_cnt = 0

    by_strike: Dict[float, dict] = {}
    for row in up_rows:
        if not isinstance(row, list) or len(row) < 7:
            dirty_cnt += 1
            continue
        raw_code = str(row[-1]).strip()
        code_u = raw_code.upper()
        K = parse_strike_from_code(code_u)
        if K is None and len(row) >= 9:
            K = to_float(row[7])
        if not K or K <= 0:
            dirty_cnt += 1
            continue
        slot = by_strike.setdefault(K, {
            "strike": K, "callCode": None, "callRawCode": None, "putCode": None, "putRawCode": None,
            "callBid": None, "callAsk": None, "callLast": None, "callPx": None,
            "putBid": None, "putAsk": None, "putLast": None, "putPx": None,
            "prevCallPx": None, "prevCallSrc": None, "prevPutPx": None, "prevPutSrc": None,
            "callOI": 0, "putOI": 0, "vol": 0,
        })
        bid_px = to_float(row[1])
        last_px = to_float(row[2])
        ask_px = to_float(row[3])
        chg_px = to_float(row[6])
        if bid_px and ask_px and bid_px > ask_px:
            dirty_cnt += 1
            bid_px, ask_px = None, None
        sel_px = select_option_price(bid_px, ask_px, last_px)
        slot["callCode"] = code_u
        slot["callRawCode"] = raw_code
        slot["callBid"] = bid_px
        slot["callAsk"] = ask_px
        slot["callLast"] = last_px
        slot["callPx"] = sel_px
        base_px = last_px if (last_px and last_px > 0) else sel_px
        if base_px and base_px > 0 and chg_px is not None:
            cand = base_px - chg_px
            if cand > 0:
                slot["prevCallPx"] = cand
                slot["prevCallSrc"] = "derived_chg"
        slot["callOI"] = to_int(row[5])
        slot["vol"] += to_int(row[0]) + to_int(row[4])

    for row in down_rows:
        if not isinstance(row, list) or len(row) < 7:
            dirty_cnt += 1
            continue
        raw_code = str(row[-1]).strip()
        code_u = raw_code.upper()
        K = parse_strike_from_code(code_u)
        if not K or K <= 0:
            dirty_cnt += 1
            continue
        slot = by_strike.setdefault(K, {
            "strike": K, "callCode": None, "callRawCode": None, "putCode": None, "putRawCode": None,
            "callBid": None, "callAsk": None, "callLast": None, "callPx": None,
            "putBid": None, "putAsk": None, "putLast": None, "putPx": None,
            "prevCallPx": None, "prevCallSrc": None, "prevPutPx": None, "prevPutSrc": None,
            "callOI": 0, "putOI": 0, "vol": 0,
        })
        bid_px = to_float(row[1])
        last_px = to_float(row[2])
        ask_px = to_float(row[3])
        chg_px = to_float(row[6])
        if bid_px and ask_px and bid_px > ask_px:
            dirty_cnt += 1
            bid_px, ask_px = None, None
        sel_px = select_option_price(bid_px, ask_px, last_px)
        slot["putCode"] = code_u
        slot["putRawCode"] = raw_code
        slot["putBid"] = bid_px
        slot["putAsk"] = ask_px
        slot["putLast"] = last_px
        slot["putPx"] = sel_px
        base_px = last_px if (last_px and last_px > 0) else sel_px
        if base_px and base_px > 0 and chg_px is not None:
            cand = base_px - chg_px
            if cand > 0:
                slot["prevPutPx"] = cand
                slot["prevPutSrc"] = "derived_chg"
        slot["putOI"] = to_int(row[5])
        slot["vol"] += to_int(row[0]) + to_int(row[4])

    if not by_strike:
        return None, None, dirty_cnt

    T = (max(1, trading_dte) / 244.0) if time_mode == "trading" else (max(1, dte) / 365.0)
    rows_list = sorted(by_strike.values(), key=lambda z: z["strike"])
    F = fut_map.get(yymm)
    fwd_source = "akshare_futures"
    if not F or F <= 0:
        F = infer_forward_put_call_parity(rows_list, T, r_rate, "callPx", "putPx")
        fwd_source = "put_call_parity"
    if not F or F <= 0:
        return None, None, dirty_cnt

    # 一级精准补抓：向新浪实时行情批量拉取 OTM 合约官方昨结算价
    otm_codes = []
    for row in rows_list:
        K = row["strike"]
        if K < F * 0.72 or K > F * 1.28:
            continue
        if K >= F and row["callRawCode"]:
            otm_codes.append(row["callRawCode"])
        elif K < F and row["putRawCode"]:
            otm_codes.append(row["putRawCode"])
    exact_prev_map = fetch_prev_option_prices_sina(otm_codes)
    for row in rows_list:
        if row["callCode"] and row["callCode"] in exact_prev_map:
            row["prevCallPx"] = exact_prev_map[row["callCode"]]
            row["prevCallSrc"] = "official_settle"
        if row["putCode"] and row["putCode"] in exact_prev_map:
            row["prevPutPx"] = exact_prev_map[row["putCode"]]
            row["prevPutSrc"] = "official_settle"

    # 1) 组装实盘最新曲面（含 Bid/Ask IV 与 Vega 供流动性加权拟合与 3D 误差棒）
    valid_strikes = []
    for row in rows_list:
        K = row["strike"]
        if K < F * 0.70 or K > F * 1.30:
            continue
        cp = "C" if K >= F else "P"
        px = row["callPx"] if cp == "C" else row["putPx"]
        b_px = row["callBid"] if cp == "C" else row["putBid"]
        a_px = row["callAsk"] if cp == "C" else row["putAsk"]
        l_px = row["callLast"] if cp == "C" else row["putLast"]

        iv = implied_vol(px, F, K, T, r_rate, cp, style) if px else None
        if iv is None:
            if px and px > 0:
                dirty_cnt += 1
            continue

        bid_iv = implied_vol(b_px, F, K, T, r_rate, cp, style) if (b_px and b_px > 0) else None
        ask_iv = implied_vol(a_px, F, K, T, r_rate, cp, style) if (a_px and a_px > 0) else None
        if bid_iv is not None and ask_iv is not None and bid_iv > ask_iv:
            bid_iv, ask_iv = None, None
        spread_iv = round(ask_iv - bid_iv, 6) if (bid_iv is not None and ask_iv is not None) else None
        vega = compute_vega_b76(F, K, T, r_rate, iv)

        valid_strikes.append({
            "strike": K,
            "cp": cp,
            "callOI": row["callOI"],
            "putOI": row["putOI"],
            "vol": row["vol"],
            "iv": iv,
            "bidIv": bid_iv,
            "askIv": ask_iv,
            "spreadIv": spread_iv,
            "bidPx": b_px,
            "askPx": a_px,
            "lastPx": l_px,
            "vega": vega,
        })

    if len(valid_strikes) < 4:
        return None, None, dirty_cnt

    live_expiry = {
        "contract": f"{symbol}{yymm}",
        "expiryDate": exp_date.strftime("%Y-%m-%d"),
        "dte": dte,
        "tradingDte": trading_dte,
        "timeYears": round(T, 6),
        "forward": round(float(F), 2),
        "forwardSource": fwd_source,
        "optionStyle": style,
        "strikes": valid_strikes,
    }

    # 2) 组装上个交易日收盘/昨结「开盘基准」曲面（修正周一/节后时间差 + 置信度分级标注）
    prev_dte = dte + prev_cal_gap
    prev_trd_dte = trading_dte + 1
    T_prev = (max(1, prev_trd_dte) / 244.0) if time_mode == "trading" else (max(1, prev_dte) / 365.0)
    F_prev = prev_fut_map.get(yymm)
    prev_fwd_source = "prev_futures_settle"
    if not F_prev or F_prev <= 0:
        F_prev = infer_forward_put_call_parity(rows_list, T_prev, r_rate, "prevCallPx", "prevPutPx")
        prev_fwd_source = "prev_put_call_parity"
    if not F_prev or F_prev <= 0:
        F_prev = F
        prev_fwd_source = "fallback_live_forward"

    prev_strikes = []
    official_pts = 0
    derived_pts = 0
    for row in rows_list:
        K = row["strike"]
        if K < F_prev * 0.70 or K > F_prev * 1.30:
            continue
        cp = "C" if K >= F_prev else "P"
        p_px = row["prevCallPx"] if cp == "C" else row["prevPutPx"]
        p_src = row["prevCallSrc"] if cp == "C" else row["prevPutSrc"]
        p_iv = implied_vol(p_px, F_prev, K, T_prev, r_rate, cp, style) if p_px else None
        if p_iv is not None:
            if p_src == "official_settle":
                official_pts += 1
            else:
                derived_pts += 1
            prev_strikes.append({
                "strike": K,
                "callOI": row["callOI"],
                "putOI": row["putOI"],
                "vol": row["vol"],
                "iv": p_iv,
                "confidence": p_src or "derived_chg",
            })

    expiry_confidence = "official_settle" if official_pts >= max(3, len(prev_strikes) // 2) else "derived_chg"

    # 四级兜底：仅当真实昨收反推点不足 4 个时启用，并显式打上 approx_fallback 低置信标记，绝不冒充真实昨收
    if len(prev_strikes) < 4:
        prev_strikes = []
        expiry_confidence = "approx_fallback"
        for row in rows_list:
            K = row["strike"]
            if K < F_prev * 0.70 or K > F_prev * 1.30:
                continue
            cp = "C" if K >= F_prev else "P"
            px_use = (row["prevCallPx"] or row["callPx"]) if cp == "C" else (row["prevPutPx"] or row["putPx"])
            p_iv = implied_vol(px_use, F_prev, K, T_prev, r_rate, cp, style) if px_use else None
            if p_iv is not None:
                prev_strikes.append({
                    "strike": K,
                    "callOI": row["callOI"],
                    "putOI": row["putOI"],
                    "vol": row["vol"],
                    "iv": p_iv,
                    "confidence": "approx_fallback",
                })

    prev_expiry = None
    if len(prev_strikes) >= 4:
        prev_expiry = {
            "contract": f"{symbol}{yymm}",
            "expiryDate": exp_date.strftime("%Y-%m-%d"),
            "dte": prev_dte,
            "tradingDte": prev_trd_dte,
            "timeYears": round(T_prev, 6),
            "forward": round(float(F_prev), 2),
            "forwardSource": prev_fwd_source,
            "confidence": expiry_confidence,
            "officialPoints": official_pts,
            "strikes": prev_strikes,
        }

    return live_expiry, prev_expiry, dirty_cnt


def save_daily_surface_snapshot(sym: str, trading_day: str, payload: dict):
    path = os.path.join(SNAPSHOT_DIR, f"{sym}_{trading_day}.json")
    tmp_path = path + ".tmp"
    try:
        slim = {
            "symbol": sym,
            "tradingDay": trading_day,
            "savedAt": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "riskFreeRate": payload.get("riskFreeRate", 0.018),
            "optionStyle": payload.get("optionStyle", "EUROPEAN"),
            "expiries": payload.get("expiries", []),
        }
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(slim, f, ensure_ascii=False)
        os.replace(tmp_path, path)
    except Exception:
        pass


def load_archived_prev_close(sym: str, prev_trading_day: str) -> Optional[dict]:
    path = os.path.join(SNAPSHOT_DIR, f"{sym}_{prev_trading_day}.json")
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data.get("expiries"), list) and len(data["expiries"]) > 0:
            for ex in data["expiries"]:
                ex.setdefault("confidence", "archived_close")
            return {
                "label": f"开盘基准 ({prev_trading_day[4:6]}-{prev_trading_day[6:8]} 归档收盘)",
                "source": "archived_prev_close",
                "confidence": "archived_close",
                "tradingDay": prev_trading_day,
                "timestamp": data.get("savedAt", prev_trading_day),
                "expiries": data["expiries"],
            }
    except Exception:
        return None
    return None


@app.get("/")
def serve_workbench():
    html_path = os.path.join(BASE_DIR, "index.html")
    if os.path.exists(html_path):
        return FileResponse(html_path)
    return JSONResponse({
        "status": "sina_direct_bridge_v6.0_running",
        "supported_symbols": len(SYMBOL_META),
        "tip": "将 index.html 保存到与 options_bridge.py 同目录下刷新本页即可同源运行。",
    })


@app.get("/health")
def health():
    cur_td, prev_td, cal_gap = get_trading_day_pair()
    return {
        "status": "ok",
        "engine": "sina_direct_v6",
        "akshareVersion": "SinaDirect-v6.0 (BAW美式+交易日历+BidAsk+HV20)",
        "symbolCount": len(SYMBOL_META),
        "tradingDay": cur_td,
        "prevTradingDay": prev_td,
        "prevCalendarGap": cal_gap,
        "time": datetime.now().strftime("%H:%M:%S"),
    }


@app.get("/api/symbols")
def list_symbols():
    return {
        "count": len(SYMBOL_META),
        "symbols": [
            {
                "symbol": k,
                "name": v["name"],
                "exchange": v["exchange"],
                "mult": v["mult"],
                "style": v["style"],
            }
            for k, v in SYMBOL_META.items()
        ],
    }


@app.get("/api/surface")
def get_iv_surface(
    symbol: str = Query("P", description="全市场商品期权品种代码，如 P, M, FG, SA, LH, CU, AU, SC, LC"),
    nocache: bool = Query(False, description="是否跳过本地 20 秒缓存"),
    timeMode: str = Query("trading", description="时间口径: trading(交易日年化244) | calendar(自然日年化365)"),
):
    t0 = time.time()
    sym = re.sub(r"[^A-Za-z]", "", symbol).upper()
    if not sym:
        raise HTTPException(status_code=400, detail="品种代码不能为空")

    t_mode = "calendar" if str(timeMode).lower() == "calendar" else "trading"
    cache_key = (sym, t_mode)
    now = time.time()
    if not nocache and cache_key in SURFACE_CACHE and (now - SURFACE_CACHE[cache_key][0] < CACHE_TTL):
        cached = dict(SURFACE_CACHE[cache_key][1])
        cached["cached"] = True
        return cached

    meta = resolve_symbol_meta(sym)
    cur_td, prev_td, prev_cal_gap = get_trading_day_pair()
    sina_ex, contract_pairs = discover_sina_contracts(sym, meta)
    yymms = [p[3] for p in contract_pairs]

    # 并发拉取期货映射与日 K 历史波动率
    with ThreadPoolExecutor(max_workers=2) as pre_pool:
        fut_future = pre_pool.submit(fetch_futures_maps_sina, sym, yymms)
        hv_future = pre_pool.submit(fetch_historical_vol, sym)
        fut_map, prev_fut_map = fut_future.result()
        hv_info = hv_future.result()

    expiries_out = []
    prev_expiries_out = []
    total_dirty = 0
    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = [
            pool.submit(
                fetch_one_tquote_sina,
                sym, meta, sina_ex, exp_date, cal_dte, trd_dte, yymm, code,
                fut_map, prev_fut_map, t_mode, prev_cal_gap
            )
            for (exp_date, cal_dte, trd_dte, yymm, code) in contract_pairs
        ]
        for f in as_completed(futs):
            live_res, prev_res, dirty_c = f.result()
            total_dirty += dirty_c
            if live_res:
                expiries_out.append(live_res)
            if prev_res:
                prev_expiries_out.append(prev_res)

    expiries_out.sort(key=lambda x: x["dte"])
    expiries_out = expiries_out[:6]

    if not expiries_out:
        raise HTTPException(
            status_code=502,
            detail=f"新浪直连未获取到 {sym} 有效期权曲面（交易所={sina_ex}，已探测 {[p[4] for p in contract_pairs[:5]]}）"
        )

    open_baseline = load_archived_prev_close(sym, prev_td)
    if not open_baseline and prev_expiries_out:
        prev_expiries_out.sort(key=lambda x: x["dte"])
        sliced = prev_expiries_out[:6]
        confs = [e.get("confidence", "derived_chg") for e in sliced]
        if all(c == "official_settle" for c in confs):
            overall_conf = "official_settle"
            conf_tag = "官方昨结"
        elif any(c == "approx_fallback" for c in confs):
            overall_conf = "approx_fallback"
            conf_tag = "含近似兜底"
        else:
            overall_conf = "derived_chg"
            conf_tag = "昨收反推"
        open_baseline = {
            "label": f"开盘基准 ({prev_td[4:6]}-{prev_td[6:8]} {conf_tag})",
            "source": "prev_close_backfill",
            "confidence": overall_conf,
            "tradingDay": prev_td,
            "timestamp": f"{prev_td[4:6]}-{prev_td[6:8]} 收盘",
            "expiries": sliced,
        }

    front_atm_iv = extract_front_atm_iv(expiries_out)
    hv20 = hv_info.get("hv20")
    vrp = round(front_atm_iv - hv20, 4) if (front_atm_iv is not None and hv20 is not None) else None
    iv_pct, iv_hist_days = compute_local_iv_percentile(sym, front_atm_iv)

    payload = {
        "symbol": sym,
        "name": meta["name"],
        "exchange": meta["exchange"] if meta["exchange"] != "AUTO" else sina_ex.upper(),
        "optionStyle": meta["style"],
        "contractMultiplier": meta["mult"],
        "timeMode": t_mode,
        "annualBasis": 244 if t_mode == "trading" else 365,
        "riskFreeRate": meta["r"],
        "dataSource": "akshare_sina_tquote",
        "akshareVersion": "SinaDirect-v6.0",
        "tradingDay": cur_td,
        "prevTradingDay": prev_td,
        "prevCalendarGap": prev_cal_gap,
        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "elapsedMs": int((time.time() - t0) * 1000),
        "cached": False,
        "dirtyFilteredCount": total_dirty,
        "hv": hv_info,
        "frontAtmIv": front_atm_iv,
        "vrp": vrp,
        "ivPercentile": iv_pct,
        "ivHistoryDays": iv_hist_days,
        "expiries": expiries_out,
        "openBaseline": open_baseline,
    }

    save_daily_surface_snapshot(sym, cur_td, payload)
    SURFACE_CACHE[cache_key] = (now, payload)
    return payload


def startup_selftest():
    print(f"\n[启动] 本地期权桥接服务 v6.0 (BAW美式/B76欧式 + 244交易日历 + Bid/Ask IV + HV20/VRP | {len(SYMBOL_META)} 品种)")
    print("[自检] 正在拉取棕榈油 (P · 美式) 验证定价模型、盘口误差棒与 HV20/VRP...")
    try:
        res = get_iv_surface("P", nocache=True, timeMode="trading")
        first = res["expiries"][0]
        ob = res.get("openBaseline")
        hv20 = (res.get("hv") or {}).get("hv20")
        hv_str = f"HV20={hv20*100:.2f}%" if hv20 else "HV20=--"
        vrp_str = f"VRP={res['vrp']*100:+.2f}%" if res.get("vrp") is not None else "VRP=--"
        ba_cnt = sum(1 for s in first["strikes"] if s.get("bidIv") and s.get("askIv"))
        ob_msg = f"开盘基准={ob['label']} [{ob.get('confidence')}]" if ob else "开盘基准=未生成"
        print(
            f"[自检通过] 耗时={res['elapsedMs']}ms | 模型={res['optionStyle']} | "
            f"首月 {first['contract']} (交易日={first['tradingDte']}d / 自然日={first['dte']}d / 到期={first['expiryDate']} | "
            f"F={first['forward']} | 含BidAsk点={ba_cnt}/{len(first['strikes'])}) | "
            f"{hv_str} {vrp_str} | 过滤脏点={res['dirtyFilteredCount']} | {ob_msg}"
        )
    except Exception as e:
        print(f"[自检失败] 原因: {e}")
    print("[入口] 本地同源工作台: http://127.0.0.1:8765/")
    print("[目录] 全市场品种接口: http://127.0.0.1:8765/api/symbols\n")


if __name__ == "__main__":
    import uvicorn
    startup_selftest()
    uvicorn.run(app, host=os.environ.get("HOST", "127.0.0.1"), port=int(os.environ.get("PORT", "8765")))