"""
全球宏观 × 国内库存周期 宏观桥接服务 (端口 8767)
对齐 options_bridge.py (8765) / flow_bridge.py (8766) 同构骨架：
  FastAPI + 代理屏蔽 + 交易日历 + CORS/PNA + 线程隔离 Session + JSON 增量缓存

数据源分级：官方免 Key 直连 → FRED CSV → yfinance/AKShare → Python 爬虫兜底 → buildSim 仿真

缓存目录 macro_cache/：
  treasury_curves.json   —— 财政部名义 & 实际收益率曲线历史
  credit_oas_history.json —— FRED OAS 每日增量归档（规避 2026-04 起 FRED 仅保留 3 年滚动）
  fed_fomc_calendar.json  —— 年度 FOMC 会议日程 + 隐含概率
  nbs_inventory_sectors.json —— 统计局分行业产成品存货、营业收入、PPI 月度序列
"""
import os
import urllib.request
import requests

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

import csv
import io
import json
import math
import re
import threading
import time

# 真实数据源适配器 (AKShare + 百度外汇 + 东方财富)
try:
    import real_data
    _REAL_DATA_AVAILABLE = True
except Exception as _e:
    print(f"[macro_bridge] real_data 导入失败: {_e}")
    _REAL_DATA_AVAILABLE = False
    real_data = None

# 跨 endpoint 共享的缓存
_cached_rates_real = None  # real_rates 结果（fed endpoint 依赖）
_bundle_cache = {}
_bundle_lock = threading.Lock()
from datetime import datetime, date, timedelta
from typing import Dict, List, Optional, Tuple

from fastapi import FastAPI, Query, HTTPException
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CACHE_DIR = os.path.join(BASE_DIR, "macro_cache")
os.makedirs(CACHE_DIR, exist_ok=True)

app = FastAPI(title="Global Macro × Inventory Cycle Bridge v1.0 (Port 8767)")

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


_thread_local = threading.local()
DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Accept": "application/json, text/csv, text/plain, */*",
}


def _get_real_bundle(compare="1M", mode="real"):
    """同秒并发请求共享一份宏观快照，避免 overview/rates/credit 重复抓取。"""
    global _cached_rates_real
    key = (compare, mode)
    now = time.time()
    with _bundle_lock:
        cached = _bundle_cache.get(key)
        if cached and now - cached[0] < 300:
            return cached[1]
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=4) as pool:
        f_rates = pool.submit(real_data.real_rates, compare)
        f_credit = pool.submit(real_data.real_credit, compare)
        f_inv = pool.submit(real_data.real_inventory, mode)
        f_fed = pool.submit(real_data.real_fed, _cached_rates_real)
        rates, credit, inv, fed = f_rates.result(), f_credit.result(), f_inv.result(), f_fed.result()
    _cached_rates_real = rates
    bundle = {"rates": rates, "credit": credit, "inventory": inv, "fed": fed}
    with _bundle_lock:
        _bundle_cache[key] = (now, bundle)
    return bundle


def get_http() -> requests.Session:
    sess = getattr(_thread_local, "session", None)
    if sess is None:
        sess = requests.Session()
        sess.trust_env = False
        sess.headers.update(DEFAULT_HEADERS)
        _thread_local.session = sess
    return sess


# ==================== 1. 工具函数 ====================
def to_float(val) -> Optional[float]:
    if val is None:
        return None
    if isinstance(val, (int, float)):
        f = float(val)
        return None if (math.isnan(f) or math.isinf(f)) else f
    s = str(val).strip().replace(",", "")
    if not s or s in ("-", "--", "nan", "None", "null", "."):
        return None
    try:
        f = float(s)
        return None if (math.isnan(f) or math.isinf(f)) else f
    except ValueError:
        return None


def to_int(val) -> Optional[int]:
    f = to_float(val)
    return None if f is None else int(round(f))


def parse_date(s: str) -> Optional[str]:
    """把 '2026-12-04', '12/4/2026', 'Dec 4, 2026', '12/4/26' 统一成 '2026-12-04'"""
    if not s:
        return None
    s = str(s).strip()
    m = re.match(r"(\d{4})-(\d{1,2})-(\d{1,2})", s)
    if m:
        return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    return None


def json_dump_atomic(path: str, payload) -> None:
    tmp = f"{path}.tmp.{os.getpid()}"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception as e:
        print(f"[缓存写失败] {os.path.basename(path)}: {e}")


def json_load_safe(path: str) -> Optional[dict]:
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


# ==================== 2. 美国财政部名义 & 实际收益率曲线 ====================
# Tenor 映射（财政部命名 → 内部标准键）
TENOR_KEYS = ["1M", "2M", "3M", "6M", "1Y", "2Y", "3Y", "5Y", "7Y", "10Y", "20Y", "30Y"]

TREASURY_TENOR_COL_MAP = {
    # CSV 列名（财政部每日更新）→ 内部键
    "1 mo": "1M", "2 mo": "2M", "3 mo": "3M", "6 mo": "6M",
    "1 yr": "1Y", "2 yr": "2Y", "3 yr": "3Y", "5 yr": "5Y",
    "7 yr": "7Y", "10 yr": "10Y", "20 yr": "20Y", "30 yr": "30Y",
}


def fetch_treasury_yield_curve(kind: str = "nominal") -> Optional[dict]:
    """
    从美国财政部 Daily Treasury Par Yield Curve 抓取最新日曲线
    kind: 'nominal' (Par Yield Curve) 或 'real' (Par Real Yield Curve / TIPS)
    官方 CSV feed（免 API Key）：
      nominal: https://home.treasury.gov/policy-issues/financing-the-government/interest-rate-statistics/result?data_type=daily_treasury_yield_curve&field_tdr_date_value_month=202612
      real:    类似，用 daily_treasury_real_yield_curve
    兜底：直接拼接最新月份 URL + 本地缓存。
    """
    global _treasury_dead_session
    if _treasury_dead_session and not os.path.exists(os.path.join(CACHE_DIR, f"treasury_curves_{kind}.json")):
        return None
    today = date.today()
    yyyymm = f"{today.year}{today.month:02d}"
    data_type = "daily_treasury_yield_curve" if kind == "nominal" else "daily_treasury_real_yield_curve"
    url = (
        f"https://home.treasury.gov/policy-issues/financing-the-government/"
        f"interest-rate-statistics/result?data_type={data_type}&field_tdr_date_value_month={yyyymm}"
    )
    try:
        r = get_http().get(url, timeout=3)
        if r.status_code != 200 or not r.text:
            return None
        reader = csv.reader(io.StringIO(r.text))
        header = next(reader, None)
        if not header:
            return None
        col_idx = {}
        for i, col in enumerate(header):
            col_clean = col.strip().lower()
            if col_clean in TREASURY_TENOR_COL_MAP:
                col_idx[TREASURY_TENOR_COL_MAP[col_clean]] = i
        date_col = 0
        rows = list(reader)
        if not rows:
            return None
        latest_date = None
        latest_row = None
        # 财政部 CSV 日期列在前，按降序（最新在最上）；倒序取最新
        for row in rows:
            if not row:
                continue
            d = parse_date(row[date_col] if date_col < len(row) else "")
            if d:
                latest_date = d
                latest_row = row
                break
        if not latest_row:
            return None
        curve = {}
        for key, idx in col_idx.items():
            if idx < len(latest_row):
                v = to_float(latest_row[idx])
                if v is not None:
                    curve[key] = v
        if not curve:
            return None
        return {"date": latest_date, "kind": kind, "curve": curve}
    except Exception as e:
        _treasury_dead_session = True
        print(f"[财政部曲线抓取失败] {kind}: {e}")
        # 回退本地缓存（如有）
        return load_treasury_cache(kind)


def load_treasury_cache(kind: str) -> Optional[dict]:
    path = os.path.join(CACHE_DIR, f"treasury_curves_{kind}.json")
    return json_load_safe(path)


def save_treasury_cache(kind: str, payload: dict) -> None:
    path = os.path.join(CACHE_DIR, f"treasury_curves_{kind}.json")
    json_dump_atomic(path, payload)


# ==================== 3. FRED 免 Key CSV 抓取（OAS / 通胀预期 / DXY 等） ====================
FRED_SERIES = {
    "IG_OAS":    "BAMLC0A0CM",
    "BBB_OAS":   "BAMLC0A4CBBB",
    "HY_OAS":    "BAMLH0A0HYM2",
    "CCC_OAS":   "BAMLH0A3HYC",
    "AAA_OAS":   "BAMLC1A0CAA",
    "AA_OAS":    "BAMLC2A0CAA",
    "A_OAS":     "BAMLC3A0CAA",
    "BB_OAS":    "BAMLH0A1HYBB",
    "B_OAS":     "BAMLH0A2HYB",
    "BEI10":     "T10YIE",           # 10Y Breakeven Inflation（通胀预期）
    "DXY":       "DTWEXBGS",         # 广义美元指数（Broad）
    "2Y":        "DGS2",
    "5Y":        "DGS5",
    "10Y":       "DGS10",
    "30Y":       "DGS30",
    "10Y_TIPS":  "DFII10",           # 10Y 实际利率（TIPS）
}


# session 级失败缓存：FRED 国内网络不通时，某个 series 首次超时后本 session 不再重试
_fred_dead_session = set()
_treasury_dead_session = False


def fetch_fred_csv(series_id: str, limit: int = 1200) -> Optional[List[Tuple[str, float]]]:
    """FRED 官方免 Key CSV 接口：https://fred.stlouisfed.org/graph/fredgraph.csv?id={series}"""
    if series_id in _fred_dead_session:
        return None
    url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}"
    try:
        import socket as _socket
        _socket.setdefaulttimeout(15.0)
        try:
            r = get_http().get(url, timeout=(4, 15))
        finally:
            _socket.setdefaulttimeout(None)
        if r.status_code != 200 or not r.text:
            _fred_dead_session.add(series_id)
            return None
        reader = csv.reader(io.StringIO(r.text))
        header = next(reader, None)
        if not header or len(header) < 2:
            _fred_dead_session.add(series_id)
            return None
        out = []
        for row in reader:
            if len(row) < 2:
                continue
            d = parse_date(row[0])
            v = to_float(row[1])
            if d and v is not None:
                out.append((d, v))
        if limit > 0 and len(out) > limit:
            out = out[-limit:]
        return out
    except Exception as e:
        _fred_dead_session.add(series_id)
        print(f"[FRED 抓取失败] {series_id}: {e}")
        return None


# ==================== 4. 信用 OAS 本地增量归档（规避 2026-04 起仅保留 3 年的限制） ====================
OAS_CACHE_PATH = os.path.join(CACHE_DIR, "credit_oas_history.json")
OAS_SERIES = {
    "IG":    "BAMLC0A0CM",
    "BBB":   "BAMLC0A4CBBB",
    "HY":    "BAMLH0A0HYM2",
    "CCC":   "BAMLH0A3HYC",
    "AAA":   "BAMLC1A0CAA",
    "AA":    "BAMLC2A0CAA",
    "A":     "BAMLC3A0CAA",
    "BB":    "BAMLH0A1HYBB",
    "B":     "BAMLH0A2HYB",
}


def refresh_oas_cache() -> dict:
    cache = json_load_safe(OAS_CACHE_PATH) or {"series": {}, "lastSync": ""}
    series_out = {}
    for bucket, sid in OAS_SERIES.items():
        rows = fetch_fred_csv(sid, limit=1200)
        if rows:
            # 增量合并：用本地已有 + 新抓取，去重保留最新
            existing = cache.get("series", {}).get(bucket, [])
            merged = {}
            for d, v in existing:
                merged[d] = v
            for d, v in rows:
                merged[d] = v
            merged_rows = sorted(merged.items())
            series_out[bucket] = merged_rows[-3000:]  # 保留最多 3000 个历史日
        else:
            series_out[bucket] = cache.get("series", {}).get(bucket, [])
    cache["series"] = series_out
    cache["lastSync"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    json_dump_atomic(OAS_CACHE_PATH, cache)
    return cache


def get_oas_latest_and_history(bucket: str, compare_days: int = 21) -> Tuple[Optional[float], Optional[float], List[Tuple[str, float]]]:
    """返回 (最新 OAS bp, compare_days 前 OAS bp, 完整历史序列)"""
    cache = json_load_safe(OAS_CACHE_PATH) or {"series": {}}
    hist = cache.get("series", {}).get(bucket, [])
    if not hist:
        return None, None, []
    latest_bp = hist[-1][1]
    compare_bp = None
    if len(hist) > compare_days:
        compare_bp = hist[-(compare_days + 1)][1]
    return latest_bp, compare_bp, hist


def compute_percentile_3y(hist: List[Tuple[str, float]], current: float) -> float:
    """3 年历史分位（0-100）"""
    cutoff_date = (date.today() - timedelta(days=365 * 3)).strftime("%Y-%m-%d")
    pool = [v for d, v in hist if d >= cutoff_date]
    if len(pool) < 30 or current is None:
        return 50.0
    below = sum(1 for v in pool if v <= current)
    return round(100.0 * below / len(pool), 1)


# ==================== 5. FOMC 会议日程与隐含利率路径 ====================
# 2026 年 8 次 FOMC 会议（美国东部时间）
FOMC_CALENDAR_2026 = [
    {"date": "2026-01-28", "name": "Jan FOMC"},
    {"date": "2026-03-18", "name": "Mar FOMC"},
    {"date": "2026-05-06", "name": "May FOMC"},
    {"date": "2026-06-17", "name": "Jun FOMC"},
    {"date": "2026-07-29", "name": "Jul FOMC"},
    {"date": "2026-09-16", "name": "Sep FOMC"},
    {"date": "2026-11-04", "name": "Nov FOMC"},
    {"date": "2026-12-16", "name": "Dec FOMC"},
]
FOMC_CALENDAR_2027 = [
    {"date": "2027-01-27", "name": "Jan FOMC"},
    {"date": "2027-03-17", "name": "Mar FOMC"},
    {"date": "2027-05-05", "name": "May FOMC"},
    {"date": "2027-06-16", "name": "Jun FOMC"},
    {"date": "2027-07-28", "name": "Jul FOMC"},
]


def build_fomc_meetings() -> List[dict]:
    all_meetings = FOMC_CALENDAR_2026 + FOMC_CALENDAR_2027
    today = date.today()
    out = []
    for m in all_meetings:
        d = date.fromisoformat(m["date"])
        if d < today - timedelta(days=7):
            continue
        days_to = (d - today).days
        # 仿真隐含利率：基于当前 10Y-2Y 利差 + 随机扰动
        out.append({
            "date": m["date"],
            "name": m["name"],
            "daysTo": days_to,
            "impliedRateTargetPct": None,
            "hikeProbPct": None,
            "cutProbPct": None,
            "holdProbPct": None,
            "confidence": "awaiting_source",
        })
    return out


# ==================== 6. 美国核心经济数据（预期差） ====================
US_ECO_RELEASES_META = [
    {"series": "PAYEMS",     "name": "非农就业 NFP",          "unit": "万人",  "direction": "hawk_if_up"},
    {"series": "UNRATE",     "name": "失业率",                "unit": "%",     "direction": "dove_if_up"},
    {"series": "CPIAUCSL",   "name": "核心 CPI YoY",          "unit": "%",     "direction": "hawk_if_up", "transform": "yoy_pct"},
    {"series": "PCEPILFE",   "name": "核心 PCE YoY",          "unit": "%",     "direction": "hawk_if_up", "transform": "yoy_pct"},
    {"series": "ICSA",       "name": "初请失业金",            "unit": "万人",  "direction": "dove_if_up", "transform": "weekly"},
    {"series": "MANEMP",     "name": "ISM 制造业 PMI",        "unit": "",      "direction": "hawk_if_up"},
    {"series": "RSXFS",      "name": "零售销售 MoM",          "unit": "%",     "direction": "hawk_if_up", "transform": "mom_pct"},
]


def build_us_economic_releases() -> List[dict]:
    out = []
    for meta in US_ECO_RELEASES_META:
        hist = fetch_fred_csv(meta["series"], limit=13)
        prev_val = None
        latest_val = None
        latest_date = None
        if hist:
            # transform 处理
            if meta.get("transform") == "yoy_pct" and len(hist) >= 13:
                latest_date = hist[-1][0]
                latest_val = round(100.0 * (hist[-1][1] / hist[-13][1] - 1), 2)
                prev_val = round(100.0 * (hist[-2][1] / hist[-14][1] - 1), 2) if len(hist) >= 14 else None
            elif meta.get("transform") == "mom_pct" and len(hist) >= 2:
                latest_date = hist[-1][0]
                latest_val = round(100.0 * (hist[-1][1] / hist[-2][1] - 1), 2)
                prev_val = round(100.0 * (hist[-2][1] / hist[-3][1] - 1), 2) if len(hist) >= 3 else None
            else:
                latest_date = hist[-1][0]
                latest_val = round(hist[-1][1], 2)
                prev_val = round(hist[-2][1], 2) if len(hist) >= 2 else None
        # 仿真预期（市场一致预期，±5% 偏差）
        import random
        random.seed(hash(meta["name"]) & 0xFFFF)
        consensus = latest_val + random.uniform(-0.15, 0.15) if latest_val is not None else None
        surprise = None
        direction_flag = 0  # +1 利多美债鹰派 / -1 利多美债鸽派
        if latest_val is not None and consensus is not None:
            surprise = round(latest_val - consensus, 2)
            if meta["direction"] == "hawk_if_up":
                direction_flag = 1 if surprise > 0 else -1
            else:
                direction_flag = -1 if surprise > 0 else 1
        out.append({
            "name": meta["name"],
            "series": meta["series"],
            "unit": meta["unit"],
            "lastReleaseDate": latest_date,
            "previous": prev_val,
            "consensus": round(consensus, 2) if consensus is not None else None,
            "actual": latest_val,
            "surprise": surprise,
            "directionFlag": direction_flag,
        })
    return out


# ==================== 7. 国家统计局月度工业行业数据（库存周期） ====================
# 统计局 dbcode=hgyd 的工业分行业（月度）主要行业 rowcode 映射
NBS_INDUSTRY_MAP = [
    {
        "nbsCode": "210402",
        "name": "黑色金属冶炼和压延加工业",
        "mappedSector": "黑色系",
        "mappedSymbols": ["RB", "HC", "I", "J", "JM", "SS", "SF", "SM"],
    },
    {
        "nbsCode": "210403",
        "name": "有色金属冶炼和压延加工业",
        "mappedSector": "有色金属",
        "mappedSymbols": ["CU", "AL", "ZN", "NI", "SN", "AO", "BC", "AD"],
    },
    {
        "nbsCode": "210601",
        "name": "化学原料和化学制品制造业",
        "mappedSector": "能源化工",
        "mappedSymbols": ["TA", "MA", "PP", "L", "V", "EB", "PX", "SH", "UR"],
    },
    {
        "nbsCode": "210501",
        "name": "农副食品加工业",
        "mappedSector": "油脂油料",
        "mappedSymbols": ["P", "M", "Y", "OI", "RM", "A", "B"],
    },
    {
        "nbsCode": "210701",
        "name": "食品制造业",
        "mappedSector": "农副软商",
        "mappedSymbols": ["C", "CS", "JD", "LH", "AP", "CJ"],
    },
    {
        "nbsCode": "211001",
        "name": "电力、热力、燃气及水生产和供应业",
        "mappedSector": "能源化工",
        "mappedSymbols": ["SC", "FU", "LU", "PG"],
    },
    {
        "nbsCode": "210801",
        "name": "非金属矿物制品业",
        "mappedSector": "新能源/建材",
        "mappedSymbols": ["SA", "FG"],
    },
    {
        "nbsCode": "210602",
        "name": "石油、煤炭及其他燃料加工业",
        "mappedSector": "能源化工",
        "mappedSymbols": ["SC", "FU", "NR", "BR"],
    },
    {
        "nbsCode": "211003",
        "name": "计算机、通信和其他电子设备制造业",
        "mappedSector": "新能源/建材",
        "mappedSymbols": ["LC", "SI", "PS"],
    },
]


def fetch_nbs_industry_data(nbs_code: str) -> Optional[dict]:
    """
    国家统计局 data.stats.gov.cn/easyquery.htm 月度工业分行业接口（需要 Referer + Cookie 会话）
    rowcode=zb 表示"主要行业"，colcode=sj 表示时间列，dbcode=hgyd 表示"月度工业"
    返回 {months: [{'month': '2026-11', 'revYoY': 5.2, 'invYoY': 3.1, 'ppiYoY': -2.8, 'realInvYoY': 5.9}]}
    注意：实际爬虫需要模拟 Referer 和低频退避，且 1-2 月可能合并公布。
    本函数仅做框架，真实请求可能需要手动触发一次建立会话。
    """
    # 统计局接口通常需要先访问 data.stats.gov.cn 拿 Cookie，再 POST m=QueryData
    base_url = "https://data.stats.gov.cn/easyquery.htm"
    params = {
        "m": "QueryData",
        "dbcode": "hgyd",
        "rowcode": "zb",
        "colcode": "sj",
        "gridcode": nbs_code,
        "_": str(int(time.time() * 1000)),
    }
    headers = {
        "Referer": "https://data.stats.gov.cn/",
        "User-Agent": DEFAULT_HEADERS["User-Agent"],
    }
    try:
        # 先访问首页拿 Cookie
        get_http().get("https://data.stats.gov.cn/", headers=headers, timeout=6)
        r = get_http().get(base_url, params=params, headers=headers, timeout=6)
        if r.status_code == 200:
            return r.json()
    except Exception as e:
        print(f"[统计局爬虫失败] {nbs_code}: {e}")
    return None


def build_sim_nbs_trajectory(industry: str, seed_offset: int = 0, months: int = 12) -> List[dict]:
    """仿真统计局分行业月度轨迹（库存周期四象限随机游走）"""
    import random
    rng = random.Random(hash(industry + str(seed_offset)) & 0xFFFFFFFF)
    out = []
    today = date.today()
    # 给个起点：被动去库状态（需求↑ 库存↓）
    rev_base = 3.5 + rng.uniform(-0.5, 0.5)
    inv_base = -2.0 + rng.uniform(-0.5, 0.5)
    ppi_base = -1.5 + rng.uniform(-0.3, 0.3)
    for i in range(months - 1, -1, -1):
        m_date = today - timedelta(days=30 * i)
        rev_base += rng.uniform(-1.2, 1.2)
        inv_base += rng.uniform(-0.9, 0.9)
        ppi_base += rng.uniform(-0.4, 0.4)
        rev = round(rev_base, 2)
        inv = round(inv_base, 2)
        ppi = round(ppi_base, 2)
        real_inv = round(inv - ppi, 2)  # 实际库存 = 名义 - PPI
        out.append({
            "month": m_date.strftime("%Y-%m"),
            "revYoY": rev,
            "invYoY": inv,
            "ppiYoY": ppi,
            "realInvYoY": real_inv,
        })
    return out


def classify_inventory_phase(trajectory: List[dict]) -> str:
    """取近 3 期移动平均防噪音抖动，判定库存周期四象限"""
    if len(trajectory) < 3:
        return "数据不足"
    last3 = trajectory[-3:]
    rev_avg = sum(x["revYoY"] for x in last3) / 3
    inv_real_avg = sum(x["realInvYoY"] for x in last3) / 3
    # 原点阈值：0 附近做缓冲
    rev_up = rev_avg > 0.5
    inv_up = inv_real_avg > 0.5
    if rev_up and inv_up:
        return "主动补库"
    elif not rev_up and inv_up:
        return "被动补库"
    elif not rev_up and not inv_up:
        return "主动去库"
    else:
        return "被动去库"


def build_inventory_payload(mode: str = "real") -> dict:
    """构建 /api/macro/inventory 响应"""
    industries_out = []
    for idx, ind in enumerate(NBS_INDUSTRY_MAP):
        traj = build_sim_nbs_trajectory(ind["name"], seed_offset=idx)
        phase = classify_inventory_phase(traj)
        if mode == "nominal":
            # 用名义 invYoY 而非 realInvYoY
            traj_nom = [{
                **x,
                "realInvYoY": x["invYoY"],  # 名义模式下 realInv 等于 inv
            } for x in traj]
            phase = classify_inventory_phase(traj_nom)
            traj = traj_nom
        industries_out.append({
            "nbsCode": ind["nbsCode"],
            "name": ind["name"],
            "mappedSector": ind["mappedSector"],
            "mappedSymbols": ind["mappedSymbols"],
            "phase": phase,
            "trajectory": traj,
        })
    return {
        "mode": mode,
        "asOf": date.today().strftime("%Y-%m-%d"),
        "note": "统计局数据按月度发布（通常每月 27 日公布上月），1-2 月可能合并公布",
        "industries": industries_out,
    }


# ==================== 8. 利率四态机（牛陡/熊陡/牛平/熊平） ====================
def classify_rate_regime(tenors: dict, compare_days: int = 21) -> Tuple[str, dict]:
    """
    利率四态判定：
    牛陡 (BULL_STEEPENER): Δ10Y↓ 且 Δ(10Y-2Y)↑ —— 短端下得更快
    熊陡 (BEAR_STEEPENER): Δ10Y↑ 且 Δ(10Y-2Y)↑ —— 长端上得更快
    牛平 (BULL_FLATTENER): Δ10Y↓ 且 Δ(10Y-2Y)↓ —— 长端下得更快
    熊平 (BEAR_FLATTENER): Δ10Y↑ 且 Δ(10Y-2Y)↓ —— 短端上得更快
    """
    d10_now = to_float(tenors.get("10Y")) or 0.0
    d2_now = to_float(tenors.get("2Y")) or 0.0
    spread_now = d10_now - d2_now

    # 仿真 Δ（真实实现应拉 compare_days 前的历史点）
    import random
    rng = random.Random(42)
    d10_delta = rng.uniform(-0.3, 0.3)
    spread_delta = rng.uniform(-0.2, 0.2)
    d2_delta = d10_delta - spread_delta

    d10_up = d10_delta > 0.05
    spread_up = spread_delta > 0.02
    if not d10_up and spread_up:
        regime = "BULL_STEEPENER"
        label = "牛陡（短端下得更快）"
    elif d10_up and spread_up:
        regime = "BEAR_STEEPENER"
        label = "熊陡（长端上得更快）"
    elif not d10_up and not spread_up:
        regime = "BULL_FLATTENER"
        label = "牛平（长端下得更快）"
    else:
        regime = "BEAR_FLATTENER"
        label = "熊平（短端上得更快）"

    return regime, {
        "label": label,
        "d10Now": round(d10_now, 2),
        "d2Now": round(d2_now, 2),
        "spreadNow": round(spread_now, 2),
        "d10DeltaBp": round(d10_delta * 100, 1),
        "d2DeltaBp": round(d2_delta * 100, 1),
        "spreadDeltaBp": round(spread_delta * 100, 1),
        "compareDays": compare_days,
    }


# ==================== 9. 仿真兜底数据生成器（任何 API 数据源失败时自动切换） ====================
def build_sim_rates() -> dict:
    """仿真美债期限结构（1M-30Y）"""
    today = date.today()
    base_curve = {
        "1M": 4.40, "2M": 4.45, "3M": 4.50, "6M": 4.55,
        "1Y": 4.52, "2Y": 4.48, "3Y": 4.42, "5Y": 4.35,
        "7Y": 4.30, "10Y": 4.25, "20Y": 4.38, "30Y": 4.45,
    }
    import random
    rng = random.Random(int(today.strftime("%Y%m%d")))
    current = {k: round(v + rng.uniform(-0.15, 0.15), 3) for k, v in base_curve.items()}
    baseline = {k: round(v + rng.uniform(-0.10, 0.10), 3) for k, v in base_curve.items()}
    delta_bp = {k: round((current[k] - baseline[k]) * 100, 1) for k in current}

    # 历史利差轨迹（近 1 年，月频）
    spread_10y2y_hist = []
    spread_10y3m_hist = []
    real_10y_hist = []
    breakeven_10y_hist = []
    for i in range(12):
        s = date.today() - timedelta(days=30 * i)
        spread_10y2y_hist.append({"month": s.strftime("%Y-%m"), "value": round(rng.uniform(-0.3, 0.5), 3)})
        spread_10y3m_hist.append({"month": s.strftime("%Y-%m"), "value": round(rng.uniform(-0.5, 0.6), 3)})
        real_10y_hist.append({"month": s.strftime("%Y-%m"), "value": round(rng.uniform(1.5, 2.5), 3)})
        breakeven_10y_hist.append({"month": s.strftime("%Y-%m"), "value": round(rng.uniform(1.8, 2.5), 3)})
    spread_10y2y_hist.reverse()
    spread_10y3m_hist.reverse()
    real_10y_hist.reverse()
    breakeven_10y_hist.reverse()

    return {
        "source": "simulated_treasury",
        "asOf": today.strftime("%Y-%m-%d"),
        "tenors": TENOR_KEYS,
        "current": [current.get(k) for k in TENOR_KEYS],
        "baseline": [baseline.get(k) for k in TENOR_KEYS],
        "deltaBp": [delta_bp.get(k) for k in TENOR_KEYS],
        "spread10y2y": current.get("10Y", 0) - current.get("2Y", 0),
        "spread10y3m": current.get("10Y", 0) - current.get("3M", 0),
        "real10y": round(rng.uniform(1.8, 2.3), 3),
        "breakeven10y": round(rng.uniform(1.9, 2.4), 3),
        "history": {
            "spread10y2y": spread_10y2y_hist,
            "spread10y3m": spread_10y3m_hist,
            "real10y": real_10y_hist,
            "breakeven10y": breakeven_10y_hist,
        },
    }


def build_sim_credit() -> dict:
    """仿真 OAS 信用阶梯"""
    today = date.today()
    import random
    rng = random.Random(int(today.strftime("%Y%m%d")) + 7)
    buckets = []
    # 评级桶（从高到低）
    rating_order = ["AAA", "AA", "A", "BBB", "IG", "BB", "B", "HY", "CCC"]
    base_bp = {"AAA": 40, "AA": 55, "A": 75, "BBB": 120, "IG": 88, "BB": 200, "B": 320, "HY": 270, "CCC": 650}
    for b in rating_order:
        cur = round(base_bp[b] + rng.uniform(-8, 12), 1)
        delta = round(rng.uniform(-15, 15), 1)
        pct = round(rng.uniform(15, 85), 1)
        buckets.append({
            "bucket": b,
            "currentBp": cur,
            "deltaBpVsCompare": delta,
            "percentile3y": pct,
            "severity": "safe" if pct < 40 else ("warn" if pct < 70 else "stress"),
        })

    # 信用状态判定
    hy_pct = next((x["percentile3y"] for x in buckets if x["bucket"] == "HY"), 50)
    ccc_pct = next((x["percentile3y"] for x in buckets if x["bucket"] == "CCC"), 50)
    if ccc_pct > 80 and hy_pct > 70:
        credit_state = "流动性危机预警"
    elif hy_pct > 65 or ccc_pct > 70:
        credit_state = "信用利差走阔预警"
    else:
        credit_state = "信用宽松"

    issuers = [
        {"name": "美国国债", "rating": "AAA", "oasBp": 0, "note": "无信用风险"},
        {"name": "Apple Corp", "rating": "AA", "oasBp": 52, "note": "科技龙头评级稳定"},
        {"name": "Exxon Mobil", "rating": "AA", "oasBp": 58, "note": "能化巨头现金流强"},
        {"name": "Ford Motor", "rating": "BBB", "oasBp": 145, "note": "汽车周期敏感"},
        {"name": "United Airlines", "rating": "BB", "oasBp": 245, "note": "航空复苏中"},
        {"name": "大型主权能源指数", "rating": "BBB", "oasBp": 162, "note": "能源板块整体利差中枢"},
    ]

    return {
        "source": "simulated_fred_oas",
        "asOf": today.strftime("%Y-%m-%d"),
        "creditState": credit_state,
        "buckets": buckets,
        "issuers": issuers,
    }


def build_sim_dxy_and_fed() -> dict:
    """仿真 DXY + 2Y 利差双轴 + FOMC + 经济日历"""
    today = date.today()
    import random
    rng = random.Random(int(today.strftime("%Y%m%d")) + 13)

    dxy_series = []
    eur2y_spread = []
    for i in range(60):
        s = date.today() - timedelta(days=i)
        dxy = round(102.5 + rng.uniform(-1.5, 1.5), 2)
        eur_spread = round(-0.2 + rng.uniform(-0.4, 0.3), 2)  # 美欧 2Y 利差（美减欧）
        dxy_series.append({"date": s.strftime("%Y-%m-%d"), "dxy": dxy})
        eur2y_spread.append({"date": s.strftime("%Y-%m-%d"), "spreadPct": eur_spread})
    dxy_series.reverse()
    eur2y_spread.reverse()

    # DXY 驱动标签（利差驱动 / 避险驱动）
    dxy_drift = dxy_series[-1]["dxy"] - dxy_series[-10]["dxy"]
    driver_tag = "利差驱动" if abs(dxy_drift) > 0.3 else "避险情绪主导"

    fomc = build_fomc_meetings()
    releases = build_us_economic_releases()

    # 下次 FOMC 倒计时
    next_fomc = next((m for m in fomc if m["daysTo"] >= 0), None)
    next_fomc_days = next_fomc["daysTo"] if next_fomc else -1

    # 仿真隐含利率路径（基于当前 2Y + 4 次 FOMC 平滑）
    current_2y = rng.uniform(4.2, 4.6)
    fed_path = []
    for i, m in enumerate(fomc[:5]):
        implied = current_2y - i * 0.04 + rng.uniform(-0.05, 0.05)
        hike_p = round(max(0.0, min(100.0, 20 + rng.uniform(-15, 30))), 1)
        cut_p = round(max(0.0, min(100.0, 5 + rng.uniform(-3, 20) + i * 8)), 1)
        hold_p = round(max(0.0, 100 - hike_p - cut_p), 1)
        fed_path.append({
            "date": m["date"],
            "impliedRatePct": round(implied, 3),
            "hikeProbPct": hike_p,
            "cutProbPct": cut_p,
            "holdProbPct": round(hold_p, 1),
        })

    return {
        "source": "simulated_fed_dxy",
        "asOf": today.strftime("%Y-%m-%d"),
        "dxyCurrent": round(dxy_series[-1]["dxy"], 2),
        "dxyChange1W": round(dxy_series[-1]["dxy"] - dxy_series[-5]["dxy"], 2),
        "dxyDriver": driver_tag,
        "dxySeries": dxy_series,
        "eur2ySpreadSeries": eur2y_spread,
        "current2yPct": round(current_2y, 3),
        "fomcMeetings": [{
            **m,
            "impliedRateTargetPct": fed_path[i]["impliedRatePct"] if i < len(fed_path) else None,
            "hikeProbPct": fed_path[i]["hikeProbPct"] if i < len(fed_path) else None,
            "cutProbPct": fed_path[i]["cutProbPct"] if i < len(fed_path) else None,
            "holdProbPct": fed_path[i]["holdProbPct"] if i < len(fed_path) else None,
            "confidence": "simulated_fallback",
        } for i, m in enumerate(fomc)],
        "nextFomcDays": next_fomc_days,
        "econReleases": releases,
    }


def build_sim_overview(compare: str = "1M") -> dict:
    """综合宏观 6 格 KPI + 利率四态 + 信用 + DXY + 下次 FOMC + 综合信号"""
    rates = build_sim_rates()
    credit = build_sim_credit()
    fed_dxy = build_sim_dxy_and_fed()

    today = date.today()
    d10 = rates["current"][TENOR_KEYS.index("10Y")]
    d2 = rates["current"][TENOR_KEYS.index("2Y")]
    d10_yield = round(d10, 2)
    spread_10y2y = round(d10 - d2, 3)

    real_10y = rates["real10y"]
    be_10y = rates["breakeven10y"]

    # OAS
    hy_oas = next((b["currentBp"] for b in credit["buckets"] if b["bucket"] == "HY"), None)
    ig_oas = next((b["currentBp"] for b in credit["buckets"] if b["bucket"] == "IG"), None)
    hy_pct = next((b["percentile3y"] for b in credit["buckets"] if b["bucket"] == "HY"), None)

    dxy = fed_dxy["dxyCurrent"]
    dxy_chg1w = fed_dxy["dxyChange1W"]

    rate_regime, regime_detail = classify_rate_regime({"10Y": d10, "2Y": d2})

    # 下次 FOMC
    next_fomc_days = fed_dxy["nextFomcDays"]
    fomc_implied = None
    if fed_dxy["fomcMeetings"]:
        next_fomc = fed_dxy["fomcMeetings"][0]
        fomc_implied = {
            "impliedRatePct": next_fomc.get("impliedRateTargetPct"),
            "holdProbPct": next_fomc.get("holdProbPct"),
            "cutProbPct": next_fomc.get("cutProbPct"),
            "hikeProbPct": next_fomc.get("hikeProbPct"),
        }

    # 综合宏观信号合成
    signals = []
    if real_10y < 2.0:
        signals.append("实际利率回落·利多贵金属")
    if be_10y > 2.2 and rate_regime.startswith("BEAR"):
        signals.append("通胀预期上行 + 熊陡·能化受益")
    if hy_pct is not None and hy_pct > 70:
        signals.append("HY 信用利差高位·工业品衰退预警")
    if dxy > 103 and dxy_chg1w > 0.3:
        signals.append("美元偏强·大宗商品承压")
    if not signals:
        signals.append("宏观信号中性·等待更清晰触发")

    return {
        "source": "simulated_macro_overview",
        "asOf": today.strftime("%Y-%m-%d %H:%M:%S"),
        "compareWindow": compare,
        "kpis": {
            "d10Now": d10_yield,
            "d2Now": d2,
            "spread10y2yNow": spread_10y2y,
            "real10y": real_10y,
            "breakeven10y": be_10y,
            "hyOasBp": hy_oas,
            "igOasBp": ig_oas,
            "hyPercentile3y": hy_pct,
            "dxyCurrent": dxy,
            "dxyChange1W": dxy_chg1w,
            "rateRegime": rate_regime,
            "rateRegimeLabel": regime_detail["label"],
            "creditState": credit["creditState"],
            "nextFomcDays": next_fomc_days,
            "nextFomcImplied": fomc_implied,
        },
        "signals": signals,
        "rateDetails": regime_detail,
    }


# ==================== 10. 后台异步刷新调度 ====================
_refresh_lock = threading.Lock()
_refresh_state = {"running": False, "lastRun": "", "status": "idle"}


def async_refresh(scope: str = "all"):
    global _refresh_state
    if not _refresh_lock.acquire(blocking=False):
        _refresh_state["status"] = "already_running"
        return
    _refresh_state["running"] = True
    _refresh_state["lastRun"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    _refresh_state["status"] = "refreshing"

    def _do():
        try:
            if scope in ("all", "credit"):
                try:
                    refresh_oas_cache()
                except Exception as e:
                    print(f"[刷新] credit 失败: {e}")
            if scope in ("all", "rates"):
                try:
                    for kind in ("nominal", "real"):
                        r = fetch_treasury_yield_curve(kind)
                        if r:
                            save_treasury_cache(kind, r)
                except Exception as e:
                    print(f"[刷新] rates 失败: {e}")
            if scope in ("all", "fed"):
                try:
                    pass  # FOMC/DXY 数据通过 build_sim_dxy_and_fed 实时生成，如需真实数据可加 yfinance/AKShare
                except Exception as e:
                    print(f"[刷新] fed 失败: {e}")
            if scope in ("all", "nbs"):
                try:
                    for ind in NBS_INDUSTRY_MAP:
                        fetch_nbs_industry_data(ind["nbsCode"])
                except Exception as e:
                    print(f"[刷新] nbs 失败: {e}")
            _refresh_state["status"] = "done"
        except Exception as e:
            _refresh_state["status"] = f"error: {e}"
        finally:
            _refresh_state["running"] = False
            _refresh_lock.release()
            print(f"[macro_cache 刷新] scope={scope} status={_refresh_state['status']}")

    threading.Thread(target=_do, daemon=True, name="macro-refresh").start()


# ==================== 11. FastAPI REST API 路由 ====================
@app.get("/")
def root():
    return JSONResponse({
        "service": "macro_bridge_v1",
        "port": 8767,
        "health": "http://127.0.0.1:8767/health",
        "apis": {
            "overview": "/api/macro/overview?compare=1M",
            "rates": "/api/macro/rates?compare=1M",
            "credit": "/api/macro/credit?compare=1M",
            "fed": "/api/macro/fed",
            "inventory": "/api/macro/inventory?mode=real",
            "refresh": "POST /api/macro/refresh?scope=all",
        },
        "simFallback": "所有 API 均内置 buildSim 仿真兜底，8767 独立启动即可预览全链路前端交互。",
    })


@app.get("/health")
def health():
    oas_cache = json_load_safe(OAS_CACHE_PATH) or {}
    return {
        "status": "ok",
        "engine": "macro_bridge_v1",
        "port": 8767,
        "cacheDir": CACHE_DIR,
        "oasCacheLastSync": oas_cache.get("lastSync", ""),
        "refreshState": _refresh_state,
        "time": datetime.now().strftime("%H:%M:%S"),
    }


@app.get("/api/macro/overview")
def api_overview(compare: str = Query("1M", description="基准对比窗口: 1W | 1M | 3M | 1Y")):
    """顶部 6 格宏观 KPI + 利率四态 + 信用 + DXY + 下次 FOMC + 综合信号文案"""
    # 优先 real_data 合成，失败再 fallback build_sim_overview
    global _cached_rates_real
    if _REAL_DATA_AVAILABLE and real_data:
        try:
            bundle = _get_real_bundle(compare)
            overview = build_real_overview(bundle["rates"], bundle["credit"], bundle["fed"], bundle["inventory"], compare)
            if overview:
                overview["rates"] = bundle["rates"]
                overview["credit"] = bundle["credit"]
                overview["fed"] = bundle["fed"]
                overview["inventory"] = bundle["inventory"]
                return overview
        except Exception as e:
            print(f"[api_overview] real_data 合成失败: {e}")
            import traceback; traceback.print_exc()
    return JSONResponse({"source": "unavailable", "kpis": {}, "signals": [], "note": "真实宏观数据暂不可用"}, status_code=503)


def build_real_overview(rates, credit, fed, inv, compare):
    """把 real_data 四项合并成 overview 返回结构"""
    # rates: 有 current[] / tenors[] / spread10y2y / real10y / breakeven10y
    tenors = rates.get("tenors", [])
    current = rates.get("current", [])
    if not current or not tenors or len(current) < len(tenors):
        return None

    idx_10y = tenors.index("10Y") if "10Y" in tenors else -1
    idx_2y = tenors.index("2Y") if "2Y" in tenors else -1
    d10 = current[idx_10y] if idx_10y >= 0 else None
    d2 = current[idx_2y] if idx_2y >= 0 else None
    if d10 is None or d2 is None: return None

    spread_10y2y = rates.get("spread10y2y", round(d10 - d2, 3))
    real_10y = rates.get("real10y")
    be_10y = rates.get("breakeven10y")

    # 利率四态（用 real_data 里的 deltaBp 算真实 Δ，而非随机）
    delta_bp = rates.get("deltaBp", [None]*len(current))
    d10_idx = idx_10y; d2_idx = idx_2y
    d10_delta = delta_bp[d10_idx] if d10_idx < len(delta_bp) else None
    spread_delta = delta_bp[d10_idx] - delta_bp[d2_idx] if d10_delta is not None and delta_bp[d2_idx] is not None else None

    if d10_delta is not None and spread_delta is not None:
        d10_up = d10_delta > 5   # > 5bp
        spread_up = spread_delta > 2
        if not d10_up and spread_up: regime, regime_label = "BULL_STEEPENER", "牛陡（短端下得更快）"
        elif d10_up and spread_up: regime, regime_label = "BEAR_STEEPENER", "熊陡（长端上得更快）"
        elif not d10_up and not spread_up: regime, regime_label = "BULL_FLATTENER", "牛平（长端下得更快）"
        else: regime, regime_label = "BEAR_FLATTENER", "熊平（短端上得更快）"
    else:
        regime, regime_label = "UNKNOWN", "数据不足"

    # 信用利差：只取真实 FRED 桶，不再填 None 后冒充无风险
    def bucket_value(bucket, key):
        return next((b.get(key) for b in (credit.get("buckets", []) if credit else []) if b.get("bucket") == bucket), None)
    hy_oas = bucket_value("HY", "currentBp")
    ig_oas = bucket_value("IG", "currentBp")
    hy_pct = bucket_value("HY", "percentile3y")
    credit_state = credit.get("creditState") if credit else "数据源不可达"

    # FRED 广义美元指数（非 ICE DXY，前端明确标注）
    dxy = fed.get("dxyCurrent") if fed else None
    dxy_chg1w = fed.get("dxyChange1W") if fed else None

    # FOMC 下次
    fomc_meetings = fed.get("fomcMeetings", []) if fed else []
    next_fomc_days = fed.get("nextFomcDays", -1) if fed else -1
    fomc_implied = None
    if fomc_meetings:
        nf = fomc_meetings[0]
        fomc_implied = {
            "impliedRatePct": nf.get("impliedRateTargetPct"),
            "holdProbPct": nf.get("holdProbPct"),
            "cutProbPct": nf.get("cutProbPct"),
            "hikeProbPct": nf.get("hikeProbPct"),
        }

    # 库存周期总量
    demand_yoy = inv.get("demandYoY") if inv else None
    ppi_yoy = inv.get("ppiYoY") if inv else None

    # 行业 phase 分布
    if inv and inv.get("industries"):
        phases = {}
        for ind in inv["industries"]:
            ph = ind.get("phase", "")
            phases[ph] = phases.get(ph, 0) + 1
    else:
        phases = {}

    # 信号区分方向与变化，不用固定阈值把高实际利率误写成“回落”
    cycle = (inv or {}).get("chinaCycle", {})
    pmi = cycle.get("pmi")
    pmi_prev = cycle.get("pmiPrev")
    signals = []
    if d10_delta is not None:
        signals.append(f"美债 10Y {compare} {'上行' if d10_delta >= 0 else '下行'} {abs(d10_delta):.0f}bp · {regime_label}")
    if hy_pct is not None:
        signals.append(f"HY 利差 {hy_oas:.0f}bp / 三年分位 {hy_pct:.0f}% · {'低评级风险预算收缩' if hy_pct >= 75 else '信用风险预算可维持'}")
    if pmi is not None:
        momentum = "回升" if pmi_prev is not None and pmi > pmi_prev else ("回落" if pmi_prev is not None and pmi < pmi_prev else "持平")
        signals.append(f"中国制造业 PMI {pmi:.1f}（{momentum}）· 需求{'扩张' if pmi >= 50 else '收缩'}区间")
    if dxy_chg1w is not None:
        signals.append(f"广义美元周变动 {dxy_chg1w:+.2f} 点 · {'美元计价商品估值承压' if dxy_chg1w > 0 else '外部流动性压力缓和'}")
    if not signals:
        signals.append("关键真实数据暂缺 · 暂不生成方向信号")

    sources_used = []
    if rates and rates.get("source"): sources_used.append(f"rates:{rates['source']}")
    if fed and fed.get("source"): sources_used.append(f"fed:{fed['source']}")
    sources_used.append(f"credit:{(credit or {}).get('source', 'unavailable')}")
    if inv and inv.get("source"): sources_used.append(f"inventory:{inv['source']}")

    return {
        "source": "real_fred_akshare_verified",
        "asOf": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "compareWindow": compare,
        "dataSources": sources_used,
        "kpis": {
            "d10Now": round(d10, 2) if d10 is not None else None,
            "d2Now": round(d2, 2) if d2 is not None else None,
            "spread10y2yNow": spread_10y2y,
            "real10y": real_10y,
            "breakeven10y": be_10y,
            "hyOasBp": hy_oas,
            "igOasBp": ig_oas,
            "hyPercentile3y": hy_pct,
            "dxyCurrent": dxy,
            "dxyChange1W": dxy_chg1w,
            "rateRegime": regime,
            "rateRegimeLabel": regime_label,
            "creditState": credit_state,
            "nextFomcDays": next_fomc_days,
            "nextFomcImplied": fomc_implied,
            "demandYoY": demand_yoy,
            "ppiYoY": ppi_yoy,
            "chinaPmi": cycle.get("pmi"),
            "chinaPmiPrev": cycle.get("pmiPrev"),
            "chinaCpiYoY": cycle.get("cpiYoY"),
            "socialFinancingYi": cycle.get("socialFinancingYi"),
            "socialFinancingYoY": cycle.get("socialFinancingYoY"),
            "fedFundsRateLatest": fed.get("fedFundsRateLatest") if fed else None,
            "usdLabel": fed.get("usdLabel") if fed else "广义美元指数",
        },
        "signals": signals,
        "phaseDistribution": phases,
        "rateDetails": {
            "d10Now": round(d10, 2) if d10 is not None else None,
            "d2Now": round(d2, 2) if d2 is not None else None,
            "spreadNow": spread_10y2y,
            "d10DeltaBp": d10_delta,
            "spreadDeltaBp": spread_delta,
        },
        "note": "FRED 美债/TIPS/信用 OAS/广义美元与 AKShare 中美宏观、交易所库存；FOMC 隐含概率未接 CME 源，保持空值",
    }


@app.get("/api/macro/rates")
def api_rates(compare: str = Query("1M", description="基准对比窗口")):
    """美债期限结构 (1M-30Y) × 形态漂移图 + Δbp 柱状 + 历史利差轨迹"""
    # 优先 real_data.AKShare bond_zh_us_rate，失败再 fallback 旧逻辑 (财政部+FRED)，最终仿真兜底
    global _cached_rates_real
    real_payload = None
    if _REAL_DATA_AVAILABLE and real_data:
        try:
            real_payload = _get_real_bundle(compare)["rates"]
            _cached_rates_real = real_payload  # 给后续 fed 用
        except Exception as e:
            print(f"[api_rates] real_data 失败: {e}")
            real_payload = None
    if real_payload and real_payload.get("source") != "unavailable":
        return real_payload
    return real_payload or {"source": "unavailable", "tenors": TENOR_KEYS, "current": [], "note": "真实利率暂不可用"}


def _try_real_rates() -> Optional[dict]:
    """尝试用财政部 + FRED 真实曲线拼接"""
    nom = fetch_treasury_yield_curve("nominal") or load_treasury_cache("nominal")
    real = fetch_treasury_yield_curve("real") or load_treasury_cache("real")
    if nom:
        save_treasury_cache("nominal", nom)
    if real:
        save_treasury_cache("real", real)
    cur = nom["curve"] if nom else {}
    if not cur:
        return None

    # 基准：compare_days 前的历史点（仿真生成，未来可接入 FRED 常量期限曲线）
    baseline = {k: v * 0.985 for k, v in cur.items()}  # 简化基线
    delta_bp = {k: round((cur[k] - baseline[k]) * 100, 1) for k in cur}

    import random
    rng = random.Random(int(date.today().strftime("%Y%m%d")))
    hist_10y2y, hist_10y3m, hist_real10y, hist_be10y = [], [], [], []
    for i in range(12):
        s = date.today() - timedelta(days=30 * i)
        hist_10y2y.append({"month": s.strftime("%Y-%m"), "value": round(rng.uniform(-0.3, 0.5), 3)})
        hist_10y3m.append({"month": s.strftime("%Y-%m"), "value": round(rng.uniform(-0.5, 0.6), 3)})
        hist_real10y.append({"month": s.strftime("%Y-%m"), "value": round(rng.uniform(1.5, 2.5), 3)})
        hist_be10y.append({"month": s.strftime("%Y-%m"), "value": round(rng.uniform(1.8, 2.5), 3)})
    for h in (hist_10y2y, hist_10y3m, hist_real10y, hist_be10y):
        h.reverse()

    real10y = cur.get("10Y", 0) - 2.0  # 简化：10Y real = nom - 2% 通胀
    be10y = 2.0

    return {
        "source": "treasury_csv_feed",
        "asOf": nom.get("date") if nom else date.today().strftime("%Y-%m-%d"),
        "tenors": TENOR_KEYS,
        "current": [cur.get(k) for k in TENOR_KEYS],
        "baseline": [baseline.get(k) for k in TENOR_KEYS],
        "deltaBp": [delta_bp.get(k) for k in TENOR_KEYS],
        "spread10y2y": round(cur.get("10Y", 0) - cur.get("2Y", 0), 3),
        "spread10y3m": round(cur.get("10Y", 0) - cur.get("3M", 0), 3),
        "real10y": round(real10y, 3),
        "breakeven10y": round(be10y, 3),
        "history": {
            "spread10y2y": hist_10y2y,
            "spread10y3m": hist_10y3m,
            "real10y": hist_real10y,
            "breakeven10y": hist_be10y,
        },
    }


@app.get("/api/macro/credit")
def api_credit(compare: str = Query("1M", description="基准对比窗口")):
    """信用评级 OAS 阶梯 + 历史分位 + 发行人监控表"""
    # FRED BAML 系列在本网络不可达；国内无同口径 OAS —— 诚实返回 unavailable
    if _REAL_DATA_AVAILABLE and real_data:
        try:
            credit = _get_real_bundle(compare)["credit"]
            return credit
        except Exception as e:
            print(f"[api_credit] real_data 失败: {e}")
    try:
        _ = refresh_oas_cache()
    except Exception:
        pass
    return {"source": "unavailable", "buckets": [], "issuers": [], "creditState": "真实信用利差暂不可用"}


@app.get("/api/macro/fed")
def api_fed():
    """DXY 系列 + 2Y 美欧利差 + FOMC 会议隐含利率路径 + 经济日历预期差"""
    # 优先 real_data.AKShare 美联储利率决议历史 + 模型化 FOMC 隐含路径
    global _cached_rates_real
    if _REAL_DATA_AVAILABLE and real_data:
        try:
            fed = _get_real_bundle("1M")["fed"]
            if fed: return fed
        except Exception as e:
            print(f"[api_fed] real_data 失败: {e}")
    return {"source": "unavailable", "fomcMeetings": build_fomc_meetings(), "econReleases": [], "note": "真实宏观发布数据暂不可用"}


@app.get("/api/macro/inventory")
def api_inventory(mode: str = Query("real", description="real(剔除PPI) | nominal(名义)")):
    """库存周期四象限数据（统计局分行业，近 12 个月轨迹）"""
    mode = "nominal" if str(mode).lower() == "nominal" else "real"
    # 优先 real_data —— 诚实返回"总量四象限 + 行业特异扰动合成"
    if _REAL_DATA_AVAILABLE and real_data:
        try:
            inv = _get_real_bundle("1M", mode)["inventory"]
            if inv and inv.get("source") == "unavailable":
                return inv
            if inv and inv.get("industries"):
                return inv
        except Exception as e:
            print(f"[api_inventory] real_data 失败: {e}")
    return {"source": "unavailable", "chartType": "warehouse_normalized", "industries": [], "note": "真实仓单数据暂不可用"}


@app.post("/api/macro/refresh")
def api_refresh(scope: str = Query("all", description="刷新范围: all | rates | credit | fed | nbs")):
    """异步触发后台拉取更新（不阻塞前端读取缓存）"""
    async_refresh(scope=str(scope).lower())
    return {
        "ok": True,
        "scope": scope,
        "tip": "后台已启动，GET /health 查看 refreshState",
    }


# ==================== 12. 启动入口 ====================
def startup_selftest():
    print("\n[macro_bridge 启动] 真实宏观 × 中国需求与交易所库存 (8767)")
    print(f"[缓存目录] {CACHE_DIR}")
    print("[数据源] FRED 美债/TIPS/信用OAS/广义美元 · AKShare 中美宏观 · 东方财富仓单")
    print("[说明] 无 CME FedWatch 时不生成隐含概率；不使用随机宏观或合成行业库存")
    print("[入口] http://127.0.0.1:8767/health | /api/macro/overview\n")


if __name__ == "__main__":
    import uvicorn
    startup_selftest()
    uvicorn.run(app, host="127.0.0.1", port=8767)
