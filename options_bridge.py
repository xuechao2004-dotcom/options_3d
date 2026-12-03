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
import math
import time
import calendar
from datetime import datetime, date
from typing import Dict, List, Optional, Tuple
from concurrent.futures import ThreadPoolExecutor, as_completed

import numpy as np
from scipy.stats import norm
from scipy.optimize import brentq
from fastapi import FastAPI, Query, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware

app = FastAPI(title="Commodity Options 3D IV Surface Bridge v4 (Full Market)")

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


http = requests.Session()
http.trust_env = False
http.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Referer": "https://stock.finance.sina.com.cn/",
    "Accept": "application/json, text/plain, */*",
})

# 全市场 63 个商品期权品种映射（覆盖 DCE / CZCE / SHFE / INE / GFEX）
RAW_SYMBOLS = [
    # 大商所 DCE (20)
    ("P",  "棕榈油",   "DCE",  ["dce"]),
    ("M",  "豆粕",     "DCE",  ["dce"]),
    ("Y",  "豆油",     "DCE",  ["dce"]),
    ("C",  "玉米",     "DCE",  ["dce"]),
    ("I",  "铁矿石",   "DCE",  ["dce"]),
    ("L",  "塑料",     "DCE",  ["dce"]),
    ("V",  "PVC",      "DCE",  ["dce"]),
    ("PP", "聚丙烯",   "DCE",  ["dce"]),
    ("PG", "液化气",   "DCE",  ["dce"]),
    ("EB", "苯乙烯",   "DCE",  ["dce"]),
    ("EG", "乙二醇",   "DCE",  ["dce"]),
    ("A",  "豆一",     "DCE",  ["dce"]),
    ("B",  "豆二",     "DCE",  ["dce"]),
    ("JD", "鸡蛋",     "DCE",  ["dce"]),
    ("LH", "生猪",     "DCE",  ["dce"]),
    ("JM", "焦煤",     "DCE",  ["dce"]),
    ("J",  "焦炭",     "DCE",  ["dce"]),
    ("CS", "玉米淀粉", "DCE",  ["dce"]),
    ("LG", "原木",     "DCE",  ["dce"]),
    ("BZ", "纯苯",     "DCE",  ["dce"]),
    # 郑商所 CZCE (18)
    ("SR", "白糖",     "CZCE", ["czce"]),
    ("CF", "棉花",     "CZCE", ["czce"]),
    ("TA", "PTA",      "CZCE", ["czce"]),
    ("MA", "甲醇",     "CZCE", ["czce"]),
    ("RM", "菜粕",     "CZCE", ["czce"]),
    ("OI", "菜油",     "CZCE", ["czce"]),
    ("PF", "短纤",     "CZCE", ["czce"]),
    ("PK", "花生",     "CZCE", ["czce"]),
    ("PX", "对二甲苯", "CZCE", ["czce"]),
    ("SH", "烧碱",     "CZCE", ["czce"]),
    ("SA", "纯碱",     "CZCE", ["czce"]),
    ("FG", "玻璃",     "CZCE", ["czce"]),
    ("UR", "尿素",     "CZCE", ["czce"]),
    ("AP", "苹果",     "CZCE", ["czce"]),
    ("SM", "锰硅",     "CZCE", ["czce"]),
    ("SF", "硅铁",     "CZCE", ["czce"]),
    ("PR", "瓶片",     "CZCE", ["czce"]),
    ("CJ", "红枣",     "CZCE", ["czce"]),
    # 上期所 SHFE (18)
    ("CU", "沪铜",     "SHFE", ["shfe"]),
    ("AL", "沪铝",     "SHFE", ["shfe"]),
    ("ZN", "沪锌",     "SHFE", ["shfe"]),
    ("AU", "沪金",     "SHFE", ["shfe"]),
    ("AG", "沪银",     "SHFE", ["shfe"]),
    ("RU", "天然橡胶", "SHFE", ["shfe"]),
    ("RB", "螺纹钢",   "SHFE", ["shfe"]),
    ("BU", "沥青",     "SHFE", ["shfe"]),
    ("PB", "沪铅",     "SHFE", ["shfe"]),
    ("NI", "沪镍",     "SHFE", ["shfe"]),
    ("SN", "沪锡",     "SHFE", ["shfe"]),
    ("AO", "氧化铝",   "SHFE", ["shfe"]),
    ("BR", "合成橡胶", "SHFE", ["shfe"]),
    ("FU", "燃料油",   "SHFE", ["shfe"]),
    ("HC", "热轧卷板", "SHFE", ["shfe"]),
    ("SP", "纸浆",     "SHFE", ["shfe"]),
    ("SS", "不锈钢",   "SHFE", ["shfe"]),
    ("AD", "铸造铝合金", "SHFE", ["shfe"]),
    # 能源中心 INE (4)
    ("SC", "原油",     "INE",  ["ine", "shfe"]),
    ("BC", "国际铜",   "INE",  ["ine", "shfe"]),
    ("NR", "20号胶",   "INE",  ["ine", "shfe"]),
    ("LU", "低硫燃油", "INE",  ["ine", "shfe"]),
    # 广期所 GFEX (3)
    ("SI", "工业硅",   "GFEX", ["gfex"]),
    ("LC", "碳酸锂",   "GFEX", ["gfex"]),
    ("PS", "多晶硅",   "GFEX", ["gfex"]),
]

SYMBOL_META: Dict[str, dict] = {
    sym: {
        "name": name,
        "exchange": ex,
        "sina_product": f"{sym.lower()}_o",
        "sina_ex": sina_ex,
        "r": 0.018,
    }
    for sym, name, ex, sina_ex in RAW_SYMBOLS
}

SURFACE_CACHE: Dict[str, Tuple[float, dict]] = {}
CACHE_TTL = 20.0


def resolve_symbol_meta(sym: str) -> dict:
    """已知 63 品种直接查表；未收录的新上市品种自动按新浪规则跨交易所探测"""
    if sym in SYMBOL_META:
        return SYMBOL_META[sym]
    return {
        "name": sym,
        "exchange": "AUTO",
        "sina_product": f"{sym.lower()}_o",
        "sina_ex": ["dce", "czce", "shfe", "ine", "gfex"],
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


def estimate_dte(yymm: str, exchange: str) -> int:
    yr = 2000 + int(yymm[:2])
    mo = int(yymm[2:4])
    exp_mo = mo - 1 if mo > 1 else 12
    exp_yr = yr if mo > 1 else yr - 1
    last_day = calendar.monthrange(exp_yr, exp_mo)[1]
    if exchange == "CZCE":
        exp_day = 5
    elif exchange in ("DCE", "GFEX"):
        exp_day = 7
    elif exchange == "INE":
        exp_day = min(13, last_day)
    elif exchange == "SHFE":
        exp_day = max(20, last_day - 6)
    else:
        exp_day = 7
    return (date(exp_yr, exp_mo, exp_day) - date.today()).days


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


def implied_vol_b76(price: float, F: float, K: float, T: float, r: float, cp: str) -> Optional[float]:
    if price <= 0 or F <= 0 or K <= 0 or T <= 1e-5:
        return None
    df = math.exp(-r * T)
    intrinsic = max(0.0, (F - K) if cp == "C" else (K - F)) * df
    if price <= intrinsic + 1e-6:
        return None
    try:
        iv = brentq(
            lambda s: black76_price(F, K, T, r, s, cp) - price,
            1e-4, 3.0, xtol=1e-5, maxiter=100
        )
        return round(float(iv), 6)
    except Exception:
        return None


def select_option_price(bid: Optional[float], ask: Optional[float], last: Optional[float]) -> Optional[float]:
    if bid and ask and bid > 0 and ask >= bid:
        mid = 0.5 * (bid + ask)
        if mid > 0 and (ask - bid) / mid <= 0.35:
            return mid
    if last and last > 0:
        return last
    if bid and ask and bid > 0 and ask > 0:
        return 0.5 * (bid + ask)
    return None


def infer_forward_put_call_parity(rows: List[dict], T: float, r: float) -> Optional[float]:
    candidates = []
    for x in rows:
        c_px, p_px, K = x.get("callPx"), x.get("putPx"), x.get("strike")
        if c_px and p_px and c_px > 0 and p_px > 0 and K and K > 0:
            diff = abs(c_px - p_px)
            f_syn = K + (c_px - p_px) * math.exp(r * T)
            if f_syn > 0:
                candidates.append((diff, f_syn))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0])
    return round(float(np.median([f for _, f in candidates[:3]])), 2)


def generate_candidate_yymms(months_ahead: int = 13) -> List[str]:
    today = date.today()
    out = []
    for offset in range(0, months_ahead + 1):
        total_m = today.year * 12 + (today.month - 1) + offset
        yr = total_m // 12
        mo = total_m % 12 + 1
        out.append(f"{yr % 100:02d}{mo:02d}")
    return out


def fetch_futures_map_sina(symbol: str, yymms: List[str]) -> Dict[str, float]:
    sym_u = symbol.upper()
    query_codes = []
    for yymm in yymms:
        query_codes.append(f"nf_{sym_u}{yymm}")
        query_codes.append(f"nf_{sym_u}{yymm[1:]}")

    url = f"https://hq.sinajs.cn/list={','.join(dict.fromkeys(query_codes))}"
    try:
        resp = http.get(url, headers={"Referer": "https://finance.sina.com.cn"}, timeout=6)
        resp.encoding = "gbk"
        text = resp.text
    except Exception:
        return {}

    fut_map: Dict[str, float] = {}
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
    return fut_map


def discover_sina_contracts(symbol: str, meta: dict) -> Tuple[str, List[Tuple[int, str, str]]]:
    sym_l = symbol.lower()
    product = meta["sina_product"]
    chosen_ex = meta["sina_ex"][0]
    found_codes: List[str] = []

    for ex in meta["sina_ex"]:
        try:
            page_url = f"https://stock.finance.sina.com.cn/futures/view/optionsCffexDP.php/{product}/{ex}"
            r = http.get(page_url, timeout=6)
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

    pairs: List[Tuple[int, str, str]] = []
    seen_yymm = set()
    for code in found_codes:
        m = re.search(r"(\d{3,4})$", code)
        if not m:
            continue
        yymm = normalize_yymm(m.group(1))
        if yymm in seen_yymm:
            continue
        dte = estimate_dte(yymm, meta["exchange"])
        if dte >= 3:
            seen_yymm.add(yymm)
            pairs.append((dte, yymm, code))

    pairs.sort(key=lambda x: x[0])
    return chosen_ex, pairs[:10]


def parse_strike_from_code(code: str) -> Optional[float]:
    m = re.search(r"[CP]-?(\d+(?:\.\d+)?)$", str(code).strip().upper())
    return float(m.group(1)) if m else None


def fetch_one_tquote_sina(
    symbol: str, meta: dict, sina_ex: str, dte: int, yymm: str, pinzhong: str, fut_map: Dict[str, float]
) -> Optional[dict]:
    url = "https://stock.finance.sina.com.cn/futures/api/openapi.php/OptionService.getOptionData"
    params = {
        "type": "futures",
        "product": meta["sina_product"],
        "exchange": sina_ex,
        "pinzhong": pinzhong,
    }
    try:
        r = http.get(url, params=params, timeout=6)
        payload = r.json()
    except Exception:
        return None

    data = (payload.get("result") or {}).get("data")
    if not isinstance(data, dict):
        return None

    up_rows = data.get("up") or []
    down_rows = data.get("down") or []
    if not up_rows and not down_rows:
        return None

    by_strike: Dict[float, dict] = {}
    for row in up_rows:
        if not isinstance(row, list) or len(row) < 7:
            continue
        K = parse_strike_from_code(row[-1])
        if K is None and len(row) >= 9:
            K = to_float(row[7])
        if not K or K <= 0:
            continue
        slot = by_strike.setdefault(K, {"strike": K, "callPx": None, "putPx": None, "callOI": 0, "putOI": 0, "vol": 0})
        slot["callPx"] = select_option_price(to_float(row[1]), to_float(row[3]), to_float(row[2]))
        slot["callOI"] = to_int(row[5])
        slot["vol"] += to_int(row[0]) + to_int(row[4])

    for row in down_rows:
        if not isinstance(row, list) or len(row) < 7:
            continue
        K = parse_strike_from_code(row[-1])
        if not K or K <= 0:
            continue
        slot = by_strike.setdefault(K, {"strike": K, "callPx": None, "putPx": None, "callOI": 0, "putOI": 0, "vol": 0})
        slot["putPx"] = select_option_price(to_float(row[1]), to_float(row[3]), to_float(row[2]))
        slot["putOI"] = to_int(row[5])
        slot["vol"] += to_int(row[0]) + to_int(row[4])

    if not by_strike:
        return None

    T = dte / 365.0
    rows_list = sorted(by_strike.values(), key=lambda z: z["strike"])
    F = fut_map.get(yymm)
    fwd_source = "akshare_futures"
    if not F or F <= 0:
        F = infer_forward_put_call_parity(rows_list, T, meta["r"])
        fwd_source = "put_call_parity"
    if not F or F <= 0:
        return None

    valid_strikes = []
    for row in rows_list:
        K = row["strike"]
        if K < F * 0.70 or K > F * 1.30:
            continue
        if K >= F:
            iv = implied_vol_b76(row["callPx"], F, K, T, meta["r"], "C") if row["callPx"] else None
        else:
            iv = implied_vol_b76(row["putPx"], F, K, T, meta["r"], "P") if row["putPx"] else None
        if iv is not None:
            valid_strikes.append({
                "strike": K,
                "callOI": row["callOI"],
                "putOI": row["putOI"],
                "vol": row["vol"],
                "iv": iv,
            })

    if len(valid_strikes) < 4:
        return None

    return {
        "contract": f"{symbol}{yymm}",
        "dte": dte,
        "forward": round(float(F), 2),
        "forwardSource": fwd_source,
        "strikes": valid_strikes,
    }


@app.get("/")
def serve_workbench():
    html_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html")
    if os.path.exists(html_path):
        return FileResponse(html_path)
    return JSONResponse({
        "status": "sina_direct_bridge_v4_running",
        "supported_symbols": len(SYMBOL_META),
        "tip": "将 index.html 保存到与 options_bridge.py 同目录下刷新本页即可同源运行。",
    })


@app.get("/health")
def health():
    return {
        "status": "ok",
        "engine": "sina_direct",
        "akshareVersion": "SinaDirect-v4 (63品种)",
        "symbolCount": len(SYMBOL_META),
        "time": datetime.now().strftime("%H:%M:%S"),
    }


@app.get("/api/symbols")
def list_symbols():
    return {
        "count": len(SYMBOL_META),
        "symbols": [
            {"symbol": k, "name": v["name"], "exchange": v["exchange"]}
            for k, v in SYMBOL_META.items()
        ],
    }


@app.get("/api/surface")
def get_iv_surface(
    symbol: str = Query("P", description="全市场商品期权品种代码，如 P, M, FG, SA, LH, CU, AU, SC, LC"),
    nocache: bool = Query(False, description="是否跳过本地 20 秒缓存"),
):
    t0 = time.time()
    sym = re.sub(r"[^A-Za-z]", "", symbol).upper()
    if not sym:
        raise HTTPException(status_code=400, detail="品种代码不能为空")

    now = time.time()
    if not nocache and sym in SURFACE_CACHE and (now - SURFACE_CACHE[sym][0] < CACHE_TTL):
        cached = dict(SURFACE_CACHE[sym][1])
        cached["cached"] = True
        return cached

    meta = resolve_symbol_meta(sym)
    sina_ex, contract_pairs = discover_sina_contracts(sym, meta)
    yymms = [p[1] for p in contract_pairs]
    fut_map = fetch_futures_map_sina(sym, yymms)

    expiries_out = []
    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = [
            pool.submit(fetch_one_tquote_sina, sym, meta, sina_ex, dte, yymm, code, fut_map)
            for (dte, yymm, code) in contract_pairs
        ]
        for f in as_completed(futs):
            res = f.result()
            if res:
                expiries_out.append(res)

    expiries_out.sort(key=lambda x: x["dte"])
    expiries_out = expiries_out[:6]

    if not expiries_out:
        raise HTTPException(
            status_code=502,
            detail=f"新浪直连未获取到 {sym} 有效期权曲面（交易所={sina_ex}，已探测 {[p[2] for p in contract_pairs[:5]]}，期货匹配 {list(fut_map.keys())}）"
        )

    payload = {
        "symbol": sym,
        "name": meta["name"],
        "exchange": meta["exchange"] if meta["exchange"] != "AUTO" else sina_ex.upper(),
        "riskFreeRate": meta["r"],
        "dataSource": "akshare_sina_tquote",
        "akshareVersion": "SinaDirect-v4",
        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "elapsedMs": int((time.time() - t0) * 1000),
        "cached": False,
        "expiries": expiries_out,
    }
    SURFACE_CACHE[sym] = (now, payload)
    return payload


def startup_selftest():
    print(f"\n[启动] 本地期权桥接服务 v4 (新浪原生直连 | 内置 {len(SYMBOL_META)} 个全市场商品期权 + 动态探测)")
    print("[自检] 正在拉取棕榈油 (P) 验证连通性...")
    try:
        res = get_iv_surface("P", nocache=True)
        first = res["expiries"][0]
        print(
            f"[自检通过] 耗时={res['elapsedMs']}ms | "
            f"有效到期月={len(res['expiries'])} 个 | "
            f"首月 {first['contract']} (DTE={first['dte']}d, F={first['forward']}, "
            f"有效行权价={len(first['strikes'])} 个)"
        )
    except Exception as e:
        print(f"[自检失败] 原因: {e}")
    print("[入口] 本地同源工作台: http://127.0.0.1:8765/")
    print("[目录] 全市场品种接口: http://127.0.0.1:8765/api/symbols\n")


if __name__ == "__main__":
    import uvicorn
    startup_selftest()
    uvicorn.run(app, host="127.0.0.1", port=8765)