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
import copy
import hashlib
import glob
import json
import math
import time
import atexit
import signal
import threading
from datetime import datetime, date, timedelta
from typing import Dict, List, Optional, Tuple
from concurrent.futures import ThreadPoolExecutor

from fastapi import FastAPI, Query
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware

from sentiment_engine import MarketSentimentEngine
from core_common import trading_calendar as _tc
from maintenance import safe_io

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
MARGIN_OVERRIDE_PATH = os.path.join(BASE_DIR, "margin_overrides.json")
# 交易所合约细则最低保证金率（兜底值，由 margin_rates.json 提供）
MARGIN_RATES_PATH = os.path.join(BASE_DIR, "margin_rates.json")
# 逐合约当前交易所一般持仓保证金率（权威口径，由 contract_margin_rates.json 提供）
CONTRACT_MARGIN_PATH = os.path.join(BASE_DIR, "contract_margin_rates.json")
MARGIN_BASIS = "exchange_contract_current"
MARGIN_SCHEMA_VERSION = 2
MARGIN_RATES_SIGNATURE = ""
CONTRACT_MARGIN_RATES: Dict[str, float] = {}
PRODUCT_CURRENT_RATES: Dict[str, dict] = {}
MARGIN_OVERRIDES: Dict[str, float] = {}
CONTRACT_MARGIN_AS_OF = ""

app = FastAPI(title="Commodity Futures Intraday Fund Flow Bridge v3.0 (Pure Signal Edition)")

# 全市场情绪指数引擎（复用 /api/flow 的品种快照）
sentiment_engine = MarketSentimentEngine()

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


# 线程隔离 HTTP Session，消除多线程共享连接池隐患
_thread_local = threading.local()
DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Referer": "https://finance.sina.com.cn/",
    "Accept": "*/*",
}


def get_http() -> requests.Session:
    sess = getattr(_thread_local, "session", None)
    if sess is None:
        sess = requests.Session()
        sess.trust_env = False
        sess.headers.update(DEFAULT_HEADERS)
        _thread_local.session = sess
    return sess


# 中国法定节假日表 (2025-2027)，确保节假日自动进入冻结态不误重置
CN_HOLIDAYS = {
    "2025-01-01",
    "2025-01-28", "2025-01-29", "2025-01-30", "2025-01-31", "2025-02-03", "2025-02-04",
    "2025-04-04", "2025-05-01", "2025-05-02", "2025-05-05", "2025-06-02",
    "2025-10-01", "2025-10-02", "2025-10-03", "2025-10-06", "2025-10-07", "2025-10-08",
    "2026-01-01", "2026-01-02",
    "2026-02-16", "2026-02-17", "2026-02-18", "2026-02-19", "2026-02-20", "2026-02-23",
    "2026-04-06", "2026-05-01", "2026-05-04", "2026-05-05", "2026-06-19", "2026-09-25",
    "2026-10-01", "2026-10-02", "2026-10-05", "2026-10-06", "2026-10-07",
    "2027-01-01",
    "2027-02-05", "2027-02-08", "2027-02-09", "2027-02-10", "2027-02-11",
    "2027-04-05", "2027-05-03", "2027-05-04", "2027-05-05", "2027-06-09", "2027-09-15",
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


# 7 大商品板块固定展示顺序
SECTORS_ORDER = [
    "贵金属",
    "有色金属",
    "黑色系",
    "能源化工",
    "油脂油料",
    "农副软商",
    "新能源/建材",
]

# 全市场 63 个主力商品期货合约元数据:
# (代码, 名称, 交易所, 板块, 合约乘数, 兜底保证金率；运行时由 margin_rates.json 覆盖为交易所合约最低标准)
RAW_FUTURES = [
    # 贵金属 (2)
    ("AU", "沪金",       "SHFE", "贵金属",      1000, 0.10),
    ("AG", "沪银",       "SHFE", "贵金属",      15,   0.12),
    # 有色金属 (9)
    ("CU", "沪铜",       "SHFE", "有色金属",    5,    0.10),
    ("AL", "沪铝",       "SHFE", "有色金属",    5,    0.10),
    ("ZN", "沪锌",       "SHFE", "有色金属",    5,    0.10),
    ("PB", "沪铅",       "SHFE", "有色金属",    5,    0.10),
    ("NI", "沪镍",       "SHFE", "有色金属",    1,    0.12),
    ("SN", "沪锡",       "SHFE", "有色金属",    1,    0.12),
    ("AO", "氧化铝",     "SHFE", "有色金属",    20,   0.10),
    ("BC", "国际铜",     "INE",  "有色金属",    5,    0.10),
    ("AD", "铸造铝合金", "SHFE", "有色金属",    10,   0.10),
    # 黑色系 (8)
    ("I",  "铁矿石",     "DCE",  "黑色系",      100,  0.12),
    ("RB", "螺纹钢",     "SHFE", "黑色系",      10,   0.10),
    ("HC", "热轧卷板",   "SHFE", "黑色系",      10,   0.10),
    ("JM", "焦煤",       "DCE",  "黑色系",      60,   0.12),
    ("J",  "焦炭",       "DCE",  "黑色系",      100,  0.12),
    ("SS", "不锈钢",     "SHFE", "黑色系",      5,    0.10),
    ("SM", "锰硅",       "CZCE", "黑色系",      5,    0.10),
    ("SF", "硅铁",       "CZCE", "黑色系",      5,    0.10),
    # 能源化工 (22)
    ("SC", "原油",       "INE",  "能源化工",    1000, 0.12),
    ("FU", "燃料油",     "SHFE", "能源化工",    10,   0.10),
    ("LU", "低硫燃油",   "INE",  "能源化工",    10,   0.10),
    ("BU", "沥青",       "SHFE", "能源化工",    10,   0.10),
    ("PG", "液化气",     "DCE",  "能源化工",    20,   0.10),
    ("RU", "天然橡胶",   "SHFE", "能源化工",    10,   0.10),
    ("NR", "20号胶",     "INE",  "能源化工",    10,   0.10),
    ("BR", "合成橡胶",   "SHFE", "能源化工",    5,    0.10),
    ("TA", "PTA",        "CZCE", "能源化工",    5,    0.09),
    ("MA", "甲醇",       "CZCE", "能源化工",    10,   0.09),
    ("EG", "乙二醇",     "DCE",  "能源化工",    10,   0.09),
    ("EB", "苯乙烯",     "DCE",  "能源化工",    5,    0.10),
    ("L",  "塑料",       "DCE",  "能源化工",    5,    0.09),
    ("V",  "PVC",        "DCE",  "能源化工",    5,    0.09),
    ("PP", "聚丙烯",     "DCE",  "能源化工",    5,    0.09),
    ("PF", "短纤",       "CZCE", "能源化工",    5,    0.09),
    ("PX", "对二甲苯",   "CZCE", "能源化工",    5,    0.09),
    ("SH", "烧碱",       "CZCE", "能源化工",    30,   0.10),
    ("UR", "尿素",       "CZCE", "能源化工",    20,   0.09),
    ("PR", "瓶片",       "CZCE", "能源化工",    15,   0.09),
    ("BZ", "纯苯",       "DCE",  "能源化工",    30,   0.10),
    ("SP", "纸浆",       "SHFE", "能源化工",    10,   0.10),
    # 油脂油料 (7)
    ("P",  "棕榈油",     "DCE",  "油脂油料",    10,   0.10),
    ("Y",  "豆油",       "DCE",  "油脂油料",    10,   0.09),
    ("OI", "菜油",       "CZCE", "油脂油料",    10,   0.09),
    ("M",  "豆粕",       "DCE",  "油脂油料",    10,   0.09),
    ("RM", "菜粕",       "CZCE", "油脂油料",    10,   0.09),
    ("A",  "豆一",       "DCE",  "油脂油料",    10,   0.09),
    ("B",  "豆二",       "DCE",  "油脂油料",    10,   0.09),
    # 农副软商 (10)
    ("C",  "玉米",       "DCE",  "农副软商",    10,   0.08),
    ("CS", "玉米淀粉",   "DCE",  "农副软商",    10,   0.08),
    ("SR", "白糖",       "CZCE", "农副软商",    10,   0.09),
    ("CF", "棉花",       "CZCE", "农副软商",    5,    0.09),
    ("JD", "鸡蛋",       "DCE",  "农副软商",    10,   0.09),
    ("LH", "生猪",       "DCE",  "农副软商",    16,   0.10),
    ("AP", "苹果",       "CZCE", "农副软商",    10,   0.10),
    ("CJ", "红枣",       "CZCE", "农副软商",    5,    0.10),
    ("PK", "花生",       "CZCE", "农副软商",    5,    0.09),
    ("LG", "原木",       "DCE",  "农副软商",    90,   0.10),
    # 新能源/建材 (5)
    ("LC", "碳酸锂",     "GFEX", "新能源/建材", 1,    0.14),
    ("SI", "工业硅",     "GFEX", "新能源/建材", 5,    0.12),
    ("PS", "多晶硅",     "GFEX", "新能源/建材", 3,    0.12),
    ("SA", "纯碱",       "CZCE", "新能源/建材", 20,   0.12),
    ("FG", "玻璃",       "CZCE", "新能源/建材", 20,   0.12),
]

SYMBOL_INFO: Dict[str, dict] = {
    sym: {
        "symbol": sym,
        "name": name,
        "exchange": ex,
        "sector": sec,
        "mult": mult,
        "margin": margin,
    }
    for sym, name, ex, sec, mult, margin in RAW_FUTURES
}

# 内置兜底保证金率：仅在 margin_rates.json 缺失或旧缓存迁移时用于推算历史口径
DEFAULT_MARGINS: Dict[str, float] = {row[0]: row[5] for row in RAW_FUTURES}


def load_margin_rates() -> int:
    """加载交易所合约细则最低保证金率，作为沉淀资金计算的权威口径。

    文件缺失或条目异常时保留 RAW_FUTURES 兜底值，避免服务不可用。
    """
    if not os.path.exists(MARGIN_RATES_PATH):
        print(f"[保证金基准] 未找到 {os.path.basename(MARGIN_RATES_PATH)}，沿用内置兜底值")
        return 0
    applied = 0
    try:
        with open(MARGIN_RATES_PATH, "r", encoding="utf-8") as f:
            payload = json.load(f)
        rates = payload.get("rates") if isinstance(payload, dict) else None
        if not isinstance(rates, dict):
            print("[保证金基准] margin_rates.json 缺少 rates 字段，沿用内置兜底值")
            return 0
        for key, value in rates.items():
            sym = str(key).strip().upper()
            try:
                rate = float(value)
            except Exception:
                continue
            if sym in SYMBOL_INFO and 0.01 <= rate <= 0.50:
                SYMBOL_INFO[sym]["margin"] = rate
                applied += 1
        print(
            f"[保证金基准] 已加载合约细则兜底保证金率 {applied}/{len(SYMBOL_INFO)} 项"
            f"（基准日 {payload.get('asOf', '未标注')}）"
        )
    except Exception as e:
        print(f"[保证金基准加载失败] {e}")
    return applied


def load_contract_margins() -> int:
    """加载逐合约当前交易所一般持仓保证金率。

    该文件是沉淀资金与资金流的权威口径；缺失时回退到 margin_rates.json
    的品种级兜底费率，保证服务仍可运行。
    """
    global CONTRACT_MARGIN_RATES, PRODUCT_CURRENT_RATES, CONTRACT_MARGIN_AS_OF
    CONTRACT_MARGIN_RATES = {}
    PRODUCT_CURRENT_RATES = {}
    CONTRACT_MARGIN_AS_OF = ""
    if not os.path.exists(CONTRACT_MARGIN_PATH):
        print(f"[保证金基准] 未找到 {os.path.basename(CONTRACT_MARGIN_PATH)}，回退品种级兜底费率")
        return 0
    try:
        with open(CONTRACT_MARGIN_PATH, "r", encoding="utf-8") as f:
            payload = json.load(f)
        rates = payload.get("rates") if isinstance(payload, dict) else None
        product_rates = payload.get("productRates") if isinstance(payload, dict) else None
        if isinstance(rates, dict):
            for key, value in rates.items():
                try:
                    rate = float(value)
                except Exception:
                    continue
                if 0.01 <= rate <= 0.50:
                    CONTRACT_MARGIN_RATES[str(key).strip().upper()] = rate
        if isinstance(product_rates, dict):
            for key, value in product_rates.items():
                if isinstance(value, dict):
                    PRODUCT_CURRENT_RATES[str(key).strip().upper()] = value
        CONTRACT_MARGIN_AS_OF = str(payload.get("asOf", "") or "")
        print(
            f"[保证金基准] 已加载逐合约当前保证金率 {len(CONTRACT_MARGIN_RATES)} 个合约"
            f" / {len(PRODUCT_CURRENT_RATES)} 品种（数据时间 {CONTRACT_MARGIN_AS_OF or '未标注'}）"
        )
        return len(CONTRACT_MARGIN_RATES)
    except Exception as e:
        print(f"[保证金基准加载失败] {e}")
        return 0


def get_contract_margin(sym: str, code: str) -> float:
    """获取单合约当前保证金率；优先逐合约，其次产品加权/主力，最后合约细则兜底。"""
    override = MARGIN_OVERRIDES.get(sym)
    if override is not None:
        return override
    rate = CONTRACT_MARGIN_RATES.get(str(code).strip().upper())
    if rate is not None:
        return rate
    info = PRODUCT_CURRENT_RATES.get(sym) or {}
    # 缺失合约（通常是临近交割或新挂牌）取品种当前最高档，避免低估保证金
    for key in ("max", "main", "weighted", "min"):
        try:
            rate = float(info.get(key))
            if 0.01 <= rate <= 0.50:
                return rate
        except Exception:
            continue
    return float(SYMBOL_INFO.get(sym, {}).get("margin", 0.05))


def get_product_current_rate(sym: str) -> float:
    """产品级当前保证金率（用于旧缓存换算与兜底），优先持仓加权。"""
    override = MARGIN_OVERRIDES.get(sym)
    if override is not None:
        return override
    info = PRODUCT_CURRENT_RATES.get(sym) or {}
    for key in ("weighted", "main", "max", "min"):
        try:
            rate = float(info.get(key))
            if 0.01 <= rate <= 0.50:
                return rate
        except Exception:
            continue
    return float(SYMBOL_INFO.get(sym, {}).get("margin", 0.05))


def compute_margin_signature() -> str:
    """当前生效保证金率集合的短签名，用于识别费率变更并触发缓存换算。"""
    payload = {
        "contracts": {k: round(float(v), 6) for k, v in CONTRACT_MARGIN_RATES.items()},
        "products": {
            sym: {
                k: round(float(info.get(k)), 6)
                for k in ("min", "max", "main", "weighted")
                if isinstance(info, dict) and info.get(k) is not None
            }
            for sym, info in PRODUCT_CURRENT_RATES.items()
        },
        "overrides": {k: round(float(v), 6) for k, v in MARGIN_OVERRIDES.items()},
        "fallback": {sym: round(float(meta["margin"]), 6) for sym, meta in SYMBOL_INFO.items()},
    }
    return hashlib.md5(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()[:12]


def load_margin_overrides() -> int:
    """支持本地 margin_overrides.json 按需覆盖节前/异动提保品种保证金率"""
    global MARGIN_OVERRIDES
    MARGIN_OVERRIDES = {}
    if not os.path.exists(MARGIN_OVERRIDE_PATH):
        return 0
    applied = 0
    try:
        with open(MARGIN_OVERRIDE_PATH, "r", encoding="utf-8") as f:
            overrides = json.load(f)
        if isinstance(overrides, dict):
            for k, v in overrides.items():
                sym = str(k).strip().upper()
                try:
                    rate = float(v)
                    if sym in SYMBOL_INFO and 0.03 <= rate <= 0.50:
                        SYMBOL_INFO[sym]["margin"] = rate
                        MARGIN_OVERRIDES[sym] = rate
                        applied += 1
                except Exception:
                    continue
    except Exception as e:
        print(f"[保证金配置跳过] {e}")
    return applied


state_lock = threading.Lock()
io_lock = threading.Lock()

flow_state = {
    "tradingDay": date.today().strftime("%Y%m%d"),
    "marketStatus": "INIT",
    "pollCount": 0,
    "lastPollTime": "",
    "lastPollMs": 0,
    "lastError": "",
    "backfilled": False,
    "backfilledCount": 0,
    "rolloverFilteredCount": 0,
    "marginOverridesCount": 0,
    "marginRatesCount": 0,
    "timestamps": [],
    "symbols": {},
}
last_save_ts = 0.0


def to_float(val) -> float:
    if val is None:
        return 0.0
    if isinstance(val, (int, float)):
        f = float(val)
        return 0.0 if (math.isnan(f) or math.isinf(f)) else f
    s = str(val).strip().replace(",", "")
    if not s or s in ("-", "--", "nan", "None", "null"):
        return 0.0
    try:
        f = float(s)
        return 0.0 if (math.isnan(f) or math.isinf(f)) else f
    except ValueError:
        return 0.0


def classify_nature(d_oi: float, d_p: float) -> str:
    """国内商品期货经典四象限持仓性质分类（仅用于真实 ΔOI 采样）"""
    if d_oi > 0:
        return "多增" if d_p >= 0 else "空增"
    if d_oi < 0:
        return "空平" if d_p >= 0 else "多平"
    return "持平"


def bucket_to_granularity(hhmm: str, granularity: int) -> str:
    try:
        h, m = int(hhmm[:2]), int(hhmm[3:5])
        step = max(1, int(granularity))
        aligned_m = (m // step) * step
        return f"{h:02d}:{aligned_m:02d}"
    except Exception:
        return hhmm


def session_minute_offset(hhmm: str) -> int:
    h, m = int(hhmm[:2]), int(hhmm[3:5])
    total = h * 60 + m
    if total >= 20 * 60 + 50:
        return total - 21 * 60
    return (24 - 21) * 60 + total


def get_trading_day_info(now: Optional[datetime] = None) -> dict:
    """结合法定节假日判定交易日归属与市场冻结状态"""
    now = now or datetime.now()
    hm = now.hour * 60 + now.minute
    d = now.date()
    today_is_td = is_trading_day(d)
    prev_day_is_td = is_trading_day(d - timedelta(days=1))

    # 节前夜盘关闭：节假日前一交易日当晚（20:50 起，含跨夜至次日 02:30）不开夜盘，
    # 不应被判定为 TRADING_NIGHT，而应冻结在最近已收盘交易日。
    night_eve = d if hm >= 20 * 60 + 50 else (d - timedelta(days=1))
    night_closed = _tc.is_night_closed_eve(night_eve)

    is_night_pre = (not night_closed) and today_is_td and (20 * 60 + 50 <= hm < 21 * 60)
    is_night_late = (not night_closed) and today_is_td and (hm >= 21 * 60)
    is_night_early = (not night_closed) and prev_day_is_td and (hm <= 2 * 60 + 30)
    is_day_am1 = today_is_td and (9 * 60 <= hm <= 10 * 60 + 15)
    is_day_am2 = today_is_td and (10 * 60 + 30 <= hm <= 11 * 60 + 30)
    is_day_pm = today_is_td and (13 * 60 + 30 <= hm <= 15 * 60)
    is_mid_break = today_is_td and (
        (10 * 60 + 15 < hm < 10 * 60 + 30)
        or (11 * 60 + 30 < hm < 13 * 60 + 30)
        or (2 * 60 + 30 < hm < 9 * 60)
    )

    if is_night_pre or is_night_late:
        tday = next_trading_day(d)
    elif is_night_early:
        tday = d if today_is_td else next_trading_day(d)
    elif today_is_td:
        tday = d
    else:
        tday = prev_trading_day(d)

    if is_night_late or is_night_early:
        status, is_trading, is_frozen = "TRADING_NIGHT", True, False
    elif is_day_am1 or is_day_am2 or is_day_pm:
        status, is_trading, is_frozen = "TRADING_DAY", True, False
    elif is_night_pre:
        status, is_trading, is_frozen = "PRE_OPEN", False, False
    elif is_mid_break:
        status, is_trading, is_frozen = "MID_BREAK", False, False
    else:
        status, is_trading, is_frozen = "CLOSED_FROZEN", False, True

    night_start_date = prev_trading_day(tday)

    return {
        "tradingDay": tday.strftime("%Y%m%d"),
        "dayDateStr": tday.strftime("%Y-%m-%d"),
        "nightDateStr": night_start_date.strftime("%Y-%m-%d"),
        "status": status,
        "isTrading": is_trading,
        "isFrozen": is_frozen,
        "hhmm": now.strftime("%H:%M"),
    }


def build_day_schedule(granularity: int, session_mode: str = "full") -> List[str]:
    step = max(1, int(granularity))
    slots: List[str] = []

    def fmt(m: int) -> str:
        return f"{(m // 60) % 24:02d}:{m % 60:02d}"

    def add_range(start_m: int, end_m: int, include_end: bool = True):
        m = start_m
        while m < end_m:
            slots.append(fmt(m))
            m += step
        # 收盘分钟（10:15/11:30/15:00/02:30）同样是有效采样点，必须与落桶规则保持一致
        if include_end:
            end_s = fmt(end_m)
            if not slots or slots[-1] != end_s:
                slots.append(end_s)

    if session_mode != "day":
        add_range(21 * 60, 24 * 60, include_end=False)  # 24:00 非法，交给次日 00:00 段
        add_range(0, 2 * 60 + 30)
    add_range(9 * 60, 10 * 60 + 15)
    add_range(10 * 60 + 30, 11 * 60 + 30)
    add_range(13 * 60 + 30, 15 * 60)
    return slots


def reset_for_new_trading_day(trading_day: str, market_status: str):
    flow_state["tradingDay"] = trading_day
    flow_state["marketStatus"] = market_status
    flow_state["timestamps"] = []
    flow_state["symbols"] = {}
    flow_state["backfilled"] = False
    flow_state["backfilledCount"] = 0
    flow_state["rolloverFilteredCount"] = 0


# 缓存口径版本：v2 = 全合约持仓加权；旧版为主力单合约，加载/补档时一律跳过避免口径混算
CACHE_SCHEMA_VERSION = 2
CACHE_BASIS = "all_contract_weighted"


def get_cache_path(trading_day: str) -> str:
    return os.path.join(BASE_DIR, f"flow_cache_{trading_day}.json")


def snapshot_for_disk() -> Tuple[str, dict]:
    """在锁内快速拷贝待持久化快照（调用者须已持有 state_lock 或本函数单独加锁）"""
    trading_day = flow_state["tradingDay"]
    payload = {
        "tradingDay": trading_day,
        "savedAt": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "backfilled": flow_state["backfilled"],
        "backfilledCount": flow_state["backfilledCount"],
        "rolloverFilteredCount": flow_state["rolloverFilteredCount"],
        "schemaVersion": CACHE_SCHEMA_VERSION,
        "basis": CACHE_BASIS,
        "marginSchemaVersion": MARGIN_SCHEMA_VERSION,
        "marginBasis": MARGIN_BASIS,
        "marginRatesSignature": MARGIN_RATES_SIGNATURE,
        "marginRates": {
            sym: round(get_product_current_rate(sym), 6)
            for sym in flow_state["symbols"]
            if sym in SYMBOL_INFO
        },
        "timestamps": list(flow_state["timestamps"]),
        "symbols": copy.deepcopy(flow_state["symbols"]),
    }
    return trading_day, payload


def write_snapshot_to_disk(trading_day: str, payload: dict):
    """在 state_lock 外部执行原子磁盘写入，彻底避免阻塞前端轮询。

    走 safe_io：写同目录临时文件 -> fsync -> os.replace；失败时保留旧文件并记
    logs/data_error.log，不再静默 except: pass。"""
    path = get_cache_path(trading_day)
    with io_lock:
        text = json.dumps(payload, ensure_ascii=False)
        ok = safe_io.atomic_save_text(path, text)
        if not ok:
            print(f"[资金流] 缓存落盘失败（已记 logs/data_error.log，旧文件保留）: {path}")


def save_cache_if_needed(force: bool = False):
    global last_save_ts
    now_ts = time.time()
    if not force and (now_ts - last_save_ts < 25.0):
        return
    with state_lock:
        # 盘前/空状态绝不落盘：避免写出全 0 的当日或次日缓存，干扰次日首采
        if not flow_state["symbols"]:
            return
        if not any(sd.get("buckets") for sd in flow_state["symbols"].values()):
            return
        tday, payload = snapshot_for_disk()
    last_save_ts = now_ts
    write_snapshot_to_disk(tday, payload)
    try:
        refresh_today_daily_summary()
    except Exception:
        pass


def flush_on_exit(*_args):
    """进程退出或 Ctrl+C 时立刻落盘，防止丢失最后 25 秒实时数据"""
    try:
        with state_lock:
            has_data = bool(flow_state["symbols"])
        if not has_data:
            return
        save_cache_if_needed(force=True)
        print("\n[安全落盘] 已保存当日资金流向分时缓存。")
    except Exception:
        pass


atexit.register(flush_on_exit)


def apply_margin_basis_to_saved(saved: dict) -> bool:
    """把旧保证金口径缓存中的资金流桶按新旧保证金率比例换算。

    只调整与保证金率线性相关的 depFlow；名义流 nomFlow 不含保证金率，保持不变。
    旧费率优先取缓存内记录，缺失时回退到 RAW_FUTURES 内置参考值。
    """
    old_rates = saved.get("marginRates") if isinstance(saved.get("marginRates"), dict) else {}
    migrated = False
    for sym, sdata in (saved.get("symbols") or {}).items():
        meta = SYMBOL_INFO.get(sym)
        if not meta or not isinstance(sdata, dict):
            continue
        new_rate = get_product_current_rate(sym)
        old_rate = to_float(old_rates.get(sym))
        if old_rate <= 0:
            old_rate = to_float(sdata.get("margin")) or DEFAULT_MARGINS.get(sym, 0.0)
        if old_rate > 0 and abs(new_rate - old_rate) > 1e-12:
            ratio = new_rate / old_rate
            for b in (sdata.get("buckets") or {}).values():
                b["depFlow"] = to_float(b.get("depFlow")) * ratio
            migrated = True
        sdata["margin"] = new_rate
        sdata["avgMargin"] = new_rate
        # 首轮逐合约采集前，先用产品加权费率给出当前保证金存量估计
        try:
            last_oi = float(sdata.get("lastOi") or 0)
            last_px = float(sdata.get("price") or 0)
            mult = float(SYMBOL_INFO[sym]["mult"])
            sdata["nomCap"] = (last_oi * last_px * mult) / 1e8
            sdata["depCap1x"] = sdata["nomCap"] * new_rate
        except Exception:
            pass
    saved["marginSchemaVersion"] = MARGIN_SCHEMA_VERSION
    saved["marginBasis"] = MARGIN_BASIS
    saved["marginRatesSignature"] = MARGIN_RATES_SIGNATURE
    saved["marginRates"] = {
        sym: round(get_product_current_rate(sym), 6)
        for sym in (saved.get("symbols") or {})
        if sym in SYMBOL_INFO
    }
    return migrated


def load_today_cache(info: dict) -> bool:
    target_day = info["tradingDay"]
    path = get_cache_path(target_day)

    if not os.path.exists(path) and info["isFrozen"]:
        candidates = sorted(glob.glob(os.path.join(BASE_DIR, "flow_cache_*.json")), reverse=True)
        if candidates:
            path = candidates[0]

    if not os.path.exists(path):
        reset_for_new_trading_day(target_day, info["status"])
        return False

    try:
        with open(path, "r", encoding="utf-8") as f:
            saved = json.load(f)
        if int(saved.get("schemaVersion", 0)) != CACHE_SCHEMA_VERSION:
            print(f"[缓存跳过] {os.path.basename(path)} 为旧口径缓存（非全合约加权），已忽略")
            reset_for_new_trading_day(target_day, info["status"])
            return False
        if (
            int(saved.get("marginSchemaVersion", 0)) != MARGIN_SCHEMA_VERSION
            or saved.get("marginRatesSignature") != MARGIN_RATES_SIGNATURE
        ):
            changed = apply_margin_basis_to_saved(saved)
            print(
                f"[缓存迁移] {os.path.basename(path)} 保证金口径 -> 交易所合约最低"
                f"（{'已按比例换算历史资金流' if changed else '费率无变化'}）"
            )
        if not saved.get("symbols") or not any(
            (sd or {}).get("buckets") for sd in (saved.get("symbols") or {}).values()
        ):
            reset_for_new_trading_day(target_day, info["status"])
            return False
        if isinstance(saved.get("timestamps"), list):
            flow_state["tradingDay"] = saved.get("tradingDay", target_day)
            flow_state["marketStatus"] = info["status"]
            flow_state["timestamps"] = saved["timestamps"]
            flow_state["symbols"] = saved.get("symbols", {})
            flow_state["backfilled"] = bool(saved.get("backfilled", False))
            flow_state["rolloverFilteredCount"] = int(saved.get("rolloverFilteredCount", 0))
            print(
                f"[缓存恢复] 已加载 {os.path.basename(path)} "
                f"(交易日 {flow_state['tradingDay']} | {len(flow_state['timestamps'])} 个历史桶)"
            )
            return True
    except Exception as e:
        print(f"[缓存跳过] 读取本地缓存失败: {e}")

    reset_for_new_trading_day(target_day, info["status"])
    return False


# ==================== 日度累计资金趋势归档 ====================
# 把每个交易日的分时桶按板块/全市场汇总成当日净流，供前端画日度累计曲线
daily_io_lock = threading.Lock()


def get_daily_summary_path(trading_day: str) -> str:
    return os.path.join(BASE_DIR, f"flow_daily_{trading_day}.json")


def summarize_flow_symbols(symbols: dict) -> dict:
    """将某交易日分时桶聚合为全市场/板块日度净流（亿元，dep1x 为单边沉淀基准，nom 为名义）"""
    keys = ("dep1x", "nom", "approxDep1x", "approxNom")
    sec_map: Dict[str, dict] = {}
    for sym, sdata in symbols.items():
        meta = SYMBOL_INFO.get(sym)
        if not meta:
            continue
        slot = sec_map.setdefault(meta["sector"], {k: 0.0 for k in keys})
        for b in (sdata.get("buckets") or {}).values():
            dep = to_float(b.get("depFlow"))
            nom = to_float(b.get("nomFlow"))
            if b.get("approx"):
                slot["approxDep1x"] += dep
                slot["approxNom"] += nom
            else:
                slot["dep1x"] += dep
                slot["nom"] += nom

    market = {k: round(sum(v[k] for v in sec_map.values()), 4) for k in keys}
    sectors = {sec: {k: round(v[k], 4) for k in keys} for sec, v in sec_map.items()}
    return {"market": market, "sectors": sectors}


def write_daily_summary(trading_day: str, summary: dict):
    payload = {
        "tradingDay": trading_day,
        "savedAt": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "schemaVersion": CACHE_SCHEMA_VERSION,
        "basis": CACHE_BASIS,
        "marginSchemaVersion": MARGIN_SCHEMA_VERSION,
        "marginBasis": MARGIN_BASIS,
        "marginRatesSignature": MARGIN_RATES_SIGNATURE,
        "market": summary.get("market", {}),
        "sectors": summary.get("sectors", {}),
    }
    path = get_daily_summary_path(trading_day)
    with daily_io_lock:
        text = json.dumps(payload, ensure_ascii=False)
        ok = safe_io.atomic_save_text(path, text)
        if not ok:
            print(f"[资金流] 日度汇总落盘失败（已记 logs/data_error.log，旧文件保留）: {path}")


def refresh_today_daily_summary():
    with state_lock:
        if not flow_state["symbols"]:
            return
        # 尚未产生任何分时桶（盘前/刚启动）时不写 0 值日度，避免污染累计曲线
        if not any(sd.get("buckets") for sd in flow_state["symbols"].values()):
            return
        day = flow_state["tradingDay"]
        summary = summarize_flow_symbols(flow_state["symbols"])
    write_daily_summary(day, summary)


def bootstrap_daily_summaries():
    """启动时补齐日度汇总；保证金口径升级后从历史分时缓存重算旧日汇总。"""
    for fp in sorted(glob.glob(os.path.join(BASE_DIR, "flow_cache_*.json"))):
        m = re.search(r"flow_cache_(\d{8})\.json$", fp)
        if not m:
            continue
        day = m.group(1)
        if os.path.exists(get_daily_summary_path(day)):
            try:
                with open(get_daily_summary_path(day), "r", encoding="utf-8") as f:
                    existing = json.load(f)
                if int(existing.get("marginSchemaVersion", 0)) == MARGIN_SCHEMA_VERSION and existing.get(
                    "marginRatesSignature"
                ) == MARGIN_RATES_SIGNATURE:
                    continue
            except Exception:
                pass
        try:
            with open(fp, "r", encoding="utf-8") as f:
                saved = json.load(f)
            # 旧版主力单合约口径的历史缓存不得重算成日度，避免累计曲线口径断裂
            if int(saved.get("schemaVersion", 0)) != CACHE_SCHEMA_VERSION:
                continue
            symbols = saved.get("symbols") or {}
            if symbols:
                apply_margin_basis_to_saved(saved)
                write_daily_summary(day, summarize_flow_symbols(symbols))
                print(f"[日度归档] 已按交易所合约最低保证金率重算 {day} 日度汇总")
        except Exception:
            continue


# ==================== 全合约持仓加权行情 ====================
# 口径：品种沉淀资金/资金流 = 全部挂牌月份合约的持仓合计 × 持仓加权价 × 乘数 × 保证金率
_contract_cache = {"day": "", "map": {}}
_contract_lock = threading.Lock()


def generate_candidate_yymms(months_ahead: int = 13) -> List[str]:
    today = date.today()
    out = []
    for offset in range(0, months_ahead + 1):
        total_m = today.year * 12 + (today.month - 1) + offset
        out.append(f"{total_m // 12 % 100:02d}{total_m % 12 + 1:02d}")
    return out


def _fetch_quote_text(codes: List[str]) -> str:
    url = "https://hq.sinajs.cn/list=" + ",".join(f"nf_{c}" for c in codes)
    resp = get_http().get(url, headers={"Referer": "https://finance.sina.com.cn"}, timeout=6)
    resp.encoding = "gbk"
    return resp.text


def _parse_quote_line(line: str):
    m = re.match(r'var\s+hq_str_nf_([A-Za-z0-9]+)="([^"]*)"', line.strip(), re.I)
    if not m or not m.group(2):
        return None, None
    return m.group(1).upper(), m.group(2).split(",")


def _pick_field(parts: List[str], idxs) -> float:
    for idx in idxs:
        if idx < len(parts):
            v = to_float(parts[idx])
            if v > 0:
                return v
    return 0.0


def load_contract_map() -> Dict[str, List[str]]:
    """发现每个品种当前挂牌的全部月份合约（按交易日缓存，日内不再重复发现）"""
    day = date.today().strftime("%Y%m%d")
    with _contract_lock:
        if _contract_cache["day"] == day and _contract_cache["map"]:
            return _contract_cache["map"]

    candidates = [f"{sym}{ym}" for sym in SYMBOL_INFO for ym in generate_candidate_yymms()]
    found: Dict[str, List[str]] = {}

    def _probe(chunk: List[str]):
        valid = []
        try:
            text = _fetch_quote_text(chunk)
        except Exception:
            return valid, False
        for line in text.splitlines():
            code, parts = _parse_quote_line(line)
            if not code or not parts or len(parts) < 15:
                continue
            m = re.match(r"([A-Za-z]+)\d{4}$", code)
            if not m or m.group(1).upper() not in SYMBOL_INFO:
                continue
            if to_float(parts[13]) <= 0:
                continue
            valid.append(code)
        return valid, True

    chunks = [candidates[i:i + 60] for i in range(0, len(candidates), 60)]
    all_ok = True
    with ThreadPoolExecutor(max_workers=6) as pool:
        for valid, ok in pool.map(_probe, chunks):
            all_ok = all_ok and ok
            for code in valid:
                sym = re.match(r"([A-Za-z]+)\d{4}$", code).group(1).upper()
                found.setdefault(sym, []).append(code)

    cmap = {s: sorted(set(c)) for s, c in found.items() if c}
    with _contract_lock:
        _contract_cache["incomplete"] = not all_ok
        if cmap and all_ok:
            _contract_cache["day"] = day
            _contract_cache["map"] = cmap
    if cmap and all_ok:
        print(f"[合约发现] 全合约加权：{len(cmap)} 品种 / {sum(len(v) for v in cmap.values())} 个合约")
    return cmap


def fetch_all_futures_sina() -> Tuple[Dict[str, dict], int]:
    """批量拉取全部月份合约，按持仓加权聚合，并计算逐合约当前保证金沉淀。"""
    t0 = time.time()
    cmap = load_contract_map()

    rows_by_sym: Dict[str, List[Tuple[str, float, float, float, float]]] = {}
    all_codes = [c for codes in cmap.values() for c in codes]
    chunks = [all_codes[i:i + 60] for i in range(0, len(all_codes), 60)]

    def _fetch(chunk):
        out = []
        try:
            text = _fetch_quote_text(chunk)
        except Exception:
            return out, False
        for line in text.splitlines():
            code, parts = _parse_quote_line(line)
            if not code or not parts or len(parts) < 15:
                continue
            m = re.match(r"([A-Za-z]+)\d{4}$", code)
            if not m or m.group(1).upper() not in SYMBOL_INFO:
                continue
            px = _pick_field(parts, (8, 9, 10, 5))
            oi = to_float(parts[13])
            if px <= 0 or oi <= 0:
                continue
            prev_s = _pick_field(parts, (10, 5, 8))
            out.append((m.group(1).upper(), code.upper(), px, prev_s, oi, to_float(parts[14])))
        return out, True

    all_ok = True
    with ThreadPoolExecutor(max_workers=6) as pool:
        for rows, ok in pool.map(_fetch, chunks):
            all_ok = all_ok and ok
            for sym, code, px, prev_s, oi, vol in rows:
                rows_by_sym.setdefault(sym, []).append((code, px, prev_s, oi, vol))

    quotes: Dict[str, dict] = {}
    for sym, rows in rows_by_sym.items():
        total_oi = sum(r[3] for r in rows)
        if total_oi <= 0:
            continue
        mult = SYMBOL_INFO[sym]["mult"]
        w_px = sum(r[1] * r[3] for r in rows) / total_oi
        w_prev = sum((r[2] if r[2] > 0 else r[1]) * r[3] for r in rows) / total_oi
        contracts = {}
        dep_cap_1x = 0.0
        nom_cap = 0.0
        for code, px, prev_s, oi, vol in rows:
            margin = get_contract_margin(sym, code)
            contracts[code] = {
                "px": px,
                "prevSettle": prev_s if prev_s > 0 else px,
                "oi": oi,
                "vol": vol,
                "margin": margin,
            }
            dep_cap_1x += (oi * px * mult * margin) / 1e8
            nom_cap += (oi * px * mult) / 1e8
        quotes[sym] = {
            "price": w_px,
            "prevSettle": w_prev if w_prev > 0 else w_px,
            "oi": total_oi,
            "vol": sum(r[4] for r in rows),
            "contractCount": len(rows),
            "depCap1x": dep_cap_1x,
            "nomCap": nom_cap,
            "avgMargin": (dep_cap_1x / nom_cap) if nom_cap > 0 else SYMBOL_INFO[sym]["margin"],
            "contracts": contracts,
        }

    # 兜底：仅当合约发现完整、且本轮回包完整时才用主力连续；否则宁可本轮跳过，
    # 避免主力单合约持仓（往往只有全合约的 60%）混进全合约口径触发假换月
    with _contract_lock:
        discovery_ok = not _contract_cache.get("incomplete", False)
    missing = [s for s in SYMBOL_INFO if s not in quotes] if (all_ok and discovery_ok) else []
    if missing:
        try:
            text = _fetch_quote_text([f"{s}0" for s in missing])
            for line in text.splitlines():
                m = re.match(r'var\s+hq_str_nf_([A-Za-z]+)0="([^"]+)"', line.strip(), re.I)
                if not m:
                    continue
                sym = m.group(1).upper()
                if sym not in SYMBOL_INFO:
                    continue
                parts = m.group(2).split(",")
                if len(parts) < 15:
                    continue
                px = _pick_field(parts, (8, 9, 10, 5))
                oi = to_float(parts[13])
                if px <= 0 or oi <= 0:
                    continue
                prev_s = _pick_field(parts, (10, 5, 8))
                code = f"{sym}0"
                margin = get_contract_margin(sym, code)
                mult = SYMBOL_INFO[sym]["mult"]
                nom_cap = (oi * px * mult) / 1e8
                dep_cap_1x = (oi * px * mult * margin) / 1e8
                quotes[sym] = {
                    "price": px,
                    "prevSettle": prev_s if prev_s > 0 else px,
                    "oi": oi,
                    "vol": to_float(parts[14]),
                    "contractCount": 1,
                    "depCap1x": dep_cap_1x,
                    "nomCap": nom_cap,
                    "avgMargin": margin,
                    "contracts": {
                        code: {
                            "px": px,
                            "prevSettle": prev_s if prev_s > 0 else px,
                            "oi": oi,
                            "vol": to_float(parts[14]),
                            "margin": margin,
                        }
                    },
                }
        except Exception:
            pass

    elapsed_ms = int((time.time() - t0) * 1000)
    return quotes, elapsed_ms


def poll_once(force_snapshot: bool = False) -> dict:
    """
    执行一次全市场行情抓取：
    - 收盘/节假日冻结不覆写；
    - 加入主力换月/脏帧突变守卫（单帧 |ΔOI|/OI > 25% 或 |ΔP|/P > 12% 仅重置基准不计净流）；
    - 磁盘持久化完全在锁外执行。
    """
    info = get_trading_day_info()
    need_disk_save = False
    with state_lock:
        flow_state["marketStatus"] = info["status"]
        if info["isFrozen"] and flow_state["symbols"] and not force_snapshot:
            return {"ok": True, "frozen": True, "status": info["status"], "count": len(flow_state["symbols"])}
        if info["status"] == "PRE_OPEN":
            if flow_state["tradingDay"] != info["tradingDay"]:
                reset_for_new_trading_day(info["tradingDay"], info["status"])
                need_disk_save = True
            else:
                return {"ok": True, "frozen": False, "status": info["status"], "count": 0}
        if info["status"] == "MID_BREAK" and flow_state["symbols"] and not force_snapshot:
            return {"ok": True, "frozen": False, "status": info["status"], "count": len(flow_state["symbols"])}

    if need_disk_save:
        save_cache_if_needed(force=True)
        return {"ok": True, "frozen": False, "status": info["status"], "count": 0}

    try:
        quotes, elapsed_ms = fetch_all_futures_sina()
        now = datetime.now()
        bucket_ts = now.strftime("%H:%M")

        with state_lock:
            if not info["isFrozen"] and flow_state["tradingDay"] != info["tradingDay"]:
                reset_for_new_trading_day(info["tradingDay"], info["status"])

            if quotes:
                should_record_bucket = info["isTrading"]
                if should_record_bucket and bucket_ts not in flow_state["timestamps"]:
                    flow_state["timestamps"].append(bucket_ts)
                    if len(flow_state["timestamps"]) > 660:
                        drop_ts = flow_state["timestamps"].pop(0)
                        for sdata in flow_state["symbols"].values():
                            sdata.get("buckets", {}).pop(drop_ts, None)

                for sym, q in quotes.items():
                    meta = SYMBOL_INFO[sym]
                    mult = meta["mult"]
                    px = q["price"]
                    prev_s = q["prevSettle"]
                    oi = q["oi"]
                    vol = q["vol"]
                    new_contracts = q.get("contracts") or {}

                    sdata = flow_state["symbols"].get(sym)
                    if not sdata:
                        sdata = {
                            "price": px,
                            "prevSettle": prev_s,
                            "openOi": oi,
                            "lastOi": oi,
                            "lastPrice": px,
                            "lastVol": vol,
                            "contractCount": int(q.get("contractCount") or 0),
                            "depCap1x": float(q.get("depCap1x") or 0.0),
                            "nomCap": float(q.get("nomCap") or 0.0),
                            "avgMargin": float(q.get("avgMargin") or meta["margin"]),
                            "contractOi": {c: d["oi"] for c, d in new_contracts.items()},
                            "buckets": {},
                        }
                        flow_state["symbols"][sym] = sdata

                    prev_oi = sdata["lastOi"]
                    prev_px = sdata["lastPrice"]
                    d_p = px - prev_px

                    # 旧缓存迁移后首轮没有逐合约持仓基准：仅重建基准，不把基准差记成资金流
                    baseline_missing = "contractOi" not in sdata
                    prev_contracts = sdata.get("contractOi") or {}

                    # 挂牌合约数变化（新合约上市/旧合约摘牌）同样会让总持仓跳变，需重置基准而不是记成资金流
                    prev_cc = int(sdata.get("contractCount") or 0)
                    cur_cc = int(q.get("contractCount") or 0)
                    contract_changed = bool(prev_cc and cur_cc and prev_cc != cur_cc)

                    # 逐合约 ΔOI 汇总，并按各合约自身当前保证金率计算资金流
                    d_oi = 0.0
                    dep_flow_1x = 0.0
                    nom_flow = 0.0
                    if not baseline_missing:
                        for code, c in new_contracts.items():
                            prev_c_oi = prev_contracts.get(code)
                            if prev_c_oi is None:
                                continue  # 新挂牌合约从下一轮开始计流
                            delta = float(c["oi"]) - float(prev_c_oi)
                            d_oi += delta
                            dep_flow_1x += (delta * float(c["px"]) * mult * float(c["margin"])) / 1e8
                            nom_flow += (delta * float(c["px"]) * mult) / 1e8

                    # 主力连续合约换月 / 脏帧突变守卫
                    is_rollover_or_dirty = contract_changed or baseline_missing
                    if prev_oi > 100 and abs(d_oi) / prev_oi > 0.25:
                        is_rollover_or_dirty = True
                    elif prev_px > 0 and abs(d_p) / prev_px > 0.12:
                        is_rollover_or_dirty = True

                    if baseline_missing or is_rollover_or_dirty:
                        flow_state["rolloverFilteredCount"] += 1 if is_rollover_or_dirty else 0
                        sdata["contractOi"] = {c: d["oi"] for c, d in new_contracts.items()}
                        sdata["depCap1x"] = float(q.get("depCap1x") or 0.0)
                        sdata["nomCap"] = float(q.get("nomCap") or 0.0)
                        sdata["avgMargin"] = float(q.get("avgMargin") or meta["margin"])
                        sdata["price"] = px
                        sdata["prevSettle"] = prev_s
                        sdata["lastOi"] = oi
                        sdata["lastPrice"] = px
                        sdata["lastVol"] = vol
                        sdata["contractCount"] = cur_cc or prev_cc
                        continue

                    if should_record_bucket:
                        b = sdata["buckets"].get(bucket_ts)
                        if not b or b.get("approx"):
                            # 若该分钟此前是回补估算桶，一旦进入实时轮询立刻替换为真实 ΔOI 桶
                            b = {
                                "p": px,
                                "oi": oi,
                                "dOi": d_oi,
                                "dp": d_p,
                                "depFlow": dep_flow_1x,
                                "nomFlow": nom_flow,
                                "nature": classify_nature(d_oi, d_p),
                                "approx": False,
                            }
                            sdata["buckets"][bucket_ts] = b
                        else:
                            b["p"] = px
                            b["oi"] = oi
                            b["dOi"] += d_oi
                            b["dp"] += d_p
                            b["depFlow"] += dep_flow_1x
                            b["nomFlow"] += nom_flow
                            b["nature"] = classify_nature(b["dOi"], b["dp"])
                            b["approx"] = False

                    sdata["contractOi"] = {c: d["oi"] for c, d in new_contracts.items()}
                    sdata["depCap1x"] = float(q.get("depCap1x") or 0.0)
                    sdata["nomCap"] = float(q.get("nomCap") or 0.0)
                    sdata["avgMargin"] = float(q.get("avgMargin") or meta["margin"])
                    sdata["price"] = px
                    sdata["prevSettle"] = prev_s
                    sdata["lastOi"] = oi
                    sdata["lastPrice"] = px
                    sdata["lastVol"] = vol
                    sdata["contractCount"] = cur_cc or prev_cc

            flow_state["pollCount"] += 1
            flow_state["lastPollTime"] = now.strftime("%H:%M:%S")
            flow_state["lastPollMs"] = elapsed_ms
            flow_state["lastError"] = ""

        # 释放 state_lock 后执行磁盘持久化
        save_cache_if_needed(force=False)
        return {
            "ok": True,
            "status": info["status"],
            "count": len(quotes),
            "ms": elapsed_ms,
            "bucket": bucket_ts,
        }
    except Exception as e:
        with state_lock:
            flow_state["lastError"] = str(e)
        return {"ok": False, "error": str(e)}


def backfill_from_sina_5m():
    """
    迟启动视觉热度回补（与真实 ΔOI 严格双轨隔离）：
    - 拉取新浪 5 分钟 K 线，仅填补本交易日已走过的缺失时段视觉热力槽；
    - 强制标记 approx=True 且性质标为 "热度估算"（不伪装为多增/空增）；
    - 默认不计入全市场资金 KPI、板块净流入柱状图与板块累计轮动折线，杜绝空平伪信号污染。
    """
    info = get_trading_day_info()
    if info["status"] == "PRE_OPEN":
        return

    with state_lock:
        if flow_state["backfilled"]:
            return
        flow_state["backfilled"] = True

    now_offset = 1080 if info["isFrozen"] else session_minute_offset(info["hhmm"])
    if now_offset < 5:
        return

    day_str = info["dayDateStr"]
    night_str = info["nightDateStr"]
    try:
        next_night_date = (datetime.strptime(night_str, "%Y-%m-%d").date() + timedelta(days=1)).strftime("%Y-%m-%d")
    except Exception:
        next_night_date = day_str

    def belongs_to_current_trading_day(dstr: str) -> Optional[str]:
        if len(dstr) < 16:
            return None
        d_part = dstr[:10]
        hhmm = dstr[11:16]
        off = session_minute_offset(hhmm)
        if off < 0 or off > now_offset:
            return None
        if d_part == night_str and hhmm >= "21:00":
            return hhmm
        if d_part == next_night_date and hhmm <= "02:30":
            return hhmm
        if d_part == day_str and "09:00" <= hhmm <= "15:00":
            return hhmm
        return None

    def fetch_one_kline(sym: str):
        url = f"https://stock2.finance.sina.com.cn/futures/api/jsonp.php/var%20_k=/InnerFuturesNewService.getFewMinLine?symbol={sym}0&type=5"
        try:
            r = get_http().get(url, timeout=5)
            m = re.search(r"\[.*\]", r.text, re.S)
            if not m:
                return sym, []
            arr = json.loads(m.group(0))
            if not isinstance(arr, list):
                return sym, []
            return sym, arr[-120:]
        except Exception:
            return sym, []

    try:
        all_syms = list(SYMBOL_INFO.keys())
        results = {}
        with ThreadPoolExecutor(max_workers=10) as pool:
            for sym, rows in pool.map(fetch_one_kline, all_syms):
                if rows:
                    results[sym] = rows

        if not results:
            return

        filled_buckets = 0
        with state_lock:
            ts_set = set(flow_state["timestamps"])
            for sym, rows in results.items():
                meta = SYMBOL_INFO[sym]
                sdata = flow_state["symbols"].get(sym)
                if not sdata:
                    continue
                mult = meta["mult"]
                margin = to_float(sdata.get("avgMargin"))
                if margin <= 0:
                    info = PRODUCT_CURRENT_RATES.get(sym) or {}
                    margin = to_float(info.get("weighted")) or float(meta["margin"])
                prev_c = None
                for row in rows:
                    hhmm = belongs_to_current_trading_day(str(row.get("d", "")))
                    if not hhmm:
                        continue
                    c_px = to_float(row.get("c"))
                    o_px = to_float(row.get("o")) or c_px
                    vol = to_float(row.get("v"))
                    if c_px <= 0:
                        continue
                    dp = (c_px - prev_c) if prev_c else (c_px - o_px)
                    prev_c = c_px
                    if hhmm in sdata["buckets"]:
                        continue
                    # 仅作视觉量价热度估算，绝不冒充真实增仓信号
                    est_vol_proxy = (vol * 0.14) * (1.0 if dp >= 0 else -1.0)
                    dep_heat_1x = (est_vol_proxy * c_px * mult * margin) / 1e8
                    nom_heat = (est_vol_proxy * c_px * mult) / 1e8
                    sdata["buckets"][hhmm] = {
                        "p": c_px,
                        "oi": sdata["lastOi"],
                        "dOi": 0.0,
                        "dp": round(dp, 3),
                        "depFlow": dep_heat_1x,
                        "nomFlow": nom_heat,
                        "nature": "量价热度",
                        "approx": True,
                    }
                    ts_set.add(hhmm)
                    filled_buckets += 1

            flow_state["timestamps"] = sorted(ts_set, key=session_minute_offset)
            flow_state["backfilledCount"] = filled_buckets

        save_cache_if_needed(force=True)
        print(
            f"[热度回补隔离完成] 交易日 {info['tradingDay']} 回补 {len(results)} 品种视觉热度"
            f"（{filled_buckets} 格已标记 approx=True，默认不污染真实 ΔOI 资金排行）"
        )
    except Exception as e:
        print(f"[历史回补跳过] {e}")


def background_poller():
    while True:
        time.sleep(5.0)
        try:
            poll_once(force_snapshot=False)
        except Exception:
            pass


@app.get("/")
def root():
    return JSONResponse({
        "service": "flow_bridge_v3",
        "port": 8766,
        "health": "http://127.0.0.1:8766/health",
        "api": "http://127.0.0.1:8766/api/flow?granularity=5&metric=deposit2x&session=full&includeApprox=false",
    })


@app.get("/health")
def health():
    info = get_trading_day_info()
    with state_lock:
        return {
            "status": "ok",
            "engine": "sina_futures_flow_v3",
            "marketStatus": info["status"],
            "isFrozen": info["isFrozen"],
            "tradingDay": flow_state["tradingDay"],
            "symbolCount": len(SYMBOL_INFO),
            "trackedSymbols": len(flow_state["symbols"]),
            "bucketCount": len(flow_state["timestamps"]),
            "backfilled": flow_state["backfilled"],
            "rolloverFilteredCount": flow_state["rolloverFilteredCount"],
            "marginBasis": MARGIN_BASIS,
            "marginSchemaVersion": MARGIN_SCHEMA_VERSION,
            "marginRatesSignature": MARGIN_RATES_SIGNATURE,
            "marginRatesCount": flow_state["marginRatesCount"],
            "marginAsOf": CONTRACT_MARGIN_AS_OF,
            "marginOverridesCount": flow_state["marginOverridesCount"],
            "pollCount": flow_state["pollCount"],
            "lastPollTime": flow_state["lastPollTime"],
            "lastPollMs": flow_state["lastPollMs"],
            "time": datetime.now().strftime("%H:%M:%S"),
        }


@app.get("/api/flow/refresh")
def manual_refresh():
    return poll_once(force_snapshot=False)


@app.get("/api/flow")
def get_flow_snapshot(
    granularity: int = Query(5, ge=1, le=30, description="时间粒度(分钟): 1, 3, 5, 15"),
    metric: str = Query("deposit2x", description="资金口径: deposit2x(双边沉淀) | deposit1x(单边沉淀) | nominal(名义市值)"),
    session: str = Query("full", description="交易时段骨架: full(全天含夜盘) | day(仅日盘)"),
    includeApprox: bool = Query(False, description="排行与板块累计是否包含回补热度估算(默认 false，仅统计真实 ΔOI)"),
):
    m_key = str(metric).lower()
    if m_key == "nominal":
        use_nominal, dep_scale = True, 1.0
    elif m_key in ("deposit1x", "deposit"):
        use_nominal, dep_scale = False, 1.0
    else:
        m_key = "deposit2x"
        use_nominal, dep_scale = False, 2.0

    info = get_trading_day_info()
    fixed_slots = build_day_schedule(granularity, session)
    slot_set = set(fixed_slots)

    if info["status"] == "PRE_OPEN":
        current_slot_idx = -1
    elif info["isFrozen"]:
        current_slot_idx = len(fixed_slots) - 1
    else:
        now_off = session_minute_offset(info["hhmm"])
        current_slot_idx = -1
        for i, ts in enumerate(fixed_slots):
            if session_minute_offset(ts) <= now_off:
                current_slot_idx = i

    with state_lock:
        symbols_out = []
        sector_agg: Dict[str, dict] = {
            sec: {
                "sector": sec,
                "totalDepositYi": 0.0,
                "netFlowYi": 0.0,
                "symbolCount": 0,
                "upOiCount": 0,
                "series": [0.0] * len(fixed_slots),
            }
            for sec in SECTORS_ORDER
        }

        total_market_deposit = 0.0
        total_market_net_flow = 0.0
        total_oi_up_symbols = 0
        real_slots_seen = set()
        approx_slots_seen = set()

        for sym, meta in SYMBOL_INFO.items():
            sdata = flow_state["symbols"].get(sym)
            if not sdata:
                continue
            mult = meta["mult"]
            px = sdata["price"]
            prev_s = sdata["prevSettle"] or px
            oi = sdata["lastOi"]
            chg_pct = ((px - prev_s) / prev_s * 100.0) if prev_s > 0 else 0.0

            # 逐合约当前保证金沉淀：depCap1x 为单边 1x，nomCap 为名义市值
            if use_nominal:
                total_cap_yi = to_float(sdata.get("nomCap"))
                if total_cap_yi <= 0:
                    total_cap_yi = (oi * px * mult) / 1e8
            else:
                total_cap_yi = to_float(sdata.get("depCap1x")) * dep_scale
                if total_cap_yi <= 0:
                    total_cap_yi = (oi * px * mult * meta["margin"] * dep_scale) / 1e8
            total_market_deposit += total_cap_yi

            # 分别聚合真实桶与回补估算桶，严禁混算
            grouped_cells: Dict[str, dict] = {}
            for ts, b in sdata.get("buckets", {}).items():
                gts = bucket_to_granularity(ts, granularity)
                if gts not in slot_set:
                    continue
                is_approx = bool(b.get("approx", False))
                flow_val = b["nomFlow"] if use_nominal else (b["depFlow"] * dep_scale)
                slot = grouped_cells.get(gts)
                if not slot:
                    grouped_cells[gts] = {
                        "ts": gts,
                        "p": b["p"],
                        "dOi": 0.0 if is_approx else b["dOi"],
                        "dp": b["dp"],
                        "realFlow": 0.0 if is_approx else flow_val,
                        "approxFlow": flow_val if is_approx else 0.0,
                        "hasReal": not is_approx,
                        "hasApprox": is_approx,
                    }
                else:
                    slot["p"] = b["p"]
                    slot["dp"] += b["dp"]
                    if is_approx:
                        slot["approxFlow"] += flow_val
                        slot["hasApprox"] = True
                    else:
                        slot["dOi"] += b["dOi"]
                        slot["realFlow"] += flow_val
                        slot["hasReal"] = True

            cells_list = []
            day_net_flow = 0.0
            day_d_oi = 0.0
            for idx_t, gts in enumerate(fixed_slots):
                if idx_t > current_slot_idx:
                    cells_list.append(None)
                    continue
                c = grouped_cells.get(gts)
                if c:
                    is_pure_approx = (not c["hasReal"]) and c["hasApprox"]
                    if c["hasReal"]:
                        real_slots_seen.add(gts)
                    elif c["hasApprox"]:
                        approx_slots_seen.add(gts)

                    # 热力图单元格数值：真实桶显示真实资金流，纯回补桶显示视觉热度估算
                    display_flow = c["approxFlow"] if is_pure_approx else c["realFlow"]
                    # 排行、KPI 与板块累计严格隔离回补噪声（除非显式开启 includeApprox）
                    counted_flow = (c["realFlow"] + c["approxFlow"]) if includeApprox else c["realFlow"]
                    day_net_flow += counted_flow
                    day_d_oi += c["dOi"]
                    sector_agg[meta["sector"]]["series"][idx_t] += counted_flow

                    cells_list.append({
                        "ts": gts,
                        "p": round(c["p"], 2),
                        "dOi": round(c["dOi"], 0),
                        "dp": round(c["dp"], 2),
                        "flow": round(display_flow, 4),
                        "realFlow": round(c["realFlow"], 4),
                        "nature": "量价热度" if is_pure_approx else classify_nature(c["dOi"], c["dp"]),
                        "approx": is_pure_approx,
                    })
                else:
                    cells_list.append({
                        "ts": gts,
                        "p": round(px, 2),
                        "dOi": 0,
                        "dp": 0,
                        "flow": 0.0,
                        "realFlow": 0.0,
                        "nature": "持平",
                        "approx": False,
                    })

            total_market_net_flow += day_net_flow
            if day_d_oi > 0:
                total_oi_up_symbols += 1

            sec_slot = sector_agg[meta["sector"]]
            sec_slot["totalDepositYi"] += total_cap_yi
            sec_slot["netFlowYi"] += day_net_flow
            sec_slot["symbolCount"] += 1
            if day_d_oi > 0:
                sec_slot["upOiCount"] += 1

            symbols_out.append({
                "symbol": sym,
                "name": meta["name"],
                "exchange": meta["exchange"],
                "sector": meta["sector"],
                "price": round(px, 2),
                "chgPct": round(chg_pct, 2),
                "oi": int(round(oi)),
                "dayDeltaOi": int(round(day_d_oi)),
                "totalCapYi": round(total_cap_yi, 2),
                "netFlowYi": round(day_net_flow, 3),
                "nature": classify_nature(day_d_oi, px - prev_s),
                "cells": cells_list,
            })

        sectors_out = []
        for sec in SECTORS_ORDER:
            s = sector_agg[sec]
            cum = 0.0
            cum_series: List[Optional[float]] = []
            for idx_t, v in enumerate(s["series"]):
                if idx_t > current_slot_idx:
                    cum_series.append(None)
                else:
                    cum += v
                    cum_series.append(round(cum, 3))
            dep_pct = (s["netFlowYi"] / s["totalDepositYi"] * 100.0) if s["totalDepositYi"] > 0.01 else 0.0
            sectors_out.append({
                "sector": sec,
                "totalDepositYi": round(s["totalDepositYi"], 2),
                "netFlowYi": round(s["netFlowYi"], 3),
                "flowPct": round(dep_pct, 2),
                "symbolCount": s["symbolCount"],
                "upOiCount": s["upOiCount"],
                "cumSeries": cum_series,
            })

        sectors_sorted = sorted(sectors_out, key=lambda x: x["netFlowYi"], reverse=True)
        top_sym = max(symbols_out, key=lambda x: abs(x["netFlowYi"]), default=None)

        payload = {
            "source": "sina_futures_flow_v3",
            "marginBasis": MARGIN_BASIS,
            "marginSchemaVersion": MARGIN_SCHEMA_VERSION,
            "marginRatesSignature": MARGIN_RATES_SIGNATURE,
            "marginRatesCount": flow_state["marginRatesCount"],
            "marginAsOf": CONTRACT_MARGIN_AS_OF,
            "metric": m_key,
            "granularity": granularity,
            "session": session,
            "includeApprox": includeApprox,
            "marketStatus": info["status"],
            "isFrozen": info["isFrozen"],
            "backfilled": flow_state["backfilled"],
            "realBucketCount": len(real_slots_seen),
            "approxBucketCount": len(approx_slots_seen),
            "rolloverFilteredCount": flow_state["rolloverFilteredCount"],
            "marginOverridesCount": flow_state["marginOverridesCount"],
            "tradingDay": flow_state["tradingDay"],
            "lastPollTime": flow_state["lastPollTime"],
            "lastPollMs": flow_state["lastPollMs"],
            "pollCount": flow_state["pollCount"],
            "timestamps": fixed_slots,
            "currentSlotIndex": current_slot_idx,
            "kpi": {
                "totalDepositYi": round(total_market_deposit, 1),
                "netFlowYi": round(total_market_net_flow, 2),
                "topInSector": sectors_sorted[0] if sectors_sorted else None,
                "topOutSector": sectors_sorted[-1] if sectors_sorted else None,
                "topBurstSymbol": top_sym,
                "upOiRatioPct": round((total_oi_up_symbols / max(1, len(symbols_out))) * 100.0, 1),
                "trackedCount": len(symbols_out),
            },
            "sectors": sectors_out,
            "symbols": symbols_out,
        }

        # 轻量情绪摘要：供顶部导航栏等场景秒级读取，同时驱动盘中情绪轨迹
        senti = sentiment_engine.compute(payload)
        payload["sentiment"] = {
            "ready": senti.get("ready", False),
            "score": senti.get("score"),
            "regime": senti.get("regime"),
        }
        return payload


# ==================== 情绪指数后台采样与持久化 ====================
# 口径：仅在国内商品期货有效交易时段写入盘中采样点；非交易时段最多补 1 个收盘定格点。
SENTIMENT_SNAPSHOT_DIR = os.path.join(BASE_DIR, "sentiment_snapshots")
os.makedirs(SENTIMENT_SNAPSHOT_DIR, exist_ok=True)
SENTIMENT_SCHEMA_VERSION = 1
SENTIMENT_SAMPLE_INTERVAL_SEC = 120.0


def classify_sentiment_session(hhmm: str) -> str:
    """按 HH:MM 分类交易会话；非有效交易时段返回 off。

    日盘：09:00-10:15 / 10:30-11:30 / 13:30-15:00
    夜盘：21:00-次日 02:30（覆盖 23:00 / 01:00 / 02:30 各品种收盘）
    """
    try:
        h = int(str(hhmm)[:2])
        m = int(str(hhmm)[3:5])
    except Exception:
        return "off"
    t = h * 60 + m
    if t >= 21 * 60 or t <= 2 * 60 + 30:
        return "night"
    if 9 * 60 <= t <= 10 * 60 + 15:
        return "am1"
    if 10 * 60 + 30 <= t <= 11 * 60 + 30:
        return "am2"
    if 13 * 60 + 30 <= t <= 15 * 60:
        return "pm"
    return "off"


def _series_item(row: dict) -> dict:
    sub = row.get("subScores") or {}
    return {
        "ts": row.get("ts"),
        "session": row.get("session") or classify_sentiment_session(str(row.get("ts") or "")),
        "sentiment": row.get("score"),
        "score": row.get("score"),
        "weightedChgPct": row.get("weightedChgPct"),
        "regime": row.get("regime"),
        "kind": row.get("kind") or "sample",
        "closeTag": row.get("closeTag"),
        "subScores": {
            "priceMomentum": sub.get("priceMomentum"),
            "capitalBehavior": sub.get("capitalBehavior"),
            "marketBreadth": sub.get("marketBreadth"),
        },
    }


class SentimentSnapshotStore:
    """按交易日归档情绪快照：序列用于绘图，最后一条完整快照用于盘后/断线回退。"""

    def __init__(self, directory: str):
        self.directory = directory
        self._lock = threading.Lock()
        self.series: List[dict] = []
        self.latest: Optional[dict] = None
        self.series_day = ""
        self.latest_day = ""
        self.source = "empty"
        self.last_sample_ts = ""
        self.close_done = set()

    def _path(self, day: str) -> str:
        return os.path.join(self.directory, f"sentiment_{day}.jsonl")

    @staticmethod
    def _valid_row(row: dict) -> bool:
        sess = str(row.get("session") or "")
        if sess in ("am1", "am2", "pm", "night", "close"):
            return True
        return classify_sentiment_session(str(row.get("ts") or "")) != "off"

    @staticmethod
    def _read_file(path: str) -> List[dict]:
        rows: List[dict] = []
        try:
            with open(path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    if isinstance(obj, dict):
                        rows.append(obj)
        except Exception:
            pass
        return rows

    def load(self, day: str) -> bool:
        """优先加载当前交易日文件；无数据时回退到最近一个有效交易日归档。"""
        rows: List[dict] = []
        src_day = day
        path = self._path(day)
        if os.path.exists(path):
            rows = self._read_file(path)
        if not rows:
            for fp in sorted(glob.glob(os.path.join(self.directory, "sentiment_*.jsonl")), reverse=True):
                if os.path.basename(fp) == os.path.basename(path):
                    continue
                candidate = self._read_file(fp)
                if candidate:
                    rows = candidate
                    m = re.search(r"sentiment_(\d{8})\.jsonl$", os.path.basename(fp))
                    src_day = m.group(1) if m else ""
                    break

        clean = [r for r in rows if self._valid_row(r)]
        clean.sort(key=lambda x: session_minute_offset(str(x.get("ts") or "00:00")))
        dedup: Dict[str, dict] = {}
        for r in clean:
            ts = str(r.get("ts") or "")
            if ts:
                dedup[ts] = r
        ordered = [dedup[k] for k in sorted(dedup.keys(), key=session_minute_offset)]
        series = [_series_item(r) for r in ordered if isinstance(r.get("score"), (int, float))]
        latest = dict(ordered[-1]) if ordered else None
        if latest is not None:
            latest.pop("intradaySeries", None)

        with self._lock:
            self.series = series
            self.series_day = str((latest or {}).get("tradingDay") or src_day or "")
            self.latest = latest
            self.latest_day = self.series_day
            self.last_sample_ts = series[-1]["ts"] if series else ""
            self.source = "persisted" if series else "empty"
        if series:
            print(f"[情绪归档] 已加载 {self.series_day or src_day} 快照 {len(series)} 点"
                  f"{'（最近有效交易日回退）' if src_day and src_day != day else ''}")
        return bool(series)

    def append(self, snapshot: dict) -> bool:
        day = str(snapshot.get("tradingDay") or "")
        ts = str(snapshot.get("ts") or "")
        if not day or not ts:
            return False
        with self._lock:
            if self.series_day == day and any(x.get("ts") == ts for x in self.series):
                return False
        row = dict(snapshot)
        row.pop("intradaySeries", None)
        row["schemaVersion"] = SENTIMENT_SCHEMA_VERSION
        try:
            with open(self._path(day), "a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        except Exception as e:
            safe_io.log_data_error(self._path(day), f"sentiment append write failed: {e}", row)
            return False
        with self._lock:
            if self.series_day != day:
                self.series = []
                self.series_day = day
            self.series.append(_series_item(row))
            self.series.sort(key=lambda x: session_minute_offset(str(x.get("ts") or "00:00")))
            self.latest = row
            self.latest_day = day
            self.last_sample_ts = ts
            self.source = "persisted"
        return True

    def has_close(self, day: str, tag: str) -> bool:
        key = f"{day}:{tag}"
        with self._lock:
            if key in self.close_done:
                return True
            if self.series_day == day:
                return any(
                    r.get("kind") == "close" and (r.get("closeTag") or tag) == tag
                    for r in self.series
                )
        return False

    def mark_close(self, day: str, tag: str):
        with self._lock:
            self.close_done.add(f"{day}:{tag}")

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "series": list(self.series),
                "latest": dict(self.latest) if self.latest else None,
                "seriesDay": self.series_day,
                "latestDay": self.latest_day,
                "source": self.source,
                "lastSampleTs": self.last_sample_ts,
            }


sentiment_store = SentimentSnapshotStore(SENTIMENT_SNAPSHOT_DIR)


def build_sentiment_snapshot(trading_day: str, session: str, kind: str) -> Optional[dict]:
    """从当前资金流快照计算一份完整情绪快照（真实数据，不生成仿真值）。"""
    flow_payload = get_flow_snapshot(granularity=5, metric="deposit2x", session="full", includeApprox=False)
    senti = sentiment_engine.compute(flow_payload)
    if not senti.get("ready"):
        return None
    clock = str(senti.get("timestamp") or flow_payload.get("lastPollTime") or datetime.now().strftime("%H:%M:%S"))
    ts = clock[:5] if len(clock) >= 5 else datetime.now().strftime("%H:%M")
    snap = dict(senti)
    snap.pop("intradaySeries", None)
    snap.update({
        "tradingDay": trading_day,
        "date": f"{trading_day[:4]}-{trading_day[4:6]}-{trading_day[6:]}",
        "ts": ts,
        "session": session,
        "kind": kind,
        "capturedAt": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "source": "flow_bridge_background",
    })
    return snap


def sentiment_sampling_loop():
    """后台情绪采样：交易时段每 2 分钟落盘一次；收盘后仅补 1 个定格点。"""
    time.sleep(10.0)
    last_attempt = 0.0
    while True:
        try:
            info = get_trading_day_info()
            day = info["tradingDay"]
            with state_lock:
                data_day = str(flow_state.get("tradingDay") or "") or day
            now = datetime.now()
            hhmm = now.strftime("%H:%M")
            sess = classify_sentiment_session(hhmm) if info["isTrading"] else "off"

            if info["isFrozen"]:
                # 仅在实际收盘后的时间窗补 1 个定格点；节假日/周末冻结不生成任何新点
                if hhmm <= "03:00":
                    close_tag = "night"
                elif "15:00" <= hhmm < "21:00":
                    close_tag = "day"
                else:
                    close_tag = ""
                # 若缓存数据属于更早交易日且已有更新的归档，禁止用旧数据覆盖新序列
                store_state = sentiment_store.snapshot()
                stale_old_day = bool(
                    data_day and data_day != day
                    and store_state.get("seriesDay")
                    and store_state.get("seriesDay") != data_day
                )
                if close_tag and not stale_old_day and not sentiment_store.has_close(data_day, close_tag):
                    snap = build_sentiment_snapshot(data_day, "close", "close")
                    if snap:
                        snap["closeTag"] = close_tag
                        # 仅在落盘成功时标记 close_done，避免写失败后该定格点永远不再重试
                        if sentiment_store.append(snap):
                            sentiment_store.mark_close(data_day, close_tag)
                        else:
                            print(f"[情绪] 收盘定格点落盘失败（已记 logs/data_error.log）: {data_day} {close_tag}")
                time.sleep(30.0)
                continue

            if sess != "off" and (time.time() - last_attempt) >= SENTIMENT_SAMPLE_INTERVAL_SEC:
                snap = build_sentiment_snapshot(data_day, sess, "sample")
                if snap:
                    if not sentiment_store.append(snap):
                        print(f"[情绪] 采样点落盘失败（已记 logs/data_error.log）: {data_day} {sess}")
                last_attempt = time.time()
            time.sleep(20.0)
        except Exception:
            time.sleep(20.0)


def _sentiment_response(info: dict, store_state: dict, live: Optional[dict]) -> dict:
    """组装情绪接口响应：完整快照 + 标准化双序列（ts/session/sentiment）。"""
    day = info["tradingDay"]
    latest = live if (live and live.get("ready")) else store_state.get("latest")
    series = list(store_state.get("series") or [])
    series_day = store_state.get("seriesDay") or ""
    source = store_state.get("source") or "empty"

    if not latest:
        return {
            "ready": False,
            "timestamp": "--:--:--",
            "score": None,
            "regime": "无数据",
            "intradaySeries": series,
            "seriesDay": series_day,
            "seriesDate": f"{series_day[:4]}-{series_day[4:6]}-{series_day[6:]}" if len(series_day) == 8 else "",
            "snapshotDate": "",
            "fallback": False,
            "isTrading": info["isTrading"],
            "isFrozen": info["isFrozen"],
            "marketStatus": info["status"],
            "sampleIntervalSec": int(SENTIMENT_SAMPLE_INTERVAL_SEC),
            "source": "empty",
        }

    out = dict(latest)
    out.pop("intradaySeries", None)
    out["ready"] = True

    # 盘中实时点 / 冷启动冻结快照：只并入返回序列，不直接落盘（落盘由后台采样器统一负责）
    live_ok = bool(live and live.get("ready") and (info["isTrading"] or live.get("kind") == "close"))
    if live_ok:
        live_ts = str(live.get("ts") or "")
        live_day = str(live.get("tradingDay") or day)
        if live_ts:
            if series_day != live_day:
                series = []
                series_day = live_day
            if not any(x.get("ts") == live_ts for x in series):
                series.append(_series_item(live))
                series.sort(key=lambda x: session_minute_offset(str(x.get("ts") or "00:00")))
            source = "live" if info["isTrading"] else str(live.get("source") or "frozen_cache")
        out["ts"] = live.get("ts")
        out["session"] = live.get("session")

    snap_day = str(out.get("tradingDay") or "")
    out["intradaySeries"] = series
    out["seriesDay"] = series_day
    out["seriesDate"] = f"{series_day[:4]}-{series_day[4:6]}-{series_day[6:]}" if len(series_day) == 8 else ""
    out["snapshotDate"] = f"{snap_day[:4]}-{snap_day[4:6]}-{snap_day[6:]}" if len(snap_day) == 8 else (out.get("date") or "")
    out["snapshotTradingDay"] = snap_day
    out["fallback"] = bool(snap_day and snap_day != day) or bool(series_day and series_day != day)
    out["isTrading"] = info["isTrading"]
    out["isFrozen"] = info["isFrozen"]
    out["marketStatus"] = info["status"]
    out["sampleIntervalSec"] = int(SENTIMENT_SAMPLE_INTERVAL_SEC)
    out["lastSampleTs"] = store_state.get("lastSampleTs") or (series[-1]["ts"] if series else "")
    out["source"] = ("live" if info["isTrading"] else str((live or {}).get("source") or "frozen_cache")) if live_ok else source
    return out


@app.get("/api/sentiment")
def get_market_sentiment(
    includeApprox: bool = Query(False, description="是否将回补热度估算纳入情绪计算(默认仅真实 ΔOI)"),
):
    """全市场商品情绪指数：资金加权涨跌 40% + 四象限资金行为 35% + 市场广度 25%

    盘中返回实时值并合并持久化序列；盘后/断线/刷新自动回退到最近一次有效交易时段完整快照。
    """
    info = get_trading_day_info()
    day = info["tradingDay"]
    store_state = sentiment_store.snapshot()
    live = None
    if info["isTrading"] or store_state.get("latest") is None:
        flow_payload = get_flow_snapshot(granularity=5, metric="deposit2x", session="full", includeApprox=includeApprox)
        senti = sentiment_engine.compute(flow_payload)
        if senti.get("ready"):
            live = dict(senti)
            clock = str(live.get("timestamp") or flow_payload.get("lastPollTime") or "")
            with state_lock:
                data_day = str(flow_state.get("tradingDay") or "") or day
            live.update({
                "tradingDay": data_day,
                "date": f"{data_day[:4]}-{data_day[4:6]}-{data_day[6:]}",
                "ts": clock[:5] if len(clock) >= 5 else datetime.now().strftime("%H:%M"),
                "session": classify_sentiment_session(clock[:5]) if info["isTrading"] else "close",
                "kind": "live" if info["isTrading"] else "close",
                "capturedAt": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "source": "flow_bridge_live" if info["isTrading"] else "frozen_cache",
            })
    return _sentiment_response(info, store_state, live)


@app.get("/api/flow/daily")
def get_flow_daily(
    metric: str = Query("deposit2x", description="资金口径: deposit2x | deposit1x | nominal"),
    includeApprox: bool = Query(False, description="是否叠加回补热度估算(默认仅真实 ΔOI)"),
    limit: int = Query(60, ge=5, le=250, description="返回最近多少个交易日"),
):
    """按交易日聚合的日度净流与累计曲线（全市场 + 7 大板块）"""
    m_key = str(metric).lower()
    if m_key == "nominal":
        use_nominal, scale = True, 1.0
    elif m_key in ("deposit1x", "deposit"):
        use_nominal, scale = False, 1.0
    else:
        m_key = "deposit2x"
        use_nominal, scale = False, 2.0

    with state_lock:
        today_day = flow_state["tradingDay"]
        today_summary = summarize_flow_symbols(flow_state["symbols"]) if flow_state["symbols"] else None

    records: Dict[str, dict] = {}
    for fp in sorted(glob.glob(os.path.join(BASE_DIR, "flow_daily_*.json"))):
        m = re.search(r"flow_daily_(\d{8})\.json$", fp)
        if not m:
            continue
        try:
            with open(fp, "r", encoding="utf-8") as f:
                data = json.load(f)
            # 只纳入全合约加权 + 同一保证金口径的日度记录，旧口径历史不混入累计
            if int(data.get("schemaVersion", 0)) != CACHE_SCHEMA_VERSION:
                continue
            if int(data.get("marginSchemaVersion", 0)) != MARGIN_SCHEMA_VERSION:
                continue
            if data.get("marginRatesSignature") != MARGIN_RATES_SIGNATURE:
                continue
            records[m.group(1)] = data
        except Exception:
            continue
    if today_summary:
        records[today_day] = {
            "tradingDay": today_day,
            "schemaVersion": CACHE_SCHEMA_VERSION,
            "basis": CACHE_BASIS,
            "marginSchemaVersion": MARGIN_SCHEMA_VERSION,
            "marginBasis": MARGIN_BASIS,
            "marginRatesSignature": MARGIN_RATES_SIGNATURE,
            **today_summary,
        }

    days = sorted(records.keys())[-limit:]

    def _pick(node: dict) -> float:
        if not node:
            return 0.0
        v = to_float(node.get("nom")) if use_nominal else to_float(node.get("dep1x"))
        if includeApprox:
            v += to_float(node.get("approxNom")) if use_nominal else to_float(node.get("approxDep1x"))
        return v * scale if not use_nominal else v

    def _cum(arr: List[float]) -> List[float]:
        out, acc = [], 0.0
        for v in arr:
            acc += v
            out.append(round(acc, 3))
        return out

    market_daily = [round(_pick(records[d].get("market", {})), 3) for d in days]
    sectors_out = []
    for sec in SECTORS_ORDER:
        daily = [round(_pick((records[d].get("sectors") or {}).get(sec, {})), 3) for d in days]
        sectors_out.append({
            "sector": sec,
            "daily": daily,
            "cum": _cum(daily),
            "total": round(sum(daily), 3),
        })

    return {
        "source": "flow_daily_v2",
        "schemaVersion": CACHE_SCHEMA_VERSION,
        "basis": CACHE_BASIS,
        "marginSchemaVersion": MARGIN_SCHEMA_VERSION,
        "marginBasis": MARGIN_BASIS,
        "marginRatesSignature": MARGIN_RATES_SIGNATURE,
        "marginAsOf": CONTRACT_MARGIN_AS_OF,
        "metric": m_key,
        "includeApprox": includeApprox,
        "tradingDay": today_day,
        "count": len(days),
        "days": [f"{d[:4]}-{d[4:6]}-{d[6:]}" for d in days],
        "market": {"daily": market_daily, "cum": _cum(market_daily), "total": round(sum(market_daily), 3)},
        "sectors": sectors_out,
    }


def startup_init():
    global MARGIN_RATES_SIGNATURE
    floor_cnt = load_margin_rates()
    contract_cnt = load_contract_margins()
    ov_cnt = load_margin_overrides()
    MARGIN_RATES_SIGNATURE = compute_margin_signature()
    flow_state["marginRatesCount"] = contract_cnt
    flow_state["marginOverridesCount"] = ov_cnt
    info = get_trading_day_info()
    print(
        f"\n[启动] 全市场商品期货资金流向独立服务 v3.0 "
        f"(端口 8766 | 交易日 {info['tradingDay']} | 状态 {info['status']} | "
        f"保证金基准=逐合约当前 {contract_cnt}个合约 | 品种兜底={floor_cnt}项 | 手工覆盖={ov_cnt}项)"
    )
    loaded = load_today_cache(info)
    if loaded:
        # 保证金口径迁移后立刻落盘，并同步刷新当日日度汇总
        save_cache_if_needed(force=True)
    # 恢复最近有效交易日的情绪快照与盘中序列（盘后/断线/刷新仍可完整展示）
    sentiment_store.load(info["tradingDay"])

    if not loaded or not info["isFrozen"]:
        res = poll_once(force_snapshot=(not loaded))
        if res.get("ok"):
            print(f"[首帧采集] 状态={res.get('status')} | 品种={res.get('count')} | 耗时={res.get('ms', 0)}ms")
        else:
            print(f"[首帧采集异常] {res.get('error')}")
    else:
        print(f"[收盘冻结] 当前为非交易时段 ({info['status']})，已保留 {flow_state['tradingDay']} 完整冻结数据，待新交易日自动重置。")

    if info["status"] != "PRE_OPEN":
        threading.Thread(target=backfill_from_sina_5m, daemon=True).start()

    threading.Thread(target=bootstrap_daily_summaries, daemon=True).start()
    threading.Thread(target=background_poller, daemon=True).start()
    threading.Thread(target=sentiment_sampling_loop, daemon=True, name="SentimentSampler").start()
    print("[接口] 健康检查: http://127.0.0.1:8766/health")
    print("[接口] 资金热力: http://127.0.0.1:8766/api/flow?granularity=5&metric=deposit2x&session=full&includeApprox=false\n")


if __name__ == "__main__":
    import uvicorn

    def _handle_sig(_sig, _frame):
        flush_on_exit()
        raise SystemExit(0)

    signal.signal(signal.SIGINT, _handle_sig)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_sig)

    startup_init()
    uvicorn.run(app, host="127.0.0.1", port=8766)