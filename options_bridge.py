import os
import io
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
import sys
import glob
import json
import math
import time
import hashlib
import sqlite3
import calendar
import threading
import email.utils
from collections import OrderedDict
from datetime import datetime, date, timedelta
from typing import Dict, List, Optional, Tuple
from concurrent.futures import ThreadPoolExecutor, ProcessPoolExecutor, as_completed

import numpy as np
from scipy.stats import norm
from scipy.optimize import brentq
from fastapi import FastAPI, Query, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.staticfiles import StaticFiles

from commodity_vix import CommodityVixScheduler, compute_symbol_vix30

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)
from core_common import exchange_store as _exchange_store
from core_common import instrument_master as _instrument_master
from core_common import trading_calendar as _trading_calendar
from core_common import eod_flow as _eod_flow
from core_common import ops_alert as _ops_alert
# 情绪行为权重与实时情绪引擎共用同一套四象限权重，避免历史回算口径漂移
from sentiment_engine import BEHAVIOR_WEIGHTS as _SENT_BEHAVIOR_WEIGHTS
SNAPSHOT_DIR = os.path.join(BASE_DIR, "surface_snapshots")
os.makedirs(SNAPSHOT_DIR, exist_ok=True)
SURFACE_HIST_DIR = os.path.join(BASE_DIR, "surface_hist")
TS_DIR = os.path.join(BASE_DIR, "data", "ts")
TS_UNIFIED_DIR = os.path.join(TS_DIR, "unified")
TS_SNAPSHOT_DB = os.path.join(TS_DIR, "ts_snapshots.sqlite3")
OPT_HIST_DB = os.path.join(TS_DIR, "option_hist.sqlite3")

# ================================================================
# 期限结构 × 仓单 本地缓存（从旧版 term-structure 工具迁移）
# 数据来源: data/ts/wr/*.jsonl + data/ts/history/*.jsonl
# 旧版工具已稳定运行 511 交易日 × 74 品种 × 四所，无 AKShare 波动
# ================================================================
_TS_CACHE = {
    "receipt": {},       # symbol -> [ {d, ex, c, q, ch, reg, u} ]
    "receipt_by_date": {},# symbol -> date -> record  (快速查当日)
    "delivery_daily": {},# symbol -> [ {d, ex, c, con, q, a, eq, ea, u} ]
    "delivery_monthly": {}, # symbol -> [ {m, ex, c, q, a, src, u} ]  CZCE
    "efp": {},           # symbol -> [ {d, ex, c, con, q, u} ]
    "history": {},       # symbol -> [ 合约日K合并 ]
    "manifest": None,    # data/wr/manifest.json
    "loadedAt": None,
    "wr_range": {"first": None, "last": None, "days": 0},
}
_TS_LOCK = threading.RLock()

# 缓存热重载元信息：签名由 wr/*.jsonl + history/*.jsonl 的 mtime/size 计算
_TS_CACHE_STATE = {
    "signature": None,
    "checkedAt": 0.0,
    "loadedAt": None,
    "version": 0,
    "files": 0,
}
_TS_CACHE_CHECK_INTERVAL = 10.0


def _ts_cache_files() -> List[str]:
    ts_dir = os.path.join(BASE_DIR, "data", "ts")
    wr_dir = os.path.join(ts_dir, "wr")
    hist_dir = os.path.join(ts_dir, "history")
    files: List[str] = []
    files.extend(sorted(glob.glob(os.path.join(wr_dir, "*.jsonl"))))
    manifest = os.path.join(wr_dir, "manifest.json")
    if os.path.exists(manifest):
        files.append(manifest)
    files.extend(sorted(glob.glob(os.path.join(hist_dir, "*.jsonl"))))
    return files


def _ts_cache_signature() -> str:
    h = hashlib.sha1()
    files = _ts_cache_files()
    for path in files:
        try:
            st = os.stat(path)
            h.update(f"{os.path.basename(path)}:{st.st_mtime_ns}:{st.st_size}|".encode("utf-8"))
        except OSError:
            h.update(f"{os.path.basename(path)}:missing|".encode("utf-8"))
    # SQLite 官方 EOD 更新也应触发缓存版本变化（便于 /api/admin/reload-cache 观测）
    try:
        h.update(("db:" + _exchange_store.db_signature()).encode("utf-8"))
    except Exception:
        pass
    return h.hexdigest()


def _ts_load_jsonl(path: str) -> List[dict]:
    rows = []
    if not os.path.exists(path):
        return rows
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line: continue
            try:
                rows.append(json.loads(line))
            except Exception: continue
    return rows


def preload_ts_cache():
    """bridge 启动时预加载仓单 + 历史K缓存；构建完成后原子 swap 到 _TS_CACHE。

    注意：_TS_CACHE 对象本身必须保持不变（advisor_bridge 持有其引用），
    因此使用 clear/update 原地替换，而不是重新绑定变量。
    """
    ts_dir = os.path.join(BASE_DIR, "data", "ts")
    wr_dir = os.path.join(ts_dir, "wr")
    hist_dir = os.path.join(ts_dir, "history")
    if not os.path.isdir(wr_dir):
        print(f"[TS缓存] data/ts/wr 不存在，跳过（可用旧版 fetch_wr.py 重建）")
        return

    signature = _ts_cache_signature()
    new_cache = {
        "receipt": {},
        "receipt_by_date": {},
        "delivery_daily": {},
        "delivery_monthly": {},
        "efp": {},
        "history": {},
        "manifest": None,
        "loadedAt": None,
        "wr_range": {"first": None, "last": None, "days": 0},
    }

    # 1. manifest
    mpath = os.path.join(wr_dir, "manifest.json")
    if os.path.exists(mpath):
        try:
            with open(mpath, "r", encoding="utf-8") as f:
                new_cache["manifest"] = json.load(f)
            rng = (new_cache["manifest"] or {}).get("range", {})
            new_cache["wr_range"] = {
                "first": rng.get("receipt_first"),
                "last": rng.get("receipt_last"),
                "days": rng.get("receipt_days", 0),
            }
        except Exception as e:
            print(f"[TS缓存] manifest 读取失败: {e}")

    # 2. receipt.jsonl
    rec_rows = _ts_load_jsonl(os.path.join(wr_dir, "receipt.jsonl"))
    rec_by_sym: Dict[str, List[dict]] = {}
    rec_by_sym_date: Dict[str, Dict[str, dict]] = {}
    for r in rec_rows:
        sym = r.get("c", "?").upper()
        rec_by_sym.setdefault(sym, []).append(r)
        rec_by_sym_date.setdefault(sym, {})[r.get("d")] = r
    for sym in rec_by_sym:
        rec_by_sym[sym].sort(key=lambda x: x.get("d", ""))
    new_cache["receipt"] = rec_by_sym
    new_cache["receipt_by_date"] = rec_by_sym_date

    # 3. delivery.jsonl
    dl_rows = _ts_load_jsonl(os.path.join(wr_dir, "delivery.jsonl"))
    dl_daily: Dict[str, List[dict]] = {}
    dl_monthly: Dict[str, List[dict]] = {}
    for r in dl_rows:
        sym = r.get("c", "?").upper()
        if "m" in r and "d" not in r:
            dl_monthly.setdefault(sym, []).append(r)
        else:
            dl_daily.setdefault(sym, []).append(r)
    for sym in dl_daily:
        dl_daily[sym].sort(key=lambda x: x.get("d", ""))
    for sym in dl_monthly:
        dl_monthly[sym].sort(key=lambda x: x.get("m", ""))
    new_cache["delivery_daily"] = dl_daily
    new_cache["delivery_monthly"] = dl_monthly

    # 4. efp.jsonl
    efp_rows = _ts_load_jsonl(os.path.join(wr_dir, "efp.jsonl"))
    efp_by_sym: Dict[str, List[dict]] = {}
    for r in efp_rows:
        sym = r.get("c", "?").upper()
        efp_by_sym.setdefault(sym, []).append(r)
    for sym in efp_by_sym:
        efp_by_sym[sym].sort(key=lambda x: x.get("d", ""))
    new_cache["efp"] = efp_by_sym

    # 5. history/*.jsonl
    if os.path.isdir(hist_dir):
        hist_cache: Dict[str, dict] = {}
        for fname in os.listdir(hist_dir):
            if not fname.endswith(".jsonl"): continue
            sym = fname[:-5].upper()
            sym_records = []
            seen = set()
            for line in _ts_load_jsonl(os.path.join(hist_dir, fname)):
                data_list = line.get("data", [])
                for bar in data_list:
                    td = bar.get("trade_date", "")
                    key = (td,)
                    if td and key not in seen:
                        seen.add(key)
                        sym_records.append((td, bar.get("close"), bar.get("open_interest")))
            sym_records.sort()
            hist_cache[sym] = {td: {"close": c, "oi": oi} for td, c, oi in sym_records if c is not None}
        new_cache["history"] = hist_cache

    new_cache["loadedAt"] = datetime.now().isoformat(timespec="seconds")

    with _TS_LOCK:
        _TS_CACHE.clear()
        _TS_CACHE.update(new_cache)
        _TS_CACHE_STATE.update({
            "signature": signature,
            "checkedAt": time.time(),
            "loadedAt": new_cache["loadedAt"],
            "version": int(_TS_CACHE_STATE.get("version") or 0) + 1,
            "files": len(_ts_cache_files()),
        })

    n_rec = sum(len(v) for v in new_cache["receipt"].values())
    n_dl = sum(len(v) for v in new_cache["delivery_daily"].values()) + sum(len(v) for v in new_cache["delivery_monthly"].values())
    n_efp = sum(len(v) for v in new_cache["efp"].values())
    n_hist = len(new_cache["history"])
    wr_first = new_cache["wr_range"]["first"]
    wr_last = new_cache["wr_range"]["last"]
    print(
        f"[TS缓存OK] receipt={n_rec}行 / delivery={n_dl} / efp={n_efp} / hist品种={n_hist} "
        f"| 仓单范围 {wr_first} → {wr_last} | ver={_TS_CACHE_STATE['version']} sig={signature[:10]}"
    )


def maybe_reload_ts_cache(force: bool = False, min_interval: Optional[float] = None) -> bool:
    """检测 wr/history 文件是否变化，自动热重载 _TS_CACHE。

    返回 True 表示发生了重载。交互接口在读取缓存前调用即可，正常情况下
    只有文件 mtime 变化后才会真正解析，日常开销仅为一次 glob+stat。
    """
    now = time.time()
    interval = _TS_CACHE_CHECK_INTERVAL if min_interval is None else float(min_interval)
    if not force and now - float(_TS_CACHE_STATE.get("checkedAt") or 0.0) < interval:
        return False
    sig = _ts_cache_signature()
    changed = force or sig != _TS_CACHE_STATE.get("signature")
    if changed:
        print(f"[TS缓存] 检测到数据资产变化，执行热重载 (force={force})")
        preload_ts_cache()
        return True
    _TS_CACHE_STATE["checkedAt"] = now
    return False


def _ts_cache_meta() -> dict:
    with _TS_LOCK:
        return {
            "signature": _TS_CACHE_STATE.get("signature"),
            "checkedAt": _TS_CACHE_STATE.get("checkedAt"),
            "loadedAt": _TS_CACHE.get("loadedAt"),
            "version": _TS_CACHE_STATE.get("version"),
            "files": _TS_CACHE_STATE.get("files"),
            "wrRange": _TS_CACHE.get("wr_range"),
        }


def _ts_symbol_map(sym: str) -> str:
    """旧版 history 文件用 2 位字母 (P/JM)，直接 upper() 就对"""
    return sym.upper()


def _ts_latest_receipt(sym: str) -> Optional[dict]:
    """取某品种最新一条仓单记录"""
    rec = _TS_CACHE["receipt_by_date"].get(sym.upper(), {})
    if not rec: return None
    latest_key = max(rec.keys())
    return rec[latest_key]


def _ts_receipt_range(sym: str, start: str, end: str) -> List[dict]:
    """取某品种 [start, end] 区间仓单序列（闭区间，d 为 "YYYY-MM-DD" 格式）"""
    rows = _TS_CACHE["receipt"].get(sym.upper(), [])
    return [r for r in rows if start <= r.get("d", "") <= end]


_TS_HISTORY_SOURCE = threading.local()


def _ts_history_bars(sym: str, days: int = 60) -> List[dict]:
    """取某品种主力历史K（最新 days 个交易日）。

    优先使用 SQLite 官方 EOD（按每日持仓量最大合约识别主力），
    SQLite 不可用时回退旧版 data/ts/history/*.jsonl 缓存。
    """
    # 1) 官方 EOD 单一事实源
    try:
        payload = _exchange_store.read_symbol_history(sym)
        rows_by_date = payload.get("rows") or {}
        dates = sorted(rows_by_date.keys())[-days:]
        out = []
        for d in dates:
            arr = rows_by_date.get(d) or []
            if not arr:
                continue
            main = max(arr, key=lambda r: (r.get("oi") or 0))
            close = main.get("price")
            if close is None:
                close = main.get("settle")
            out.append({"date": d, "close": close, "oi": main.get("oi")})
        if out:
            _TS_HISTORY_SOURCE.value = "sqlite_exchange_eod"
            return out
    except Exception as e:
        print(f"[TS历史] SQLite 读取失败，回退旧缓存: {e}")

    # 2) 旧版本地缓存
    hist = _TS_CACHE["history"].get(sym.upper(), {})
    if not hist:
        _TS_HISTORY_SOURCE.value = "unavailable"
        return []
    dates = sorted(hist.keys())[-days:]
    out = []
    for d in dates:
        bar = hist[d]
        out.append({
            "date": f"{d[:4]}-{d[4:6]}-{d[6:8]}",
            "close": bar.get("close"),
            "oi": bar.get("oi"),
        })
    _TS_HISTORY_SOURCE.value = "local_ts_cache"
    return out


app = FastAPI(title="Commodity Options 3D IV Surface Bridge v6.0 (Institutional Quant Edition)")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)
# JSON 历史接口体积较大（单品种 400~800KB），开启 Gzip 降低本地传输与前端解析开销
app.add_middleware(GZipMiddleware, minimum_size=1024)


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
        # 郑商所期权接口的 product 不带 _o 后缀，其余交易所需要（否则返回空报价）
        "sina_product": sym.lower() if ex == "CZCE" else f"{sym.lower()}_o",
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

# 昨结算/昨收价缓存：同一交易日内该字段不变，重复刷新时避免重复请求新浪
PREV_PX_CACHE: Dict[str, Tuple[float, float]] = {}
PREV_PX_CACHE_TTL = 600.0
_prev_px_lock = threading.Lock()

# 合约列表缓存：日内合约挂牌结构稳定，避免每次刷新都抓列表页
_DISCOVERY_CACHE: Dict[str, Tuple[float, str, str, list]] = {}
DISCOVERY_CACHE_TTL = 600.0

# 快照归档类型：intraday=盘中按需快照，eod=收盘批量归档（仅 eod 参与隐波分位计算）
# 用线程局部标记，避免批量归档期间把并发用户请求的快照也误标成 eod
_archive_local = threading.local()


def archive_kind() -> str:
    return getattr(_archive_local, "kind", "intraday")

# 昨收由行情行涨跌幅反推（新浪期权接口无昨收字段，hq 接口也不返回期权）；
# 有真实收盘归档时优先使用归档，反推仅作无归档时的兜底
ALLOW_PREV_BACKFILL = True

# 定价属于 CPU 密集型，多线程受 GIL 限制，改用常驻进程池并行各到期月计算
_PROC_POOL = None
_PROC_POOL_LOCK = threading.Lock()


def get_proc_pool() -> ProcessPoolExecutor:
    global _PROC_POOL
    with _PROC_POOL_LOCK:
        if _PROC_POOL is None:
            workers = max(1, min(6, (os.cpu_count() or 4) - 1))
            _PROC_POOL = ProcessPoolExecutor(max_workers=workers)
        return _PROC_POOL


def prewarm_proc_pool():
    """启动时预热定价进程池，避免首个曲面请求承担进程创建开销"""
    try:
        get_proc_pool().submit(os.getpid).result(timeout=120)
        print("[并行] 定价进程池已就绪")
    except Exception as e:
        print(f"[并行] 进程池预热失败（不影响使用）: {e}")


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


# 新浪交易所代码 -> 标准交易所代码
_SINA_EX_TO_EXCHANGE = {
    "dce": "DCE", "shfe": "SHFE", "ine": "INE", "czce": "CZCE", "gfex": "GFEX",
}

# CTP 官方期权到期日（最后交易日）映射：内存 + 磁盘日缓存，彻底摆脱手工推算误差
_CTP_EXPIRY_CACHE: Dict[str, object] = {"date": None, "map": None}


def get_official_expiry_map() -> Dict[Tuple[str, str, str], str]:
    """
    返回 {(交易所, 品种, yymm): 'YYYY-MM-DD'}，来自 AKShare CTP 合约信息的官方「最后交易日」。
    按自然日缓存：内存一份 + macro_cache/ctp_expiry_map_YYYYMMDD.json 一份，缺失/异常时返回空字典，
    调用方自动回退到 estimate_expiry_info 规则兜底。
    """
    today_key = date.today().strftime("%Y%m%d")
    if _CTP_EXPIRY_CACHE["date"] == today_key and _CTP_EXPIRY_CACHE["map"] is not None:
        return _CTP_EXPIRY_CACHE["map"]  # type: ignore[return-value]

    emap: Dict[Tuple[str, str, str], str] = {}
    cache_path = os.path.join(BASE_DIR, "macro_cache", f"ctp_expiry_map_{today_key}.json")
    try:
        if os.path.exists(cache_path):
            with open(cache_path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            emap = {tuple(k.split("|", 2)): v for k, v in raw.items()}  # type: ignore
    except Exception:
        emap = {}

    if not emap:
        try:
            import akshare as ak  # 延迟导入，避免无 akshare 环境直接崩溃
            import pandas as pd
            df = ak.option_contract_info_ctp()
            for _, r in df.iterrows():
                ex = str(r["交易所ID"])
                if ex not in _SINA_EX_TO_EXCHANGE.values():
                    continue
                pid = str(r["品种ID"])
                cid = str(r["合约ID"])
                ltd = r["最后交易日"]
                if ex == "CZCE":
                    mm = re.match(r"^([A-Z]+)", cid)
                    sym = mm.group(1) if mm else ""
                else:
                    sym = pid[:-2].upper() if pid.endswith("_o") else ""
                if not sym:
                    continue
                dm = re.match(r"^[A-Za-z]+(\d{3,4})", cid)
                if not dm:
                    continue
                yymm = normalize_yymm(dm.group(1))
                try:
                    d = pd.to_datetime(ltd).date()
                except Exception:
                    continue
                emap[(ex, sym, yymm)] = d.isoformat()
            if emap:
                os.makedirs(os.path.dirname(cache_path), exist_ok=True)
                with open(cache_path, "w", encoding="utf-8") as f:
                    json.dump({f"{k[0]}|{k[1]}|{k[2]}": v for k, v in emap.items()}, f, ensure_ascii=False)
        except Exception as e:
            print(f"[CTP到期日] 官方数据加载失败，将使用规则兜底: {e!r}")
            emap = {}

    _CTP_EXPIRY_CACHE["date"] = today_key
    _CTP_EXPIRY_CACHE["map"] = emap
    return emap


def resolve_expiry_info(yymm: str, exchange: str, product: str = "") -> Tuple[date, int, int, str]:
    """优先返回 CTP 官方到期日；缺失时按交易所规则推算。返回 (到期日, 自然日DTE, 交易日trdDte, 来源)。"""
    ex = _SINA_EX_TO_EXCHANGE.get(str(exchange).lower(), str(exchange).upper())
    emap = get_official_expiry_map()
    official = emap.get((ex, (product or "").upper(), normalize_yymm(yymm)))
    if official:
        try:
            exp_date = date.fromisoformat(official)
            today = date.today()
            return exp_date, (exp_date - today).days, count_trading_days(today, exp_date), "official"
        except Exception:
            pass
    exp_date, cal_dte, trd_dte = estimate_expiry_info(yymm, ex, product)
    return exp_date, cal_dte, trd_dte, "rule"


def estimate_expiry_info(yymm: str, exchange: str, product: str = "") -> Tuple[date, int, int]:
    """
    官方到期日缺失时的兜底规则（已与各交易所现行规则对齐）：
    - DCE:  交割月前 1 个月第 12 个交易日（含系列期权）
    - CZCE: 交割月前 1 个月 15 日（含）前倒数第 3 个交易日
    - GFEX: 交割月前 1 个月第 5 个交易日
    - SHFE: 交割月前 1 个月倒数第 5 个交易日
    - INE:  SC 倒数第 13；LU 倒数第 10；BC/NR 倒数第 5（与上期所一致）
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
    else:
        ex = str(exchange).upper()
        prod = (product or "").upper()
        if ex == "DCE":
            exp_date = tdays[min(11, len(tdays) - 1)]
        elif ex == "CZCE":
            early = [d for d in tdays if d.day <= 15]
            pool = early or tdays
            exp_date = pool[max(0, len(pool) - 3)]
        elif ex == "GFEX":
            exp_date = tdays[min(4, len(tdays) - 1)]
        elif ex == "INE":
            if prod == "SC":
                exp_date = tdays[max(0, len(tdays) - 13)]
            elif prod == "LU":
                exp_date = tdays[max(0, len(tdays) - 10)]
            else:
                exp_date = tdays[max(0, len(tdays) - 5)]
        elif ex == "SHFE":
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
def _hv_from_sqlite(symbol: str) -> Tuple[List[float], Optional[str]]:
    """Phase 1 切源：从 exchange_store SQLite 合成主力连续（每日 oi 最大合约的 settle 拼序列）。

    返回 (closes, last_date_str)。数据不足 20 根时返回 ([], None) 让调用方回退新浪。
    """
    try:
        from core_common import exchange_store as store
    except Exception:
        return [], None
    hist = store.read_symbol_history(symbol)
    if not hist or not hist.get("dates"):
        return [], None
    # 取最近 120 个交易日，足够算到 HV60（需要 60 + 1 = 61 根收盘）
    dates = hist["dates"][-120:]
    closes: List[float] = []
    last_d: Optional[str] = None
    for d in dates:
        rows = hist.get("rows", {}).get(d, [])
        if not rows:
            continue
        # 主力 = oi 最大的合约
        best = max(rows, key=lambda r: int(r.get("oi") or 0))
        # 优先用 close（price 字段）而非 settle，与新浪主力连续 K 线口径一致：
        # close 是交易日连续形成的收盘价，不会因主力切换产生人为跳空；
        # settle 仅作兜底回退（理论上交易所 EOD 两者同时有值）
        close = to_float(best.get("price"))
        if close is None:
            close = to_float(best.get("settle"))
        if close and close > 0:
            closes.append(close)
            last_d = d
    # 需要至少 20 根收盘才能算 HV20（HV10 也需要）
    if len(closes) < 20:
        return [], None
    return closes, last_d


def fetch_historical_vol(symbol: str) -> dict:
    """计算 HV10 / HV20 / HV60（年化 244 交易日）。

    Phase 1 切源（2026-12-08）：
      - 优先从 exchange_store SQLite 合成主力连续（交易所官方 EOD settle）；
      - 数据不足（< 20 根收盘）或 SQLite 不可用时，回退新浪主力连续日 K 线；
      - 两种数据源 HV 计算逻辑完全相同（对数收益率标准差 × sqrt(244)），
        仅主力识别口径略有差异：SQLite 用每日 oi 最大，新浪用主力连续映射。
    """
    now_ts = time.time()
    cached = HV_CACHE.get(symbol)
    if cached and (now_ts - cached[0] < HV_CACHE_TTL):
        return cached[1]

    out = {"hv10": None, "hv20": None, "hv60": None, "asOf": None, "bars": 0,
           "source": "sina_daily_kline"}
    closes: List[float] = []
    last_d: Optional[str] = None

    # Phase 1 优先：exchange_store SQLite 合成主力连续
    closes, last_d = _hv_from_sqlite(symbol)
    if closes:
        out["source"] = "exchange_eod_sqlite_primary"
    else:
        # 回退新浪主力连续日 K 线
        url = f"https://stock2.finance.sina.com.cn/futures/api/jsonp.php/var%20_d=/InnerFuturesNewService.getDailyKLine?symbol={symbol}0"
        try:
            r = get_http().get(url, timeout=5)
            m = re.search(r"\[.*\]", r.text, re.S)
            if m:
                arr = json.loads(m.group(0))
                if isinstance(arr, list) and len(arr) >= 12:
                    for row in arr[-90:]:
                        c = to_float(row.get("c") if isinstance(row, dict) else None)
                        if c is None and isinstance(row, dict):
                            c = to_float(row.get("close"))
                        if c and c > 0:
                            closes.append(c)
                            last_d = row.get("d") or row.get("date")
                    out["source"] = "sina_daily_kline_fallback"
        except Exception:
            pass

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
    """计算当前近月 ATM IV 历史分位。

    样本优先级：
      1. data/ts/option_hist.sqlite3 -> iv_daily（两年历史期权曲面构建产物）
      2. surface_snapshots/{SYM}_{DATE}.json 中 kind='eod' 的收盘归档（与历史表按日期去重）
    不使用盘中快照，避免分位失真；同一交易日只计一次。
    """
    if cur_atm_iv is None:
        return None, 0

    samples: Dict[str, float] = {}

    # 1) 历史期权 IV 日表（只读打开，文件不存在时直接跳过）
    if os.path.exists(OPT_HIST_DB):
        try:
            conn = sqlite3.connect(f"file:{OPT_HIST_DB}?mode=ro", uri=True, timeout=5.0)
            try:
                rows = conn.execute(
                    "SELECT trade_date, front_atm_iv FROM iv_daily "
                    "WHERE symbol = ? AND front_atm_iv IS NOT NULL "
                    "ORDER BY trade_date DESC LIMIT 252",
                    (sym,),
                ).fetchall()
            finally:
                conn.close()
            for d, iv in rows:
                try:
                    v = float(iv)
                except (TypeError, ValueError):
                    continue
                if 0.02 <= v <= 2.5:
                    samples[str(d)] = v
        except Exception:
            pass

    # 2) 现有收盘归档（按日期去重，不覆盖历史表）
    files = sorted(glob.glob(os.path.join(SNAPSHOT_DIR, f"{sym}_*.json")))
    for fp in files[-252:]:
        m = re.search(r"_(\d{8})\.json$", os.path.basename(fp))
        if not m:
            continue
        day = m.group(1)
        if day in samples:
            continue
        try:
            with open(fp, "r", encoding="utf-8") as f:
                data = json.load(f)
            if data.get("kind") not in ("eod", "eod_hist"):
                continue
            iv = extract_front_atm_iv(data.get("expiries") or [])
            if iv and 0.02 <= iv <= 2.5:
                samples[day] = iv
        except Exception:
            continue

    hist_ivs = [samples[d] for d in sorted(samples)][-252:]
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


def fetch_futures_maps_sina(symbol: str, yymms: List[str]) -> Tuple[Dict[str, float], Dict[str, float], Dict[str, int], Dict[str, Optional[str]]]:
    sym_u = symbol.upper()
    query_codes = [f"nf_{sym_u}0"]
    for yymm in yymms:
        query_codes.append(f"nf_{sym_u}{yymm}")
        query_codes.append(f"nf_{sym_u}{yymm[1:]}")

    quote_meta: Dict[str, Optional[str]] = {"quoteDate": None, "quoteClock": None, "quoteTime": None}
    url = f"https://hq.sinajs.cn/list={','.join(dict.fromkeys(query_codes))}"
    try:
        resp = get_http().get(url, headers={"Referer": "https://finance.sina.com.cn"}, timeout=6)
        resp.encoding = "gbk"
        text = resp.text
    except Exception:
        return {}, {}, {}, quote_meta

    fut_map: Dict[str, float] = {}
    prev_fut_map: Dict[str, float] = {}
    fut_oi_map: Dict[str, int] = {}
    for line in text.splitlines():
        line = line.strip()
        # 主力连续 nf_{SYM}0 自带行情日期与最后成交时间，用于标注数据截取时间
        m_main = re.match(rf'var\s+hq_str_nf_{sym_u}0="([^"]*)"', line, re.I)
        if m_main:
            parts = m_main.group(1).split(",")
            q_date = next(
                (str(p).strip() for p in parts if re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(p).strip())),
                None,
            )
            q_clock = None
            if len(parts) > 1 and re.fullmatch(r"\d{6}", str(parts[1]).strip()):
                raw_t = str(parts[1]).strip()
                q_clock = f"{raw_t[:2]}:{raw_t[2:4]}:{raw_t[4:6]}"
            if q_date and q_clock:
                quote_meta = {
                    "quoteDate": q_date,
                    "quoteClock": q_clock,
                    "quoteTime": f"{q_date} {q_clock}",
                }
            continue
        m = re.match(rf'var\s+hq_str_nf_{sym_u}(\d{{3,4}})="([^"]+)"', line, re.I)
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

        # parts[14] 为持仓量（OI），用于主力合约动态判定
        if len(parts) > 14:
            oi = to_int(parts[14])
            if oi:
                fut_oi_map[yymm] = oi

    return fut_map, prev_fut_map, fut_oi_map, quote_meta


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

    now_ts = time.time()
    prev_map: Dict[str, float] = {}
    pending: List[str] = []
    with _prev_px_lock:
        for c in query_list:
            cu = c.upper()
            cached = PREV_PX_CACHE.get(cu)
            if cached and (now_ts - cached[0] < PREV_PX_CACHE_TTL):
                prev_map[cu] = cached[1]
            else:
                pending.append(c)

    if not pending:
        return prev_map

    sess = get_http()
    for i in range(0, len(pending), 50):
        batch = pending[i:i + 50]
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

    if prev_map:
        with _prev_px_lock:
            for k, v in prev_map.items():
                PREV_PX_CACHE[k] = (now_ts, v)
    return prev_map


def discover_sina_contracts(symbol: str, meta: dict) -> Tuple[str, List[Tuple[date, int, int, str, str]]]:
    sym_l = symbol.lower()
    product = meta["sina_product"]
    chosen_ex = meta["sina_ex"][0]
    found_codes: List[str] = []
    sess = get_http()

    now_ts = time.time()
    today_key = date.today().strftime("%Y%m%d")
    cached = _DISCOVERY_CACHE.get(symbol.upper())
    if cached and cached[1] == today_key and (now_ts - cached[0] < DISCOVERY_CACHE_TTL):
        return cached[2], cached[3]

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

    discovered = bool(found_codes)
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
        exp_date, cal_dte, trd_dte, _exp_src = resolve_expiry_info(yymm, chosen_ex, symbol)
        if cal_dte >= 2 and trd_dte >= 1:
            seen_yymm.add(yymm)
            pairs.append((exp_date, cal_dte, trd_dte, yymm, code))

    pairs.sort(key=lambda x: x[1])
    result = pairs[:10]
    if discovered and result:
        _DISCOVERY_CACHE[symbol.upper()] = (now_ts, today_key, chosen_ex, result)
    return chosen_ex, result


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
    need_prev: bool = True,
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
        chg_pct = to_float(row[6]) or 0.0  # 索引6是涨跌幅(%)，不是昨收价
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
        # 昨收 = 最新价 / (1 + 涨跌幅%)；百分比异常时留空，绝不用今日价硬凑
        base_px = last_px if (last_px and last_px > 0) else sel_px
        if base_px and base_px > 0 and chg_pct > -100:
            slot["prevCallPx"] = base_px / (1 + chg_pct / 100.0)
            slot["prevCallSrc"] = "prev_close"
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
        chg_pct = to_float(row[6]) or 0.0  # 索引6是涨跌幅(%)，不是昨收价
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
        # 昨收 = 最新价 / (1 + 涨跌幅%)；百分比异常时留空
        base_px = last_px if (last_px and last_px > 0) else sel_px
        if base_px and base_px > 0 and chg_pct > -100:
            slot["prevPutPx"] = base_px / (1 + chg_pct / 100.0)
            slot["prevPutSrc"] = "prev_close"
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

    # 注：新浪 hq.sinajs.cn 对期权合约返回空串，昨结只能由行情行的涨跌幅反推，
    # 原「官方昨结批量补抓」请求永远为空且每个到期月白跑一次网络，已移除。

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

    # 已有昨日收盘归档时无需再反推昨收曲面，直接跳过这部分定价计算
    if not need_prev:
        return live_expiry, None, dirty_cnt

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
            if p_src in ("prev_close", "official_settle"):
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

    # 真实昨收点不足时不再用「今日价格 + 昨日远期」硬凑：
    # 标的隔夜跳空时该做法会把时间价值当成 IV，短月基准可被抬高数十个波动率点
    if len(prev_strikes) < 4:
        prev_strikes = []
        expiry_confidence = "no_prev_data"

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

    # 合理性校验：昨收基准 ATM 与实时 ATM 偏离超过 60% 视为反推失真，直接丢弃该月基准
    if prev_expiry:
        def _atm_of(strikes, fwd):
            if not strikes:
                return None
            return min(strikes, key=lambda z: abs(z["strike"] - fwd))["iv"]

        p_atm = _atm_of(prev_strikes, F_prev)
        l_atm = _atm_of(valid_strikes, F)
        if p_atm and l_atm and not (0.5 <= p_atm / l_atm <= 1.6):
            prev_expiry = None

    return live_expiry, prev_expiry, dirty_cnt


def save_daily_surface_snapshot(sym: str, trading_day: str, payload: dict):
    path = os.path.join(SNAPSHOT_DIR, f"{sym}_{trading_day}.json")
    tmp_path = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    # 收盘归档一旦写入，不再被当日后续盘中快照覆盖，保证隐波分位样本干净
    kind = archive_kind()
    if kind != "eod" and os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                if json.load(f).get("kind") == "eod":
                    return
        except Exception:
            pass
    try:
        slim = {
            "symbol": sym,
            "tradingDay": trading_day,
            "kind": kind,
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
    """读取上一交易日归档曲面作为开盘基准（Phase 3 双轨）。

    优先级：
      1. surface_snapshots/{SYM}_{DATE}.json —— 新浪收盘定格归档（kind=eod，收盘价口径）
      2. surface_hist/{DATE}/{SYM}.json      —— 交易所官方 EOD 曲面（kind=eod_hist，结算价口径）
    两者互不覆盖；仅在 1 缺失时回退 2，置信度明确标注，不混淆口径。
    """
    path = os.path.join(SNAPSHOT_DIR, f"{sym}_{prev_trading_day}.json")
    if os.path.exists(path):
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
                    "dataSource": "sina_snapshot_eod",
                    "tradingDay": prev_trading_day,
                    "timestamp": data.get("savedAt", prev_trading_day),
                    "expiries": data["expiries"],
                }
        except Exception:
            pass
    # Phase 3 回退：交易所官方 EOD 曲面（结算价口径，权威但非收盘价）
    hist_path = os.path.join(SURFACE_HIST_DIR, prev_trading_day, f"{sym}.json")
    if os.path.exists(hist_path):
        try:
            with open(hist_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data.get("expiries"), list) and len(data["expiries"]) > 0:
                for ex in data["expiries"]:
                    ex.setdefault("confidence", "official_eod")
                return {
                    "label": f"开盘基准 ({prev_trading_day[4:6]}-{prev_trading_day[6:8]} 交易所官方EOD)",
                    "source": "official_eod_prev_close",
                    "confidence": "official_eod",
                    "dataSource": "exchange_official_eod",
                    "tradingDay": prev_trading_day,
                    "timestamp": data.get("savedAt") or prev_trading_day,
                    "expiries": data["expiries"],
                }
        except Exception:
            pass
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


@app.get("/digest")
def serve_digest():
    """移动端每日收盘数据速览页（供长图截图使用，不进入主导航）。"""
    html_path = os.path.join(BASE_DIR, "digest.html")
    if os.path.exists(html_path):
        return FileResponse(html_path, headers={"Cache-Control": "no-store"})
    return JSONResponse(status_code=404, content={"ok": False, "error": "digest.html not found"})


# ====== 静态资源挂载 + 强制无缓存中间件 ======
# FastAPI StaticFiles 默认 Cache-Control: max-age=604800（7天） —— 会导致浏览器
# 继续用旧缓存而磁盘已更新（wr.js / surface 定时归档后必须让浏览器拿到新版）
# 这是历史上期货价"缺失"反复出现的根因：浏览器缓存了旧版 wr.js！
CSS_DIR = os.path.join(BASE_DIR, "css")
JS_DIR = os.path.join(BASE_DIR, "js")
DATA_DIR = os.path.join(BASE_DIR, "data")
if os.path.isdir(CSS_DIR):
    app.mount("/css", StaticFiles(directory=CSS_DIR), name="css")
if os.path.isdir(JS_DIR):
    app.mount("/js", StaticFiles(directory=JS_DIR), name="js")
if os.path.isdir(DATA_DIR):
    app.mount("/data", StaticFiles(directory=DATA_DIR), name="data")

@app.middleware("http")
async def _no_cache_middleware(request, call_next):
    """仅对 /js /css 与首页强制 no-cache。

    /data 静态资产恢复浏览器缓存；前端通过 ?v= 版本号主动失效。
    /api/ts/hist/{sym} 由接口自身输出 ETag / Last-Modified，不在此处覆盖。
    """
    response = await call_next(request)
    path = request.url.path
    if (path == "/" or path.startswith(("/js/", "/css/"))) and response.status_code == 200:
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response


# ================================================================
# 期限结构 × 仓单（旧版 futures-term-struct 工具整合）
# ================================================================

# ---------- symbol → 交易所 / AKShare 接口映射 ----------
_EXCHANGE_MAP = {
    # DCE 大商所
    "P": "DCE", "M": "DCE", "Y": "DCE", "C": "DCE", "CS": "DCE", "A": "DCE", "B": "DCE",
    "I": "DCE", "J": "DCE", "JM": "DCE", "EG": "DCE", "EB": "DCE", "PG": "DCE", "L": "DCE",
    "V": "DCE", "PP": "DCE", "JD": "DCE", "LH": "DCE", "BB": "DCE", "FB": "DCE", "RR": "DCE", "BZ": "DCE", "LG": "DCE", "LHD": "DCE",
    # SHFE 上期所
    "CU": "SHFE", "AL": "SHFE", "ZN": "SHFE", "PB": "SHFE", "NI": "SHFE", "SN": "SHFE", "AU": "SHFE", "AG": "SHFE",
    "RB": "SHFE", "HC": "SHFE", "SS": "SHFE", "WR": "SHFE", "BU": "SHFE", "RU": "SHFE", "SP": "SHFE", "NR": "SHFE",
    "FU": "SHFE", "SC": "SHFE", "LU": "SHFE", "BC": "SHFE", "EC": "SHFE", "AD": "SHFE", "AO": "SHFE", "BR": "SHFE",
    # CZCE 郑商所
    "CF": "CZCE", "SR": "CZCE", "OI": "CZCE", "TA": "CZCE", "MA": "CZCE", "FG": "CZCE", "SA": "CZCE",
    "RS": "CZCE", "JR": "CZCE", "LR": "CZCE", "ZC": "CZCE", "SM": "CZCE", "CY": "CZCE", "AP": "CZCE",
    "CJ": "CZCE", "UR": "CZCE", "PF": "CZCE", "PK": "CZCE", "SH": "CZCE", "WH": "CZCE", "PM": "CZCE", "RI": "CZCE", "PR": "CZCE", "PX": "CZCE", "RM": "CZCE", "SF": "CZCE",
    # GFEX 广期所
    "SI": "GFEX", "LC": "GFEX", "PS": "GFEX", "NI2501": "GFEX",
    # CFFEX 中金所
    "IF": "CFFEX", "IH": "CFFEX", "IC": "CFFEX", "IM": "CFFEX",
}

# 旧版主力合约代码映射（AKShare futures_main_sina 用的是 1 位或 2 位字母，不是 3 位 P/M/JM）
_SINA_SYMBOL_MAP = {
    "P": "P0", "M": "M0", "Y": "Y0", "C": "C0", "CS": "CS0", "A": "A0", "B": "B0",
    "I": "I0", "J": "J0", "JM": "J0", "EG": "EG0", "EB": "EB0", "PG": "PG0",
    "CU": "CU0", "AL": "AL0", "ZN": "ZN0", "AU": "AU0", "AG": "AG0", "RB": "RB0",
    "HC": "HC0", "BU": "BU0", "RU": "RU0", "SC": "SC0", "FU": "FU0", "LU": "LU0",
    "CF": "CF0", "SR": "SR0", "OI": "OI0", "TA": "TA0", "MA": "MA0", "FG": "FG0",
    "IF": "IF0", "IH": "IH0", "IC": "IC0", "IM": "IM0",
}


def _term_struct_from_sqlite(sym: str, day: str) -> dict:
    """用官方 EOD 单一事实源构建指定交易日的期限结构（无期权 Greeks）。"""
    payload = _exchange_store.read_symbol_history(sym)
    rows = (payload.get("rows") or {}).get(day)
    if not rows:
        raise HTTPException(status_code=404, detail=f"no_exchange_eod for {sym} on {day}")
    rows = sorted(rows, key=lambda r: (r.get("dte") if r.get("dte") is not None else 9999,
                                       r.get("exp") or ""))
    max_oi = max((r.get("oi") or 0) for r in rows) if rows else 0
    contracts = []
    for r in rows:
        px = r.get("price")
        if px is None:
            px = r.get("settle")
        if px is None:
            continue
        contracts.append({
            "contract": f"{sym}{r.get('exp')}",
            "forward": px,
            "dte": r.get("dte"),
            "tradingDte": r.get("dte"),
            "is_main": bool(max_oi and (r.get("oi") or 0) == max_oi),
            "totalOI": r.get("oi") or 0,
            "callOI": 0,
            "putOI": 0,
            "vol": r.get("volume") or 0,
        })
    spreads = []
    n = len(contracts)
    for i in range(n):
        for j in range(i + 1, n):
            c1, c2 = contracts[i], contracts[j]
            f1, f2 = c1.get("forward"), c2.get("forward")
            if f1 is None or f2 is None:
                continue
            gap = (c2.get("tradingDte") or 0) - (c1.get("tradingDte") or 0)
            spread = f2 - f1
            spreads.append({
                "near": c1["contract"], "far": c2["contract"],
                "nearF": f1, "farF": f2,
                "spread": round(spread, 2),
                "spreadPct": round(spread / f1 * 100, 3) if f1 else None,
                "daysGap": gap,
                "annRollYield": round((f2 / f1 - 1) * 365 / gap * 100, 3) if (f1 and gap > 0) else None,
                "contango": spread > 0,
            })
    recent = [s for s in spreads[:max(0, n - 1)]]
    if recent:
        avg = sum(s["spread"] for s in recent) / len(recent)
        shape = "backwardation" if avg < 0 else "contango"
        signal = "近月贴水/去库" if avg < 0 else "远月升水/累库"
        is_back = avg < 0
    else:
        avg, shape, signal, is_back = 0, "unknown", "合约不足无法判定", None
    return {
        "ok": True,
        "symbol": sym,
        "exchange": payload.get("exchange") or _EXCHANGE_MAP.get(sym, "UNKNOWN"),
        "date": day,
        "fetchTs": datetime.now().isoformat(timespec="seconds"),
        "source": {
            "forwardPrices": "sqlite_exchange_eod_ssot",
            "historyCurves": "sqlite_exchange_eod_ssot",
            "note": "指定历史交易日：官方 EOD 收盘/结算价与持仓；不含期权 Greeks",
        },
        "contracts": contracts,
        "spreads": spreads,
        "recentSpreads": recent,
        "structure": {
            "avgRecentSpread": round(avg, 2) if recent else None,
            "isBackwardation": is_back,
            "shape": shape,
            "signal": signal,
        },
        "history": _ts_history_bars(sym, days=60),
        "spreadHistory": [],
        "historyError": None,
    }


@app.get("/api/term-struct")
def api_term_struct(symbol: str = Query("P", description="品种代码"),
                    history_days: int = Query(60, description="历史曲线天数"),
                    date: str = Query("", description="可选：指定官方 EOD 交易日 YYYY-MM-DD")):
    """期限结构：挂牌合约价格/持仓 + 月差矩阵 + 年化展期率 + 主力历史曲线 + 结构判定"""
    try:
        maybe_reload_ts_cache()
        sym = symbol.upper()
        if date and re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
            return _term_struct_from_sqlite(sym, date)
        sina_sym = _SINA_SYMBOL_MAP.get(sym)  # 提前定义，避免 spread_history 块里未定义
        # 1. 复用现有 surface 接口的 expiries（含 forward + dte + is_main）
        import urllib.request
        try:
            url = f"http://127.0.0.1:8765/api/surface?symbol={sym}&nocache=false&timeMode=trading"
            with urllib.request.urlopen(url, timeout=8) as resp:
                import json as _json
                srf = _json.loads(resp.read())
        except Exception as e:
            return JSONResponse(status_code=502, content={"ok": False, "error": f"surface_fetch_fail: {e}"})

        expiries_raw = srf.get("expiries", [])
        if not expiries_raw:
            return JSONResponse(status_code=404, content={"ok": False, "error": f"no_expiries for {sym}"})

        # 2. 整理期限结构（按 tradingDte 升序）
        expiries_sorted = sorted(expiries_raw, key=lambda e: (e.get("tradingDte") or 0, e.get("dte") or 0))
        contracts = []
        for ex in expiries_sorted:
            strikes = ex.get("strikes", [])
            total_call_oi = sum(s.get("callOI", 0) or 0 for s in strikes)
            total_put_oi = sum(s.get("putOI", 0) or 0 for s in strikes)
            total_vol = sum(s.get("vol", 0) or 0 for s in strikes)
            contracts.append({
                "contract": ex["contract"],
                "forward": ex.get("forward"),
                "dte": ex.get("dte"),
                "tradingDte": ex.get("tradingDte"),
                "is_main": ex.get("is_main", False),
                "totalOI": total_call_oi + total_put_oi,
                "callOI": total_call_oi,
                "putOI": total_put_oi,
                "vol": total_vol,
            })

        # 3. 计算月差矩阵（相邻 vs 跨段）
        spreads = []
        n = len(contracts)
        for i in range(n):
            for j in range(i + 1, n):
                c1, c2 = contracts[i], contracts[j]
                f1, f2 = c1["forward"], c2["forward"]
                if f1 is None or f2 is None: continue
                days_gap = (c2.get("tradingDte") or c2.get("dte", 0)) - (c1.get("tradingDte") or c1.get("dte", 0))
                spread = f2 - f1
                spread_pct = spread / f1 * 100 if f1 else None
                # 年化展期收益率 = (远月/近月 - 1) × 365 / 天数差
                ann_roll_yield = ((f2 / f1 - 1) * 365 / days_gap * 100) if (f1 and days_gap > 0) else None
                spreads.append({
                    "near": c1["contract"],
                    "far": c2["contract"],
                    "nearF": f1, "farF": f2,
                    "spread": round(spread, 2),
                    "spreadPct": round(spread_pct, 3) if spread_pct is not None else None,
                    "daysGap": days_gap,
                    "annRollYield": round(ann_roll_yield, 3) if ann_roll_yield is not None else None,
                    "contango": spread > 0,  # 远月 > 近月 = Contango（期货升水 / 现货贴水）
                })

        # 4. Backwardation / Contango 判定（按近 4 段月差均值）
        recent_spreads = [s for s in spreads[:n - 1]]  # 仅相邻
        if recent_spreads:
            avg_spread = sum(s["spread"] for s in recent_spreads) / len(recent_spreads)
            is_backwardation = avg_spread < 0  # Backward 远月低于近月
            # 近陡 vs 远缓：近 2 段 vs 远 2 段斜率
            near_slope = sum(s["spread"] for s in recent_spreads[:2]) / max(1, min(2, len(recent_spreads)))
            far_slope = sum(s["spread"] for s in recent_spreads[-2:]) / max(1, min(2, len(recent_spreads)))
            near_steep = abs(near_slope) > abs(far_slope) * 1.3  # 近段斜率显著更陡
            if is_backwardation:
                shape = "backwardation" + ("_near_steep" if near_steep else "_far_steep")
                signal = "短缺/去库/现货紧张" if near_steep else "远月预期偏弱"
            else:
                shape = "contango" + ("_near_steep" if near_steep else "_far_steep")
                signal = "供应宽松/累库" if near_steep else "近月预期偏弱"
        else:
            avg_spread = 0
            shape = "unknown"
            signal = "合约不足无法判定"

        # 5. 主力历史曲线（优先 SQLite 官方 EOD → 旧本地缓存 → AKShare 兜底）
        history = _ts_history_bars(sym, days=history_days)
        h_err = None
        h_from = getattr(_TS_HISTORY_SOURCE, "value", "local_ts_cache")
        if not history:
            # 降级：AKShare futures_main_sina
            try:
                import akshare as ak
                end_date = datetime.now().strftime("%Y%m%d")
                start_date = (datetime.now() - timedelta(days=history_days * 2)).strftime("%Y%m%d")
                df = ak.futures_main_sina(symbol=sina_sym, start_date=start_date, end_date=end_date)
                if df is not None and len(df) > 0:
                    col_map = {}
                    for c in df.columns:
                        cl = c.lower()
                        if "date" in cl or "日期" in c: col_map["date"] = c
                        elif "close" in cl or "收盘" in c: col_map["close"] = c
                    if "date" in col_map and "close" in col_map:
                        for _, row in df.iterrows():
                            history.append({
                                "date": str(row[col_map["date"]])[:10],
                                "close": float(row[col_map["close"]]),
                            })
                        history = history[-history_days:]
                        h_from = "akshare_fallback"
            except Exception as e:
                h_err = str(e)
        if not history:
            h_err = h_err or "本地缓存无历史曲线，AKShare 降级也失败"

        # 6. 同月龄差历史分位（旧版"结构解读"异动雷达）
        spread_history = []
        if sina_sym and len(history) >= 20:
            # 每段月差的时间序列（用主力历史 + 近月次月合约近似 — 简化版：用主力历史的 N 日变动）
            # 更精确做法需要全合约历史 K — 旧版也是近似
            closes = [h["close"] for h in history if h["close"] is not None]
            if len(closes) >= 14:
                # 14 日窗口分位
                current_14d_change = closes[-1] - closes[-14]
                changes = [closes[i] - closes[i - 14] for i in range(14, len(closes))]
                if changes:
                    sorted_changes = sorted(changes)
                    rank = sum(1 for c in sorted_changes if c <= current_14d_change)
                    pct = round(rank / len(sorted_changes) * 100, 1)
                    spread_history = [{"window": "14d_change", "current": round(current_14d_change, 2),
                                       "pctRank": pct, "sampleSize": len(changes)}]

        # 数据溯源
        fetch_ts = datetime.now().isoformat(timespec="seconds")

        return {
            "ok": True,
            "symbol": sym,
            "exchange": _EXCHANGE_MAP.get(sym, "UNKNOWN"),
            "fetchTs": fetch_ts,
            "source": {
                "forwardPrices": "sina_direct_v6 (options_bridge /api/surface)",
                "historyCurves": h_from,
                "note": "年化展期率 = (far/near - 1) × 365 / daysGap; Contango = far>near",
            },
            "contracts": contracts,
            "spreads": spreads,
            "recentSpreads": recent_spreads,
            "structure": {
                "avgRecentSpread": round(avg_spread, 2) if recent_spreads else None,
                "isBackwardation": is_backwardation if recent_spreads else None,
                "shape": shape,
                "signal": signal,
            },
            "history": history,
            "spreadHistory": spread_history,
            "historyError": h_err,
        }
    except Exception as e:
        import traceback as _tb
        return JSONResponse(status_code=500, content={"ok": False, "error": f"term_struct_internal: {e}", "trace": _tb.format_exc()})


# ---------------- 期限结构统一快照（ts_pipeline.py 产物，只读接口） ----------------
def _load_unified_snapshots(symbol: str, days: int = 60) -> List[dict]:
    """读取统一快照：优先 SQLite，失败/为空时回退 data/ts/unified/*.json。"""
    symbol = (symbol or "").upper()
    days = max(1, min(int(days or 60), 250))
    out: List[dict] = []
    if os.path.exists(TS_SNAPSHOT_DB):
        conn = None
        try:
            conn = sqlite3.connect(TS_SNAPSHOT_DB, timeout=5)
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT asof, payload FROM ts_snapshots WHERE symbol=? ORDER BY asof DESC LIMIT ?",
                (symbol, days),
            ).fetchall()
            for row in rows:
                try:
                    snap = json.loads(row["payload"])
                    if isinstance(snap, dict) and snap.get("asof"):
                        out.append(snap)
                except (TypeError, ValueError):
                    continue
        except sqlite3.Error as exc:
            print(f"[TS统一快照] SQLite 读取失败，回退 unified 文件: {exc}")
        finally:
            if conn is not None:
                conn.close()
    if not out and os.path.isdir(TS_UNIFIED_DIR):
        files = sorted(glob.glob(os.path.join(TS_UNIFIED_DIR, "*.json")))[-days:]
        for path in files:
            try:
                with open(path, "r", encoding="utf-8") as f:
                    payload = json.load(f)
                snap = (payload.get("snapshots") or {}).get(symbol)
                if isinstance(snap, dict) and snap.get("asof"):
                    out.append(snap)
            except (OSError, ValueError):
                continue
    out.sort(key=lambda s: str(s.get("asof") or ""))
    return out


@app.get("/api/term-structure/history")
def api_term_structure_history(symbol: str = Query("P", description="品种代码"),
                               days: int = Query(60, description="最近快照天数", ge=1, le=250)):
    """期限结构统一快照历史（前端只读；失败时前端回退旧静态数据）。"""
    try:
        sym = symbol.upper()
        snaps = _load_unified_snapshots(sym, days)
        if not snaps:
            return JSONResponse(status_code=404, content={
                "ok": False,
                "symbol": sym,
                "error": "no_unified_snapshots",
                "fallback": "legacy_static",
                "tip": "运行 python ts_pipeline.py --all 生成统一快照",
            })
        dates = [str(s.get("asof")) for s in snaps]
        latest = snaps[-1]
        health = latest.get("health") or {}
        sources = health.get("sources") or {}
        payload = {
            "ok": True,
            "schema_version": latest.get("schema_version"),
            "symbol": sym,
            "dates": dates,
            "snapshots": {str(s.get("asof")): s for s in snaps},
            "latest": latest,
            "coverage": {
                "days": len(snaps),
                "first": dates[0],
                "last": dates[-1],
                "session": latest.get("session"),
                "source": (sources.get("contracts") or {}).get("provider"),
                "official": sources.get("official"),
                "stale": bool(latest.get("stale")),
                "health": health.get("status"),
            },
        }
        return JSONResponse(content=payload, headers={"Cache-Control": "no-cache"})
    except Exception as e:
        import traceback as _tb
        return JSONResponse(status_code=500, content={
            "ok": False,
            "error": f"term_structure_history: {e}",
            "trace": _tb.format_exc(),
        })


@app.get("/api/term-structure/snapshot")
def api_term_structure_snapshot(symbol: str = Query("P", description="品种代码"),
                                date: str = Query("latest", description="latest 或 YYYY-MM-DD")):
    """单日统一快照。"""
    try:
        sym = symbol.upper()
        snaps = _load_unified_snapshots(sym, 250)
        if not snaps:
            return JSONResponse(status_code=404, content={
                "ok": False, "symbol": sym, "error": "no_unified_snapshots",
                "fallback": "legacy_static",
            })
        want = str(date or "latest").strip()
        if want.lower() == "latest":
            snap = snaps[-1]
        else:
            snap = next((s for s in snaps if str(s.get("asof")) == want), None)
        if snap is None:
            return JSONResponse(status_code=404, content={
                "ok": False, "symbol": sym, "error": f"snapshot_not_found:{want}",
                "dates": [str(s.get("asof")) for s in snaps],
            })
        return JSONResponse(content={"ok": True, "symbol": sym, "snapshot": snap},
                            headers={"Cache-Control": "no-cache"})
    except Exception as e:
        import traceback as _tb
        return JSONResponse(status_code=500, content={
            "ok": False, "error": f"term_structure_snapshot: {e}", "trace": _tb.format_exc(),
        })


# ---------------- 官方 EOD 历史 JSON 接口（替代 41.8MB 的 /data/ts/hist/*.js） ----------------
_TS_HIST_CACHE: "OrderedDict[str, dict]" = OrderedDict()
_TS_HIST_CACHE_MAX = 12
_TS_HIST_LOCK = threading.Lock()


def _ts_hist_cache_get(key: str):
    with _TS_HIST_LOCK:
        item = _TS_HIST_CACHE.get(key)
        if item is not None:
            _TS_HIST_CACHE.move_to_end(key)
        return item


def _ts_hist_cache_put(key: str, item: dict) -> None:
    with _TS_HIST_LOCK:
        _TS_HIST_CACHE[key] = item
        _TS_HIST_CACHE.move_to_end(key)
        while len(_TS_HIST_CACHE) > _TS_HIST_CACHE_MAX:
            _TS_HIST_CACHE.popitem(last=False)


@app.get("/api/ts/hist/{sym}")
def api_ts_hist(sym: str, request: Request):
    """返回某品种官方 EOD 全合约历史（纯 JSON，Gzip + ETag / Last-Modified，支持 304）。

    数据源：SQLite exchange_daily_quotes（仅 status in completed/migrated 且 is_eod=1）。
    该接口不使用 /data 静态目录，也不会被首页 no-cache 中间件覆盖。
    """
    symbol = re.sub(r"[^A-Za-z]", "", sym or "").upper()
    if not symbol:
        return JSONResponse(status_code=400, content={"ok": False, "error": "invalid_symbol"})
    if not os.path.exists(_exchange_store.DB_PATH):
        return JSONResponse(status_code=503, content={
            "ok": False, "symbol": symbol, "error": "ssot_db_missing",
            "tip": "先运行 python maintenance/migrate_hist_to_sqlite.py",
        })

    db_sig = _exchange_store.db_signature()
    cache_key = f"{symbol}:{db_sig}"
    cached = _ts_hist_cache_get(cache_key)
    if cached is None:
        payload = _exchange_store.read_symbol_history(symbol)
        dates = payload.get("dates") or []
        if not dates:
            return JSONResponse(status_code=404, content={
                "ok": False, "symbol": symbol,
                "error": "no_exchange_eod",
                "source": "sqlite_exchange_eod",
                "tip": "该品种尚未同步官方 EOD，或仍在 readiness gate 待确认",
            })
        payload["ok"] = True
        payload["rowCount"] = sum(len(v) for v in (payload.get("rows") or {}).values())
        payload["serverTime"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        text = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        etag_raw = hashlib.sha1()
        etag_raw.update(db_sig.encode("utf-8"))
        etag_raw.update(b"|")
        etag_raw.update(symbol.encode("utf-8"))
        etag_raw.update(b"|")
        etag_raw.update(str(len(text)).encode("ascii"))
        etag = '"' + etag_raw.hexdigest() + '"'
        try:
            db_mtime = os.path.getmtime(_exchange_store.DB_PATH)
        except OSError:
            db_mtime = time.time()
        last_mod = email.utils.formatdate(db_mtime, usegmt=True)
        cached = {
            "etag": etag,
            "lastModified": last_mod,
            "lastModifiedTs": db_mtime,
            "text": text,
        }
        _ts_hist_cache_put(cache_key, cached)

    # 条件请求：ETag 优先，其次 Last-Modified
    inm = request.headers.get("if-none-match") or ""
    if inm:
        candidates = [x.strip() for x in inm.split(",")]
        if cached["etag"] in candidates or f"W/{cached['etag']}" in candidates:
            return Response(status_code=304, headers={
                "ETag": cached["etag"],
                "Last-Modified": cached["lastModified"],
                "Cache-Control": "private, max-age=0, must-revalidate",
            })
    ims = request.headers.get("if-modified-since") or ""
    if ims:
        try:
            since = email.utils.parsedate_to_datetime(ims)
            if since.timestamp() >= cached["lastModifiedTs"] - 1:
                return Response(status_code=304, headers={
                    "ETag": cached["etag"],
                    "Last-Modified": cached["lastModified"],
                    "Cache-Control": "private, max-age=0, must-revalidate",
                })
        except (TypeError, ValueError):
            pass

    return Response(
        content=cached["text"],
        media_type="application/json",
        headers={
            "ETag": cached["etag"],
            "Last-Modified": cached["lastModified"],
            "Cache-Control": "private, max-age=0, must-revalidate",
            "X-Data-Source": "sqlite_exchange_eod",
        },
    )


@app.post("/api/admin/reload-cache")
def api_admin_reload_cache(full: bool = Query(False, description="同时清空曲面/HV 内存缓存")):
    """手动热重载 _TS_CACHE 与 /api/ts/hist 内存缓存（更新 wr/history 后无需重启 8765）。"""
    reloaded = maybe_reload_ts_cache(force=True)
    with _TS_HIST_LOCK:
        hist_cached = len(_TS_HIST_CACHE)
        _TS_HIST_CACHE.clear()
    surface_cleared = 0
    hv_cleared = 0
    if full:
        surface_cleared = len(SURFACE_CACHE)
        SURFACE_CACHE.clear()
        hv_cleared = len(HV_CACHE)
        HV_CACHE.clear()
    return {
        "ok": True,
        "tsCache": _ts_cache_meta(),
        "reloaded": reloaded,
        "cleared": {
            "tsHistEntries": hist_cached,
            "surfaceCache": surface_cleared,
            "hvCache": hv_cleared,
        },
        "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }


@app.get("/api/warehouse")
def api_warehouse(symbol: str = Query("P", description="品种代码"),
                  days: int = Query(120, description="历史天数")):
    """交易所仓单数据 — 优先读本地 JSONL 缓存（旧版 term-structure 工具稳定 511 交易日 × 四所）"""
    maybe_reload_ts_cache()
    sym = symbol.upper()
    exch = _EXCHANGE_MAP.get(sym)
    fetch_ts = datetime.now().isoformat(timespec="seconds")
    loaded_at = _TS_CACHE.get("loadedAt")
    wr_range = _TS_CACHE.get("wr_range", {})

    base = {
        "ok": True, "symbol": sym, "exchange": exch, "fetchTs": fetch_ts,
        "source": f"本地缓存 data/ts/wr/*.jsonl（loaded={loaded_at}, 仓单范围 {wr_range.get('first')}→{wr_range.get('last')}, {wr_range.get('days')}日）",
        "cacheLoadedAt": loaded_at,
        "wrRange": wr_range,
        "history": [],           # [{d, q, ch}]  按日期升序
        "todayTotal": None,
        "todayChg": None,
        "asOfDate": None,
        "unit": None,
        "delivery": [],          # 逐日逐合约
        "deliveryMonthly": [],   # CZCE 月度品种级
        "efp": [],               # 期转现
        "warehouseErrors": [],
        "note": "本地缓存来自旧版 term-structure 工具 511 交易日稳定抓取；更新方法: 跑旧版 tools/fetch_wr.py --daily 后重新启动 bridge",
    }
    if exch is None:
        base["ok"] = False
        base["warehouseErrors"].append(f"unknown_symbol {sym} — 不在已知四所映射表中")
        return base

    if not _TS_CACHE.get("receipt"):
        base["ok"] = False
        base["warehouseErrors"].append("本地 TS 缓存未加载 — 确认 data/ts/wr/receipt.jsonl 存在并重启 bridge")
        return base

    with _TS_LOCK:
        # ---------- 1. 仓单历史序列 ----------
        rec_rows = _TS_CACHE["receipt"].get(sym, [])
        if rec_rows:
            # 取最近 days 条
            recent = rec_rows[-days:]
            base["history"] = [{
                "d": r["d"],
                "q": r.get("q"),
                "ch": r.get("ch"),
            } for r in recent]

            # 最新一条 = 当日
            latest = rec_rows[-1]
            base["asOfDate"] = latest.get("d")
            base["todayTotal"] = latest.get("q")
            base["todayChg"] = latest.get("ch")
            base["unit"] = latest.get("u")
            base["exchange"] = latest.get("ex", exch)

            # 5 日统计
            if len(rec_rows) >= 5:
                last5 = rec_rows[-5:]
                base["last5Total"] = sum(r.get("q", 0) for r in last5) / 5
                base["last5ChgAvg"] = sum(r.get("ch", 0) for r in last5) / 5

            # 同区间其他交易所汇总（诊断用）
            same_day = _TS_CACHE["receipt_by_date"].get(sym, {}).get(base["asOfDate"])
            if same_day and same_day.get("reg"):
                base["todayReg"] = same_day["reg"]

        else:
            base["warehouseErrors"].append(f"本地缓存无 {sym} 仓单数据（覆盖 {wr_range.get('first')}→{wr_range.get('last')} 共 {wr_range.get('days')} 日）")

        # ---------- 2. 交割（逐日逐合约）----------
        dl_daily = _TS_CACHE["delivery_daily"].get(sym, [])
        # 取最近 90 天
        if dl_daily:
            dl_daily_sorted = sorted(dl_daily, key=lambda r: r.get("d", ""))[-90:]
            base["delivery"] = [{
                "date": r.get("d"), "contract": r.get("con"),
                "vol": r.get("q"), "amount": r.get("a"),
                "efpVol": r.get("eq"), "efpAmount": r.get("ea"),
                "unit": r.get("u"),
            } for r in dl_daily_sorted]

        # ---------- 3. 交割（CZCE 月度品种级）----------
        dl_monthly = _TS_CACHE["delivery_monthly"].get(sym, [])
        if dl_monthly:
            dl_m_sorted = sorted(dl_monthly, key=lambda r: r.get("m", ""))[-12:]
            base["deliveryMonthly"] = [{
                "month": r.get("m"), "vol": r.get("q"),
                "amount": r.get("a"), "asOf": r.get("src"), "unit": r.get("u"),
            } for r in dl_m_sorted]

        # ---------- 4. 期转现 ----------
        efp_rows = _TS_CACHE["efp"].get(sym, [])
        if efp_rows:
            efp_sorted = sorted(efp_rows, key=lambda r: r.get("d", ""))[-60:]
            base["efp"] = [{
                "date": r.get("d"), "contract": r.get("con"),
                "vol": r.get("q"), "unit": r.get("u"),
            } for r in efp_sorted]

        # ---------- 5. 结构信号（仓单侧）----------
        if rec_rows and len(rec_rows) >= 20:
            # 最近 14 日仓单变动率 vs 14 日历史标准差
            recent14 = [r.get("ch", 0) or 0 for r in rec_rows[-14:]]
            chg_mean = sum(recent14) / len(recent14)
            chg_std = math.sqrt(sum((x - chg_mean) ** 2 for x in recent14) / len(recent14))
            latest_chg = rec_rows[-1].get("ch", 0) or 0
            if chg_std > 0:
                z_chg = (latest_chg - chg_mean) / chg_std
            else:
                z_chg = 0
            base["signals"] = {
                "14dChgMean": round(chg_mean, 2),
                "14dChgStd": round(chg_std, 2),
                "latestChgZscore": round(z_chg, 2),
                "latestChgAlert": z_chg > 2.0 or z_chg < -2.0,
                "trend": "累库加速" if latest_chg > 0 and z_chg > 0.5 else
                         "去库加速" if latest_chg < 0 and z_chg < -0.5 else
                         "正常波动",
            }

    return base


# ================================================================
# 广期所滚动交割配对 × 仓单（官方接口聚合）
# 数据源：GFEX 交割配对表 / 交割数据 / 仓单日报
# 口径：配对 ≠ 当日出库；配对日后第 2 个交易日为交收日
# ================================================================
_GFEX_HOST = "http://www.gfex.com.cn"
_GFEX_REFERERS = {
    "match": _GFEX_HOST + "/gfex/jgpdb/hqsj_tjsj.shtml",
    "delivery": _GFEX_HOST + "/gfex/jgsj/hqsj_tjsj.shtml",
    "wbill": _GFEX_HOST + "/gfex/cdrb/hqsj_tjsj.shtml",
}
_GFEX_PRODUCTS = [
    {"variety": "lc", "symbol": "LC", "name": "碳酸锂", "unit": "吨"},
    {"variety": "si", "symbol": "SI", "name": "工业硅", "unit": "吨"},
    {"variety": "ps", "symbol": "PS", "name": "多晶硅", "unit": "吨"},
    {"variety": "pt", "symbol": "PT", "name": "铂", "unit": "克"},
    {"variety": "pd", "symbol": "PD", "name": "钯", "unit": "克"},
]
_gfex_tls = threading.local()
_gfex_cache: Dict[str, tuple] = {}
_gfex_cache_lock = threading.RLock()


def _gfex_http() -> requests.Session:
    """线程隔离 GFEX Session，避免共享连接池并发异常"""
    sess = getattr(_gfex_tls, "session", None)
    if sess is None:
        sess = requests.Session()
        sess.trust_env = False
        sess.headers.update({
            "User-Agent": DEFAULT_HEADERS["User-Agent"],
            "Accept": "application/json, text/plain, */*",
        })
        _gfex_tls.session = sess
    return sess


def _gfex_cached(key: str, ttl: int, fetcher):
    now = time.time()
    with _gfex_cache_lock:
        hit = _gfex_cache.get(key)
        if hit and now - hit[0] < ttl:
            return hit[1]
    val = fetcher()
    with _gfex_cache_lock:
        _gfex_cache[key] = (now, val)
    return val


def _gfex_post(path: str, payload: dict, referer: str, timeout: int = 30) -> List[dict]:
    last_err = None
    for attempt in range(2):
        try:
            resp = _gfex_http().post(
                _GFEX_HOST + path,
                data=payload,
                headers={"Referer": referer, "Origin": _GFEX_HOST},
                timeout=timeout,
            )
            if resp.status_code != 200:
                raise RuntimeError(f"http_{resp.status_code}")
            body = resp.json()
            if str(body.get("code")) != "0":
                raise RuntimeError(str(body.get("msg") or "gfex_api_error"))
            rows = body.get("data")
            return rows if isinstance(rows, list) else []
        except Exception as e:
            last_err = e
            time.sleep(0.35 * (attempt + 1))
    raise RuntimeError(f"gfex_request_failed: {last_err}")


def _gfex_match_month(variety: str, month_compact: str) -> List[dict]:
    """交割配对表：返回指定月、剔除「总计」行后的逐笔配对"""
    current_month = datetime.now().strftime("%Y%m")
    ttl = 600 if month_compact == current_month else 86400

    def fetch():
        rows = _gfex_post(
            "/u/interfacesWebTiDeliveryMatchQuotes/loadList",
            {"variety": variety},
            _GFEX_REFERERS["match"],
        )
        out = []
        for r in rows:
            con = str(r.get("contractId") or "")
            d = str(r.get("matchDate") or "")
            if not con or con == "总计" or not d:
                continue
            if d.startswith(month_compact):
                out.append(r)
        return out

    return _gfex_cached(f"match:{variety}:{month_compact}", ttl, fetch)


def _gfex_delivery_month(variety: str, month_compact: str) -> List[dict]:
    """交割数据：按品种 + 月份返回真实出库/交收量（T+2）"""
    current_month = datetime.now().strftime("%Y%m")
    ttl = 600 if month_compact == current_month else 86400

    def fetch():
        rows = _gfex_post(
            "/u/interfacesWebTcDeliveryQuotes/loadList",
            {"begin_month": month_compact, "end_month": month_compact, "variety": variety},
            _GFEX_REFERERS["delivery"],
        )
        return [r for r in rows if str(r.get("contractId") or "")]

    return _gfex_cached(f"delivery:{variety}:{month_compact}", ttl, fetch)


def _gfex_warehouse(variety: str, anchor_compact: str) -> Optional[dict]:
    """仓单日报：从锚定日向前最多试 5 个自然日，返回「总计」行"""
    anchor = datetime.strptime(anchor_compact, "%Y%m%d")
    for step in range(0, 5):
        d = (anchor - timedelta(days=step)).strftime("%Y%m%d")
        key = f"wbill:{variety}:{d}"
        ttl = 300 if step == 0 else 3600

        def fetch(dd=d):
            rows = _gfex_post(
                "/u/interfacesWebTdWbillWeeklyQuotes/loadList",
                {"gen_date": dd, "variety": variety},
                _GFEX_REFERERS["wbill"],
                timeout=20,
            )
            if not rows:
                return None
            total = rows[0]
            if total.get("wbillQty") is None:
                return None
            return {
                "date": dd,
                "lastQty": total.get("lastWbillQty"),
                "qty": total.get("wbillQty"),
                "chg": total.get("diff"),
            }

        try:
            hit = _gfex_cached(key, ttl, fetch)
        except Exception:
            hit = None
        if hit:
            return hit
    return None


# ================================================================
# 郑商所滚动交割配对（CZCE FutureDataDelsettle）
# 数据源: http://www.czce.com.cn/cn/DFSStaticFiles/Future/YYYY/YYYYMMDD/FutureDataDelsettle.{xlsx|xls}
# 口径: 交易所原表「交割量（手，单边计算）」，即单边配对手数
# ================================================================
_CZCE_MATCH_HOST = "http://www.czce.com.cn"
_CZCE_MATCH_REFERER = _CZCE_MATCH_HOST + "/cn/jysj/jgpd/H770308index_1.htm"
_CZCE_MATCH_CACHE_DIR = os.path.join(BASE_DIR, "data", "ts", "czce_match")
_CZCE_VARIETY_NAMES = {
    "AP": "苹果", "CF": "棉花", "CJ": "红枣", "CY": "棉纱", "FG": "玻璃",
    "JR": "粳稻", "LR": "晚籼稻", "MA": "甲醇", "OI": "菜油", "PF": "短纤",
    "PK": "花生", "PL": "丙烯", "PM": "普麦", "PR": "瓶片", "PX": "对二甲苯",
    "RI": "早籼稻", "RM": "菜粕", "RS": "菜籽", "SA": "纯碱", "SF": "硅铁",
    "SH": "烧碱", "SM": "锰硅", "SR": "白糖", "TA": "PTA", "UR": "尿素",
    "WH": "强麦", "ZC": "动力煤",
}
_czce_day_cache: Dict[str, tuple] = {}
_czce_day_lock = threading.RLock()


def _czce_match_url(day_compact: str, ext: str) -> str:
    return (f"{_CZCE_MATCH_HOST}/cn/DFSStaticFiles/Future/"
            f"{day_compact[:4]}/{day_compact}/FutureDataDelsettle.{ext}")


def _czce_parse_rows(raw_rows: List[list]) -> List[dict]:
    """解析交割配对表：按「配对日期/合约代码」分块，跳过表头与合计行"""
    out: List[dict] = []
    cur: Optional[str] = None
    for row in raw_rows:
        if not row:
            continue
        c0 = str(row[0] if row[0] is not None else "").strip()
        if "配对日期" in c0 and "合约代码" in c0:
            m = re.search(r"合约代码[：:]\s*([A-Za-z]{1,2}\d{3,4})", c0)
            cur = m.group(1).upper() if m else None
            continue
        if cur is None or not c0 or c0 == "卖方会员":
            continue
        if "合计" in c0 or "小计" in c0:
            cur = None
            continue
        if len(row) < 5:
            continue
        try:
            qty = int(float(str(row[4]).replace(",", "").strip()))
        except Exception:
            continue
        if qty <= 0:
            continue
        out.append({
            "contract": cur,
            "sellerId": str(row[0] or "").strip(),
            "sellerName": str(row[1] or "").strip(),
            "buyerId": str(row[2] or "").strip(),
            "buyerName": str(row[3] or "").strip(),
            "qty": qty,
        })
    return out


def _czce_read_sheet(content: bytes, ext: str) -> List[dict]:
    """xlsx 走 openpyxl，旧 .xls 走 xlrd（交易所原始文件）"""
    if ext == "xlsx":
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(content), read_only=True, data_only=True)
        try:
            ws = wb.worksheets[0]
            raw = [list(r) for r in ws.iter_rows(values_only=True)]
        finally:
            wb.close()
    else:
        import xlrd
        wb = xlrd.open_workbook(file_contents=content)
        sh = wb.sheet_by_index(0)
        raw = [[sh.cell_value(i, j) for j in range(sh.ncols)] for i in range(sh.nrows)]
    return _czce_parse_rows(raw)


def _czce_fetch_day(day_compact: str) -> Optional[List[dict]]:
    """抓取单日配对文件；文件不存在返回 None；网络/解析异常抛错"""
    last_err = None
    net_err = None
    for ext in ("xlsx", "xls"):
        url = _czce_match_url(day_compact, ext)
        try:
            resp = _gfex_http().get(
                url,
                headers={"Referer": _CZCE_MATCH_REFERER},
                timeout=25,
            )
        except Exception as e:
            net_err = e
            continue
        if resp.status_code == 404:
            continue
        if resp.status_code != 200:
            last_err = RuntimeError(f"http_{resp.status_code}")
            continue
        if len(resp.content) < 200:
            last_err = RuntimeError("empty_file")
            continue
        try:
            return _czce_read_sheet(resp.content, ext)
        except Exception as e:
            last_err = e
            continue
    if net_err is not None and last_err is None:
        raise RuntimeError(f"czce_request_failed: {net_err}")
    if last_err is not None:
        raise RuntimeError(f"czce_parse_failed: {last_err}")
    return None


def _czce_day_rows(day_compact: str, today_compact: str) -> Optional[List[dict]]:
    """单日缓存：当日 5 分钟 TTL；历史日期成功解析后落盘永久缓存"""
    now = time.time()
    is_today = day_compact == today_compact
    ttl = 300 if is_today else 86400
    with _czce_day_lock:
        hit = _czce_day_cache.get(day_compact)
        if hit and now - hit[0] < ttl:
            return hit[1]

    if not is_today and os.path.isdir(_CZCE_MATCH_CACHE_DIR):
        path = os.path.join(_CZCE_MATCH_CACHE_DIR, f"{day_compact}.json")
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    rows = json.load(f)
                if isinstance(rows, list):
                    with _czce_day_lock:
                        _czce_day_cache[day_compact] = (now, rows)
                    return rows
            except Exception:
                pass

    rows = _czce_fetch_day(day_compact)
    if rows is not None and not is_today:
        try:
            os.makedirs(_CZCE_MATCH_CACHE_DIR, exist_ok=True)
            path = os.path.join(_CZCE_MATCH_CACHE_DIR, f"{day_compact}.json")
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(rows, f, ensure_ascii=False, separators=(",", ":"))
            os.replace(tmp, path)
        except Exception:
            pass
    with _czce_day_lock:
        _czce_day_cache[day_compact] = (now, rows)
    return rows


def _czce_month_days(month_compact: str, as_of_compact: str) -> List[str]:
    """当月交易日：优先取本地仓单日期序列（真实交易日），缺失时按工作日兜底"""
    prefix = f"{month_compact[:4]}-{month_compact[4:6]}"
    days = set()
    with _TS_LOCK:
        for rows in _TS_CACHE.get("receipt", {}).values():
            for r in rows:
                d = str(r.get("d") or "")
                if d.startswith(prefix) and d.replace("-", "") <= as_of_compact:
                    days.add(d)
    if days:
        return sorted(d.replace("-", "") for d in days)
    out = []
    y, m = int(month_compact[:4]), int(month_compact[4:6])
    cur = date(y, m, 1)
    while cur.month == m:
        c = cur.strftime("%Y%m%d")
        if c > as_of_compact:
            break
        if cur.weekday() < 5:
            out.append(c)
        cur += timedelta(days=1)
    return out


def _czce_receipt(symbol: str, as_of_dash: str) -> Optional[dict]:
    """取该品种不晚于数据日的最新仓单记录"""
    with _TS_LOCK:
        recs = _TS_CACHE.get("receipt", {}).get(symbol.upper(), [])
    best = None
    for r in recs:
        d = str(r.get("d") or "")
        if d and d <= as_of_dash and (best is None or d >= str(best.get("d") or "")):
            best = r
    return best


def _top_seats(counter: dict, limit: int = 3) -> List[dict]:
    """席位按配对手数降序，返回 Top N 及占比（单边口径）"""
    total = sum(counter.values())
    if total <= 0:
        return []
    ranked = sorted(counter.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]
    return [{"name": n, "lots": int(v), "share": round(v / total, 4)} for n, v in ranked]


def _seats_text(counter: dict, limit: int = 2) -> str:
    """席位摘要字符串：中粮期货、光大期货等"""
    if not counter:
        return "-"
    ranked = sorted(counter.items(), key=lambda kv: (-kv[1], kv[0]))
    names = [n for n, _ in ranked[:limit]]
    if not names:
        return "-"
    return "、".join(names) + ("等" if len(ranked) > limit else "")


def _build_czce_match_items(month_compact: str, today_compact: str,
                            errors: List[str]) -> Tuple[List[dict], Optional[str], bool]:
    """郑商所滚动交割配对：按合约聚合月累计/今日配对/成交笔数/席位，并关联本地仓单"""
    days = _czce_month_days(month_compact, today_compact)
    if not days:
        return [], None, True

    err_start = len(errors)
    by_day: Dict[str, List[dict]] = {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = {pool.submit(_czce_day_rows, d, today_compact): d for d in days}
        for fut in as_completed(futures):
            d = futures[fut]
            try:
                rows = fut.result()
            except Exception as e:
                errors.append(f"CZCE {d} 交割配对: {e}")
                continue
            if rows is not None:
                by_day[d] = rows

    if not by_day:
        # 全部日期都取不到：有错误即视为失败；无错误说明整月无配对文件
        return [], None, len(errors) == err_start

    # 数据日：当月取今日（若文件已生成）；历史月取最后一个有配对记录的交易日
    available_days = sorted(by_day.keys())
    if month_compact == today_compact[:6]:
        data_day = today_compact if today_compact in by_day else available_days[-1]
    else:
        with_rows = [d for d in available_days if by_day.get(d)]
        data_day = with_rows[-1] if with_rows else available_days[-1]
    as_of_dash = f"{data_day[:4]}-{data_day[4:6]}-{data_day[6:]}"

    con_total: Dict[str, int] = {}
    con_day_qty: Dict[str, Dict[str, int]] = {}
    con_day_deals: Dict[str, Dict[str, int]] = {}
    con_day_sellers: Dict[str, Dict[str, Dict[str, int]]] = {}
    con_day_buyers: Dict[str, Dict[str, Dict[str, int]]] = {}
    con_month_sellers: Dict[str, Dict[str, int]] = {}
    con_month_buyers: Dict[str, Dict[str, int]] = {}

    for d, rows in by_day.items():
        for r in rows:
            con = r["contract"]
            qty = int(r["qty"])
            con_total[con] = con_total.get(con, 0) + qty
            con_day_qty.setdefault(con, {})
            con_day_qty[con][d] = con_day_qty[con].get(d, 0) + qty
            con_day_deals.setdefault(con, {})
            con_day_deals[con][d] = con_day_deals[con].get(d, 0) + 1
            sellers = con_day_sellers.setdefault(con, {}).setdefault(d, {})
            buyers = con_day_buyers.setdefault(con, {}).setdefault(d, {})
            sname = r["sellerName"] or r["sellerId"]
            bname = r["buyerName"] or r["buyerId"]
            sellers[sname] = sellers.get(sname, 0) + qty
            buyers[bname] = buyers.get(bname, 0) + qty
            ms = con_month_sellers.setdefault(con, {})
            mb = con_month_buyers.setdefault(con, {})
            ms[sname] = ms.get(sname, 0) + qty
            mb[bname] = mb.get(bname, 0) + qty

    items: List[dict] = []
    for con, total in con_total.items():
        if total <= 0:
            continue
        m = re.match(r"^([A-Za-z]+)", con)
        variety = (m.group(1).upper() if m else con)
        name = _CZCE_VARIETY_NAMES.get(variety, variety)
        day_qty = con_day_qty.get(con, {})
        today_lots = int(day_qty.get(data_day, 0))
        deal_count = int(con_day_deals.get(con, {}).get(data_day, 0))
        sellers = con_day_sellers.get(con, {}).get(data_day) or con_month_sellers.get(con, {})
        buyers = con_day_buyers.get(con, {}).get(data_day) or con_month_buyers.get(con, {})
        seat_basis = "today" if today_lots > 0 and con_day_sellers.get(con, {}).get(data_day) else "month"
        rec = _czce_receipt(variety, as_of_dash)

        items.append({
            "exchange": "CZCE",
            "symbol": variety,
            "variety": name,
            "varietyCode": variety,
            "name": name,
            "contract": con,
            "monthMatched": int(total),
            "todayMatched": today_lots,
            "dealCount": deal_count,
            "month_cum_lots": int(total),
            "today_lots": today_lots,
            "deal_count": deal_count,
            "topSellers": _top_seats(sellers),
            "topBuyers": _top_seats(buyers),
            "top_sellers": _seats_text(sellers),
            "top_buyers": _seats_text(buyers),
            "sellerSeatCount": len(sellers),
            "buyerSeatCount": len(buyers),
            "seatBasis": seat_basis,
            "dailyVolumes": [
                {
                    "date": d[4:6] + "/" + d[6:8],
                    "fullDate": f"{d[:4]}-{d[4:6]}-{d[6:]}",
                    "lots": int(con_day_qty.get(con, {}).get(d, 0)),
                }
                for d in sorted(con_day_qty.get(con, {}).keys())
            ],
            "warehouseQty": rec.get("q") if rec else None,
            "warehouseUnit": (rec.get("u") or "手") if rec else "手",
            "warehouseChg": rec.get("ch") if rec else None,
            "warehouseAsOf": rec.get("d") if rec else None,
            "warehouseSource": "本地缓存 receipt.jsonl" if rec else "暂无",
            "dailyPrices": [],
        })

    items.sort(key=lambda x: (-x["monthMatched"], x["symbol"]))
    return items, data_day, True


def _trade_day_ordinal(month_dash: str, as_of_dash: str) -> int:
    """当月第 N 个交易日：优先用本地仓单日期序列（真实交易日），缺失时按工作日兜底"""
    days = set()
    with _TS_LOCK:
        for rows in _TS_CACHE.get("receipt", {}).values():
            for r in rows:
                d = r.get("d")
                if d and d.startswith(month_dash):
                    days.add(d)
    if days:
        return sum(1 for d in sorted(days) if d <= as_of_dash)
    y, m = int(month_dash[:4]), int(month_dash[5:7])
    cur = date(y, m, 1)
    cnt = 0
    while cur.month == m:
        if cur.weekday() < 5:
            cnt += 1
        cur += timedelta(days=1)
    return cnt


def _build_gfex_match_items(month_compact: str, today_compact: str,
                            errors: List[str]) -> Tuple[List[dict], Optional[str], bool]:
    """广期所滚动交割配对：官方接口实时聚合（配对/交割/仓单）"""
    err_start = len(errors)
    items: List[dict] = []
    latest_dates: List[str] = []

    for prod in _GFEX_PRODUCTS:
        try:
            rows = _gfex_match_month(prod["variety"], month_compact)
            if not rows:
                continue

            # 按合约 → 日期聚合配对手数与交割结算价
            by_con: Dict[str, Dict[str, dict]] = {}
            for r in rows:
                con = str(r.get("contractId") or "")
                d = str(r.get("matchDate") or "")
                qty = int(r.get("deliveryQty") or 0)
                if not con or not d:
                    continue
                slot = by_con.setdefault(con, {})
                day = slot.setdefault(d, {"qty": 0, "price": None})
                day["qty"] += qty
                if r.get("deliveryPrice") is not None:
                    day["price"] = float(r.get("deliveryPrice"))
            if not by_con:
                continue

            con_totals = {c: sum(v["qty"] for v in days.values()) for c, days in by_con.items()}
            main_con = max(con_totals, key=lambda c: (con_totals[c], c))
            days_map = by_con[main_con]
            latest_d = max(days_map.keys())
            latest_dates.append(latest_d)

            daily_prices = []
            for d in sorted(days_map.keys()):
                daily_prices.append({
                    "date": f"{d[4:6]}/{d[6:8]}",
                    "fullDate": f"{d[:4]}-{d[4:6]}-{d[6:8]}",
                    "price": days_map[d]["price"],
                    "volume": days_map[d]["qty"],
                    "isToday": False,
                })

            # 月累计已交割（交易所真实出库/交收量）
            month_delivered = None
            try:
                dl_rows = _gfex_delivery_month(prod["variety"], month_compact)
                month_delivered = sum(
                    int(r.get("deliveryQty") or 0)
                    for r in dl_rows
                    if str(r.get("contractId") or "") == main_con
                )
            except Exception as e:
                errors.append(f"{prod['symbol']} 月累计已交割: {e}")

            # 当前仓单 + 今日增减
            wh = None
            try:
                wh = _gfex_warehouse(prod["variety"], today_compact)
            except Exception as e:
                errors.append(f"{prod['symbol']} 仓单日报: {e}")
            wh_source = "GFEX 仓单日报"
            if wh is None:
                with _TS_LOCK:
                    recs = _TS_CACHE.get("receipt", {}).get(prod["symbol"], [])
                if recs:
                    last = recs[-1]
                    wh = {
                        "date": str(last.get("d", "")).replace("-", ""),
                        "qty": last.get("q"),
                        "chg": last.get("ch"),
                    }
                    wh_source = "本地缓存 receipt.jsonl"
                    errors.append(f"{prod['symbol']} 仓单日报不可用，已回退本地缓存 {last.get('d')}")

            items.append({
                "exchange": "GFEX",
                "symbol": prod["symbol"],
                "variety": prod["name"],
                "varietyCode": prod["symbol"],
                "name": prod["name"],
                "contract": main_con,
                "monthMatched": con_totals[main_con],
                "monthDelivered": month_delivered,
                "todayMatched": 0,
                "warehouseQty": wh.get("qty") if wh else None,
                "warehouseUnit": prod["unit"],
                "warehouseChg": wh.get("chg") if wh else None,
                "warehouseAsOf": (
                    f"{wh['date'][:4]}-{wh['date'][4:6]}-{wh['date'][6:]}"
                    if wh and wh.get("date") else None
                ),
                "warehouseSource": wh_source if wh else "暂无",
                "dailyPrices": daily_prices,
            })
        except Exception as e:
            errors.append(f"{prod['symbol']}: {e}")

    items.sort(key=lambda x: (-(x.get("monthMatched") or 0), x.get("symbol", "")))
    as_of_compact = max(latest_dates) if latest_dates else None
    if as_of_compact:
        as_of_dash = f"{as_of_compact[:4]}-{as_of_compact[4:6]}-{as_of_compact[6:]}"
        # “今日”统一对齐到当前数据日（asOfDate），避免数据尚未公布时误显示为 0
        for it in items:
            it["todayMatched"] = 0
            for p in it.get("dailyPrices", []):
                p["isToday"] = p.get("fullDate") == as_of_dash
                if p["isToday"]:
                    it["todayMatched"] = p.get("volume") or 0
    ok = bool(items) or len(errors) == err_start
    return items, as_of_compact, ok


@app.get("/api/delivery-match")
def api_delivery_match(month: str = Query("", description="月份 YYYY-MM，默认当月"),
                       exchange: str = Query("ALL", description="交易所筛选：ALL / GFEX / CZCE")):
    """广期所 + 郑商所滚动交割配对 · 存量与流量（配对量统一单边口径）"""
    now = datetime.now()
    default_month = now.strftime("%Y-%m")
    mm = (month or default_month).strip()
    try:
        datetime.strptime(mm, "%Y-%m")
        month_compact = mm.replace("-", "")
        month_label = mm
    except Exception:
        month_compact = now.strftime("%Y%m")
        month_label = now.strftime("%Y-%m")

    today_compact = now.strftime("%Y%m%d")
    today_dash = now.strftime("%Y-%m-%d")
    ex = str(exchange or "ALL").upper()
    if ex not in ("GFEX", "CZCE", "ALL"):
        ex = "ALL"
    want_gfex = ex in ("GFEX", "ALL")
    want_czce = ex in ("CZCE", "ALL")

    errors: List[str] = []
    items: List[dict] = []
    gfex_asof: Optional[str] = None
    czce_asof: Optional[str] = None
    gfex_ok = True
    czce_ok = True

    if want_gfex:
        g_items, gfex_asof, gfex_ok = _build_gfex_match_items(month_compact, today_compact, errors)
        items.extend(g_items)
    if want_czce:
        c_items, czce_asof, czce_ok = _build_czce_match_items(month_compact, today_compact, errors)
        items.extend(c_items)

    items.sort(key=lambda x: (-(x.get("monthMatched") or 0), x.get("exchange", ""), x.get("symbol", "")))
    as_of_compact = max([d for d in (gfex_asof, czce_asof) if d] or [today_compact])
    as_of_dash = f"{as_of_compact[:4]}-{as_of_compact[4:6]}-{as_of_compact[6:]}"
    ordinal = _trade_day_ordinal(month_label, as_of_dash)

    if ex == "ALL":
        ok = gfex_ok or czce_ok
        partial = not (gfex_ok and czce_ok)
    elif ex == "CZCE":
        ok = czce_ok
        partial = not czce_ok
    else:
        ok = gfex_ok
        partial = not gfex_ok

    if ex == "CZCE":
        source = "郑州商品交易所 · 期货交割配对表（单边口径） / 本地仓单缓存"
        unit_note = "配对量为交易所原表「交割量（手，单边计算）」；仓单取本地 receipt.jsonl，单位随品种（张/手）"
    elif ex == "GFEX":
        source = "广州期货交易所 · 交割配对表 / 交割数据 / 仓单日报"
        unit_note = "仓单量按交易所仓单日报口径展示：碳酸锂/工业硅/多晶硅为吨，铂/钯为克"
    else:
        source = ("广州期货交易所 · 交割配对表 / 交割数据 / 仓单日报 + "
                  "郑州商品交易所 · 期货交割配对表（单边口径） / 本地仓单缓存")
        unit_note = "配对量均为单边口径；广期所仓单按吨/克，郑商所仓单取本地缓存（张/手）"

    return {
        "ok": ok,
        "partial": partial,
        "mock": False,
        "exchange": ex,
        "month": month_label,
        "asOfDate": as_of_dash,
        "today": today_dash,
        "tradeDayOrdinal": ordinal,
        "source": source,
        "fetchTs": now.isoformat(timespec="seconds"),
        "unitNote": unit_note,
        "items": items,
        "errors": errors,
    }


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


# ==================== Phase 2：交易所官方 EOD 数据 API ====================
# 说明：以下接口只读 SQLite 单一事实源（data/ts/ts_snapshots.sqlite3），
#       不触达新浪，不影响盘中高频路径；数据源为五所官方收盘结算数据。

@app.get("/api/exchange/main-contracts")
def exchange_main_contracts(date: str = Query("", description="交易日 YYYY-MM-DD，空=最新")):
    """官方主力合约口径：每品种取该交易日期货 EOD 持仓量最大的合约。"""
    try:
        from core_common import exchange_store as store
        res = store.get_main_contracts(date or None)
        return {"ok": True, **res}
    except Exception as e:
        return {"ok": False, "error": f"exchange_sqlite_unavailable: {e}", "symbols": {}}


@app.get("/api/exchange/option-eod")
def exchange_option_eod(
    symbol: str = Query(..., description="品种代码，如 CU / M / AP"),
    date: str = Query("", description="交易日 YYYY-MM-DD，空=最新"),
):
    """单品种官方期权 EOD 结算数据（五所官方口径，非新浪盘中快照）。"""
    sym = str(symbol or "").upper()
    try:
        from core_common import exchange_store as store
        # 只取最近 60 个交易日窗口，避免全历史（单品种可达 23 万行）拖慢接口
        hist = store.read_option_symbol_history(sym, last_n_days=60)
        dates = hist.get("dates") or []
        if not dates:
            return {
                "ok": False, "symbol": sym, "reason": "no_official_option_eod",
                "tip": "该品种暂无官方期权 EOD 归档，请先运行 maintenance/import_opt_hist_sqlite.py",
                "rows": [], "dates": [],
            }
        target = date or dates[-1]
        rows = hist.get("rows", {}).get(target, [])
        return {
            "ok": bool(rows),
            "symbol": sym,
            "exchange": hist.get("exchange"),
            "tradeDate": target,
            "availableDates": dates[-30:],
            "count": len(rows),
            "rows": rows,
            "source": "sqlite_exchange_option_eod",
        }
    except Exception as e:
        return {"ok": False, "symbol": sym, "error": f"exchange_sqlite_unavailable: {e}", "rows": []}


@app.get("/api/flow/eod")
def api_flow_eod(date: str = Query("", description="YYYY-MM-DD，默认最新官方 EOD")):
    """官方 EOD 全合约 ΔOI 资金流，与 8766 分时 5s 资金流严格隔离。"""
    try:
        target = date.strip() if isinstance(date, str) and date.strip() else None
        return _eod_flow.compute_eod_flow(target)
    except Exception as e:
        return JSONResponse(status_code=500, content={
            "ok": False,
            "error": f"eod_flow_failed: {e}",
            "source": "sqlite_exchange_eod_ssot",
        })


@app.get("/api/flow/eod/history")
def api_flow_eod_history(days: int = Query(600, ge=30, le=700)):
    """官方 EOD 日度历史序列（全历史默认 600 个交易日）。

    market/sectors 同时返回 deposit（沉淀资金，亿元）、netFlow（日净流，亿元）、
    cumNetFlow（累计净流）与 yoy（前一年同比 %），供前端柱状图 + 同比折线使用。
    口径与 /api/flow/eod 完全一致，不与 8766 分时资金流混算。
    """
    try:
        payload = _eod_flow.compute_eod_history(days)
        if not payload.get("ok"):
            return JSONResponse(status_code=404, content=payload)
        return JSONResponse(content=payload, headers={
            "Cache-Control": "no-cache",
            "X-Data-Source": "sqlite_exchange_eod_ssot",
        })
    except Exception as e:
        return JSONResponse(status_code=500, content={
            "ok": False,
            "error": f"eod_history_failed: {e}",
            "source": "sqlite_exchange_eod_ssot",
        })


def _probe_service(url: str, timeout: float = 2.0) -> dict:
    t0 = time.time()
    try:
        sess = requests.Session()
        sess.trust_env = False
        resp = sess.get(url, timeout=timeout)
        elapsed = int((time.time() - t0) * 1000)
        try:
            body = resp.json()
        except ValueError:
            body = {}
        return {
            "ok": resp.status_code == 200,
            "httpStatus": resp.status_code,
            "latencyMs": elapsed,
            "status": body.get("status") or body.get("marketStatus"),
            "tradingDay": body.get("tradingDay"),
            "raw": body if isinstance(body, dict) else {},
        }
    except Exception as exc:
        return {
            "ok": False,
            "httpStatus": None,
            "latencyMs": int((time.time() - t0) * 1000),
            "error": f"{type(exc).__name__}: {exc}",
        }


@app.get("/api/system/health")
def api_system_health():
    """三通道健康聚合：8765 / 8766 / 8767 + 五所最近官方 EOD 日期。"""
    cur_td, prev_td, _ = get_trading_day_pair()
    now = datetime.now()
    # EOD 期望日口径：归属交易日的 EOD 只在该交易日日盘收盘（16:30）之后才应存在。
    # 夜盘 20:50 起归属交易日已切到下一交易日，但该交易日尚未开盘/收盘，
    # 此时仍以上一交易日 EOD 作为期望值，避免新交易日刚开始就误报「EOD 滞后」。
    cur_td_date = datetime.strptime(cur_td, "%Y%m%d").date()
    if now.date() > cur_td_date:
        expected_eod = cur_td          # 周末/节假日回看：最近已收盘交易日的 EOD 应已齐
    elif now.date() == cur_td_date and (now.hour, now.minute) >= (16, 30):
        expected_eod = cur_td          # 当日日盘已收盘，期望当日 EOD
    else:
        expected_eod = prev_td         # 交易日尚未收盘（含夜盘/盘中），期望上一交易日 EOD
    expected_iso = f"{expected_eod[:4]}-{expected_eod[4:6]}-{expected_eod[6:8]}"

    services = {
        "8765": {"ok": True, "status": "ok", "latencyMs": 0, "role": "options/term-struct/advisor"},
    }
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = {
            "8766": pool.submit(_probe_service, "http://127.0.0.1:8766/health"),
            "8767": pool.submit(_probe_service, "http://127.0.0.1:8767/health"),
        }
        for name, fut in futures.items():
            try:
                services[name] = fut.result(timeout=3.5)
            except Exception as exc:
                services[name] = {"ok": False, "latencyMs": None, "error": str(exc)}
    services["8766"]["role"] = "flow-5s"
    services["8767"]["role"] = "macro-inventory"

    exchange_info: Dict[str, dict] = {}
    try:
        conn = _exchange_store.connect(readonly=True)
        try:
            statuses = _exchange_store.latest_status_by_exchange(conn)
            latest = _exchange_store.latest_completed_dates(conn)
        finally:
            conn.close()
        for ex in _exchange_store.EXCHANGES:
            st = statuses.get(ex) or {}
            last = latest.get(ex)
            lag = None
            if last and expected_iso:
                try:
                    lag = _trading_calendar.count_trading_days(last, expected_iso)
                except Exception:
                    lag = None
            exchange_info[ex] = {
                "latest": last,
                "status": st.get("status") or "missing",
                "contractCount": st.get("contract_count"),
                "settleRatio": st.get("settle_nonnull_ratio"),
                "oiEqVolRatio": st.get("oi_eq_vol_ratio"),
                "lagTradingDays": lag,
                "ok": bool(last and last >= expected_iso) if last else False,
            }
    except Exception as exc:
        exchange_info = {"error": f"{type(exc).__name__}: {exc}"}

    degraded = [k for k, v in services.items() if not v.get("ok")]
    eod_ok = ("error" not in exchange_info) and all(
        v.get("ok") for ex, v in exchange_info.items()
        if ex in _exchange_store.EXCHANGES and isinstance(v, dict)
    )
    return {
        "ok": not degraded and eod_ok,
        "degradedServices": degraded,
        "time": now.strftime("%Y-%m-%d %H:%M:%S"),
        "tradingDay": cur_td,
        "prevTradingDay": prev_td,
        "expectedEodDate": expected_iso,
        "services": services,
        "exchanges": exchange_info,
        "eodOk": eod_ok,
        "note": "任一服务异常不阻断其他模块；交易所 lagTradingDays>0 表示官方 EOD 尚未到最新交易日",
    }


def get_iv_surface(
    symbol: str = Query("P", description="全市场商品期权品种代码，如 P, M, FG, SA, LH, CU, AU, SC, LC"),
    nocache: bool = Query(False, description="是否跳过本地 20 秒缓存"),
    timeMode: str = Query("trading", description="时间口径: trading(交易日年化244) | calendar(自然日年化365)"),
    date: str = Query("", description="可选：指定历史交易日(YYYYMMDD)，优先从 surface_snapshots/ 读取归档"),
):
    """曲面查询：date 参数存在时优先读归档 snapshot；否则走实时拉取。"""
    t0 = time.time()
    sym = re.sub(r"[^A-Za-z]", "", symbol).upper()
    if not sym:
        raise HTTPException(status_code=400, detail="品种代码不能为空")

    # 注意：直接以 Python 函数方式调用时（如 startup_selftest / vix_scheduler），
    # date 默认值会是 Query 对象而非字符串，必须归一化，否则会误入归档分支返回 404
    arch = date.strip() if isinstance(date, str) else ""

    # ========== 历史归档优先：收盘快照 -> 两年历史曲面 ==========
    if arch:
        snap_path = os.path.join(SNAPSHOT_DIR, f"{sym}_{arch}.json")
        hist_path = os.path.join(SURFACE_HIST_DIR, arch, f"{sym}.json")
        if os.path.exists(snap_path):
            src_path, src_tag = snap_path, "surface_snapshot_archive"
        elif os.path.exists(hist_path):
            src_path, src_tag = hist_path, "surface_hist_archive"
        else:
            src_path, src_tag = "", ""
        if src_path:
            try:
                with open(src_path, "r", encoding="utf-8") as f:
                    snap = json.load(f)
                # 归档文件格式与实时返回不同，做标准化
                return {
                    "symbol": sym,
                    "name": (SYMBOL_META.get(sym) or {}).get("name", sym),
                    "exchange": (SYMBOL_META.get(sym) or {}).get("exchange", ""),
                    "optionStyle": snap.get("optionStyle", "EUROPEAN"),
                    "contractMultiplier": (SYMBOL_META.get(sym) or {}).get("multiplier", 10),
                    "timeMode": timeMode,
                    "tradingDay": arch,
                    "prevTradingDay": "",
                    "prevCalendarGap": 0,
                    "timestamp": snap.get("savedAt", f"{arch[4:6]}-{arch[6:8]} 归档"),
                    "quoteDate": arch[:4] + "-" + arch[4:6] + "-" + arch[6:8],
                    "quoteTime": snap.get("savedAt", ""),
                    "fetchTime": snap.get("savedAt", ""),
                    "quoteSource": src_tag,
                    "dataSource": src_tag,
                    "akshareVersion": "SnapshotArchive",
                    "elapsedMs": 0,
                    "cached": True,
                    "archived": True,
                    "simulated": False,
                    "expiries": snap.get("expiries", []),
                    "hv": {"hv10": None, "hv20": None, "hv60": None, "asOf": arch, "bars": 0},
                    "frontAtmIv": None,
                    "vrp": None,
                    "mainExpiry": None,
                    "riskFreeRate": snap.get("riskFreeRate", 0.018),
                    "annualBasis": 244,
                    "strikes": [],
                    "maturities": [],
                }
            except Exception as e:
                return JSONResponse(
                    status_code=500,
                    content={"detail": f"归档文件解析失败: {e}", "path": src_path},
                )
        else:
            return JSONResponse(
                status_code=404,
                content={
                    "detail": f"归档不存在: {snap_path} / {hist_path}",
                    "tip": "只有交易日收盘归档或已构建的历史曲面才可回看",
                },
            )

    t_mode = "calendar" if str(timeMode).lower() == "calendar" else "trading"
    cache_key = (sym, t_mode)
    now = time.time()
    if not nocache and cache_key in SURFACE_CACHE and (now - SURFACE_CACHE[cache_key][0] < CACHE_TTL):
        cached = dict(SURFACE_CACHE[cache_key][1])
        cached["cached"] = True
        return cached

    meta = resolve_symbol_meta(sym)
    cur_td, prev_td, prev_cal_gap = get_trading_day_pair()

    # 合约发现与日 K 历史波动率并行，期货映射紧随发现结果发起
    with ThreadPoolExecutor(max_workers=2) as pre_pool:
        hv_future = pre_pool.submit(fetch_historical_vol, sym)
        sina_ex, contract_pairs = discover_sina_contracts(sym, meta)
        yymms = [p[3] for p in contract_pairs]
        fut_future = pre_pool.submit(fetch_futures_maps_sina, sym, yymms)
        fut_map, prev_fut_map, fut_oi_map, quote_meta = fut_future.result()
        hv_info = hv_future.result()

    expiries_out = []
    prev_expiries_out = []
    total_dirty = 0
    cached_baseline = load_archived_prev_close(sym, prev_td)
    need_prev = (cached_baseline is None) and ALLOW_PREV_BACKFILL

    def _collect(futures):
        live_out, prev_out, dirty_out = [], [], 0
        for f in as_completed(futures):
            live_res, prev_res, dirty_c = f.result()
            dirty_out += dirty_c
            if live_res:
                live_out.append(live_res)
            if prev_res:
                prev_out.append(prev_res)
        return live_out, prev_out, dirty_out

    def _fetch_expiries(batch_pairs):
        """并发抓取一批到期月，保持与原全量抓取完全一致的解析口径"""
        global _PROC_POOL
        if not batch_pairs:
            return [], [], 0
        task_args = [
            (
                sym, meta, sina_ex, exp_date, cal_dte, trd_dte, yymm, code,
                fut_map, prev_fut_map, t_mode, prev_cal_gap, need_prev,
            )
            for (exp_date, cal_dte, trd_dte, yymm, code) in batch_pairs
        ]
        # 定价为 CPU 密集型，优先用常驻进程池并行；失败则回退线程池保证可用性
        try:
            pool = get_proc_pool()
            futures = [pool.submit(fetch_one_tquote_sina, *args) for args in task_args]
            return _collect(futures)
        except Exception as e:
            print(f"[并行降级] 进程池异常，回退线程池: {e}")
            with _PROC_POOL_LOCK:
                try:
                    if _PROC_POOL is not None:
                        _PROC_POOL.shutdown(wait=False)
                except Exception:
                    pass
                _PROC_POOL = None
        with ThreadPoolExecutor(max_workers=min(6, len(task_args))) as pool:
            futures = [pool.submit(fetch_one_tquote_sina, *args) for args in task_args]
            return _collect(futures)

    # 只抓最终会展示的前 6 个到期月；不足 6 个时再补抓后续到期月，结果与全量抓取一致
    expiries_out, prev_expiries_out, total_dirty = _fetch_expiries(contract_pairs[:6])
    if len(expiries_out) < 6 and len(contract_pairs) > 6:
        live_extra, prev_extra, dirty_extra = _fetch_expiries(contract_pairs[6:])
        expiries_out += live_extra
        prev_expiries_out += prev_extra
        total_dirty += dirty_extra

    expiries_out.sort(key=lambda x: x["dte"])
    expiries_out = expiries_out[:6]

    if not expiries_out:
        raise HTTPException(
            status_code=502,
            detail=f"新浪直连未获取到 {sym} 有效期权曲面（交易所={sina_ex}，已探测 {[p[4] for p in contract_pairs[:5]]}）"
        )

    # ---- 主力合约动态识别（不再硬编码下标）----
    # 优先按标的期货持仓量（fut_oi_map）最大判定；缺失时按该到期月期权总持仓量（callOI+putOI）最大判定
    def _contract_yymm(c: str) -> str:
        return normalize_yymm(re.sub(r"\D", "", str(c or "")))

    yymm_to_exp = {_contract_yymm(e.get("contract", "")): e for e in expiries_out}
    main_yymm = None
    if fut_oi_map and yymm_to_exp:
        cand = [(y, fut_oi_map.get(y, 0)) for y in yymm_to_exp if fut_oi_map.get(y, 0) > 0]
        if cand:
            cand.sort(key=lambda x: x[1], reverse=True)
            main_yymm = cand[0][0]
    if main_yymm is None:
        cand = []
        for y, e in yymm_to_exp.items():
            tot = sum((int(s.get("callOI") or 0) + int(s.get("putOI") or 0)) for s in e.get("strikes", []))
            if tot > 0:
                cand.append((y, tot))
        if cand:
            cand.sort(key=lambda x: x[1], reverse=True)
            main_yymm = cand[0][0]
    if main_yymm is None and yymm_to_exp:
        main_yymm = sorted(yymm_to_exp.keys())[0]
    for y, e in yymm_to_exp.items():
        e["is_main"] = (y == main_yymm)
    main_expiry_contract = yymm_to_exp.get(main_yymm, {}).get("contract") if main_yymm else None
    # 同步标记开盘基准里的对应月份
    for e in prev_expiries_out:
        e["is_main"] = (_contract_yymm(e.get("contract", "")) == main_yymm)

    open_baseline = cached_baseline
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

    fetch_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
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
        "timestamp": fetch_time,
        "fetchTime": fetch_time,
        "quoteDate": quote_meta.get("quoteDate"),
        "quoteClock": quote_meta.get("quoteClock"),
        "quoteTime": quote_meta.get("quoteTime"),
        "quoteSource": "sina_nf0" if quote_meta.get("quoteTime") else None,
        "elapsedMs": int((time.time() - t0) * 1000),
        "cached": False,
        "dirtyFilteredCount": total_dirty,
        "hv": hv_info,
        "frontAtmIv": front_atm_iv,
        "vrp": vrp,
        "ivPercentile": iv_pct,
        "ivHistoryDays": iv_hist_days,
        "mainExpiry": main_expiry_contract,
        "expiries": expiries_out,
        "openBaseline": open_baseline,
    }

    save_daily_surface_snapshot(sym, cur_td, payload)
    SURFACE_CACHE[cache_key] = (now, payload)
    return payload


# ==================== 7.5 商品 VIX（C-VIX）后台全量调度 ====================
# 情绪×VIX 页面口径：单品种 30D VIX 必须放慢节奏全量扫描，交互式 /api/surface 优先
VIX_SECTOR_MAP = {
    "P": "油脂油料", "M": "油脂油料", "Y": "油脂油料", "A": "油脂油料", "B": "油脂油料",
    "RM": "油脂油料", "OI": "油脂油料",
    "C": "农副软商", "CS": "农副软商", "JD": "农副软商", "LH": "农副软商", "LG": "农副软商",
    "SR": "农副软商", "CF": "农副软商", "PK": "农副软商", "AP": "农副软商", "CJ": "农副软商",
    "I": "黑色系", "JM": "黑色系", "J": "黑色系", "RB": "黑色系", "HC": "黑色系",
    "SM": "黑色系", "SF": "黑色系", "SS": "黑色系",
    "L": "能源化工", "V": "能源化工", "PP": "能源化工", "PG": "能源化工", "EB": "能源化工",
    "EG": "能源化工", "BZ": "能源化工", "TA": "能源化工", "MA": "能源化工", "PF": "能源化工",
    "PX": "能源化工", "SH": "能源化工", "UR": "能源化工", "PR": "能源化工", "RU": "能源化工",
    "BU": "能源化工", "BR": "能源化工", "FU": "能源化工", "SP": "能源化工", "SC": "能源化工",
    "NR": "能源化工", "LU": "能源化工",
    "CU": "有色金属", "AL": "有色金属", "ZN": "有色金属", "PB": "有色金属", "NI": "有色金属",
    "SN": "有色金属", "AO": "有色金属", "BC": "有色金属", "AD": "有色金属",
    "AU": "贵金属", "AG": "贵金属",
    "SA": "新能源/建材", "FG": "新能源/建材", "SI": "新能源/建材", "LC": "新能源/建材",
    "PS": "新能源/建材",
}

VIX_SYMBOL_CATALOG = [
    {"symbol": sym, "sector": VIX_SECTOR_MAP.get(sym, "其他")}
    for sym in SYMBOL_META.keys()
]

vix_scheduler = CommodityVixScheduler(
    symbol_catalog=VIX_SYMBOL_CATALOG,
    fetch_surface_fn=lambda sym, nocache: get_iv_surface(sym, nocache=nocache, timeMode="calendar"),
    flow_bridge_url="http://127.0.0.1:8766",
    interval_sec=300,
    pace_sec=0.45,
    snapshot_dir=os.path.join(BASE_DIR, "vix_snapshots"),
    is_trading_day_fn=is_trading_day,
    night_closed_eve_fn=_trading_calendar.is_night_closed_eve,
)


@app.get("/api/surface")
def api_surface(
    symbol: str = Query("P", description="全市场商品期权品种代码，如 P, M, FG, SA, LH, CU, AU, SC, LC"),
    nocache: bool = Query(False, description="是否跳过本地 20 秒缓存"),
    timeMode: str = Query("trading", description="时间口径: trading(交易日年化244) | calendar(自然日年化365)"),
    date: str = Query("", description="可选：指定历史交易日(YYYYMMDD)，优先从 surface_snapshots/ 读取归档"),
):
    """交互式曲面请求：优先占用数据源，后台 VIX 扫描主动让路；date 非空时读归档"""
    vix_scheduler.begin_interactive()
    try:
        return get_iv_surface(symbol=symbol, nocache=nocache, timeMode=timeMode, date=date)
    finally:
        vix_scheduler.end_interactive()


@app.get("/api/vix")
def get_vix_snapshot():
    """商品 VIX 最新快照（纯内存读，秒级返回）"""
    return vix_scheduler.get_status_payload()


@app.post("/api/vix/scan")
def trigger_vix_scan():
    """异步触发一轮后台全量 VIX 扫描，立即返回"""
    vix_scheduler.trigger_now()
    return {"ok": True, "scanning": True, "tip": "后台低优先级扫描已触发，可轮询 /api/vix 查看进度"}


# ==================== 7.6 单品种两年历史（30D VIX + 历史情绪） ====================
# 数据源：data/ts/ts_snapshots.sqlite3（五所官方 EOD）+ option_hist.sqlite3（真实到期日）
# 口径：
#   1) 历史 30D VIX 与实时 C-VIX 共用同一套 CBOE 无模型方差 + 30 日恒定期限方差插值；
#      历史端使用官方结算价 settle（实时端用盘中 bid/ask 中间价），差异需在界面明示。
#   2) 历史情绪沿用三因子框架：加权涨跌 40% + 持仓行为 35% + 所属板块广度 25%；
#      单品种日频波动大，额外返回 5 日 EMA，前端同时展示原始值与平滑值。
# 本段只读 SQLite，不写入任何行情/定价数据。
HISTORY_CACHE_DIR = os.path.join(BASE_DIR, "data", "history")
os.makedirs(HISTORY_CACHE_DIR, exist_ok=True)
HISTORY_SCHEMA_VERSION = 2
_HISTORY_LOCK = threading.RLock()
_HISTORY_MEM: Dict[str, dict] = {}
_HISTORY_BUILD_LOCKS: Dict[str, threading.Lock] = {}
_FUT_DAILY_CACHE: Dict[str, object] = {"key": None, "builtAt": 0.0, "days": {}}
_FUT_BUILD_LOCK = threading.Lock()
_EXPIRY_MAP_CACHE: Dict[str, Tuple[float, Dict[str, str]]] = {}
_HISTORY_CACHE_TTL = 3600.0


def _history_ro_conn(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=15.0)
    conn.row_factory = sqlite3.Row
    return conn


def _history_latest_eod() -> str:
    """全库最新官方 EOD 交易日（期货表有 (trade_date, exchange) 索引，秒级返回）"""
    try:
        conn = _history_ro_conn(TS_SNAPSHOT_DB)
        try:
            row = conn.execute(
                "SELECT MAX(trade_date) FROM exchange_daily_quotes WHERE is_eod=1"
            ).fetchone()
            return str(row[0]) if row and row[0] else ""
        finally:
            conn.close()
    except sqlite3.Error:
        return ""


def _option_expiry_map(symbol: str) -> Dict[str, str]:
    """exp(YYMM) -> 真实到期日 YYYY-MM-DD；来自 option_hist 的官方/最后交易日字段"""
    try:
        mtime = os.path.getmtime(OPT_HIST_DB)
    except OSError:
        mtime = 0.0
    hit = _EXPIRY_MAP_CACHE.get(symbol)
    if hit and hit[0] == mtime:
        return hit[1]
    mapping: Dict[str, str] = {}
    try:
        conn = _history_ro_conn(OPT_HIST_DB)
        try:
            rows = conn.execute(
                "SELECT exp, MAX(expiry_date) FROM contract_meta "
                "WHERE symbol=? AND expiry_date IS NOT NULL GROUP BY exp",
                (symbol,),
            ).fetchall()
            mapping = {str(r[0]): str(r[1]) for r in rows if r[0] and r[1]}
        finally:
            conn.close()
    except sqlite3.Error:
        mapping = {}
    _EXPIRY_MAP_CACHE[symbol] = (mtime, mapping)
    return mapping


def _vix_history_point(symbol: str, day_iso: str, day_exp: dict, expiry_map: Dict[str, str]) -> Optional[dict]:
    """单个交易日的 30D VIX：OTM 结算价 -> CBOE 方差 -> 30D 方差插值"""
    expiries = []
    for exp, bucket in day_exp.items():
        expiry_iso = expiry_map.get(exp)
        if not expiry_iso:
            continue
        try:
            dte = (date.fromisoformat(expiry_iso) - date.fromisoformat(day_iso)).days
        except ValueError:
            continue
        if dte < 1:
            continue
        fwd_list = sorted(bucket["fwd"]) if bucket["fwd"] else []
        if not fwd_list:
            continue
        forward = fwd_list[len(fwd_list) // 2]
        if forward <= 0:
            continue
        # OTM 选择：K>=F 用 Call，K<F 用 Put（与实时曲面 OTM 行一致）
        picks: Dict[float, float] = {}
        for k, v in bucket["C"].items():
            if k >= forward and v > 0:
                picks[k] = v
        for k, v in bucket["P"].items():
            if k < forward and v > 0 and k not in picks:
                picks[k] = v
        if len(picks) < 5:
            continue
        strikes = [
            {"strike": k, "iv": 0.0, "bidPx": q, "askPx": q}
            for k, q in sorted(picks.items())
        ]
        expiries.append({
            "contract": f"{symbol}{exp}",
            "forward": forward,
            "dte": float(max(0.5, dte)),
            "strikes": strikes,
        })
    if not expiries:
        return None
    res = compute_symbol_vix30({
        "symbol": symbol,
        "riskFreeRate": 0.018,
        "hv": {},
        "expiries": expiries,
    })
    if not res:
        return None
    vix = float(res.get("vix") or 0.0)
    if not math.isfinite(vix) or vix <= 0 or vix > 300:
        return None
    return {
        "d": day_iso,
        "v": round(vix, 2),
        "nc": res.get("nearContract"),
        "nd": res.get("nearDte"),
        "xc": res.get("nextContract"),
        "xd": res.get("nextDte"),
        "m": res.get("method"),
    }


def _calc_vix_history(symbol: str) -> List[dict]:
    """全历史逐日回算 30D VIX（按 trade_date 流式处理，避免一次性载入数十万行）"""
    expiry_map = _option_expiry_map(symbol)
    if not expiry_map:
        return []
    points: List[dict] = []
    conn = None
    try:
        conn = _history_ro_conn(TS_SNAPSHOT_DB)
        cursor = conn.execute(
            """
            SELECT trade_date, exp, opt_type, strike, settle, underlying_price
            FROM exchange_option_daily_quotes
            WHERE symbol=? AND is_eod=1 AND settle>0 AND underlying_price>0 AND strike>0
            ORDER BY trade_date, exp, opt_type, strike
            """,
            (symbol,),
        )
        current_day = None
        day_exp: Dict[str, dict] = {}
        for row in cursor:
            d = str(row["trade_date"])
            if d != current_day:
                if current_day and day_exp:
                    pt = _vix_history_point(symbol, current_day, day_exp, expiry_map)
                    if pt:
                        points.append(pt)
                current_day = d
                day_exp = {}
            exp = str(row["exp"])
            bucket = day_exp.setdefault(exp, {"fwd": [], "C": {}, "P": {}})
            try:
                bucket["fwd"].append(float(row["underlying_price"]))
                strike = float(row["strike"])
                settle = float(row["settle"])
            except (TypeError, ValueError):
                continue
            side = bucket["C"] if str(row["opt_type"]).upper() == "C" else bucket["P"]
            if settle > 0 and (strike not in side or settle > side[strike]):
                side[strike] = settle
        if current_day and day_exp:
            pt = _vix_history_point(symbol, current_day, day_exp, expiry_map)
            if pt:
                points.append(pt)
    except sqlite3.Error:
        return points
    finally:
        if conn is not None:
            conn.close()
    return points


def _build_futures_daily() -> dict:
    """按交易日聚合全品种期货 EOD：OI 加权涨跌、同合约 ΔOI、所属板块广度。

    仅使用两日都存在且持仓有效的合约计算 ΔOI，避免新挂牌/摘牌造成的伪增仓；
    匹配覆盖率低于 75% 时判定为基准重置，持仓行为因子回中性。
    """
    latest = _history_latest_eod()
    now = time.time()
    cached_key = _FUT_DAILY_CACHE.get("key")
    if cached_key == latest and _FUT_DAILY_CACHE.get("days") and (now - float(_FUT_DAILY_CACHE.get("builtAt") or 0)) < _HISTORY_CACHE_TTL:
        return _FUT_DAILY_CACHE

    days: Dict[str, Dict[str, dict]] = {}
    prev_oi: Dict[str, Dict[str, int]] = {}
    conn = None
    try:
        conn = _history_ro_conn(TS_SNAPSHOT_DB)
        cursor = conn.execute(
            """
            SELECT trade_date, symbol, contract, price, settle, prev_settle, oi
            FROM exchange_daily_quotes
            WHERE is_eod=1 AND oi>0
            ORDER BY trade_date, symbol, contract
            """
        )
        current_day = None
        day_acc: Dict[str, dict] = {}

        def finalize_day(day_iso: str, acc: Dict[str, dict]) -> None:
            calc: Dict[str, dict] = {}
            for sym, a in acc.items():
                if a["den"] <= 0 or a["oi"] <= 0:
                    continue
                wpx = a["nump"] / a["den"]
                wpx_prev = (a["numpc"] / a["denc"]) if a["denc"] > 0 else wpx
                wprev = (a["numpv"] / a["denv"]) if a["denv"] > 0 else 0.0
                chg = ((wpx_prev - wprev) / wprev * 100.0) if wprev > 0 else 0.0
                po = prev_oi.get(sym) or {}
                common = set(a["oiMap"].keys()) & set(po.keys())
                base = sum(float(po[c]) for c in common)
                doi = sum(float(a["oiMap"][c]) - float(po[c]) for c in common)
                doi_pct = (doi / base * 100.0) if base > 0 else 0.0
                coverage = (base / a["oi"]) if a["oi"] > 0 else 0.0
                reset = bool(po) and coverage < 0.75
                if reset:
                    doi, doi_pct, coverage = 0.0, 0.0, coverage
                if doi > 0 and chg >= 0:
                    nature = "多增"
                elif doi > 0 and chg < 0:
                    nature = "空增"
                elif doi < 0 and chg >= 0:
                    nature = "空平"
                elif doi < 0 and chg < 0:
                    nature = "多平"
                else:
                    nature = "持平"
                calc[sym] = {
                    "chg": chg,
                    "doi": doi,
                    "doiPct": doi_pct,
                    "oi": a["oi"],
                    "close": wpx,
                    "main": a["main"],
                    "nat": nature,
                    "rst": reset,
                    "cov": coverage,
                }
            # 板块广度：上涨广度 + 多增/空增持仓广度
            sec_stat: Dict[str, dict] = {}
            for sym, v in calc.items():
                sec = VIX_SECTOR_MAP.get(sym, "其他")
                st = sec_stat.setdefault(sec, {"n": 0, "up": 0, "long": 0, "short": 0})
                st["n"] += 1
                if v["chg"] > 0.05:
                    st["up"] += 1
                if v["nat"] == "多增":
                    st["long"] += 1
                elif v["nat"] == "空增":
                    st["short"] += 1
            for sym, v in calc.items():
                st = sec_stat.get(VIX_SECTOR_MAP.get(sym, "其他")) or {"n": 1, "up": 0, "long": 0, "short": 0}
                up_ratio = st["up"] / max(1, st["n"])
                bull = (st["long"] / (st["long"] + st["short"])) if (st["long"] + st["short"]) > 0 else 0.5
                v["breadth"] = 100.0 * (0.5 * up_ratio + 0.5 * bull)
                v["secN"] = st["n"]
            days[day_iso] = calc

        for row in cursor:
            d = str(row["trade_date"])
            if d != current_day:
                if current_day and day_acc:
                    finalize_day(current_day, day_acc)
                    prev_oi = {
                        sym: dict(a["oiMap"])
                        for sym, a in day_acc.items() if a["oiMap"]
                    }
                current_day = d
                day_acc = {}
            sym = str(row["symbol"])
            a = day_acc.setdefault(sym, {
                "nump": 0.0, "den": 0.0, "numpc": 0.0, "denc": 0.0,
                "numpv": 0.0, "denv": 0.0,
                "oi": 0.0, "oiMap": {}, "main": None, "mainOi": -1.0,
            })
            try:
                oi = float(row["oi"] or 0)
                px = float(row["price"] or 0)
                settle = float(row["settle"] or 0)
                prev_settle = float(row["prev_settle"] or 0)
            except (TypeError, ValueError):
                continue
            if oi <= 0:
                continue
            use_px = px if px > 0 else settle
            if use_px <= 0:
                continue
            a["nump"] += oi * use_px
            a["den"] += oi
            if prev_settle > 0:
                # 涨跌幅必须使用同一批「有昨结」合约的加权现价与加权昨结，避免权重构成漂移
                a["numpc"] += oi * use_px
                a["denc"] += oi
                a["numpv"] += oi * prev_settle
                a["denv"] += oi
            a["oi"] += oi
            contract = str(row["contract"])
            a["oiMap"][contract] = int(round(oi))
            if oi > a["mainOi"]:
                a["mainOi"] = oi
                a["main"] = contract
        if current_day and day_acc:
            finalize_day(current_day, day_acc)
    except sqlite3.Error:
        pass
    finally:
        if conn is not None:
            conn.close()

    _FUT_DAILY_CACHE.update({"key": latest, "builtAt": now, "days": days})
    return _FUT_DAILY_CACHE


def _calc_sentiment_history(symbol: str, fut_days: Dict[str, Dict[str, dict]]) -> List[dict]:
    """单品种三因子历史情绪（0-100），并回传 5 日 EMA 平滑值"""
    points: List[dict] = []
    ema = None
    alpha = 2.0 / 6.0
    for day_iso in sorted(fut_days.keys()):
        m = fut_days[day_iso].get(symbol)
        if not m:
            continue
        chg = float(m.get("chg") or 0.0)
        clipped = max(-8.0, min(8.0, chg))
        price_f = 50.0 + 50.0 * math.tanh(clipped / 1.5)
        nature = str(m.get("nat") or "持平")
        bw = float(_SENT_BEHAVIOR_WEIGHTS.get(nature, 0.0))
        polarity = 1.0 if nature == "多增" else (-1.0 if nature == "空增" else 0.0)
        behavior_f = 50.0 + 50.0 * max(-1.0, min(1.0, 0.60 * bw + 0.40 * polarity))
        breadth_f = float(m.get("breadth") if m.get("breadth") is not None else 50.0)
        score = max(0.0, min(100.0, 0.40 * price_f + 0.35 * behavior_f + 0.25 * breadth_f))
        ema = score if ema is None else alpha * score + (1.0 - alpha) * ema
        points.append({
            "d": day_iso,
            "s": round(score, 1),
            "e": round(ema, 1),
            "p": round(price_f, 1),
            "b": round(behavior_f, 1),
            "br": round(breadth_f, 1),
            "chg": round(chg, 2),
            "doi": round(float(m.get("doiPct") or 0.0), 2),
            "nat": nature,
            "px": round(float(m.get("close") or 0.0), 2),
            "main": m.get("main"),
            "rst": bool(m.get("rst")),
        })
    return points


def _history_cache_path(symbol: str) -> str:
    return os.path.join(HISTORY_CACHE_DIR, f"macro_history_{symbol}.json")


def _history_cache_fresh(payload: dict, latest: str) -> bool:
    if not payload or payload.get("schemaVersion") != HISTORY_SCHEMA_VERSION:
        return False
    if str(payload.get("dataThrough") or "") != latest:
        return False
    try:
        ts = datetime.strptime(str(payload.get("generatedAt") or ""), "%Y-%m-%d %H:%M:%S").timestamp()
    except ValueError:
        return False
    return (time.time() - ts) < _HISTORY_CACHE_TTL


def _build_symbol_history(symbol: str) -> dict:
    fut_days = _build_futures_daily().get("days") or {}
    vix_points = _calc_vix_history(symbol)
    sent_points = _calc_sentiment_history(symbol, fut_days)
    all_dates = sorted({p["d"] for p in vix_points} | {p["d"] for p in sent_points})
    meta = resolve_symbol_meta(symbol)
    payload = {
        "ok": bool(vix_points or sent_points),
        "schemaVersion": HISTORY_SCHEMA_VERSION,
        "symbol": symbol,
        "name": meta.get("name", symbol),
        "exchange": meta.get("exchange", ""),
        "sector": VIX_SECTOR_MAP.get(symbol, "其他"),
        "generatedAt": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "dataThrough": all_dates[-1] if all_dates else "",
        "firstDate": all_dates[0] if all_dates else "",
        "lastDate": all_dates[-1] if all_dates else "",
        "days": len(all_dates),
        "vix": vix_points,
        "sent": sent_points,
        "quality": {
            "vixDays": len(vix_points),
            "sentDays": len(sent_points),
            "vixCoverage": round(len(vix_points) / len(all_dates), 3) if all_dates else 0.0,
            "sentCoverage": round(len(sent_points) / len(all_dates), 3) if all_dates else 0.0,
        },
        "meta": {
            "vix": {
                "method": "CBOE_30D_SETTLE_V1",
                "price": "official_settle",
                "underlying": "exchange_underlying_price",
                "interpolation": "30d_linear_variance",
                "note": "历史端使用官方结算价；实时端使用盘中 bid/ask 中间价，允许小幅差异",
            },
            "sent": {
                "method": "THREE_FACTOR_EOD_V1",
                "weights": {"price": 0.40, "behavior": 0.35, "breadth": 0.25},
                "breadth": "sector",
                "ema": 5,
                "resetCoverage": 0.75,
                "note": "加权涨跌按全合约持仓加权；持仓行为用两日共同合约ΔOI；广度取所属板块",
            },
            "source": "data/ts/ts_snapshots.sqlite3 + data/ts/option_hist.sqlite3",
        },
    }
    return payload


def _get_symbol_history(symbol: str, refresh: bool = False) -> dict:
    latest = _history_latest_eod()
    if not refresh:
        with _HISTORY_LOCK:
            mem = _HISTORY_MEM.get(symbol)
            if mem and _history_cache_fresh(mem, latest):
                return mem
        path = _history_cache_path(symbol)
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    cached = json.load(f)
                if _history_cache_fresh(cached, latest):
                    with _HISTORY_LOCK:
                        _HISTORY_MEM[symbol] = cached
                    return cached
            except Exception:
                pass
    with _HISTORY_LOCK:
        lock = _HISTORY_BUILD_LOCKS.get(symbol)
        if lock is None:
            lock = threading.Lock()
            _HISTORY_BUILD_LOCKS[symbol] = lock
    with lock:
        # 双重检查：并发请求只回算一次
        with _HISTORY_LOCK:
            mem = _HISTORY_MEM.get(symbol)
            if not refresh and mem and _history_cache_fresh(mem, latest):
                return mem
        payload = _build_symbol_history(symbol)
        path = _history_cache_path(symbol)
        tmp = path + f".tmp{os.getpid()}_{threading.get_ident()}"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
            os.replace(tmp, path)
        except OSError:
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except OSError:
                pass
        with _HISTORY_LOCK:
            _HISTORY_MEM[symbol] = payload
        return payload


# ---------- 板块 / 商品大盘历史聚合（单品种历史的同源扩展） ----------
# 口径：
#   VIX：成分品种 30D VIX 的加权平均，权重=持仓×收盘价×合约乘数（资金沉淀代理），10% 封顶；
#   ｜实时端使用 8766 资金沉淀权重，历史端使用 EOD 名义持仓权重，差异需在界面明示。
#   板块情绪：沿用实时板块公式 50 + 30*tanh(加权涨跌/1.5) + 20*持仓行为；
#   大盘情绪：沿用全市场三因子 40% 加权涨跌 + 35% 资金行为 + 25% 市场广度；
#   两日共同合约 ΔOI 作为历史资金行为代理，不引入任何仿真数据。
AGG_SCHEMA_VERSION = 2
VIX_SECTOR_ORDER = ["贵金属", "有色金属", "黑色系", "能源化工", "油脂油料", "农副软商", "新能源/建材"]
_AGG_LOCK = threading.RLock()
_AGG_MEM: Dict[str, dict] = {}
_AGG_BUILD_LOCKS: Dict[str, threading.Lock] = {}
_AGG_CACHE_TTL = 3600.0


def _agg_symbols(scope: str, key: str) -> List[str]:
    if scope == "market":
        return sorted(SYMBOL_META.keys())
    return [s for s in sorted(SYMBOL_META.keys()) if VIX_SECTOR_MAP.get(s) == key]


def _agg_cache_path(scope: str, key: str) -> str:
    if scope == "market":
        return os.path.join(HISTORY_CACHE_DIR, "macro_history_market.json")
    safe = re.sub(r"[^\w\u4e00-\u9fff]+", "_", str(key))
    return os.path.join(HISTORY_CACHE_DIR, f"macro_history_sector_{safe}.json")


def _agg_fingerprint(symbols: List[str]) -> str:
    h = hashlib.sha1()
    for sym in symbols:
        path = _history_cache_path(sym)
        try:
            st = os.stat(path)
            h.update(f"{sym}:{st.st_mtime_ns}:{st.st_size}|".encode("utf-8"))
        except OSError:
            h.update(f"{sym}:missing|".encode("utf-8"))
    return h.hexdigest()


def _agg_cache_ok(payload: dict) -> bool:
    if not payload or payload.get("schemaVersion") != AGG_SCHEMA_VERSION:
        return False
    try:
        ts = datetime.strptime(str(payload.get("generatedAt") or ""), "%Y-%m-%d %H:%M:%S").timestamp()
    except ValueError:
        return False
    return (time.time() - ts) < _AGG_CACHE_TTL


def _load_symbol_payload_for_agg(sym: str) -> dict:
    """聚合时优先复用已预热磁盘缓存，避免请求瞬间重算 63 个品种"""
    path = _history_cache_path(sym)
    try:
        with open(path, "r", encoding="utf-8") as f:
            cached = json.load(f)
        if cached.get("schemaVersion") == HISTORY_SCHEMA_VERSION:
            return cached
    except Exception:
        pass
    return _get_symbol_history(sym)


def _cap_normalize(raw: Dict[str, float], cap: float) -> Dict[str, float]:
    """权重归一化 + 迭代封顶，防止单品种绑架板块/大盘指数"""
    sub = {k: max(1e-6, float(v)) for k, v in raw.items()}
    total = sum(sub.values()) or 1.0
    w = {k: v / total for k, v in sub.items()}
    for _ in range(6):
        excess = 0.0
        free = []
        for k, v in w.items():
            if v > cap:
                excess += v - cap
                w[k] = cap
            else:
                free.append(k)
        if excess <= 1e-9 or not free:
            break
        fs = sum(w[k] for k in free) or 1.0
        for k in free:
            w[k] += excess * (w[k] / fs)
    return w


def _notional_weight(sym: str, entry: Optional[dict]) -> float:
    if not entry:
        return 1.0
    mult = float((SYMBOL_META.get(sym) or {}).get("mult") or 1.0)
    close = float(entry.get("close") or 0.0)
    oi = float(entry.get("oi") or 0.0)
    val = oi * close * mult
    return val if val > 0 else 1.0


def _aggregate_vix_points(scope: str, symbols: List[str], all_payloads: Dict[str, dict],
                          fut_days: Dict[str, Dict[str, dict]]) -> List[dict]:
    maps: Dict[str, Dict[str, dict]] = {}
    dates = set()
    for sym, p in all_payloads.items():
        m = {str(x["d"]): x for x in (p.get("vix") or []) if x.get("d")}
        maps[sym] = m
        if sym in symbols:
            dates.update(m.keys())
    if not dates:
        return []
    sector_set = set(symbols)
    out: List[dict] = []
    for d in sorted(dates):
        fut = fut_days.get(d) or {}
        raw: Dict[str, float] = {}
        for sym, m in maps.items():
            if d not in m:
                continue
            raw[sym] = _notional_weight(sym, fut.get(sym))
        if not raw:
            continue
        # 与实时口径一致：先对全市场权重做 10% 封顶，再在板块内重归一化
        w = _cap_normalize(raw, 0.10)
        total_w = sum(w.values()) or 1.0
        if scope == "sector":
            sub = {k: v for k, v in w.items() if k in sector_set}
            sub_sum = sum(sub.values()) or 1.0
            if not sub:
                continue
            v = sum(sub[k] * float(maps[k][d]["v"]) for k in sub) / sub_sum
            share = sub_sum / total_w * 100.0
            n = len(sub)
        else:
            v = sum(w[k] * float(maps[k][d]["v"]) for k in w)
            share = 100.0
            n = len(raw)
        out.append({
            "d": d,
            "v": round(v, 2),
            "n": n,
            "share": round(share, 1),
            "m": "weighted_avg",
        })
    return out


def _aggregate_sent_points(scope: str, sector: str, symbols: List[str], all_payloads: Dict[str, dict],
                           fut_days: Dict[str, Dict[str, dict]]) -> List[dict]:
    all_maps: Dict[str, Dict[str, dict]] = {}
    for sym, p in all_payloads.items():
        all_maps[sym] = {str(x["d"]): x for x in (p.get("sent") or []) if x.get("d")}

    dates = set()
    for sym in symbols:
        dates.update(all_maps.get(sym, {}).keys())
    if not dates:
        return []

    sector_set = set(symbols)
    out: List[dict] = []
    ema = None
    alpha = 2.0 / 6.0
    for d in sorted(dates):
        fut = fut_days.get(d) or {}
        entries = {sym: all_maps[sym][d] for sym in symbols if d in all_maps.get(sym, {})}
        if not entries:
            continue
        global_raw: Dict[str, float] = {}
        for sym in sorted(SYMBOL_META.keys()):
            if d not in all_maps.get(sym, {}):
                continue
            global_raw[sym] = _notional_weight(sym, fut.get(sym))
        global_w = _cap_normalize(global_raw, 0.12)
        if scope == "sector":
            sub_w = {k: global_w.get(k, 0.0) for k in entries}
            sub_sum = sum(sub_w.values()) or 1.0
            w = {k: v / sub_sum for k, v in sub_w.items()}
        else:
            w = {k: global_w.get(k, 0.0) for k in entries}
            w_sum = sum(w.values()) or 1.0
            w = {k: v / w_sum for k, v in w.items()}

        weighted_chg = 0.0
        behavior_net = 0.0
        doi_total = 0.0
        oi_total = 0.0
        long_flow = 0.0
        short_flow = 0.0
        total_abs_flow = 0.0
        for sym, pt in entries.items():
            f = fut.get(sym) or {}
            chg = float(f.get("chg") if f.get("chg") is not None else pt.get("chg") or 0.0)
            clipped = max(-8.0, min(8.0, chg))
            behavior_net += w.get(sym, 0.0) * float(_SENT_BEHAVIOR_WEIGHTS.get(str(f.get("nat") or "持平"), 0.0))
            weighted_chg += w.get(sym, 0.0) * clipped
            doi_total += float(f.get("doi") or 0.0)
            oi_total += float(f.get("oi") or 0.0)
            flow = float(f.get("doi") or 0.0) * float(f.get("close") or 0.0) * float(
                (SYMBOL_META.get(sym) or {}).get("mult") or 1.0
            )
            total_abs_flow += abs(flow)
            if str(f.get("nat") or "") == "多增":
                long_flow += abs(flow)
            elif str(f.get("nat") or "") == "空增":
                short_flow += abs(flow)

        if scope == "sector":
            # 与实时 7 大板块情绪表完全同公式
            breadth = 50.0
            for sym in entries:
                f = fut.get(sym) or {}
                if f.get("breadth") is not None:
                    breadth = float(f.get("breadth"))
                    break
            price_f = 50.0 + 50.0 * math.tanh(weighted_chg / 1.5)
            behav_f = 50.0 + 50.0 * max(-1.0, min(1.0, behavior_net))
            score = max(0.0, min(100.0, 50.0 + 30.0 * math.tanh(weighted_chg / 1.5) + 20.0 * behavior_net))
            method_tag = "sector_formula"
        else:
            # 与全市场情绪指数同构：广度取全市场
            n_all = len(fut) or 1
            up_cnt = sum(1 for m in fut.values() if float(m.get("chg") or 0.0) > 0.05)
            long_add = sum(1 for m in fut.values() if str(m.get("nat") or "") == "多增")
            short_add = sum(1 for m in fut.values() if str(m.get("nat") or "") == "空增")
            breadth = 100.0 * (
                0.5 * (up_cnt / n_all)
                + 0.5 * (long_add / (long_add + short_add) if (long_add + short_add) > 0 else 0.5)
            )
            polarity = (long_flow - short_flow) / (total_abs_flow + 1e-6)
            price_f = 50.0 + 50.0 * math.tanh(weighted_chg / 1.5)
            behav_f = 50.0 + 50.0 * max(-1.0, min(1.0, 0.60 * behavior_net + 0.40 * polarity))
            score = max(0.0, min(100.0, 0.40 * price_f + 0.35 * behav_f + 0.25 * breadth))
            method_tag = "market_three_factor"

        ema = score if ema is None else alpha * score + (1.0 - alpha) * ema
        if doi_total > 0 and weighted_chg >= 0:
            nature = "多增"
        elif doi_total > 0 and weighted_chg < 0:
            nature = "空增"
        elif doi_total < 0 and weighted_chg >= 0:
            nature = "空平"
        elif doi_total < 0 and weighted_chg < 0:
            nature = "多平"
        else:
            nature = "持平"
        doi_pct = (doi_total / oi_total * 100.0) if oi_total > 0 else 0.0
        out.append({
            "d": d,
            "s": round(score, 1),
            "e": round(ema, 1),
            "p": round(price_f, 1),
            "b": round(behav_f, 1),
            "br": round(breadth, 1),
            "chg": round(weighted_chg, 2),
            "doi": round(doi_pct, 2),
            "nat": nature,
            "px": 0,
            "main": None,
            "rst": False,
            "n": len(entries),
            "cov": round(len(entries) / max(1, len(symbols)), 3),
            "method": method_tag,
        })
    return out


def _build_scope_history(scope: str, key: str) -> dict:
    if scope == "market":
        symbols = _agg_symbols("market", "ALL")
        name = "商品大盘"
        sector = "全市场"
        exchange = "ALL"
    else:
        symbols = _agg_symbols("sector", key)
        name = f"{key}板块"
        sector = key
        exchange = "CROSS"
    # 板块的 VIX/情绪权重需要全市场封顶口径，补齐全部品种缓存（均为预热文件，读取成本低）
    all_payloads = {
        sym: _load_symbol_payload_for_agg(sym)
        for sym in (symbols if scope == "market" else sorted(SYMBOL_META.keys()))
    }
    fut_days = _build_futures_daily().get("days") or {}
    vix_points = _aggregate_vix_points(scope, symbols, all_payloads, fut_days)
    sent_points = _aggregate_sent_points(scope, sector, symbols, all_payloads, fut_days)
    all_dates = sorted({p["d"] for p in vix_points} | {p["d"] for p in sent_points})
    latest = all_dates[-1] if all_dates else ""
    latest_vix_n = latest_sent_n = 0
    for p in reversed(vix_points):
        if p["d"] == latest:
            latest_vix_n = int(p.get("n") or 0)
            break
    for p in reversed(sent_points):
        if p["d"] == latest:
            latest_sent_n = int(p.get("n") or 0)
            break
    member_count = len(symbols)
    return {
        "ok": bool(vix_points or sent_points),
        "schemaVersion": AGG_SCHEMA_VERSION,
        "scope": scope,
        "key": key,
        "symbol": "ALL" if scope == "market" else "SECTOR",
        "name": name,
        "exchange": exchange,
        "sector": sector,
        "members": symbols,
        "memberCount": member_count,
        "generatedAt": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "dataThrough": latest,
        "firstDate": all_dates[0] if all_dates else "",
        "lastDate": latest,
        "days": len(all_dates),
        "vix": vix_points,
        "sent": sent_points,
        "quality": {
            "vixDays": len(vix_points),
            "sentDays": len(sent_points),
            "vixCoverage": round(len(vix_points) / len(all_dates), 3) if all_dates else 0.0,
            "sentCoverage": round(len(sent_points) / len(all_dates), 3) if all_dates else 0.0,
            "memberCount": member_count,
            "latestVixMembers": latest_vix_n,
            "latestSentMembers": latest_sent_n,
        },
        "meta": {
            "vix": {
                "method": "WEIGHTED_AVG_CBOE30D",
                "weights": "oi_x_close_x_mult",
                "cap": 0.10,
                "note": "成分品种30D VIX加权均值；历史权重为EOD名义持仓代理，实时端为资金沉淀权重",
            },
            "sent": {
                "method": "SECTOR_FORMULA_EOD_V1" if scope == "sector" else "MARKET_THREE_FACTOR_EOD_V1",
                "weights": "oi_x_close_x_mult",
                "cap": 0.12,
                "ema": 5,
                "flow": "two_day_common_contract_doi_notional",
                "note": "板块沿用实时板块公式；大盘沿用全市场三因子；历史资金行为用共同合约ΔOI名义额代理",
            },
            "source": "data/ts/ts_snapshots.sqlite3 + data/ts/option_hist.sqlite3",
        },
    }


def _get_scope_history(scope: str, key: str, refresh: bool = False) -> dict:
    symbols = _agg_symbols(scope, key)
    fp = _agg_fingerprint(symbols)
    mem_key = f"{scope}:{key}"
    if not refresh:
        with _AGG_LOCK:
            mem = _AGG_MEM.get(mem_key)
            if mem and mem.get("sourceFingerprint") == fp and _agg_cache_ok(mem):
                return mem
        path = _agg_cache_path(scope, key)
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    cached = json.load(f)
                if cached.get("sourceFingerprint") == fp and _agg_cache_ok(cached):
                    with _AGG_LOCK:
                        _AGG_MEM[mem_key] = cached
                    return cached
            except Exception:
                pass
    with _AGG_LOCK:
        lock = _AGG_BUILD_LOCKS.get(mem_key)
        if lock is None:
            lock = threading.Lock()
            _AGG_BUILD_LOCKS[mem_key] = lock
    with lock:
        with _AGG_LOCK:
            mem = _AGG_MEM.get(mem_key)
            if not refresh and mem and mem.get("sourceFingerprint") == fp and _agg_cache_ok(mem):
                return mem
        payload = _build_scope_history(scope, key)
        payload["sourceFingerprint"] = fp
        path = _agg_cache_path(scope, key)
        tmp = path + f".tmp{os.getpid()}_{threading.get_ident()}"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
            os.replace(tmp, path)
        except OSError:
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except OSError:
                pass
        with _AGG_LOCK:
            _AGG_MEM[mem_key] = payload
        return payload


@app.get("/api/history/commodity")
def api_history_commodity(
    symbol: str = Query("", description="单品种代码，如 AU / P / CU"),
    scope: str = Query("symbol", description="symbol=单品种 | sector=板块 | market=商品大盘"),
    sector: str = Query("", description="板块名称，如 贵金属 / 能源化工"),
    refresh: bool = Query(False, description="true=强制重算当前范围历史"),
):
    """单品种 / 板块 / 商品大盘两年历史：30D VIX + 历史情绪。

    数据全部来自本地两年 EOD SQLite；无数据时明确返回空值，不生成仿真序列。
    """
    sc = str(scope or "symbol").strip().lower()
    if sc == "market":
        try:
            payload = _get_scope_history("market", "ALL", bool(refresh))
        except Exception as e:
            return JSONResponse(status_code=500, content={
                "ok": False, "scope": "market",
                "error": f"history_failed: {e}",
                "tip": "商品大盘两年 EOD 历史聚合失败，请检查 SQLite 数据库与品种缓存",
            })
        if not payload.get("vix") and not payload.get("sent"):
            return JSONResponse(status_code=200, content={
                **payload, "ok": False, "error": "no_history_data",
                "tip": "商品大盘在两年 EOD 数据库中暂无有效历史，不生成仿真数据",
            })
        return JSONResponse(content=payload, headers={
            "Cache-Control": "no-cache",
            "X-Data-Source": "sqlite_exchange_eod_aggregate_v1",
        })
    if sc == "sector":
        sec = str(sector or "").strip()
        if sec not in VIX_SECTOR_ORDER:
            return JSONResponse(status_code=404, content={
                "ok": False, "scope": "sector", "sector": sec,
                "error": "unknown_sector",
                "tip": "未知板块，请从 7 大板块中选择",
            })
        try:
            payload = _get_scope_history("sector", sec, bool(refresh))
        except Exception as e:
            return JSONResponse(status_code=500, content={
                "ok": False, "scope": "sector", "sector": sec,
                "error": f"history_failed: {e}",
                "tip": "板块两年 EOD 历史聚合失败，请检查 SQLite 数据库与品种缓存",
            })
        if not payload.get("vix") and not payload.get("sent"):
            return JSONResponse(status_code=200, content={
                **payload, "ok": False, "error": "no_history_data",
                "tip": "该板块在两年 EOD 数据库中暂无有效历史，不生成仿真数据",
            })
        return JSONResponse(content=payload, headers={
            "Cache-Control": "no-cache",
            "X-Data-Source": "sqlite_exchange_eod_aggregate_v1",
        })

    sym = str(symbol or "").strip().upper()
    if sym not in SYMBOL_META:
        return JSONResponse(status_code=404, content={
            "ok": False, "symbol": sym,
            "error": "unknown_symbol",
            "tip": "未知品种代码，请从 63 个商品期权品种中选择",
        })
    try:
        payload = _get_symbol_history(sym, bool(refresh))
    except Exception as e:
        return JSONResponse(status_code=500, content={
            "ok": False, "symbol": sym,
            "error": f"history_failed: {e}",
            "tip": "两年 EOD 历史回算失败，请检查 SQLite 数据库与 option_hist 到期日字段",
        })
    if not payload.get("vix") and not payload.get("sent"):
        return JSONResponse(status_code=200, content={
            **payload,
            "ok": False,
            "error": "no_history_data",
            "tip": "该品种在两年 EOD 数据库中暂无有效期权/期货历史，不生成仿真数据",
        })
    return JSONResponse(content=payload, headers={
        "Cache-Control": "no-cache",
        "X-Data-Source": "sqlite_exchange_eod_cboe30d_v1",
    })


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


# ==================== 8. 收盘后全品种快照批量归档 ====================
# 说明：盘中仍保持「点开哪个品种就实时拉哪个」，此处只在收盘后补一次全品种归档，
# 用于次日「开盘基准(归档收盘)」与本地 IV 历史分位，不改变任何定价口径。
SNAPSHOT_BATCH_STATE = {
    "running": False,
    "lastRun": "",
    "day": "",
    "ok": 0,
    "fail": 0,
    "elapsedMs": 0,
}
_snapshot_batch_lock = threading.Lock()


def _eod_marker_path(day: str) -> str:
    return os.path.join(SNAPSHOT_DIR, f".eod_{day}.done")


def run_snapshot_batch(force: bool = False) -> dict:
    """批量归档全品种日终曲面快照，完全复用实时计算路径"""
    with _snapshot_batch_lock:
        if SNAPSHOT_BATCH_STATE["running"]:
            return {"started": False, "reason": "already_running"}
        day = date.today().strftime("%Y%m%d")
        if not force and os.path.exists(_eod_marker_path(day)):
            return {"started": False, "reason": "already_done"}
        SNAPSHOT_BATCH_STATE.update({
            "running": True,
            "lastRun": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "day": day,
            "ok": 0,
            "fail": 0,
            "elapsedMs": 0,
        })

    t0 = time.time()
    ok, fail = 0, 0
    failed_syms: List[str] = []

    def _archive_one(sym: str) -> bool:
        # 仅标记本线程为收盘归档，避免影响同时进行的用户请求
        _archive_local.kind = "eod"
        try:
            get_iv_surface(sym, nocache=True, timeMode="trading")
            return True
        except Exception as e:
            print(f"[归档失败] {sym}: {e}")
            failed_syms.append(sym)
            return False
        finally:
            _archive_local.kind = "intraday"

    def _verify_archived(sym: str) -> bool:
        # save_daily_surface_snapshot 存在静默 except: pass，函数返回 True 不代表文件已落盘；
        # 这里以磁盘上的 {SYM}_{day}.json 且 kind='eod' 作为归档成功的唯一判据。
        path = os.path.join(SNAPSHOT_DIR, f"{sym}_{day}.json")
        try:
            if not os.path.exists(path):
                return False
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f).get("kind") == "eod"
        except Exception:
            return False

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            futs = [pool.submit(_archive_one, s) for s in SYMBOL_META]
            for f in as_completed(futs):
                if f.result():
                    ok += 1
                else:
                    fail += 1
        # Fail-closed：仅当全部品种归档文件真实落盘且 kind=eod 时才写 .done 标记；
        # 否则不写标记，使调度循环 / 手动触发在下一轮自动重试，避免次日开盘基准误用低置信兜底。
        missing = sorted(s for s in SYMBOL_META if not _verify_archived(s))
        if not missing:
            try:
                with open(_eod_marker_path(day), "w", encoding="utf-8") as f:
                    f.write(datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
            except Exception:
                pass
        else:
            total = ok + fail
            print(f"[归档] 未写 .done 标记：成功 {ok} 失败 {fail} 缺盘 {len(missing)} 缺盘品种={missing}")
            try:
                _ops_alert.send_ops_alert(
                    "eod_archive_failed",
                    f"日终曲面归档未完成 {day}",
                    f"ok={ok} fail={fail} total={total}；缺盘 {len(missing)} 个：{','.join(missing)}；"
                    f"抛异常 {len(failed_syms)} 个：{','.join(sorted(failed_syms))}；"
                    f"未写入 .done 标记，将在下一轮重试。",
                    cooldown_sec=1800,
                )
            except Exception:
                pass
    finally:
        SNAPSHOT_BATCH_STATE.update({
            "running": False,
            "ok": ok,
            "fail": fail,
            "elapsedMs": int((time.time() - t0) * 1000),
        })

    return {"started": True, **SNAPSHOT_BATCH_STATE}


@app.get("/api/snapshot/batch")
def trigger_snapshot_batch(force: bool = Query(True, description="是否忽略今日已完成标记强制重跑")):
    """手动触发全品种快照归档（后台执行，立即返回）"""
    if SNAPSHOT_BATCH_STATE["running"]:
        return {"started": False, "reason": "already_running"}

    def _run():
        res = run_snapshot_batch(force=force)
        print(f"[归档] 手动触发结果: {res}")

    threading.Thread(target=_run, daemon=True, name="manual-snapshot-batch").start()
    return {"started": True, "tip": "批量归档已在后台启动，可查询 /api/snapshot/batch/status"}


@app.get("/api/snapshot/batch/status")
def snapshot_batch_status():
    return SNAPSHOT_BATCH_STATE


@app.get("/api/snapshots/list")
def snapshots_list(symbol: str = Query("", description="可选：指定品种只返回该品种归档")):
    """列出可回看的交易日期（surface_snapshots 收盘归档 + surface_hist 两年历史曲面）"""
    import glob as _glob
    files = set()
    if symbol:
        sym = re.sub(r"[^A-Za-z]", "", symbol).upper()
        for p in _glob.glob(os.path.join(SNAPSHOT_DIR, f"{sym}_*.json")):
            files.add(os.path.basename(p))
        if os.path.isdir(SURFACE_HIST_DIR):
            try:
                for day in os.listdir(SURFACE_HIST_DIR):
                    if len(day) == 8 and day.isdigit() and os.path.exists(
                        os.path.join(SURFACE_HIST_DIR, day, f"{sym}.json")
                    ):
                        files.add(f"{sym}_{day}.json")
            except OSError:
                pass
    else:
        for p in _glob.glob(os.path.join(SNAPSHOT_DIR, "*.json")):
            files.add(os.path.basename(p))
        if os.path.isdir(SURFACE_HIST_DIR):
            try:
                for day in os.listdir(SURFACE_HIST_DIR):
                    day_dir = os.path.join(SURFACE_HIST_DIR, day)
                    if not (len(day) == 8 and day.isdigit() and os.path.isdir(day_dir)):
                        continue
                    for p in _glob.glob(os.path.join(day_dir, "*.json")):
                        name = os.path.basename(p)
                        if name.startswith("_"):
                            continue
                        files.add(f"{name[:-5]}_{day}.json")
            except OSError:
                pass
    out = sorted(files, reverse=True)
    return {"files": out, "total": len(out)}


@app.get("/health")
def health_check():
    """服务健康检查 —— 一键看 bridge 状态 + 数据新鲜度"""
    import os as _os, json as _json
    now = datetime.now()
    today_str = now.strftime("%Y-%m-%d")
    today_ymd = now.strftime("%Y%m%d")

    # 曲面快照
    snap_dir = SNAPSHOT_DIR
    snap_today = len(list(_os.path.glob(_os.path.join(snap_dir, f"*_{today_ymd}.json"))))
    snap_done = _os.path.exists(_os.path.join(snap_dir, f".eod_{today_ymd}.done"))

    # 仓单 receipt.jsonl
    wr_dir = _os.path.join(BASE_DIR, "data", "ts", "wr")
    receipt_path = _os.path.join(wr_dir, "receipt.jsonl")
    receipt_last = ""
    receipt_count = 0
    if _os.path.exists(receipt_path):
        with open(receipt_path, "r", encoding="utf-8") as f:
            lines = f.readlines()
            receipt_count = len(lines)
            for line in reversed(lines):
                try:
                    last_line = _json.loads(line.strip())
                    receipt_last = last_line.get("d", "")
                    break
                except: pass

    # wr.js gen
    wr_js_path = _os.path.join(BASE_DIR, "data", "ts", "wr.js")
    wr_js_gen = ""
    if _os.path.exists(wr_js_path):
        with open(wr_js_path, "r", encoding="utf-8") as f:
            txt = f.read()
            try:
                wr_js_gen = _json.loads(txt[txt.index("{"):txt.rindex("}")+1]).get("gen", "")
            except: pass

    # VIX 快照
    vix_dir = _os.path.join(BASE_DIR, "vix_snapshots")
    vix_today = _os.path.join(vix_dir, f"{today_str}.jsonl")
    vix_count = 0
    if _os.path.exists(vix_today):
        vix_count = len(open(vix_today).readlines())

    # 整体健康度
    wr_stale = receipt_last < today_str
    snap_stale = snap_done is False and is_trading_day(now.date()) and (now.hour >= 17)
    healthy = True
    issues = []
    if wr_stale: issues.append(f"仓单停更 ({receipt_last} < {today_str})")
    if snap_stale: issues.append(f"今日曲面未归档 (16:30 后应跑完)")
    if not _os.path.exists(receipt_path): issues.append("receipt.jsonl 不存在"); healthy = False

    return {
        "healthy": healthy,
        "issues": issues,
        "server": {
            "host": "127.0.0.1:8765",
            "pid": _os.getpid(),
            "now": now.isoformat(),
        },
        "snapshots": {
            "today_count": snap_today,
            "eod_done": snap_done,
            "total_files": len(list(_os.path.glob(_os.path.join(snap_dir, "*.json")))),
        },
        "warehouse": {
            "receipt_last": receipt_last,
            "receipt_total_rows": receipt_count,
            "wr_js_gen": wr_js_gen,
        },
        "vix": {
            "today_records": vix_count,
        },
        "scheduler": {
            "eod_window": "交易日 16:30-20:49",
            "snapshot_running": SNAPSHOT_BATCH_STATE.get("running", False),
            "snapshot_last_run": SNAPSHOT_BATCH_STATE.get("lastRun", ""),
        }
    }


def _daily_archive_manifest(day: str) -> str:
    """day=YYYYMMDD → data/archive/YYYY-MM/YYYY-MM-DD/manifest.json"""
    y, m, d = day[:4], day[4:6], day[6:8]
    return os.path.join(BASE_DIR, "data", "archive", f"{y}-{m}", f"{y}-{m}-{d}", "manifest.json")


def _daily_archive_done(day: str) -> bool:
    """manifest 存在且 ok != False、文件数 > 0 才算完成；失败归档会在下一轮重试。"""
    path = _daily_archive_manifest(day)
    if not os.path.exists(path):
        return False
    try:
        with open(path, "r", encoding="utf-8") as f:
            manifest = json.load(f)
        return manifest.get("ok", True) is not False and int(manifest.get("fileCount") or 0) > 0
    except Exception:
        return False


def _run_daily_archive(day: str):
    """调用 maintenance/safe_io.py 归档当日核心数据；失败不影响收盘归档主流程。"""
    script = os.path.join(BASE_DIR, "maintenance", "safe_io.py")
    if not os.path.exists(script):
        print("[归档] maintenance/safe_io.py 不存在，跳过每日核心数据归档")
        return
    try:
        import subprocess
        iso_day = f"{day[:4]}-{day[4:6]}-{day[6:8]}"
        res = subprocess.run(
            [sys.executable, script, "archive", "--date", iso_day],
            cwd=BASE_DIR, capture_output=True, text=True, timeout=600
        )
        if res.returncode == 0:
            try:
                summary = json.loads(res.stdout)
                print(
                    f"[归档] 每日核心数据归档完成: day={summary.get('day')} "
                    f"files={summary.get('fileCount')} size={summary.get('totalMB')}MB"
                )
            except Exception:
                print("[归档] 每日核心数据归档完成 rc=0")
        else:
            detail = (res.stderr or res.stdout or "").strip()
            print(f"[归档] 每日核心数据归档失败 rc={res.returncode}: {detail[-300:]}")
    except Exception as e:
        print(f"[归档] 每日核心数据归档异常: {e}")


# ==================== 维护巡检（doctor） ====================
# 8765 进程内提供：一键巡检 API + 收盘后自动巡检 + 最新结果读取
MAINT_LOG_DIR = os.path.join(BASE_DIR, "logs")
DOCTOR_SCRIPT = os.path.join(BASE_DIR, "maintenance", "doctor.py")
DOCTOR_STATUS_PATH = os.path.join(MAINT_LOG_DIR, "doctor_latest.json")
DOCTOR_RUN_JSON = os.path.join(MAINT_LOG_DIR, "doctor_last_run.json")

DOCTOR_STATE = {
    "running": False,
    "lastRun": "",
    "lastTrigger": "",
    "startedAt": "",
}

_doctor_lock = threading.Lock()


def _doctor_eod_marker(day: str) -> str:
    return os.path.join(MAINT_LOG_DIR, f".doctor_eod_{day}.done")


def _doctor_write_status(payload: dict):
    os.makedirs(MAINT_LOG_DIR, exist_ok=True)
    tmp = f"{DOCTOR_STATUS_PATH}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp, DOCTOR_STATUS_PATH)
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass


def _doctor_load_status() -> dict:
    try:
        with open(DOCTOR_STATUS_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _run_doctor_job(trigger: str = "manual", reserved: bool = False) -> bool:
    """后台/收盘巡检入口；返回是否产出了巡检报告（failed 报告也算产出）。"""
    with _doctor_lock:
        if reserved:
            DOCTOR_STATE["running"] = True
        else:
            if DOCTOR_STATE["running"]:
                return False
            DOCTOR_STATE.update({
                "running": True,
                "startedAt": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "lastTrigger": trigger,
            })

    started = time.time()
    now = datetime.now()
    os.makedirs(MAINT_LOG_DIR, exist_ok=True)
    log_name = f"doctor_{now.strftime('%Y%m%d_%H%M%S')}.log"
    log_path = os.path.join(MAINT_LOG_DIR, log_name)
    produced = False

    try:
        try:
            if os.path.exists(DOCTOR_RUN_JSON):
                os.remove(DOCTOR_RUN_JSON)
        except Exception:
            pass

        if not os.path.exists(DOCTOR_SCRIPT):
            raise FileNotFoundError(f"doctor.py not found: {DOCTOR_SCRIPT}")

        import subprocess
        cmd = [
            sys.executable,
            DOCTOR_SCRIPT,
            "--log-out", log_path,
            "--json-out", DOCTOR_RUN_JSON,
        ]
        if trigger in ("eod", "eod_final"):
            cmd.append("--alert")
        res = subprocess.run(
            cmd,
            cwd=BASE_DIR,
            capture_output=True,
            text=True,
            timeout=600,
        )

        payload = {}
        if os.path.exists(DOCTOR_RUN_JSON):
            try:
                with open(DOCTOR_RUN_JSON, "r", encoding="utf-8") as f:
                    payload = json.load(f)
                produced = True
            except Exception as e:
                payload = {"error": f"doctor JSON parse failed: {e}"}
        else:
            payload = {
                "ok": False,
                "summary": {"ok": 0, "warn": 0, "fail": 1, "info": 0},
                "checks": [],
                "error": (res.stderr or res.stdout or "doctor.py 未产出 JSON")[-500:],
            }

        status = {
            **payload,
            "running": False,
            "lastRun": now.strftime("%Y-%m-%d %H:%M:%S"),
            "trigger": trigger,
            "elapsedSec": round(time.time() - started, 2),
            "exitCode": res.returncode,
            "logFile": log_path,
            "logName": log_name,
            "stderrTail": (res.stderr or "")[-1500:],
        }
        _doctor_write_status(status)
        return produced
    except Exception as e:
        status = {
            "ok": False,
            "generatedAt": now.strftime("%Y-%m-%d %H:%M:%S"),
            "lastRun": now.strftime("%Y-%m-%d %H:%M:%S"),
            "trigger": trigger,
            "running": False,
            "elapsedSec": round(time.time() - started, 2),
            "summary": {"ok": 0, "warn": 0, "fail": 1, "info": 0},
            "checks": [],
            "error": f"doctor 运行失败: {e}",
        }
        _doctor_write_status(status)
        return produced
    finally:
        try:
            if os.path.exists(DOCTOR_RUN_JSON):
                os.remove(DOCTOR_RUN_JSON)
        except Exception:
            pass
        with _doctor_lock:
            DOCTOR_STATE["running"] = False
            DOCTOR_STATE["lastRun"] = now.strftime("%Y-%m-%d %H:%M:%S")


@app.get("/api/maintenance/doctor/status")
def maintenance_doctor_status():
    """返回最近一次巡检结果、运行状态与日志文本，供工作台右上角日志面板使用。"""
    payload = _doctor_load_status()
    with _doctor_lock:
        state = dict(DOCTOR_STATE)
    payload["running"] = state["running"]
    payload["startedAt"] = state["startedAt"]
    payload["lastTrigger"] = payload.get("trigger") or state["lastTrigger"]
    if not payload.get("lastRun"):
        payload["lastRun"] = state["lastRun"]
    log_path = payload.get("logFile") or ""
    if log_path and os.path.exists(log_path):
        try:
            with open(log_path, "r", encoding="utf-8") as f:
                text = f.read()
            payload["logText"] = text[-30000:]
        except Exception:
            payload["logText"] = ""
    payload.setdefault("checks", [])
    payload.setdefault("summary", {"ok": 0, "warn": 0, "fail": 0, "info": 0})
    return payload


@app.post("/api/maintenance/doctor/run")
def maintenance_doctor_run():
    """一键巡检：后台启动 doctor.py，立即返回；前端轮询 status 获取结果。"""
    with _doctor_lock:
        if DOCTOR_STATE["running"]:
            return {"started": False, "running": True, "tip": "巡检正在进行中"}
        DOCTOR_STATE["running"] = True
        DOCTOR_STATE["startedAt"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        DOCTOR_STATE["lastTrigger"] = "manual"

    threading.Thread(
        target=_run_doctor_job,
        args=("manual", True),
        daemon=True,
        name="doctor-manual-run",
    ).start()
    return {
        "started": True,
        "running": True,
        "tip": "巡检已在后台启动，可轮询 /api/maintenance/doctor/status",
    }


# ---------- 期限结构统一快照定时构建（ts_pipeline.py） ----------
_TS_UNIFIED_LAST_ATTEMPT: Dict[str, float] = {}
_TS_UNIFIED_LOCK = threading.Lock()


def _ts_unified_marker(day: str, session: str) -> str:
    return os.path.join(TS_DIR, f".ts_unified_{session}_{day}.done")


def _ts_unified_cooldown_ok(key: str, seconds: int = 600) -> bool:
    """失败冷却：同一会话 10 分钟内不重复触发，避免上游故障时被反复打爆。"""
    with _TS_UNIFIED_LOCK:
        now_ts = time.time()
        if now_ts - _TS_UNIFIED_LAST_ATTEMPT.get(key, 0.0) < seconds:
            return False
        _TS_UNIFIED_LAST_ATTEMPT[key] = now_ts
        return True


def _run_ts_unified_snapshot(session: str, shadow: bool = False) -> bool:
    script = os.path.join(BASE_DIR, "ts_pipeline.py")
    if not os.path.exists(script):
        print("[统一快照] ts_pipeline.py 不存在，跳过")
        return False
    import subprocess
    cmd = [sys.executable, script, "--all", "--workers", "4"]
    if shadow:
        cmd.append("--shadow")
    t0 = time.time()
    try:
        res = subprocess.run(cmd, cwd=BASE_DIR, capture_output=True, text=True, timeout=900)
        elapsed = time.time() - t0
        print(f"[统一快照] {session} 构建完成 rc={res.returncode} 耗时={elapsed:.0f}s")
        for line in (res.stdout or "").strip().splitlines()[-8:]:
            print(f"  {line}")
        if res.returncode != 0:
            print(f"[统一快照] stderr: {(res.stderr or '')[-500:]}")
        return res.returncode == 0
    except subprocess.TimeoutExpired:
        print(f"[统一快照] {session} 构建超时（900s）")
        return False
    except Exception as e:
        print(f"[统一快照] {session} 构建异常: {e}")
        return False


# ---------- 五所官方 EOD 三轮幂等同步 ----------
_SYNC_ROUNDS = (("r1", 16, 35), ("r2", 18, 15), ("r3", 20, 30))


def _sync_round_marker(day: str, rnd: str) -> str:
    return os.path.join(TS_DIR, f".sync_round_{rnd}_{day}.done")


def _sync_final_marker(day: str) -> str:
    return os.path.join(TS_DIR, f".sync_final_{day}.done")


def _marker_write(path: str, text: str = "done") -> None:
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
    except Exception as e:
        print(f"[EOD同步] 写标记失败 {path}: {e}")


def _run_exchange_sync_round(day: str, rnd: str) -> int:
    """调用 maintenance/sync_exchange_history.py --date；脚本内部负责门禁与下游重建。"""
    script = os.path.join(BASE_DIR, "maintenance", "sync_exchange_history.py")
    if not os.path.exists(script):
        print("[EOD同步] sync_exchange_history.py 不存在，跳过")
        return 1
    import subprocess
    iso = f"{day[:4]}-{day[4:6]}-{day[6:8]}"
    os.makedirs(MAINT_LOG_DIR, exist_ok=True)
    out_json = os.path.join(MAINT_LOG_DIR, f"sync_round_{rnd}_{day}.json")
    t0 = time.time()
    print(f"[EOD同步] {rnd} 开始 · {iso} · 仅拉取 status != completed 的交易所")
    try:
        res = subprocess.run(
            [sys.executable, script, "--date", iso, "--json-out", out_json],
            cwd=BASE_DIR, capture_output=True, text=True, timeout=1500,
        )
        tail = (res.stdout or "").strip().splitlines()[-8:]
        for line in tail:
            print(f"  {line}")
        if res.returncode != 0:
            print(f"[EOD同步] {rnd} rc={res.returncode} stderr={(res.stderr or '')[-500:]}")
        print(f"[EOD同步] {rnd} 完成 · rc={res.returncode} · 耗时={time.time()-t0:.0f}s")
        return res.returncode
    except subprocess.TimeoutExpired:
        print(f"[EOD同步] {rnd} 超时（1500s）")
        return 1
    except Exception as e:
        print(f"[EOD同步] {rnd} 异常: {e}")
        return 1


def _sync_pending_exchanges(day_iso: str) -> dict:
    try:
        conn = _exchange_store.connect(readonly=True)
        try:
            rows = conn.execute(
                "SELECT exchange, status FROM exchange_sync_status WHERE trade_date=?",
                (day_iso,),
            ).fetchall()
        finally:
            conn.close()
    except Exception:
        rows = []
    got = {str(r["exchange"]): str(r["status"]) for r in rows}
    pending = {}
    for ex in _exchange_store.EXCHANGES:
        st = got.get(ex)
        if st not in ("completed", "migrated"):
            pending[ex] = st or "missing"
    return pending


def _run_reconcile_eod(day_iso: str) -> None:
    script = os.path.join(BASE_DIR, "maintenance", "reconcile_flow_eod.py")
    if not os.path.exists(script):
        print("[对账] reconcile_flow_eod.py 不存在，跳过")
        return
    import subprocess
    out_json = os.path.join(MAINT_LOG_DIR, f"flow_reconcile_{day_iso.replace('-', '')}.json")
    try:
        res = subprocess.run(
            [sys.executable, script, "--date", day_iso, "--json-out", out_json],
            cwd=BASE_DIR, capture_output=True, text=True, timeout=300,
        )
        print(f"[对账] rc={res.returncode} · {(res.stdout or '').strip().splitlines()[-1] if res.stdout else ''}")
    except Exception as e:
        print(f"[对账] 异常: {e}")


def _run_backup_assets(day_iso: str) -> None:
    script = os.path.join(BASE_DIR, "maintenance", "backup_assets.py")
    if not os.path.exists(script):
        print("[备份] backup_assets.py 不存在，跳过")
        return
    import subprocess
    try:
        res = subprocess.run(
            [sys.executable, script, "--date", day_iso],
            cwd=BASE_DIR, capture_output=True, text=True, timeout=600,
        )
        print(f"[备份] rc={res.returncode} · {(res.stdout or '').strip().splitlines()[-1] if res.stdout else ''}")
    except Exception as e:
        print(f"[备份] 异常: {e}")


_OPT_HIST_ATTEMPT: Dict[str, float] = {}
_OPT_HIST_LOCK = threading.Lock()


def _opt_hist_marker(day: str) -> str:
    return os.path.join(TS_DIR, f".opt_hist_{day}.done")


def _opt_hist_sqlite_rows(day_iso: str) -> int:
    """查 SQLite 期权 EOD 当日行数（用于判断是否需要补导入）。"""
    try:
        conn = _exchange_store.connect(readonly=True)
        try:
            row = conn.execute(
                "SELECT COUNT(*) FROM exchange_option_daily_quotes WHERE trade_date=?",
                (day_iso,),
            ).fetchone()
            return int(row[0]) if row else 0
        finally:
            conn.close()
    except Exception:
        return -1


def _run_import_opt_hist(day: str) -> None:
    """把 data/opt_hist/{day} 官方归档幂等导入 SQLite SSOT（Phase 2，不发起网络请求）。"""
    script = os.path.join(BASE_DIR, "maintenance", "import_opt_hist_sqlite.py")
    if not os.path.exists(script):
        print("[期权EOD] import_opt_hist_sqlite.py 不存在，跳过 SQLite 导入")
        return
    import subprocess
    iso = f"{day[:4]}-{day[4:6]}-{day[6:8]}"
    t0 = time.time()
    try:
        res = subprocess.run(
            [sys.executable, script, "--date", day],
            cwd=BASE_DIR, capture_output=True, text=True, timeout=300,
        )
        tail = [ln for ln in (res.stdout or "").strip().splitlines() if ln][-3:]
        for ln in tail:
            print(f"  {ln}")
        print(f"[期权EOD] SQLite 导入 {iso} rc={res.returncode} 耗时={time.time()-t0:.0f}s")
    except Exception as e:
        print(f"[期权EOD] SQLite 导入 {iso} 异常: {e}")


def _ensure_opt_hist_imported(day: str) -> None:
    """marker 已存在时校验 SQLite 是否已有当日数据，缺失则补导入（幂等）。"""
    iso = f"{day[:4]}-{day[4:6]}-{day[6:8]}"
    if _opt_hist_sqlite_rows(iso) > 0:
        return
    print(f"[期权EOD] {iso} 归档已存在但 SQLite 缺失，补导入…")
    _run_import_opt_hist(day)


def _run_opt_hist_round(day: str, tag: str = "") -> bool:
    """盘后补采当日（或缺失的历史日）期权 EOD，并构建 surface_hist + iv_daily。

    完成条件：五所状态均为 completed，且构建 errors=0、symbols>0。
    历史日允许 empty 视为完成（避免某所长期无数据导致每日重试）。
    仅调用 maintenance 脚本，不改动任何定价/资金流口径。
    """
    marker = _opt_hist_marker(day)
    if os.path.exists(marker):
        _ensure_opt_hist_imported(day)
        return True
    now_ts = time.time()
    with _OPT_HIST_LOCK:
        if now_ts - float(_OPT_HIST_ATTEMPT.get(day) or 0.0) < 600:
            return False
        _OPT_HIST_ATTEMPT[day] = now_ts

    dl_script = os.path.join(BASE_DIR, "maintenance", "opt_hist_download.py")
    bd_script = os.path.join(BASE_DIR, "maintenance", "build_opt_surfaces.py")
    if not (os.path.exists(dl_script) and os.path.exists(bd_script)):
        print("[期权历史] maintenance 脚本缺失，跳过")
        return False

    import subprocess
    iso = f"{day[:4]}-{day[4:6]}-{day[6:8]}"
    os.makedirs(MAINT_LOG_DIR, exist_ok=True)
    stats_path = os.path.join(MAINT_LOG_DIR, f"opt_hist_build_{day}.json")
    t0 = time.time()
    try:
        subprocess.run(
            [sys.executable, dl_script, "--date", iso, "--retry-empty"],
            cwd=BASE_DIR, capture_output=True, text=True, timeout=900,
        )
        res = subprocess.run(
            [sys.executable, bd_script, "--date", day, "--json-out", stats_path],
            cwd=BASE_DIR, capture_output=True, text=True, timeout=900,
        )
    except subprocess.TimeoutExpired:
        print(f"[期权历史] {iso} 超时（900s）")
        return False
    except Exception as e:
        print(f"[期权历史] {iso} 异常: {e}")
        return False

    stats: dict = {}
    if os.path.exists(stats_path):
        try:
            with open(stats_path, "r", encoding="utf-8") as f:
                stats = json.load(f) or {}
        except Exception:
            stats = {}

    manifest_status: dict = {}
    mp = os.path.join(BASE_DIR, "data", "opt_hist", day, "_manifest.json")
    if os.path.exists(mp):
        try:
            with open(mp, "r", encoding="utf-8") as f:
                manifest_status = (json.load(f) or {}).get("exchanges") or {}
        except Exception:
            manifest_status = {}

    allow_empty = day != datetime.now().strftime("%Y%m%d")
    pending = []
    for ex in ("SHFE", "INE", "CZCE", "DCE", "GFEX"):
        st = str((manifest_status.get(ex) or {}).get("status") or "")
        if st == "completed" or (st == "empty" and allow_empty):
            continue
        pending.append(f"{ex}:{st or 'missing'}")

    ok = (
        bool(stats.get("ok"))
        and int(stats.get("errors") or 0) == 0
        and int(stats.get("symbols") or 0) > 0
        and not pending
    )
    if ok:
        _marker_write(marker, f"{datetime.now():%Y-%m-%d %H:%M:%S} symbols={stats.get('symbols')}")
        print(f"[期权历史] {iso} 完成 · 品种={stats.get('symbols')} 点={stats.get('points')} "
              f"耗时={time.time() - t0:.0f}s")
        # Phase 2：官方归档完成后增量导入 SQLite SSOT（幂等，供 /api/exchange/option-eod）
        _run_import_opt_hist(day)
        return True

    print(f"[期权历史] {iso} 未完成 · pending={pending or 'build'} rc={res.returncode} "
          f"errors={stats.get('errors')} symbols={stats.get('symbols')}")
    return False


def _ensure_sync_rounds(day: str, now: datetime) -> None:
    """按 16:35 / 18:15 / 20:30 触发；补启动时只跑最新到期轮次，避免连续重采。"""
    due = [
        (name, hh, mm) for name, hh, mm in _SYNC_ROUNDS
        if (now.hour, now.minute) >= (hh, mm) and not os.path.exists(_sync_round_marker(day, name))
    ]
    if due:
        for name, _, _ in due[:-1]:
            # 早期轮次已过点，标记为 skipped；由最新轮次统一补采
            _marker_write(_sync_round_marker(day, name), "skipped")
        name, _, _ = due[-1]
        rc = _run_exchange_sync_round(day, name)
        _marker_write(_sync_round_marker(day, name), f"rc={rc} at {datetime.now():%Y-%m-%d %H:%M:%S}")
        # 期权历史 EOD：与五所期货同步同轮触发（16:35 / 18:15 / 20:30 幂等重试）
        _run_opt_hist_round(day, name)
        try:
            prev_day = _trading_calendar.prev_trading_day(
                datetime.strptime(day, "%Y%m%d").date()
            ).strftime("%Y%m%d")
            if prev_day != day and not os.path.exists(_opt_hist_marker(prev_day)):
                _run_opt_hist_round(prev_day, f"{name}-catchup")
        except Exception as e:
            print(f"[期权历史] 上一交易日补采异常: {e}")

    if not os.path.exists(_sync_round_marker(day, "r3")):
        return
    if os.path.exists(_sync_final_marker(day)):
        return

    iso = f"{day[:4]}-{day[4:6]}-{day[6:8]}"
    pending = _sync_pending_exchanges(iso)
    if pending:
        print(f"[EOD同步] {iso} 20:30 后仍未就绪: {pending}")
        try:
            _ops_alert.exchange_not_ready_alert(pending, iso)
        except Exception as e:
            print(f"[告警] 发送失败: {e}")
    else:
        print(f"[EOD同步] {iso} 五所官方 EOD 全部就绪")

    _run_opt_hist_round(day, "final")
    _run_reconcile_eod(iso)
    _run_backup_assets(iso)
    if _run_doctor_job("eod_final"):
        _marker_write(os.path.join(MAINT_LOG_DIR, f".doctor_final_{day}.done"),
                      datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    _marker_write(_sync_final_marker(day), datetime.now().strftime("%Y-%m-%d %H:%M:%S"))


def _catch_up_recent_eod(now: datetime, max_days: int = 3) -> None:
    """跨日权威 EOD 补档：审计最近 max_days 个【已完成交易日】（严格早于今日），
    对缺失官方同步 / 期权历史曲面的日子幂等补跑，恢复 surface_hist / iv_daily 权威 tier。

    背景：服务宕机数日重启后，_ensure_sync_rounds 只跑 day=today，仅顺带补 1 天 opt_hist；
    更早缺失日的 surface_hist 永远不会生成，导致 load_archived_prev_close / ivPercentile
    回退到官方 EOD tier 时无数据可用。本函数用已有、已 day-参数化、marker 幂等的同步函数补档，
    不重算定价、不混淆收盘价/结算价口径，仅补 real 官方数据。

    今日不纳入：今日由 16:30-20:50 主窗口 + 20:50 后晚启动块负责，避免提前触发 r3。
    """
    today = now.date()
    days: List[str] = []
    d = _trading_calendar.prev_trading_day(today)
    guard = 0
    while len(days) < max_days and guard < max_days * 2 + 5:
        guard += 1
        if _trading_calendar.is_trading_day(d):
            days.append(d.strftime("%Y%m%d"))
        nxt = _trading_calendar.prev_trading_day(d)
        if nxt >= d:
            break
        d = nxt

    for day in days:
        try:
            if not os.path.exists(_sync_final_marker(day)):
                # 给一个当日 23:00 的“当前时间”，使 _ensure_sync_rounds 把三轮都视为到期：
                # r1/r2 标记 skipped，仅跑 r3（仅拉 status != completed 的交易所），随后对账/备份/巡检。
                fake_now = datetime.strptime(day, "%Y%m%d").replace(hour=23, minute=0)
                print(f"[补档] {day} 官方同步缺失，补跑 r3…")
                _ensure_sync_rounds(day, fake_now)
        except Exception as e:
            print(f"[补档] {day} 官方同步异常: {e}")
        try:
            if not os.path.exists(_opt_hist_marker(day)):
                print(f"[补档] {day} 期权历史曲面缺失，补采…")
                _run_opt_hist_round(day, "catchup")
        except Exception as e:
            print(f"[补档] {day} 期权历史异常: {e}")


def _eod_scheduler_loop():
    while True:
        try:
            now = datetime.now()
            # 16:30 开始跑 —— 东方财富交易所仓单/曲面数据通常 16:00 左右更新完毕
            # 窗口到夜盘开盘前（20:50），该时段日盘收盘价有效，不会取到夜盘数据
            if is_trading_day(now.date()) and (16, 30) <= (now.hour, now.minute) < (20, 50):
                day = now.date().strftime("%Y%m%d")
                if not os.path.exists(_eod_marker_path(day)):
                    print("[归档] 今日尚未归档，开始补档...")
                    res = run_snapshot_batch()
                    print(f"[归档] 完成: 成功={res.get('ok')} 失败={res.get('fail')} 耗时={res.get('elapsedMs')}ms")

                    # 曲面归档完后顺手续仓单数据 (receipt.jsonl + wr.js)
                    try:
                        wr_script = os.path.join(BASE_DIR, "_refresh_wr_receipts.py")
                        if os.path.exists(wr_script):
                            import subprocess
                            wr_res = subprocess.run(
                                [sys.executable, wr_script],
                                cwd=BASE_DIR, capture_output=True, text=True, timeout=600
                            )
                            print(f"[仓单] 刷新完成 rc={wr_res.returncode}")
                            if wr_res.returncode != 0:
                                print(f"[仓单] stderr: {wr_res.stderr[-300:]}")
                    except Exception as e:
                        print(f"[仓单] 刷新异常: {e}")

                    # 仓单刷新后补全期限结构 snapshots.js 最新交易日（曲线图与顶部日期对齐）
                    try:
                        ts_script = os.path.join(BASE_DIR, "_build_ts_snapshots.py")
                        if os.path.exists(ts_script):
                            import subprocess
                            ts_res = subprocess.run(
                                [sys.executable, ts_script],
                                cwd=BASE_DIR, capture_output=True, text=True, timeout=600
                            )
                            print(f"[期限结构] snapshots.js 补全完成 rc={ts_res.returncode}")
                            if ts_res.returncode != 0:
                                print(f"[期限结构] stderr: {ts_res.stderr[-300:]}")
                    except Exception as e:
                        print(f"[期限结构] snapshots.js 补全异常: {e}")

                # 统一快照 EOD 构建（独立标记/冷却；失败 10 分钟后自动重试）
                if not os.path.exists(_ts_unified_marker(day, "eod")):
                    key = f"eod:{day}"
                    if _ts_unified_cooldown_ok(key) and _run_ts_unified_snapshot("eod", shadow=True):
                        try:
                            with open(_ts_unified_marker(day, "eod"), "w", encoding="utf-8") as f:
                                f.write(datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
                        except Exception as e:
                            print(f"[统一快照] 写入 EOD 标记失败: {e}")

                # 曲面/仓单/期限结构完成后，归档当日核心数据（含资金、VIX、情绪）
                # 已生成 manifest 则跳过；失败下一轮（60s 后）自动重试
                if os.path.exists(_eod_marker_path(day)) and not _daily_archive_done(day):
                    _run_daily_archive(day)

                # 每日归档完成后自动巡检一次，报告写入 logs/doctor_*.log 与 doctor_latest.json
                if _daily_archive_done(day) and not os.path.exists(_doctor_eod_marker(day)):
                    if _run_doctor_job("eod"):
                        try:
                            os.makedirs(MAINT_LOG_DIR, exist_ok=True)
                            with open(_doctor_eod_marker(day), "w", encoding="utf-8") as f:
                                f.write(datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
                        except Exception as e:
                            print(f"[巡检] 写入 EOD 巡检标记失败: {e}")

                # 五所官方 EOD 三轮幂等同步（16:35 → 18:15 → 20:30）
                _ensure_sync_rounds(day, now)

            # 晚启动兜底：20:50 后若 20:30 轮次仍未执行，补跑一次（不重复已完成的交易所）
            hm = now.hour * 60 + now.minute
            if is_trading_day(now.date()) and (20 * 60 + 50) <= hm < (23 * 60 + 59):
                late_day = now.date().strftime("%Y%m%d")
                if not os.path.exists(_sync_round_marker(late_day, "r3")):
                    _ensure_sync_rounds(late_day, now)
                # 今日实时归档(新浪收盘定格)只能在 20:50 前产出，20:50 后无法用实时行情重做；
                # 但权威 surface_hist（结算价口径，load_archived_prev_close 的回退源）必须补齐，
                # 否则次日开盘基准会落到更低置信兜底。此处显式确保今日 opt_hist 完成。
                if not os.path.exists(_opt_hist_marker(late_day)):
                    _run_opt_hist_round(late_day, "late-catchup")

            # 夜盘统一快照：21:10 后构建一次（独立标记/冷却）
            if is_trading_day(now.date()) and (21 * 60 + 10) <= hm < (23 * 60 + 59):
                nday = now.date().strftime("%Y%m%d")
                if not os.path.exists(_ts_unified_marker(nday, "night")):
                    key = f"night:{nday}"
                    if _ts_unified_cooldown_ok(key) and _run_ts_unified_snapshot("night", shadow=False):
                        try:
                            with open(_ts_unified_marker(nday, "night"), "w", encoding="utf-8") as f:
                                f.write(datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
                        except Exception as e:
                            print(f"[统一快照] 写入夜盘标记失败: {e}")

            # 跨日权威 EOD 补档：服务宕机重启后，补齐最近缺失交易日的官方同步 + 期权历史曲面
            # （仅审计严格早于今日的已完成交易日；marker 幂等，无缺失时为无操作）
            try:
                _catch_up_recent_eod(now)
            except Exception as e:
                print(f"[补档] 调度异常: {e}")
        except Exception as e:
            print(f"[归档] 调度异常: {e}")
        time.sleep(60)


def start_eod_scheduler():
    threading.Thread(target=_eod_scheduler_loop, daemon=True, name="eod-snapshot-scheduler").start()
    print(
        "[归档] 已启用：交易日 16:30-20:49 自动归档全部曲面 × 刷新仓单 receipt.jsonl + wr.js × "
        "补全期限结构 × 构建统一快照 × 归档当日核心数据到 data/archive × 自动巡检 doctor；"
        "五所官方 EOD 三轮同步 16:35/18:15/20:30（仅拉取 status != completed）→ "
        "期权历史 EOD 同步 + surface_hist/iv_daily 构建（同三轮，自动补采上一交易日）→ "
        "20:30 后 EOD 资金流对账 + 冷备份（含 option_hist / surface_hist）+ 最终巡检；"
        "21:10 后自动构建夜盘统一快照"
    )


# ==================== 9. 投顾机会扫描 × 飞书定时推送 ====================
# 复用本地曲面归档 / 仓单缓存 / 资金流 8766 / 宏观 8767 / 商品VIX，不新增行情口径
# 注意：定价进程池（Windows spawn）会重新导入本模块，必须只在主进程注册路由与定时器，
# 否则每个 worker 都会启动一个定时线程，可能造成飞书重复推送。
import multiprocessing as _multiprocessing
from advisor_bridge import init_advisor as _init_advisor

if _multiprocessing.current_process().name == "MainProcess" and os.environ.get("OPTIONS_BRIDGE_NO_ADVISOR") != "1":
    advisor_engine = _init_advisor(app, {
        "base_dir": BASE_DIR,
        "snapshot_dir": SNAPSHOT_DIR,
        "vix_dir": os.path.join(BASE_DIR, "vix_snapshots"),
        "symbol_meta": SYMBOL_META,
        "ts_cache": _TS_CACHE,
        "ts_lock": _TS_LOCK,
        "is_trading_day": is_trading_day,
        "fetch_hv": fetch_historical_vol,
        "get_vix_status": vix_scheduler.get_status_payload,
        "get_surface": get_iv_surface,
        "sector_map": VIX_SECTOR_MAP,
        # 每日收盘数据长图：复用现有交割配对聚合逻辑（GFEX / CZCE，单边口径）
        "get_delivery_match": lambda month="", exchange="ALL": api_delivery_match(month, exchange),
    })
else:
    advisor_engine = None


if __name__ == "__main__":
    import uvicorn
    preload_ts_cache()
    startup_selftest()
    threading.Thread(target=prewarm_proc_pool, daemon=True).start()
    start_eod_scheduler()
    vix_scheduler.start()
    print(f"[C-VIX] 后台全量 VIX 调度已启动：每 {vix_scheduler.interval_sec // 60} 分钟一轮，交互 /api/surface 优先让路")
    print("[C-VIX] 最新快照: http://127.0.0.1:8765/api/vix | 手动触发: POST http://127.0.0.1:8765/api/vix/scan\n")
    uvicorn.run(app, host="127.0.0.1", port=8765)