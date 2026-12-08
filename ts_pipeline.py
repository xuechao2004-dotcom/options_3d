# -*- coding: utf-8 -*-
"""
期限结构统一数据管道（Term Structure Pipeline v1）
====================================================

目标
----
1. 单一事实源（Single Source of Truth）
   contracts / spreads / basis / annualized_roll_yield / structure 全部在采集端一次算好，
   前端只消费同一份 TermStructureSnapshot，禁止前端再自行推导月差、基差、展期率。

2. 统一口径（本模块是唯一计算入口）
   spread                 = near_price - far_price
                            > 0 => Back（近月升水）；< 0 => Contango（远月升水）
   spread_pct             = spread / near_price * 100
   annualized_roll_yield  = spread / far_price * 365 / days_gap * 100  (%)
                            > 0 => 多头展期收益为正（Back 结构）
   basis                  = spot - main_contract.price
   basis_rate             = basis / spot

3. 脏数据与流动性标记
   - oi < 500 或 volume == 0 的合约不删除，打 is_liquid=false，供前端过滤。
   - price 为 0 / NaN / inf / 超过价格合理性阈值的合约：
     price 置 null、is_liquid=false、quality_flags 记录原因，并进入 quality.rejected 审计。

4. 稳定采集与容灾
   - 大商所官方 API：DCE 品种优先（夜盘/日行情/仓单），Token 自动刷新 + 指数退避 + 请求节流。
   - 新浪期货行情：指数退避重试（默认 4 次）。
   - DCE 官方失败 → 新浪；新浪失败 → 本地曲面快照 forward（health=degraded）。
   - 仍失败 → 回读 SQLite 最近一次有效快照，返回时标记 stale=true、health.status=degraded。
   - health.status：fresh / delayed / degraded，并给出逐数据源状态与原因列表。

数据源
------
- 大商所官方 API v1.0：DCE 品种优先（日行情/夜盘行情/仓单日报）
  凭证：dce_config.json（已加入 .gitignore）或环境变量 DCE_API_KEY / DCE_SECRET
- 新浪期货：https://hq.sinajs.cn/list=nf_{SYM}{YYMM}（非 DCE 品种主源、DCE 备用）
- 本地期限结构历史：data/ts/snapshots.js（期货合约 dte / 到期日口径，按交易日滚动调整）
- 本地曲面归档：surface_snapshots/{SYM}_{YYYYMMDD}.json（仅作主源失败时的 forward 价格降级）
- 本地现货基差：data/ts/basis.js（生意社现货快照，含 asof）
- 本地兜底缓存：data/ts/ts_snapshots.sqlite3

交易日与 session 口径
----------------------
- 20:50 之后的夜盘报价归属下一交易日；凌晨 00:00-02:30 的报价归属当日。
- DCE 品种：日盘 08:50-15:30 用新浪实时；收盘后/夜盘优先官方行情；
  无夜盘品种（JD/LH/LG 等）自动回退上一交易日官方 EOD，并标记 delayed。
- session = night / eod / day / preopen；asof 为数据归属交易日，quote_date 为行情日历日。

注意：期权曲面里的 expiryDate 是「期权到期日」，不能用于期货期限结构的 days_to_expiry；
期货 DTE 一律取 snapshots.js 的期货合约 dte 并滚动到快照日。

本模块为增量新增，不修改现有 snapshots.js / /api/term-struct，便于灰度接入。

CLI
---
python ts_pipeline.py --symbol RB                 # 单品种，写入 SQLite + 日聚合文件
python ts_pipeline.py --symbol P                  # DCE 品种默认走官方 API
python ts_pipeline.py --symbol RB --no-save       # 只采集与校验，不落盘
python ts_pipeline.py --all                       # 全市场品种（曲面 + 历史快照品种池）
python ts_pipeline.py --symbol RB --asof 20261208 # 指定快照交易日（非抓取时间）
python ts_pipeline.py --symbol RB --no-cache      # 禁止缓存兜底（用于排查上游故障）
python ts_pipeline.py --symbol P --no-official    # 临时关闭大商所官方 API
python ts_pipeline.py --backfill-days 5           # 回补最近 5 个交易日 DCE 官方 EOD
python ts_pipeline.py --symbol P,M --backfill-days 5  # 只回补指定 DCE 品种
"""
from __future__ import annotations

import argparse
import glob
import json
import math
import os
import random
import re
import sqlite3
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import requests

from dce_api import DceApiClient, DceApiError, get_default_client

# ================================================================
# 0. 常量与配置
# ================================================================
SCHEMA_VERSION = "ts.snapshot.v1"

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
TS_DIR = os.path.join(BASE_DIR, "data", "ts")
UNIFIED_DIR = os.path.join(TS_DIR, "unified")
CACHE_DB = os.path.join(TS_DIR, "ts_snapshots.sqlite3")
SURFACE_DIR = os.path.join(BASE_DIR, "surface_snapshots")
SNAPSHOTS_JS = os.path.join(TS_DIR, "snapshots.js")
BASIS_JS = os.path.join(TS_DIR, "basis.js")
SHADOW_PATH = os.path.join(TS_DIR, "shadow_compare.json")
MARGIN_JSON = os.path.join(BASE_DIR, "contract_margin_rates.json")

TZ_CN = timezone(timedelta(hours=8))

OI_LIQUID_FLOOR = 500          # 持仓量低于该值 => is_liquid=false
DEFAULT_PRICE_LIMIT_RATIO = 0.22  # 价格合理性阈值（相对昨结），仅作异常值兜底
PRICE_LIMIT_OVERRIDES = {      # 高波动品种放宽；涨跌停权威值缺失时采用启发式阈值
    "SC": 0.30, "EC": 0.30, "LC": 0.30, "SI": 0.30, "NR": 0.30, "BC": 0.30,
    "AO": 0.25, "BR": 0.25, "AG": 0.25, "AU": 0.25,
}

# 与 options_bridge._EXCHANGE_MAP 保持一致（避免运行期重依赖 options_bridge）
EXCHANGE_MAP: Dict[str, str] = {
    # DCE
    "P": "DCE", "M": "DCE", "Y": "DCE", "C": "DCE", "CS": "DCE", "A": "DCE", "B": "DCE",
    "I": "DCE", "J": "DCE", "JM": "DCE", "EG": "DCE", "EB": "DCE", "PG": "DCE", "L": "DCE",
    "V": "DCE", "PP": "DCE", "JD": "DCE", "LH": "DCE", "BB": "DCE", "FB": "DCE", "RR": "DCE",
    "LG": "DCE", "BZ": "DCE",
    # SHFE / INE（沿用现有工作台口径，INE 并入 SHFE）
    "CU": "SHFE", "AL": "SHFE", "ZN": "SHFE", "PB": "SHFE", "NI": "SHFE", "SN": "SHFE",
    "AU": "SHFE", "AG": "SHFE", "RB": "SHFE", "HC": "SHFE", "SS": "SHFE", "WR": "SHFE",
    "BU": "SHFE", "RU": "SHFE", "SP": "SHFE", "NR": "SHFE", "FU": "SHFE", "SC": "SHFE",
    "LU": "SHFE", "BC": "SHFE", "EC": "SHFE", "AO": "SHFE", "BR": "SHFE", "AD": "SHFE",
    # CZCE
    "CF": "CZCE", "SR": "CZCE", "OI": "CZCE", "TA": "CZCE", "MA": "CZCE", "FG": "CZCE",
    "SA": "CZCE", "RS": "CZCE", "JR": "CZCE", "LR": "CZCE", "ZC": "CZCE", "SM": "CZCE",
    "CY": "CZCE", "AP": "CZCE", "CJ": "CZCE", "UR": "CZCE", "PF": "CZCE", "PK": "CZCE",
    "SH": "CZCE", "WH": "CZCE", "PM": "CZCE", "RI": "CZCE", "PX": "CZCE", "PR": "CZCE",
    "PL": "CZCE",
    # GFEX
    "SI": "GFEX", "LC": "GFEX", "PS": "GFEX",
    # CFFEX
    "IF": "CFFEX", "IH": "CFFEX", "IC": "CFFEX", "IM": "CFFEX",
}


# ================================================================
# 1. 异常与基础工具
# ================================================================
class TsError(Exception):
    """期限结构管道基础异常。"""


class DataSourceError(TsError):
    """上游数据源不可用或返回不可解析内容。"""


class RetryExhausted(DataSourceError):
    """重试次数耗尽。"""

    def __init__(self, label: str, attempts: int, last_error: Exception):
        self.label = label
        self.attempts = attempts
        self.last_error = last_error
        super().__init__(f"{label} 重试 {attempts} 次仍失败: {last_error!r}")


class SchemaError(TsError):
    """快照结构或口径校验失败。"""


def safe_float(value: Any) -> Optional[float]:
    """严格转 float：None / 空串 / NaN / inf / 非数字 一律返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        f = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def safe_int(value: Any, default: int = 0) -> int:
    f = safe_float(value)
    return int(f) if f is not None else default


def now_cn() -> datetime:
    return datetime.now(TZ_CN)


def iso_now() -> str:
    return now_cn().isoformat(timespec="seconds")


def today_iso() -> str:
    return now_cn().date().isoformat()


def compact_to_iso(value: str) -> Optional[str]:
    """YYYYMMDD -> YYYY-MM-DD；非法返回 None。"""
    s = re.sub(r"\D", "", str(value or ""))
    if len(s) != 8:
        return None
    try:
        return date(int(s[:4]), int(s[4:6]), int(s[6:])).isoformat()
    except ValueError:
        return None


def normalize_yymm(value: Any) -> str:
    """3 位郑商所月份（701）与 4 位月份（2701）统一成 4 位 YYMM。"""
    s = re.sub(r"\D", "", str(value or ""))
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


def generate_candidate_yymms(months_ahead: int = 14, base: Optional[date] = None) -> List[str]:
    """从当前月开始生成未来 N 个自然月，用于向新浪批量询价。"""
    base = base or now_cn().date()
    out: List[str] = []
    for offset in range(0, months_ahead + 1):
        total_m = base.year * 12 + (base.month - 1) + offset
        yr = total_m // 12
        mo = total_m % 12 + 1
        out.append(f"{yr % 100:02d}{mo:02d}")
    return out


def _mode(values: Iterable[str]) -> Optional[str]:
    vals = [v for v in values if v]
    if not vals:
        return None
    return Counter(vals).most_common(1)[0][0]


def _next_trading_day(d: date) -> date:
    """下一交易日（按工作日兜底）。

    不导入 options_bridge，避免触发投顾/飞书调度等模块级副作用。
    节假日夜间通常无夜盘，工作日口径足以覆盖夜盘归属判断。
    """
    cur = d + timedelta(days=1)
    while cur.weekday() >= 5:
        cur += timedelta(days=1)
    return cur


def _prev_trading_day(d: date) -> date:
    cur = d - timedelta(days=1)
    while cur.weekday() >= 5:
        cur -= timedelta(days=1)
    return cur


def quote_trading_day(quote_date: str, quote_clock: Optional[str]) -> Optional[str]:
    """按行情时钟判断该报价归属的交易日。

    夜盘 20:50 之后成交归属下一交易日；凌晨 00:00-02:30 的日期已是当日。
    这是避免“12-07 夜盘价被记到 12-07”这一日期错配的关键。
    """
    d = _parse_iso_date(quote_date)
    if d is None:
        return None
    if quote_clock:
        try:
            hh, mm = int(str(quote_clock)[:2]), int(str(quote_clock)[3:5])
            if hh * 60 + mm >= 20 * 60 + 50:
                return _next_trading_day(d).isoformat()
        except (TypeError, ValueError):
            pass
    return d.isoformat()


def current_session(now: Optional[datetime] = None) -> str:
    """night / preopen / day / eod，仅用于选择官方行情源与健康度说明。"""
    now = now or now_cn()
    hm = now.hour * 60 + now.minute
    if hm >= 20 * 60 + 50 or hm <= 2 * 60 + 30:
        return "night"
    if hm < 8 * 60 + 50:
        return "preopen"
    if hm <= 15 * 60 + 30:
        return "day"
    return "eod"


def retry_call(
    fn,
    *,
    label: str,
    attempts: int = 4,
    base_delay: float = 0.6,
    max_delay: float = 6.0,
    jitter: float = 0.35,
    log=print,
):
    """指数退避重试；最后一次失败抛 RetryExhausted。"""
    last_error: Optional[Exception] = None
    for attempt in range(1, attempts + 1):
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001 - 采集层需要兜住所有上游异常
            last_error = exc
            if attempt >= attempts:
                break
            delay = min(max_delay, base_delay * (2 ** (attempt - 1)))
            delay += random.uniform(0.0, jitter)
            log(f"[retry] {label} 第 {attempt}/{attempts} 次失败: {exc!r}；{delay:.2f}s 后重试")
            time.sleep(delay)
    raise RetryExhausted(label, attempts, last_error or RuntimeError("unknown"))


# ================================================================
# 2. 新浪期货行情客户端（主数据源）
# ================================================================
class SinaFuturesClient:
    """批量抓取新浪期货合约行情。

    商品期货 nf_ 字段（经与 futures_zh_daily_sina 逐日核对）：
      0 名称 / 1 时间HHMMSS / 2 开 / 3 高 / 4 低 / 6 买 / 7 卖 / 8 最新
      9 今结（夜盘为 0）/ 10 昨结 / 13 持仓量 / 14 成交量（当日累计）/ 15 交易所 / 17 日期
    CFFEX nf_ 字段布局不同：3 最新 / 4 成交量 / 6 持仓量，日期在尾部。
    """

    URL = "https://hq.sinajs.cn/list="
    _LINE_RE = re.compile(r'var\s+hq_str_nf_([A-Za-z]+)(\d{0,4})="([^"]*)"')
    _DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
    _CLOCK_RE = re.compile(r"^\d{6}$")

    def __init__(self, timeout: float = 6.0, log=print):
        self.timeout = timeout
        self.log = log
        self.session = requests.Session()
        # 与 options_bridge 一致：绕过系统代理，避免 127.0.0.1 代理干扰行情直连
        self.session.trust_env = False
        self.session.headers.update({
            "Referer": "https://finance.sina.com.cn",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) ts-pipeline/1.0",
        })

    def fetch(self, symbol: str, yymms: Sequence[str], exchange: str) -> Dict[str, Any]:
        symbol = symbol.upper()
        codes: List[str] = [f"nf_{symbol}0"]
        for yymm in yymms:
            codes.append(f"nf_{symbol}{yymm}")
            codes.append(f"nf_{symbol}{yymm[-3:]}")  # 郑商所 3 位月份兼容
        codes = list(dict.fromkeys(codes))

        def _do() -> Dict[str, Any]:
            started = time.time()
            resp = self.session.get(self.URL + ",".join(codes), timeout=self.timeout)
            resp.raise_for_status()
            resp.encoding = "gbk"
            text = resp.text or ""
            if "hq_str_" not in text:
                raise DataSourceError(f"新浪返回内容异常: {text[:100]!r}")
            parsed = self._parse(symbol, text, exchange)
            if not parsed["quotes"]:
                raise DataSourceError(f"新浪未返回 {symbol} 任何有效合约报价")
            parsed["latency_ms"] = int((time.time() - started) * 1000)
            return parsed

        return retry_call(_do, label=f"sina:{symbol}", log=self.log)

    def _parse(self, symbol: str, text: str, exchange: str) -> Dict[str, Any]:
        quotes: Dict[str, Dict[str, Any]] = {}
        quote_dates: List[str] = []
        quote_stamps: List[str] = []
        main_quote: Optional[Dict[str, Any]] = None

        for match in self._LINE_RE.finditer(text):
            sym, suffix, body = match.group(1).upper(), match.group(2), match.group(3).strip()
            if sym != symbol or not body:
                continue
            if not suffix or suffix == "0":
                main_quote = {"raw": body}
                continue
            raw = self._parse_body(body, exchange)
            if not raw:
                continue
            yymm = normalize_yymm(suffix)
            if not yymm:
                continue
            # 同一合约可能同时命中 4 位与 3 位查询，优先保留信息更完整的记录
            old = quotes.get(yymm)
            if old is None or (old.get("price") is None and raw.get("price") is not None):
                quotes[yymm] = raw
            if raw.get("quote_date"):
                quote_dates.append(raw["quote_date"])
            if raw.get("quote_stamp"):
                quote_stamps.append(raw["quote_stamp"])

        quote_date = _mode(quote_dates)
        # 取与主日期一致的最新时间戳；夜盘跨零点时允许混合日期，但显式记录
        stamps_same_day = [ts for ts in quote_stamps if ts.startswith(quote_date or "")] or quote_stamps
        quote_time = max(stamps_same_day) if stamps_same_day else None
        mixed_dates = sorted(set(quote_dates))

        # 主连行情只用于记录行情时钟，不参与期限结构计算
        main_time = None
        if main_quote:
            parts = [p.strip() for p in main_quote["raw"].split(",")]
            main_time = self._find_stamp(parts)

        return {
            "quotes": quotes,
            "quote_date": quote_date,
            "quote_time": main_time or quote_time,
            "mixed_quote_dates": mixed_dates if len(mixed_dates) > 1 else [],
        }

    def _parse_body(self, body: str, exchange: str) -> Optional[Dict[str, Any]]:
        parts = [p.strip() for p in body.split(",")]
        if len(parts) < 8:
            return None
        if exchange == "CFFEX" or (safe_float(parts[0]) is not None and len(parts) > 30):
            return self._parse_cffex(parts)
        return self._parse_commodity(parts)

    def _parse_commodity(self, parts: List[str]) -> Dict[str, Any]:
        price = self._first_positive(parts, (8, 6, 7))
        prev_settle = self._first_positive(parts, (10, 5))
        settle = safe_float(parts[9]) if len(parts) > 9 else None
        if settle is not None and settle <= 0:
            settle = None
        volume = max(0, safe_int(parts[14])) if len(parts) > 14 else 0
        oi = max(0, safe_int(parts[13])) if len(parts) > 13 else 0
        quote_date, quote_clock = self._find_date_clock(parts)
        return {
            "price": price if price and price > 0 else None,
            "prev_settle": prev_settle if prev_settle and prev_settle > 0 else None,
            "settle": settle,
            "volume": volume,
            "oi": oi,
            "quote_date": quote_date,
            "quote_clock": quote_clock,
            "quote_stamp": f"{quote_date} {quote_clock}" if quote_date and quote_clock else None,
        }

    def _parse_cffex(self, parts: List[str]) -> Dict[str, Any]:
        price = safe_float(parts[3]) if len(parts) > 3 else None
        volume = max(0, safe_int(parts[4])) if len(parts) > 4 else 0
        oi = max(0, safe_int(parts[6])) if len(parts) > 6 else 0
        quote_date, quote_clock = self._find_date_clock(parts)
        return {
            "price": price if price and price > 0 else None,
            "prev_settle": None,  # CFFEX 该接口未提供昨结，保持 null，不伪造
            "settle": None,
            "volume": volume,
            "oi": oi,
            "quote_date": quote_date,
            "quote_clock": quote_clock,
            "quote_stamp": f"{quote_date} {quote_clock}" if quote_date and quote_clock else None,
        }

    @staticmethod
    def _first_positive(parts: Sequence[str], indexes: Sequence[int]) -> Optional[float]:
        for idx in indexes:
            if idx < len(parts):
                v = safe_float(parts[idx])
                if v is not None and v > 0:
                    return v
        return None

    def _find_date_clock(self, parts: Sequence[str]) -> Tuple[Optional[str], Optional[str]]:
        quote_date = None
        quote_clock = None
        # 优先显式 HH:MM:SS（CFFEX 尾部格式），避免把 6 位持仓量误认成时间
        for p in parts:
            s = str(p).strip()
            if quote_date is None and self._DATE_RE.match(s):
                quote_date = s
            if quote_clock is None and re.match(r"^\d{2}:\d{2}:\d{2}$", s):
                quote_clock = s
        if quote_clock is None:
            for p in parts:
                s = str(p).strip()
                if not self._CLOCK_RE.match(s):
                    continue
                hh, mm, ss = int(s[:2]), int(s[2:4]), int(s[4:])
                if hh < 24 and mm < 60 and ss < 60:
                    quote_clock = f"{s[:2]}:{s[2:4]}:{s[4:6]}"
                    break
        return quote_date, quote_clock

    def _find_stamp(self, parts: Sequence[str]) -> Optional[str]:
        d, c = self._find_date_clock(parts)
        return f"{d} {c}" if d and c else None


# ================================================================
# 3. 本地曲面归档（到期日来源 + 备用价格源）
# ================================================================
class SurfaceProvider:
    """读取 surface_snapshots/{SYM}_{YYYYMMDD}.json。"""

    def __init__(self, root: str = SURFACE_DIR, log=print):
        self.root = root
        self.log = log
        self._days: Dict[str, List[str]] = {}
        self._lock = threading.Lock()

    def days(self, symbol: str) -> List[str]:
        symbol = symbol.upper()
        with self._lock:
            cached = self._days.get(symbol)
        if cached is not None:
            return cached
        out = []
        try:
            for path in glob.glob(os.path.join(self.root, f"{symbol}_*.json")):
                m = re.search(r"_(\d{8})\.json$", os.path.basename(path))
                if m:
                    out.append(m.group(1))
        except OSError as exc:
            self.log(f"[surface] 扫描失败 {symbol}: {exc!r}")
        days = sorted(set(out))
        with self._lock:
            self._days[symbol] = days
        return days

    def load_day(self, symbol: str, day: str) -> Optional[dict]:
        path = os.path.join(self.root, f"{symbol.upper()}_{day}.json")
        if not os.path.exists(path):
            return None
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else None
        except (OSError, json.JSONDecodeError) as exc:
            self.log(f"[surface] 读取失败 {os.path.basename(path)}: {exc!r}")
            return None

    def load_latest(self, symbol: str, asof_iso: str) -> Tuple[Optional[dict], Optional[str]]:
        """取 asof 当日或之前最近的曲面归档。"""
        target = int(asof_iso.replace("-", "")) if asof_iso else 0
        days = [d for d in self.days(symbol) if not target or int(d) <= target]
        if not days:
            days = self.days(symbol)
        if not days:
            return None, None
        day = days[-1]
        return self.load_day(symbol, day), day

    def build_fallback_contracts(
        self,
        symbol: str,
        asof_iso: str,
        futures_meta: Dict[str, Dict[str, Any]],
    ) -> Tuple[List[Dict[str, Any]], Optional[str], int]:
        """主源失败时用曲面 forward 构造降级合约；DTE 仍取 snapshots.js 期货口径。

        返回 (contracts, 曲面文件日期, 因缺少期货 DTE 被跳过的合约数)。
        """
        data, used_day = self.load_latest(symbol, asof_iso)
        contracts: List[Dict[str, Any]] = []
        skipped = 0
        asof_d = _parse_iso_date(asof_iso)
        for exp in (data or {}).get("expiries") or []:
            if not isinstance(exp, dict):
                continue
            code = str(exp.get("contract") or "").upper().strip()
            price = safe_float(exp.get("forward"))
            if not code or price is None or price <= 0:
                continue
            meta = futures_meta.get(code)
            expiry_date, dte = _resolve_expiry(meta or {}, asof_d)
            if dte is None:
                skipped += 1
                continue
            contracts.append({
                "code": code,
                "expiry": re.sub(r"\D", "", code)[-4:],
                "expiry_date": expiry_date,
                "price": round(price, 3),
                "settle": None,
                "prev_settle": None,
                "oi": 0,
                "volume": 0,
                "days_to_expiry": dte,
                "is_liquid": False,
                "chg_pct": None,
                "oi_chg": None,
                "quote_date": None,
                "price_source": "surface_forward",
                "settle_source": "missing",
                "quality_flags": ["surface_forward_fallback"],
            })
        contracts.sort(key=lambda c: (c["days_to_expiry"] is None, c["days_to_expiry"] or 10 ** 6))
        return contracts, used_day, skipped


# ================================================================
# 3.1 本地期限结构历史（期货 DTE 的唯一口径来源）
# ================================================================
class TsHistoryProvider:
    """读取 data/ts/snapshots.js，提供期货合约 dte / 到期日。

    期权曲面 expiryDate 是期权到期日，不能用于期货期限结构；
    期货 DTE 以 snapshots.js 已归档的期货 dte 为准，并滚动到当前快照日。
    """

    def __init__(self, path: str = SNAPSHOTS_JS, log=print):
        self.path = path
        self.log = log
        self._lock = threading.Lock()
        self._loaded = False
        self._data: Dict[str, Any] = {}

    def _load(self) -> None:
        with self._lock:
            if self._loaded:
                return
            self._loaded = True
            try:
                with open(self.path, "r", encoding="utf-8") as f:
                    text = f.read()
                start, end = text.find("{"), text.rfind("}")
                if start < 0 or end <= start:
                    raise ValueError("未找到 JSON 对象")
                data = json.loads(text[start:end + 1])
                self._data = data if isinstance(data, dict) else {}
            except (OSError, ValueError, json.JSONDecodeError) as exc:
                self.log(f"[ts-history] 读取失败（DTE 将缺失）: {exc!r}")
                self._data = {}

    def contract_meta(
        self, symbol: str, asof_iso: str
    ) -> Tuple[Dict[str, Dict[str, Any]], Optional[str]]:
        """返回 (contract_code -> {file_dte, file_day}, 使用的历史日期)。"""
        self._load()
        symbol = symbol.upper()
        dates = [d for d in (self._data.get("dates") or []) if isinstance(d, str)]
        snapshots = self._data.get("snapshots") or {}
        candidates = sorted([d for d in dates if d <= asof_iso]) or sorted(dates)
        for day in reversed(candidates):
            rows = (snapshots.get(day) or {}).get(symbol) or []
            meta: Dict[str, Dict[str, Any]] = {}
            for row in rows:
                if not isinstance(row, dict):
                    continue
                exp = normalize_yymm(row.get("exp"))
                dte = safe_int(row.get("dte"), default=None)  # type: ignore[arg-type]
                if len(exp) != 4 or dte is None or dte < 0:
                    continue
                meta[f"{symbol}{exp}"] = {
                    "expiry_date": None,
                    "file_dte": dte,
                    "file_day": day.replace("-", ""),
                    "source": "snapshots_js",
                }
            if meta:
                return meta, day
        return {}, None

    def symbols_on(self, asof_iso: Optional[str] = None) -> List[str]:
        """返回历史快照中某交易日覆盖的全部品种（用于补齐 --all 品种池）。"""
        self._load()
        dates = sorted(d for d in (self._data.get("dates") or []) if isinstance(d, str))
        candidates = [d for d in dates if not asof_iso or d <= asof_iso]
        if not candidates:
            return []
        day = candidates[-1]
        day_map = (self._data.get("snapshots") or {}).get(day) or {}
        return sorted(str(k).upper() for k, v in day_map.items() if v)

    def trading_dates(self, limit: int = 60, asof_iso: Optional[str] = None) -> List[str]:
        """返回历史快照中的真实交易日列表（升序，最近 limit 个）。"""
        self._load()
        dates = sorted(d for d in (self._data.get("dates") or []) if isinstance(d, str))
        if asof_iso:
            dates = [d for d in dates if d <= asof_iso]
        return dates[-max(1, int(limit)):]


# ================================================================
# 4. 本地现货基差（basis.js）
# ================================================================
class LocalBasisProvider:
    """读取 data/ts/basis.js（生意社现货快照）。缺失不抛错，由 health 标记。"""

    def __init__(self, path: str = BASIS_JS, log=print):
        self.path = path
        self.log = log
        self._lock = threading.Lock()
        self._loaded = False
        self._rows: Dict[str, Dict[str, Any]] = {}
        self._meta: Dict[str, Any] = {}

    def load(self) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Any]]:
        with self._lock:
            if self._loaded:
                return self._rows, self._meta
            self._loaded = True
            try:
                with open(self.path, "r", encoding="utf-8") as f:
                    text = f.read()
            except OSError as exc:
                self._meta = {"status": "missing", "provider": "local_basis_js", "error": repr(exc)}
                self.log(f"[basis] 读取失败: {exc!r}")
                return self._rows, self._meta

            try:
                start = text.find("{", text.find("__TS_BASIS__"))
                if start < 0:
                    start = text.find("{")
                end = text.rfind("}")
                if start < 0 or end <= start:
                    raise ValueError("未找到 JSON 对象")
                payload = json.loads(text[start:end + 1])
            except (ValueError, json.JSONDecodeError) as exc:
                self._meta = {"status": "missing", "provider": "local_basis_js", "error": repr(exc)}
                self.log(f"[basis] 解析失败: {exc!r}")
                return self._rows, self._meta

            rows = payload.get("spot") if isinstance(payload, dict) else None
            self._rows = rows if isinstance(rows, dict) else {}
            self._meta = {
                "status": "ok" if self._rows else "empty",
                "provider": "local_basis_js",
                "asof": payload.get("asof") if isinstance(payload, dict) else None,
                "src": payload.get("src") if isinstance(payload, dict) else None,
            }
            return self._rows, self._meta


# ================================================================
# 5. SQLite 快照缓存（兜底）
# ================================================================
class SnapshotCache:
    """按 (symbol, asof) 保存最近一次有效快照，供采集失败时回读。"""

    _HEALTH_RANK = {"fresh": 0, "delayed": 1, "degraded": 2}

    def __init__(self, path: str = CACHE_DB, log=print):
        self.path = path
        self.log = log
        self._lock = threading.Lock()

    def _connect(self) -> sqlite3.Connection:
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        conn = sqlite3.connect(self.path, timeout=20)
        conn.execute("PRAGMA busy_timeout=20000")
        return conn

    def init(self) -> None:
        try:
            with self._lock:
                conn = self._connect()
                try:
                    with conn:
                        conn.execute("PRAGMA journal_mode=WAL")
                        conn.execute(
                            """
                            CREATE TABLE IF NOT EXISTS ts_snapshots (
                                symbol       TEXT NOT NULL,
                                asof         TEXT NOT NULL,
                                generated_at TEXT NOT NULL,
                                health       TEXT NOT NULL,
                                payload      TEXT NOT NULL,
                                PRIMARY KEY (symbol, asof)
                            )
                            """
                        )
                        conn.execute(
                            "CREATE INDEX IF NOT EXISTS idx_ts_snap_symbol_asof "
                            "ON ts_snapshots(symbol, asof DESC)"
                        )
                finally:
                    conn.close()
        except sqlite3.Error as exc:
            self.log(f"[cache] 初始化失败（不影响采集）: {exc!r}")

    def save(self, snapshot: dict, force: bool = False) -> None:
        symbol = str(snapshot.get("symbol") or "").upper()
        asof = str(snapshot.get("asof") or "")
        health = str((snapshot.get("health") or {}).get("status") or "degraded")
        if not symbol or not asof:
            return
        payload = json.dumps(snapshot, ensure_ascii=False, separators=(",", ":"))
        try:
            with self._lock:
                conn = self._connect()
                try:
                    with conn:
                        row = conn.execute(
                            "SELECT health FROM ts_snapshots WHERE symbol=? AND asof=?",
                            (symbol, asof),
                        ).fetchone()
                        if row and not force:
                            old_rank = self._HEALTH_RANK.get(str(row[0]), 9)
                            new_rank = self._HEALTH_RANK.get(health, 9)
                            if new_rank > old_rank:
                                # 不用更差的降级快照覆盖同日的健康快照
                                return
                        conn.execute(
                            """
                            INSERT INTO ts_snapshots(symbol, asof, generated_at, health, payload)
                            VALUES(?,?,?,?,?)
                            ON CONFLICT(symbol, asof) DO UPDATE SET
                                generated_at=excluded.generated_at,
                                health=excluded.health,
                                payload=excluded.payload
                            """,
                            (symbol, asof, str(snapshot.get("generated_at") or ""), health, payload),
                        )
                finally:
                    conn.close()
        except (sqlite3.Error, TypeError, ValueError) as exc:
            self.log(f"[cache] 写入失败 {symbol}@{asof}（不影响采集）: {exc!r}")

    def load_latest(self, symbol: str) -> Optional[dict]:
        if not os.path.exists(self.path):
            return None
        conn = None
        try:
            conn = self._connect()
            row = conn.execute(
                "SELECT payload FROM ts_snapshots WHERE symbol=? ORDER BY asof DESC LIMIT 1",
                (symbol.upper(),),
            ).fetchone()
            if not row:
                return None
            data = json.loads(row[0])
            return data if isinstance(data, dict) else None
        except (sqlite3.Error, json.JSONDecodeError) as exc:
            self.log(f"[cache] 读取失败 {symbol}: {exc!r}")
            return None
        finally:
            if conn is not None:
                conn.close()

    def load_on(self, symbol: str, asof: str) -> Optional[dict]:
        if not os.path.exists(self.path):
            return None
        conn = None
        try:
            conn = self._connect()
            row = conn.execute(
                "SELECT payload FROM ts_snapshots WHERE symbol=? AND asof=?",
                (symbol.upper(), asof),
            ).fetchone()
            return json.loads(row[0]) if row else None
        except (sqlite3.Error, json.JSONDecodeError) as exc:
            self.log(f"[cache] 读取失败 {symbol}@{asof}: {exc!r}")
            return None
        finally:
            if conn is not None:
                conn.close()


# ================================================================
# 6. 快照构建
# ================================================================
def _parse_iso_date(value: Optional[str]) -> Optional[date]:
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _resolve_expiry(meta: Dict[str, Any], asof_d: Optional[date]) -> Tuple[Optional[str], Optional[int]]:
    """期货到期日解析：优先官方 expiryDate；否则用历史快照 dte 反推并滚动到 asof。"""
    expiry_iso = meta.get("expiry_date")
    expiry_d = _parse_iso_date(expiry_iso)
    if expiry_d is None and meta.get("file_dte") is not None and meta.get("file_day"):
        base_d = _parse_iso_date(compact_to_iso(str(meta["file_day"])))
        if base_d:
            expiry_d = base_d + timedelta(days=int(meta["file_dte"]))
            expiry_iso = expiry_d.isoformat()
    if expiry_d is None or asof_d is None:
        return None, None
    return expiry_iso, (expiry_d - asof_d).days


def _limit_ratio(symbol: str) -> float:
    return PRICE_LIMIT_OVERRIDES.get(symbol.upper(), DEFAULT_PRICE_LIMIT_RATIO)


def _quote_session(quote_clock: Optional[str]) -> str:
    if quote_clock:
        try:
            hh, mm = int(str(quote_clock)[:2]), int(str(quote_clock)[3:5])
            hm = hh * 60 + mm
            if hm >= 20 * 60 + 50 or hm <= 2 * 60 + 30:
                return "night"
        except (TypeError, ValueError):
            pass
    return "day"


def _build_contract_record(
    *,
    symbol: str,
    code: str,
    yymm: str,
    price: Any,
    settle: Any,
    prev_settle: Any,
    oi: Any,
    volume: Any,
    oi_chg: Any,
    futures_meta: Dict[str, Dict[str, Any]],
    asof_d: date,
    price_source: str,
    quote_date: Optional[str],
    quote_clock: Optional[str],
    trading_day: Optional[str],
    session: str,
    allow_missing_price: bool = False,
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """统一构造合约记录 + 价格合理性/流动性校验（新浪与官方源共用）。"""
    flags: List[str] = []
    raw_price = price
    px = safe_float(price)
    prev_px = safe_float(prev_settle)
    settle_px = safe_float(settle)
    oi_i = max(0, safe_int(oi))
    volume_i = max(0, safe_int(volume))

    rejection_reason = None
    if px is None or px <= 0:
        px = None
        if allow_missing_price:
            flags.append("price_missing")
        else:
            flags.append("price_invalid")
            rejection_reason = "price_invalid(0/NaN/空值)"
    elif prev_px is not None and prev_px > 0:
        ratio = abs(px / prev_px - 1.0)
        limit = _limit_ratio(symbol)
        if ratio > limit:
            flags.append(f"price_limit_breach:{ratio:.2%}>{limit:.0%}")
            rejection_reason = f"price_limit_breach({ratio:.2%}>{limit:.0%})"
            px = None

    if oi_i < OI_LIQUID_FLOOR:
        flags.append(f"oi_below_{OI_LIQUID_FLOOR}")
    if volume_i == 0:
        flags.append("volume_zero")
    is_liquid = bool(px is not None and oi_i >= OI_LIQUID_FLOOR and volume_i > 0)

    meta = futures_meta.get(code) or {}
    expiry_iso, dte = _resolve_expiry(meta, asof_d)
    if dte is None:
        flags.append("dte_missing")
    elif dte < 0:
        return None, {
            "code": code,
            "reason": "expired",
            "raw_price": raw_price,
            "prev_settle": prev_px,
        }

    chg_pct = None
    if px is not None and prev_px and prev_px > 0:
        chg_pct = round((px / prev_px - 1.0) * 100.0, 4)

    contract = {
        "code": code,
        "expiry": yymm,
        "expiry_date": expiry_iso,
        "price": round(px, 3) if px is not None else None,
        "settle": round(settle_px, 3) if settle_px is not None else None,
        "prev_settle": round(prev_px, 3) if prev_px is not None else None,
        "oi": oi_i,
        "volume": volume_i,
        "days_to_expiry": dte,
        "is_liquid": is_liquid,
        "chg_pct": chg_pct,
        "oi_chg": safe_int(oi_chg) if oi_chg is not None else None,
        "quote_date": quote_date,
        "quote_clock": quote_clock,
        "trading_day": trading_day,
        "session": session,
        "price_source": price_source,
        "settle_source": price_source if settle_px is not None else "missing",
        "quality_flags": flags,
    }
    rejected = None
    if rejection_reason:
        rejected = {
            "code": code,
            "reason": rejection_reason,
            "raw_price": raw_price,
            "prev_settle": prev_px,
        }
    return contract, rejected


def _contract_from_quote(
    symbol: str,
    yymm: str,
    quote: Dict[str, Any],
    futures_meta: Dict[str, Dict[str, Any]],
    asof_d: date,
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """把单条新浪报价转换为统一合约结构；(contract, rejected)。"""
    code = f"{symbol.upper()}{yymm}"
    quote_date = quote.get("quote_date")
    quote_clock = quote.get("quote_clock")
    return _build_contract_record(
        symbol=symbol,
        code=code,
        yymm=yymm,
        price=quote.get("price"),
        settle=quote.get("settle"),
        prev_settle=quote.get("prev_settle"),
        oi=quote.get("oi"),
        volume=quote.get("volume"),
        oi_chg=None,  # 新浪不提供官方 OI 变动，不在此处伪造
        futures_meta=futures_meta,
        asof_d=asof_d,
        price_source="sina_nf",
        quote_date=quote_date,
        quote_clock=quote_clock,
        trading_day=quote_trading_day(quote_date, quote_clock),
        session=_quote_session(quote_clock),
    )


def _contract_from_official(
    symbol: str,
    quote: Dict[str, Any],
    futures_meta: Dict[str, Dict[str, Any]],
    asof_d: date,
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """把大商所官方行情转换为统一合约结构。"""
    code = str(quote.get("code") or "").upper()
    yymm = re.sub(r"\D", "", code)[-4:]
    return _build_contract_record(
        symbol=symbol,
        code=code,
        yymm=yymm,
        price=quote.get("price"),
        settle=quote.get("settle"),
        prev_settle=quote.get("prev_settle"),
        oi=quote.get("oi"),
        volume=quote.get("volume"),
        oi_chg=quote.get("oi_chg"),
        futures_meta=futures_meta,
        asof_d=asof_d,
        price_source=str(quote.get("source") or "dce_api"),
        quote_date=asof_d.isoformat(),
        quote_clock=None,
        trading_day=asof_d.isoformat(),
        session=str(quote.get("session") or "night"),
        allow_missing_price=True,
    )


def _make_spread(near: Dict[str, Any], far: Dict[str, Any], scope: str) -> Optional[Dict[str, Any]]:
    near_px, far_px = near.get("price"), far.get("price")
    near_dte, far_dte = near.get("days_to_expiry"), far.get("days_to_expiry")
    if not near_px or not far_px or near_dte is None or far_dte is None:
        return None
    gap = int(far_dte - near_dte)
    if gap <= 0:
        return None
    spread = round(float(near_px) - float(far_px), 3)
    spread_pct = round(spread / float(near_px) * 100.0, 4)
    roll = round(spread / float(far_px) * 365.0 / gap * 100.0, 3)
    if spread > 0:
        structure = "back"
    elif spread < 0:
        structure = "contango"
    else:
        structure = "flat"
    return {
        "near": near["code"],
        "far": far["code"],
        "near_price": near_px,
        "far_price": far_px,
        "spread": spread,
        "spread_pct": spread_pct,
        "days_gap": gap,
        "annualized_roll_yield": roll,
        "structure": structure,
        "scope": scope,
        "near_liquid": bool(near.get("is_liquid")),
        "far_liquid": bool(far.get("is_liquid")),
        "is_liquid": bool(near.get("is_liquid") and far.get("is_liquid")),
    }


def _compute_spreads(
    contracts: List[Dict[str, Any]], main: Optional[Dict[str, Any]]
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], int]:
    """按挂牌日历计算相邻月差（不跳过流动性低的月份）。

    返回 (spreads, adjacent_spreads, 含非流动合约的相邻月差数量)。
    流动性只作为标记，是否过滤由前端决定，避免把跨两月的价差错标成相邻月差。
    """
    valid = [
        c for c in contracts
        if c.get("price") is not None and c.get("days_to_expiry") is not None
    ]
    if len(valid) < 2:
        return [], [], 0
    valid.sort(key=lambda c: (c["days_to_expiry"], c["code"]))
    adjacent: List[Dict[str, Any]] = []
    for near, far in zip(valid, valid[1:]):
        s = _make_spread(near, far, "adjacent")
        if s:
            adjacent.append(s)
    spreads = list(adjacent)
    # 近月 -> 主力：近月取最近的可交易（优先流动）合约
    liquid_valid = [c for c in valid if c.get("is_liquid")]
    near = (liquid_valid or valid)[0]
    if main and main["code"] != near["code"] and main.get("price") is not None:
        s = _make_spread(near, main, "near_main")
        if s and not any(x["near"] == s["near"] and x["far"] == s["far"] for x in spreads):
            spreads.append(s)
    illiquid_count = sum(1 for s in adjacent if not s["is_liquid"])
    return spreads, adjacent, illiquid_count


def _select_main_contract(contracts: List[Dict[str, Any]], prefer_liquid: bool = True) -> Optional[Dict[str, Any]]:
    if not contracts:
        return None
    if prefer_liquid:
        liquid = [c for c in contracts if c.get("is_liquid") and c.get("price") is not None]
        if liquid:
            return max(liquid, key=lambda c: (c.get("oi", 0), -int(c.get("days_to_expiry") or 10 ** 6)))
    with_oi = [c for c in contracts if c.get("price") is not None and c.get("oi", 0) > 0]
    if with_oi:
        return max(with_oi, key=lambda c: (c.get("oi", 0), -int(c.get("days_to_expiry") or 10 ** 6)))
    valid = [c for c in contracts if c.get("price") is not None]
    if not valid:
        return None
    return min(valid, key=lambda c: (c.get("days_to_expiry") is None, c.get("days_to_expiry") or 10 ** 6))


def _fetch_dce_official(
    dce_client: Optional[DceApiClient],
    symbol: str,
    requested_asof: Optional[str],
    session: str,
    log=print,
) -> Optional[Dict[str, Any]]:
    """抓取大商所官方行情（夜盘优先/收盘后日行情优先）。

    返回 {session, trade_date, quotes, errors, fetched_at}；不可用返回 None。
    日盘时段（08:50-15:30）官方日行情尚未发布，直接让新浪实时源负责。
    """
    if dce_client is None:
        return None
    try:
        max_td = dce_client.get_max_trade_date()
    except Exception as exc:  # noqa: BLE001
        log(f"[dce] {symbol} 获取 maxTradeDate 失败: {exc!r}")
        return {
            "session": None, "trade_date": None, "quotes": {},
            "errors": [f"maxTradeDate:{type(exc).__name__}:{exc}"],
            "error": f"{type(exc).__name__}: {exc}", "fetched_at": iso_now(),
        }
    if not max_td:
        return None

    trade_date = requested_asof.replace("-", "") if requested_asof else max_td
    if requested_asof and trade_date != max_td:
        # 指定历史日期：只取该日日行情
        try:
            rows = dce_client.get_day_quotes(symbol.lower(), trade_date)
        except Exception as exc:  # noqa: BLE001
            log(f"[dce] {symbol} 历史日行情失败 {trade_date}: {exc!r}")
            return {
                "session": None, "trade_date": compact_to_iso(trade_date), "quotes": {},
                "errors": [f"day:{type(exc).__name__}:{exc}"],
                "error": f"{type(exc).__name__}: {exc}", "fetched_at": iso_now(),
            }
        valid = {k: v for k, v in rows.items() if v.get("price") and v["price"] > 0}
        if len(valid) >= 2:
            return {
                "session": "eod", "trade_date": compact_to_iso(trade_date),
                "quotes": valid, "errors": [], "fetched_at": iso_now(),
            }
        return None

    if session == "day":
        # 日盘用新浪实时行情；官方日行情要收盘后才发布
        return None

    # 收盘后只认当日 EOD，避免用前一晚夜盘数据冒充收盘数据；
    # 夜盘/盘前先夜盘、再当日 EOD（EOD 已发布时优先可用），最后回退上一交易日。
    order = ["night", "eod"] if session in ("night", "preopen") else ["eod"]
    errors: List[str] = []
    for mode in order:
        try:
            rows = (
                dce_client.get_night_quotes(symbol.lower(), trade_date)
                if mode == "night"
                else dce_client.get_day_quotes(symbol.lower(), trade_date)
            )
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{mode}:{type(exc).__name__}:{exc}")
            continue
        valid = {k: v for k, v in rows.items() if v.get("price") and v["price"] > 0}
        if len(valid) >= 2:
            return {
                "session": mode,
                "trade_date": compact_to_iso(trade_date),
                "quotes": valid,
                "errors": errors,
                "fetched_at": iso_now(),
            }
        errors.append(f"{mode}:valid={len(valid)}")

    # 夜盘未发布（或品种无夜盘）时，回退上一交易日官方日行情（JD/LH/LG 等）。
    # 收盘后（eod）不回退上一日：新浪已有当日收盘，避免把昨日官方数据当今日。
    if session in ("night", "preopen"):
        try:
            cur_d = _parse_iso_date(compact_to_iso(trade_date))
            prev_d = _prev_trading_day(cur_d) if cur_d else None
            prev_compact = prev_d.strftime("%Y%m%d") if prev_d else None
            if prev_compact and prev_compact != trade_date:
                rows = dce_client.get_day_quotes(symbol.lower(), prev_compact)
                valid = {k: v for k, v in rows.items() if v.get("price") and v["price"] > 0}
                if len(valid) >= 2:
                    return {
                        "session": "eod",
                        "trade_date": compact_to_iso(prev_compact),
                        "quotes": valid,
                        "errors": errors,
                        "fetched_at": iso_now(),
                        "is_previous_day": True,
                    }
                errors.append(f"prev_eod:valid={len(valid)}")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"prev_eod:{type(exc).__name__}:{exc}")

    return {
        "session": None, "trade_date": compact_to_iso(trade_date),
        "quotes": {}, "errors": errors, "fetched_at": iso_now(),
    }


def _structure_from_adjacent(adjacent: List[Dict[str, Any]], illiquid_spreads: int) -> Dict[str, Any]:
    if not adjacent:
        return {
            "shape": "unknown",
            "adjacent_count": 0,
            "avg_spread_pct": None,
            "signal": "有效合约不足，无法判定期限结构",
        }
    pcts = [s["spread_pct"] for s in adjacent if s.get("spread_pct") is not None]
    avg_pct = round(sum(pcts) / len(pcts), 4) if pcts else None
    if all(s["spread"] > 0 for s in adjacent):
        shape = "back"
        signal = "近月升水（Back），现货偏紧或去库"
    elif all(s["spread"] < 0 for s in adjacent):
        shape = "contango"
        signal = "远月升水（Contango），供应宽松或累库"
    else:
        shape = "mixed"
        signal = "月差方向不一致，结构扭曲"
    if illiquid_spreads:
        signal += f"（含 {illiquid_spreads} 段非流动合约月差，前端可过滤）"
    return {
        "shape": shape,
        "adjacent_count": len(adjacent),
        "avg_spread_pct": avg_pct,
        "signal": signal,
    }


def _compose_health(
    *,
    contracts: List[Dict[str, Any]],
    spreads: List[Dict[str, Any]],
    illiquid_spreads: int,
    rejected: List[Dict[str, Any]],
    stale_contracts: int,
    quote_date: Optional[str],
    source_quote_date: Optional[str],
    asof_iso: str,
    source_mode: str,
    session: str,
    exchange: str,
    sina_error: Optional[str],
    official: Optional[Dict[str, Any]],
    official_error: Optional[str],
    official_configured: bool,
    futures_day: Optional[str],
    surface_day: Optional[str],
    spot_meta: Dict[str, Any],
    spot_stale_days: Optional[int],
    cache_fallback_reason: Optional[str] = None,
) -> Dict[str, Any]:
    statuses: List[str] = []
    reasons: List[str] = []
    rank = {"fresh": 0, "delayed": 1, "degraded": 2}
    official = official or {}

    contract_source_status = "ok"
    if cache_fallback_reason:
        statuses.append("degraded")
        reasons.append(f"cache_fallback:{cache_fallback_reason}")
        contract_source_status = "cache"
    elif source_mode == "surface_forward":
        statuses.append("degraded")
        reasons.append("contracts_source=surface_forward（新浪不可用，已降级到曲面 forward）")
        contract_source_status = "fallback"
    elif source_mode.startswith("dce_api"):
        contract_source_status = "ok"
    elif source_mode == "sina_nf":
        if sina_error:
            statuses.append("delayed")
            reasons.append("sina_partial_failure")
        contract_source_status = "ok"
    else:
        statuses.append("degraded")
        reasons.append(f"unknown_source_mode:{source_mode}")
        contract_source_status = "error"

    # 大商所官方源状态（仅 DCE 品种相关）
    off_err = official_error or official.get("error")
    official_status = "not_applicable"
    if exchange == "DCE":
        official_status = "disabled"
        if source_mode.startswith("dce_api"):
            official_status = "ok"
        elif off_err:
            official_status = "error"
            statuses.append("delayed")
            reasons.append("dce_official_error")
        elif official.get("errors") and official.get("session") is None:
            official_status = "empty"
            statuses.append("delayed")
            reasons.append("dce_official_empty")
        elif official_configured and session == "day":
            official_status = "skipped_day_session"
        if source_mode.startswith("dce_api") and official.get("is_previous_day"):
            statuses.append("delayed")
            reasons.append("dce_official_previous_day")

    if stale_contracts > 0:
        statuses.append("delayed")
        reasons.append(f"stale_quote_contracts={stale_contracts}")

    src_d = _parse_iso_date(source_quote_date)
    asof_d = _parse_iso_date(asof_iso)
    if src_d and asof_d and (asof_d - src_d).days > 0:
        statuses.append("delayed")
        reasons.append(f"source_trading_day_lag={(asof_d - src_d).days}d")

    liquid_count = sum(1 for c in contracts if c.get("is_liquid"))
    if len(contracts) < 2:
        statuses.append("degraded")
        reasons.append("contracts<2")
    elif liquid_count < 2:
        statuses.append("delayed")
        reasons.append(f"liquid_contracts={liquid_count}")
    if illiquid_spreads:
        statuses.append("delayed")
        reasons.append(f"spreads_include_illiquid={illiquid_spreads}")
    if contracts and rejected:
        ratio = len(rejected) / max(1, len(contracts) + len(rejected))
        if ratio >= 0.5:
            statuses.append("degraded")
            reasons.append(f"price_rejected_ratio={ratio:.0%}")

    dte_missing = sum(1 for c in contracts if c.get("days_to_expiry") is None)
    if dte_missing:
        statuses.append("delayed")
        reasons.append(f"dte_missing={dte_missing}")

    spot_status = "ok"
    if spot_meta.get("status") != "ok":
        spot_status = "missing"
        statuses.append("delayed")
        reasons.append("spot_source_missing")
    elif spot_stale_days is None:
        spot_status = "stale"
        statuses.append("delayed")
        reasons.append("spot_asof_unknown")
    elif spot_stale_days > 0:
        spot_status = "stale"
        statuses.append("delayed")
        reasons.append(f"spot_stale={spot_stale_days}d")

    overall = "fresh"
    for s in statuses:
        if rank.get(s, 2) > rank.get(overall, 0):
            overall = s

    return {
        "status": overall,
        "stale": bool(cache_fallback_reason),
        "reasons": list(dict.fromkeys(reasons)),
        "sources": {
            "contracts": {
                "provider": source_mode,
                "status": contract_source_status,
                "quote_date": source_quote_date,
                "calendar_quote_date": quote_date,
                "session": session,
                "error": sina_error,
                "fallback": source_mode == "surface_forward" or bool(cache_fallback_reason),
            },
            "official": {
                "provider": "dce_api",
                "status": official_status,
                "session": official.get("session"),
                "trade_date": official.get("trade_date"),
                "fetched_at": official.get("fetched_at"),
                "error": off_err or (";".join(official.get("errors") or []) or None),
            },
            "expiry": {
                "provider": "snapshots_js",
                "status": "ok" if futures_day else "missing",
                "file_day": futures_day,
                "surface_fallback_day": surface_day if source_mode == "surface_forward" else None,
            },
            "spot": {
                "provider": "local_basis_js",
                "status": spot_status,
                "asof": spot_meta.get("asof"),
            },
        },
        "validation": {
            "contracts_total": len(contracts),
            "liquid_contracts": liquid_count,
            "spreads": len(spreads),
            "rejected": len(rejected),
            "stale_contracts": stale_contracts,
            "price_invalid": sum(
                1 for c in contracts if "price_invalid" in (c.get("quality_flags") or [])
            ),
            "low_oi": sum(
                1 for c in contracts if f"oi_below_{OI_LIQUID_FLOOR}" in (c.get("quality_flags") or [])
            ),
            "zero_volume": sum(
                1 for c in contracts if "volume_zero" in (c.get("quality_flags") or [])
            ),
        },
    }


def _collect_snapshot(
    symbol: str,
    *,
    asof: Optional[str],
    with_spot: bool,
    client: SinaFuturesClient,
    surface: SurfaceProvider,
    ts_history: TsHistoryProvider,
    basis_provider: LocalBasisProvider,
    dce_client: Optional[DceApiClient] = None,
    log=print,
) -> dict:
    symbol = symbol.upper().strip()
    exchange = EXCHANGE_MAP.get(symbol, "UNKNOWN")
    requested_asof_iso = compact_to_iso(asof) if asof else None
    session = current_session()

    sina_error: Optional[str] = None
    fetch_result: Optional[Dict[str, Any]] = None
    try:
        fetch_result = client.fetch(symbol, generate_candidate_yymms(14), exchange)
    except Exception as exc:  # 采集失败进入降级链路，不在这里吞掉原因
        sina_error = f"{type(exc).__name__}: {exc}"
        log(f"[collect] {symbol} 新浪行情失败，尝试官方/曲面降级: {sina_error}")

    quotes = (fetch_result or {}).get("quotes") or {}
    quote_date = (fetch_result or {}).get("quote_date")
    quote_time = (fetch_result or {}).get("quote_time")

    # 按行情时钟计算每份合约归属的交易日，夜盘归属下一交易日（关键口径）
    sina_trading_days: List[str] = []
    for q in quotes.values():
        td = quote_trading_day(q.get("quote_date"), q.get("quote_clock"))
        if td:
            sina_trading_days.append(td)
    sina_asof = max(sina_trading_days) if sina_trading_days else None

    # 大商所官方行情：DCE 品种优先，日盘时段让位给新浪实时
    official: Optional[Dict[str, Any]] = None
    official_error: Optional[str] = None
    official_configured = dce_client is not None
    if exchange == "DCE" and dce_client is not None:
        try:
            official = _fetch_dce_official(
                dce_client, symbol, requested_asof_iso, session, log
            )
        except Exception as exc:  # noqa: BLE001
            official_error = f"{type(exc).__name__}: {exc}"
            log(f"[dce] {symbol} 官方行情失败，回退新浪: {official_error}")
    official_quotes = (official or {}).get("quotes") or {}
    official_session = (official or {}).get("session")
    official_date = (official or {}).get("trade_date")

    asof_iso = requested_asof_iso or official_date or sina_asof
    if not asof_iso:
        # 主源失败时用最近曲面归档日期，避免用本机日期伪造交易日
        days = surface.days(symbol)
        asof_iso = compact_to_iso(days[-1]) if days else today_iso()
    asof_d = _parse_iso_date(asof_iso)
    if asof_d is None:
        raise DataSourceError(f"非法 asof: {asof_iso!r}")
    asof_iso = asof_d.isoformat()

    futures_meta, futures_day = ts_history.contract_meta(symbol, asof_iso)
    contracts: List[Dict[str, Any]] = []
    rejected: List[Dict[str, Any]] = []
    source_mode = "sina_nf"
    surface_day: Optional[str] = None
    fallback_skipped = 0

    if official_quotes:
        # 官方源：价格/结算/持仓/成交量/OI 变动均以交易所为准
        source_mode = f"dce_api_{official_session or 'night'}"
        quote_date = asof_iso
        quote_time = None
        for code, quote in sorted(official_quotes.items()):
            contract, bad = _contract_from_official(symbol, quote, futures_meta, asof_d)
            if contract:
                contracts.append(contract)
            if bad:
                rejected.append(bad)
    elif quotes:
        source_mode = "sina_nf"
        for yymm, quote in sorted(quotes.items()):
            contract, bad = _contract_from_quote(symbol, yymm, quote, futures_meta, asof_d)
            if contract:
                contracts.append(contract)
            if bad:
                rejected.append(bad)
    else:
        # 主源失败：降级到曲面 forward（无 OI/成交量，全部非流动）
        source_mode = "surface_forward"
        contracts, surface_day, fallback_skipped = surface.build_fallback_contracts(
            symbol, asof_iso, futures_meta
        )
        quote_date = compact_to_iso(surface_day) if surface_day else None
        quote_time = None
        if not contracts:
            raise DataSourceError(
                f"{symbol} 新浪/官方行情均失败且曲面无可用 forward（sina_error={sina_error}）"
            )

    source_quote_date = asof_iso if official_quotes else sina_asof
    stale_contracts = sum(
        1 for c in contracts
        if c.get("trading_day") and str(c["trading_day"]) < asof_iso
    )
    if official_session:
        data_session = str(official_session)
    elif contracts:
        data_session = _mode([str(c.get("session") or "") for c in contracts]) or session
    else:
        data_session = "eod" if source_mode == "surface_forward" else session

    contracts.sort(key=lambda c: (c["days_to_expiry"] is None, c["days_to_expiry"] or 10 ** 6, c["code"]))
    if not contracts:
        raise DataSourceError(f"{symbol} 无任何通过校验的合约")

    main = _select_main_contract(contracts, prefer_liquid=True)
    main_selection = "max_oi_liquid"
    if main is None:
        main = _select_main_contract(contracts, prefer_liquid=False)
        main_selection = "max_oi_fallback" if main and main.get("oi") else "nearest_forward_fallback"
    if main is None:
        raise DataSourceError(f"{symbol} 无法确定主力合约")

    spreads, adjacent, illiquid_spreads = _compute_spreads(contracts, main)
    structure = _structure_from_adjacent(adjacent, illiquid_spreads)

    # 近月 -> 主力 年化展期；若主力即近月则取首段相邻月差
    near_main = next(
        (s for s in spreads if s.get("scope") == "near_main" and s["far"] == main["code"]),
        None,
    )
    roll = near_main or (adjacent[0] if adjacent else None)
    annualized_roll_yield = None
    if roll:
        annualized_roll_yield = {
            "value": roll["annualized_roll_yield"],
            "near": roll["near"],
            "far": roll["far"],
            "days_gap": roll["days_gap"],
        }

    # 现货与基差
    spot_price = None
    spot_asof = None
    spot_meta: Dict[str, Any] = {"status": "disabled" if not with_spot else "missing"}
    spot_stale_days = None
    if with_spot:
        rows, basis_meta = basis_provider.load()
        spot_meta = dict(basis_meta)
        row = rows.get(symbol) if isinstance(rows, dict) else None
        if isinstance(row, dict):
            spot_price = safe_float(row.get("spot"))
            if spot_price is not None and spot_price <= 0:
                spot_price = None
        spot_asof = basis_meta.get("asof")
        spot_asof_d = _parse_iso_date(spot_asof)
        if spot_asof_d and asof_d:
            spot_stale_days = max(0, (asof_d - spot_asof_d).days)
        if spot_price is None:
            spot_meta["status"] = "missing"

    main_price = main.get("price")
    basis = None
    if spot_price is not None and main_price is not None:
        basis_value = round(spot_price - main_price, 3)
        basis = {
            "value": basis_value,
            "rate": round(basis_value / spot_price, 6) if spot_price else None,
            "spot": round(spot_price, 3),
            "main_code": main["code"],
            "main_price": main_price,
            "asof": spot_asof,
            "source": spot_meta.get("provider") or "local_basis_js",
            "stale": bool(spot_stale_days is None or spot_stale_days > 0),
        }

    data_age_seconds = None
    if quote_time:
        try:
            qt = datetime.fromisoformat(quote_time).replace(tzinfo=TZ_CN)
            data_age_seconds = max(0, int((now_cn() - qt).total_seconds()))
        except ValueError:
            data_age_seconds = None

    health = _compose_health(
        contracts=contracts,
        spreads=spreads,
        illiquid_spreads=illiquid_spreads,
        rejected=rejected,
        stale_contracts=stale_contracts,
        quote_date=quote_date,
        source_quote_date=source_quote_date,
        asof_iso=asof_iso,
        source_mode=source_mode,
        session=data_session,
        exchange=exchange,
        sina_error=sina_error,
        official=official,
        official_error=official_error,
        official_configured=official_configured,
        futures_day=futures_day,
        surface_day=surface_day,
        spot_meta=spot_meta,
        spot_stale_days=spot_stale_days,
    )

    quality_flags: List[str] = []
    if illiquid_spreads:
        quality_flags.append(f"spreads_include_illiquid={illiquid_spreads}")
    if stale_contracts:
        quality_flags.append(f"stale_quote_contracts={stale_contracts}")
    if source_mode == "surface_forward":
        quality_flags.append("contracts_source_fallback")
    if not with_spot:
        quality_flags.append("spot_disabled")
    if fallback_skipped:
        quality_flags.append(f"fallback_dte_skipped={fallback_skipped}")

    snapshot = {
        "schema_version": SCHEMA_VERSION,
        "symbol": symbol,
        "exchange": exchange,
        "asof": asof_iso,
        "session": data_session,
        "generated_at": iso_now(),
        "quote_date": quote_date,
        "source_quote_date": source_quote_date,
        "quote_time": quote_time,
        "data_age_seconds": data_age_seconds,
        "stale": False,
        "health": health,
        "spot": {
            "price": round(spot_price, 3) if spot_price is not None else None,
            "source": spot_meta.get("provider") or "local_basis_js",
            "asof": spot_asof,
            "stale": bool(spot_stale_days is None or spot_stale_days > 0),
            "stale_days": spot_stale_days,
        },
        "main_contract": {
            "code": main["code"],
            "price": main.get("price"),
            "settle": main.get("settle"),
            "oi": main.get("oi"),
            "volume": main.get("volume"),
            "days_to_expiry": main.get("days_to_expiry"),
            "is_liquid": main.get("is_liquid"),
            "selection": main_selection,
        },
        "contracts": contracts,
        "spreads": spreads,
        "basis": basis,
        "annualized_roll_yield": annualized_roll_yield,
        "structure": structure,
        "quality": {
            "convention": {
                "spread": "near - far（>0=Back，<0=Contango）",
                "basis": "spot - main",
                "annualized_roll_yield": "spread / far * 365 / days_gap * 100 (%)",
            },
            "liquidity_rule": {
                "oi_floor": OI_LIQUID_FLOOR,
                "volume_zero_illiquid": True,
            },
            "price_limit_rule": {
                "mode": "heuristic",
                "default_ratio": DEFAULT_PRICE_LIMIT_RATIO,
                "overrides": PRICE_LIMIT_OVERRIDES,
                "note": "上游未提供权威涨跌停价，采用相对昨结的启发式阈值过滤异常值",
            },
            "spread_input": "all_valid_price_contracts",
            "session": data_session,
            "official_source": "dce_api" if source_mode.startswith("dce_api") else None,
            "oi_chg_source": "dce_api" if source_mode.startswith("dce_api") else None,
            "contracts_total": len(contracts),
            "liquid_contracts": sum(1 for c in contracts if c.get("is_liquid")),
            "rejected": rejected,
            "flags": quality_flags,
        },
    }
    validate_snapshot(snapshot)
    return snapshot


def build_snapshot(
    symbol: str,
    *,
    asof: Optional[str] = None,
    with_spot: bool = True,
    use_cache_on_error: bool = True,
    save: bool = True,
    cache: Optional[SnapshotCache] = None,
    client: Optional[SinaFuturesClient] = None,
    surface: Optional[SurfaceProvider] = None,
    ts_history: Optional[TsHistoryProvider] = None,
    basis_provider: Optional[LocalBasisProvider] = None,
    dce_client: Optional[DceApiClient] = None,
    use_official: bool = True,
    log=print,
) -> dict:
    """采集 + 校验 + 缓存 + 兜底。失败时回读最近一次有效快照并标记 stale。"""
    symbol = symbol.upper().strip()
    cache = cache or SnapshotCache(log=log)
    if save:
        cache.init()
    client = client or SinaFuturesClient(log=log)
    surface = surface or SurfaceProvider(log=log)
    ts_history = ts_history or TsHistoryProvider(log=log)
    basis_provider = basis_provider or LocalBasisProvider(log=log)
    if use_official and dce_client is None:
        dce_client = get_default_client(log=log)

    try:
        snapshot = _collect_snapshot(
            symbol,
            asof=asof,
            with_spot=with_spot,
            client=client,
            surface=surface,
            ts_history=ts_history,
            basis_provider=basis_provider,
            dce_client=dce_client,
            log=log,
        )
    except Exception as exc:
        if not use_cache_on_error:
            raise
        cached = cache.load_latest(symbol)
        if not cached:
            raise DataSourceError(f"{symbol} 采集失败且无历史缓存可用: {exc}") from exc
        log(f"[collect] {symbol} 采集失败，回读缓存快照 {cached.get('asof')}: {exc}")
        return _mark_cache_fallback(cached, str(exc))

    if save:
        cache.save(snapshot)
    return snapshot


def _mark_cache_fallback(cached: dict, reason: str) -> dict:
    snapshot = json.loads(json.dumps(cached, ensure_ascii=False))  # 深拷贝，避免污染缓存对象
    snapshot["stale"] = True
    snapshot["served_at"] = iso_now()
    health = snapshot.setdefault("health", {})
    health["status"] = "degraded"
    health["stale"] = True
    reasons = list(health.get("reasons") or [])
    reasons.append(f"cache_fallback:{reason}")
    health["reasons"] = list(dict.fromkeys(reasons))
    sources = health.setdefault("sources", {})
    contracts_src = sources.setdefault("contracts", {})
    contracts_src["status"] = "cache"
    contracts_src["fallback"] = True
    contracts_src["fallback_from_cache"] = True
    contracts_src["error"] = reason
    # 缓存快照的 asof/generated_at 保持原值，不伪装成新数据
    return snapshot


# ================================================================
# 7. Schema 校验（口径一致性硬校验）
# ================================================================
_REQUIRED_TOP = (
    "schema_version", "symbol", "exchange", "asof", "session", "generated_at", "stale",
    "source_quote_date", "health", "spot", "main_contract", "contracts", "spreads", "basis",
    "annualized_roll_yield", "structure", "quality",
)
_REQUIRED_CONTRACT = (
    "code", "price", "settle", "oi", "volume", "days_to_expiry", "is_liquid",
)
_REQUIRED_SPREAD = (
    "near", "far", "near_price", "far_price", "spread", "spread_pct",
    "days_gap", "annualized_roll_yield", "structure",
)
_HEALTH_STATES = {"fresh", "delayed", "degraded"}


def _iter_numbers(obj: Any, path: str = ""):
    if isinstance(obj, bool):
        return
    if isinstance(obj, (int, float)):
        yield path, float(obj)
    elif isinstance(obj, dict):
        for k, v in obj.items():
            yield from _iter_numbers(v, f"{path}.{k}" if path else str(k))
    elif isinstance(obj, (list, tuple)):
        for idx, v in enumerate(obj):
            yield from _iter_numbers(v, f"{path}[{idx}]")


def validate_snapshot(snapshot: dict) -> None:
    """对统一快照做结构 + 口径校验；任何不一致抛 SchemaError。"""
    errors: List[str] = []

    if not isinstance(snapshot, dict):
        raise SchemaError("快照必须是 dict")
    for key in _REQUIRED_TOP:
        if key not in snapshot:
            errors.append(f"缺少顶层字段 {key}")
    if errors:
        raise SchemaError("; ".join(errors))

    if snapshot.get("schema_version") != SCHEMA_VERSION:
        errors.append(f"schema_version={snapshot.get('schema_version')!r} != {SCHEMA_VERSION}")
    if not str(snapshot.get("symbol") or "").strip():
        errors.append("symbol 为空")
    if _parse_iso_date(str(snapshot.get("asof") or "")) is None:
        errors.append(f"asof 非法: {snapshot.get('asof')!r}")
    if snapshot.get("session") not in {"night", "day", "eod", "preopen"}:
        errors.append(f"session 非法: {snapshot.get('session')!r}")
    if _parse_iso_date(str(snapshot.get("source_quote_date") or "")) is None:
        errors.append(f"source_quote_date 非法: {snapshot.get('source_quote_date')!r}")
    if bool(snapshot.get("stale")) != bool((snapshot.get("health") or {}).get("stale")):
        errors.append("stale 与 health.stale 不一致")

    health = snapshot.get("health") or {}
    if health.get("status") not in _HEALTH_STATES:
        errors.append(f"health.status 非法: {health.get('status')!r}")

    contracts = snapshot.get("contracts")
    if not isinstance(contracts, list) or not contracts:
        errors.append("contracts 必须为非空数组")
        contracts = []
    codes = set()
    for i, c in enumerate(contracts):
        if not isinstance(c, dict):
            errors.append(f"contracts[{i}] 不是对象")
            continue
        for key in _REQUIRED_CONTRACT:
            if key not in c:
                errors.append(f"contracts[{i}] 缺少 {key}")
        code = str(c.get("code") or "")
        if not code:
            errors.append(f"contracts[{i}].code 为空")
        elif code in codes:
            errors.append(f"contracts 重复合约 {code}")
        codes.add(code)
        price = c.get("price")
        if price is not None and (not isinstance(price, (int, float)) or price <= 0):
            errors.append(f"{code}.price 非法: {price!r}")
        for key in ("oi", "volume"):
            v = c.get(key)
            if not isinstance(v, int) or v < 0:
                errors.append(f"{code}.{key} 非法: {v!r}")
        dte = c.get("days_to_expiry")
        if dte is not None and (not isinstance(dte, int) or dte < 0):
            errors.append(f"{code}.days_to_expiry 非法: {dte!r}")
        if not isinstance(c.get("is_liquid"), bool):
            errors.append(f"{code}.is_liquid 必须为 bool")
        if c.get("is_liquid") and price is None:
            errors.append(f"{code} 标记流动但 price 缺失")

    main = snapshot.get("main_contract") or {}
    if main.get("code") not in codes:
        errors.append(f"main_contract.code={main.get('code')!r} 不在 contracts 中")
    if main.get("price") is None:
        errors.append("main_contract.price 为空")

    by_code = {c.get("code"): c for c in contracts if isinstance(c, dict)}
    for i, s in enumerate(snapshot.get("spreads") or []):
        if not isinstance(s, dict):
            errors.append(f"spreads[{i}] 不是对象")
            continue
        for key in _REQUIRED_SPREAD:
            if key not in s:
                errors.append(f"spreads[{i}] 缺少 {key}")
        near, far = s.get("near"), s.get("far")
        if near not in by_code or far not in by_code:
            errors.append(f"spreads[{i}] 合约不在 contracts 中: {near}/{far}")
            continue
        expected = round(float(by_code[near]["price"]) - float(by_code[far]["price"]), 3)
        if abs(float(s.get("spread", 0)) - expected) > 0.002:
            errors.append(f"spreads[{i}] 口径错误: spread={s.get('spread')} != near-far={expected}")
        gap = s.get("days_gap")
        if not isinstance(gap, int) or gap <= 0:
            errors.append(f"spreads[{i}].days_gap 非法: {gap!r}")
        if s.get("structure") not in {"back", "contango", "flat"}:
            errors.append(f"spreads[{i}].structure 非法: {s.get('structure')!r}")
        roll = s.get("annualized_roll_yield")
        if roll is not None:
            far_price = float(by_code[far]["price"])
            expected_roll = round(float(s["spread"]) / far_price * 365.0 / gap * 100.0, 3) if gap else None
            if expected_roll is not None and abs(float(roll) - expected_roll) > 0.02:
                errors.append(f"spreads[{i}] 年化展期率口径错误: {roll} != {expected_roll}")

    basis = snapshot.get("basis")
    if basis is not None:
        if not isinstance(basis, dict):
            errors.append("basis 必须为对象或 null")
        else:
            spot = safe_float(basis.get("spot"))
            main_price = safe_float(basis.get("main_price"))
            value = safe_float(basis.get("value"))
            if spot is None or main_price is None or value is None:
                errors.append("basis.spot/main_price/value 存在空值")
            elif abs(value - round(spot - main_price, 3)) > 0.002:
                errors.append(f"basis 口径错误: {value} != spot-main={round(spot - main_price, 3)}")
            if basis.get("main_code") != main.get("code"):
                errors.append("basis.main_code 与 main_contract.code 不一致")

    roll_top = snapshot.get("annualized_roll_yield")
    if roll_top is not None:
        if not isinstance(roll_top, dict) or float(roll_top.get("value", 0)) is None:
            errors.append("annualized_roll_yield 结构非法")

    for path, value in _iter_numbers(snapshot):
        if not math.isfinite(value):
            errors.append(f"{path} 为非有限数值: {value!r}")

    if errors:
        raise SchemaError(f"快照校验失败（{len(errors)} 项）: " + "; ".join(errors[:20]))


# ================================================================
# 8. 批量构建与 CLI
# ================================================================
# 从 snapshots.js 补齐时应跳过的"幽灵品种"（CZCE 已退市 / 停止期权交易）
# 这些品种曲面目录不会再生成，新浪行情也全部返回空字符串
_GHOST_SYMBOLS = frozenset({
    # CZCE 已停止交易品种
    "JR",  # 粳米
    "WH",  # 豆一（CZCE 版，大商所豆一 A 仍在）
    "PM",  # 普麦
    "RI",  # 早籼稻
    "LR",  # 晚籼稻
    "ZC",  # 动力煤
    "PL",  # 早籼稻（另一代码）
    # 纯期货无期权 / 曲面已不再生成
    "CY", "PD", "PT", "RR", "RS",
})


def discover_symbols(asof: Optional[str] = None, history: Optional[TsHistoryProvider] = None) -> List[str]:
    """从曲面归档 + 历史快照发现品种列表；优先指定日，否则取最新归档日。

    2026-12-08：snapshots.js 补齐品种需过滤 _GHOST_SYMBOLS，否则会把已退市的
    CZCE 品种（JR/WH/PM/RI/ZC 等）拉进采集列表，新浪对这些品种全部返回空字符串。
    """
    wanted = compact_to_iso(asof) if asof else None
    by_day: Dict[str, List[str]] = {}
    try:
        for path in glob.glob(os.path.join(SURFACE_DIR, "*_*.json")):
            m = re.match(r"^([A-Za-z]+)_(\d{8})\.json$", os.path.basename(path))
            if not m:
                continue
            by_day.setdefault(m.group(2), []).append(m.group(1).upper())
    except OSError:
        by_day = {}

    symbols = set()
    if wanted:
        day = wanted.replace("-", "")
        if day in by_day:
            symbols.update(by_day[day])
    if not symbols and by_day:
        latest = sorted(by_day.keys())[-1]
        symbols.update(by_day[latest])
    # 用 snapshots.js 最新交易日品种池补齐无期权曲面/曲面缺失的品种
    # 但必须过滤掉已退市的幽灵品种（新浪行情已停推）
    if history is not None:
        try:
            extras = history.symbols_on(wanted)
            symbols.update(s for s in extras if s not in _GHOST_SYMBOLS)
        except Exception:
            pass
    return sorted(s for s in symbols if s)


def _load_legacy_snapshots() -> Optional[dict]:
    """读取旧 data/ts/snapshots.js（仅用于影子对比，不参与统一快照计算）。"""
    if not os.path.exists(SNAPSHOTS_JS):
        return None
    try:
        with open(SNAPSHOTS_JS, "r", encoding="utf-8") as f:
            text = f.read()
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            return None
        data = json.loads(text[start:end + 1])
        return data if isinstance(data, dict) else None
    except (OSError, ValueError, json.JSONDecodeError):
        return None


def compare_with_legacy(snapshots: Dict[str, dict], log=print) -> Optional[dict]:
    """新旧数据影子对比：价格/OI/结算差异，写入 data/ts/shadow_compare.json。

    仅做审计，不修改任何数据；DCE 旧快照 OI 存在“成交量当持仓量”的历史问题，
    因此 OI 差异对 DCE 单独标记为 expected_mismatch。
    """
    legacy = _load_legacy_snapshots()
    if not legacy:
        log("[shadow] 旧 snapshots.js 不存在，跳过影子对比")
        return None
    old_dates = sorted(d for d in (legacy.get("dates") or []) if isinstance(d, str))
    if not old_dates:
        return None
    old_day = old_dates[-1]
    old_map = (legacy.get("snapshots") or {}).get(old_day) or {}
    unified_dates = sorted({str(s.get("asof")) for s in snapshots.values() if s.get("asof")})

    out: Dict[str, dict] = {}
    price_diffs: List[float] = []
    oi_diffs: List[float] = []
    dce_oi_expected = 0
    matched_contracts = 0
    for sym, snap in snapshots.items():
        rows = old_map.get(sym)
        if not isinstance(rows, list) or not rows:
            continue
        new_by_exp = {}
        for c in snap.get("contracts") or []:
            exp = normalize_yymm(c.get("expiry"))
            if len(exp) == 4:
                new_by_exp[exp] = c
        contracts = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            exp = normalize_yymm(row.get("exp"))
            new = new_by_exp.get(exp)
            if not new:
                continue
            old_px = safe_float(row.get("price"))
            new_px = safe_float(new.get("price"))
            old_oi = safe_int(row.get("oi"))
            new_oi = safe_int(new.get("oi"))
            price_pct = round((new_px / old_px - 1.0) * 100.0, 4) if old_px and new_px else None
            oi_chg = new_oi - old_oi
            oi_pct = round(oi_chg / old_oi * 100.0, 3) if old_oi else None
            if price_pct is not None:
                price_diffs.append(price_pct)
            if oi_pct is not None:
                oi_diffs.append(oi_pct)
                if str(snap.get("exchange") or "").upper() == "DCE":
                    dce_oi_expected += 1
            contracts.append({
                "exp": exp,
                "old_price": old_px,
                "new_price": new_px,
                "price_diff_pct": price_pct,
                "old_oi": old_oi,
                "new_oi": new_oi,
                "oi_diff": oi_chg,
                "oi_diff_pct": oi_pct,
                "old_dte": safe_int(row.get("dte"), default=None),
                "new_dte": safe_int(new.get("days_to_expiry"), default=None),
                "is_liquid": bool(new.get("is_liquid")),
            })
            matched_contracts += 1
        if contracts:
            out[sym] = {
                "exchange": snap.get("exchange"),
                "unified_asof": snap.get("asof"),
                "session": snap.get("session"),
                "contracts": contracts,
            }

    def _stats(vals: List[float]) -> Dict[str, Any]:
        if not vals:
            return {"n": 0}
        s = sorted(vals)
        return {
            "n": len(vals),
            "min": round(s[0], 4),
            "median": round(s[len(s) // 2], 4),
            "max": round(s[-1], 4),
            "abs_gt_05": sum(1 for v in vals if abs(v) > 0.5),
            "abs_gt_2": sum(1 for v in vals if abs(v) > 2.0),
        }

    payload = {
        "generated_at": iso_now(),
        "legacy_date": old_day,
        "unified_dates": unified_dates,
        "date_match": old_day in unified_dates,
        "summary": {
            "symbols": len(out),
            "matched_contracts": matched_contracts,
            "price_diff_pct": _stats(price_diffs),
            "oi_diff_pct": _stats(oi_diffs),
            "dce_oi_expected_mismatch": dce_oi_expected,
            "note": "DCE 旧快照 oi 字段历史上可能写入成交量，OI 差异对 DCE 属预期；价格差异用于发现源数据漂移",
        },
        "symbols": out,
    }
    try:
        os.makedirs(TS_DIR, exist_ok=True)
        tmp = f"{SHADOW_PATH}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp, SHADOW_PATH)
        log(f"[shadow] 已写入 {SHADOW_PATH} · legacy={old_day} "
            f"symbols={len(out)} contracts={matched_contracts} "
            f"price|>0.5%|={payload['summary']['price_diff_pct'].get('abs_gt_05', 0)}")
    except (OSError, ValueError) as exc:
        log(f"[shadow] 写入失败: {exc!r}")
    return payload


def _write_unified(snapshots: Dict[str, dict], asof: Optional[str], log=print) -> Optional[str]:
    if not snapshots:
        return None
    asofs = [s.get("asof") for s in snapshots.values() if s.get("asof")]
    day = compact_to_iso(asof) if asof else _mode(asofs)
    if not day:
        return None
    counts = Counter((s.get("health") or {}).get("status", "unknown") for s in snapshots.values())
    payload = {
        "schema_version": SCHEMA_VERSION,
        "asof": day,
        "asof_values": sorted(set(asofs)),
        "generated_at": iso_now(),
        "health_summary": dict(counts),
        "snapshots": snapshots,
    }
    os.makedirs(UNIFIED_DIR, exist_ok=True)
    path = os.path.join(UNIFIED_DIR, f"{day}.json")
    tmp = f"{path}.{os.getpid()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
        log(f"[write] 统一快照已写入 {path}")
        return path
    except OSError as exc:
        log(f"[write] 写入失败 {path}: {exc!r}")
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        return None


def backfill_dce_history(
    days: int = 5,
    symbols: Optional[Sequence[str]] = None,
    *,
    save: bool = True,
    log=print,
) -> int:
    """回补大商所官方历史 EOD 快照（写入 SQLite，按交易日倒序取最近 N 日）。

    只补 DCE 品种，价格/结算/持仓/成交量/OI 变动全部来自官方日行情；
    历史现货基差不可得，basis 置 null 并在 health 标记 spot_unavailable。
    """
    dce_client = get_default_client(log=log)
    if dce_client is None:
        log("[backfill] 未配置大商所凭证，退出")
        return 1
    history = TsHistoryProvider(log=log)
    dates = history.trading_dates(limit=days)
    if not dates:
        log("[backfill] 无可用交易日历（snapshots.js）")
        return 1

    if symbols:
        wanted = [s.upper() for s in symbols if EXCHANGE_MAP.get(s.upper()) == "DCE"]
    else:
        wanted = sorted(s for s, ex in EXCHANGE_MAP.items() if ex == "DCE")
    if not wanted:
        log("[backfill] 没有可回补的 DCE 品种")
        return 1

    cache = SnapshotCache(log=log)
    if save:
        cache.init()

    ok = 0
    fail = 0
    log(f"[backfill] 目标 {len(wanted)} 个 DCE 品种 × {len(dates)} 个交易日 "
        f"({dates[0]} → {dates[-1]})，请求节流约 1.5s/次")
    for day in dates:
        day_compact = day.replace("-", "")
        asof_d = _parse_iso_date(day)
        if asof_d is None:
            continue
        for sym in wanted:
            try:
                rows = dce_client.get_day_quotes(sym.lower(), day_compact)
                valid = {k: v for k, v in rows.items() if v.get("price") and v["price"] > 0}
                if len(valid) < 2:
                    log(f"[backfill] {sym} {day}: 官方有效合约<2，跳过")
                    fail += 1
                    continue
                futures_meta, futures_day = history.contract_meta(sym, day)
                contracts: List[Dict[str, Any]] = []
                rejected: List[Dict[str, Any]] = []
                for code, quote in sorted(valid.items()):
                    contract, bad = _contract_from_official(sym, quote, futures_meta, asof_d)
                    if contract:
                        contracts.append(contract)
                    if bad:
                        rejected.append(bad)
                contracts.sort(key=lambda c: (c["days_to_expiry"] is None, c["days_to_expiry"] or 10 ** 6, c["code"]))
                if not contracts:
                    log(f"[backfill] {sym} {day}: 无通过校验合约")
                    fail += 1
                    continue

                main = _select_main_contract(contracts, prefer_liquid=True)
                if main is None:
                    main = _select_main_contract(contracts, prefer_liquid=False)
                if main is None:
                    log(f"[backfill] {sym} {day}: 无法确定主力")
                    fail += 1
                    continue

                spreads, adjacent, illiquid = _compute_spreads(contracts, main)
                structure = _structure_from_adjacent(adjacent, illiquid)
                near_main = next(
                    (s for s in spreads if s.get("scope") == "near_main" and s["far"] == main["code"]),
                    None,
                )
                roll = near_main or (adjacent[0] if adjacent else None)
                annualized_roll_yield = None
                if roll:
                    annualized_roll_yield = {
                        "value": roll["annualized_roll_yield"],
                        "near": roll["near"],
                        "far": roll["far"],
                        "days_gap": roll["days_gap"],
                    }

                official = {
                    "session": "eod",
                    "trade_date": day,
                    "quotes": valid,
                    "errors": [],
                    "fetched_at": iso_now(),
                }
                health = _compose_health(
                    contracts=contracts,
                    spreads=spreads,
                    illiquid_spreads=illiquid,
                    rejected=rejected,
                    stale_contracts=0,
                    quote_date=day,
                    source_quote_date=day,
                    asof_iso=day,
                    source_mode="dce_api_eod",
                    session="eod",
                    exchange="DCE",
                    sina_error=None,
                    official=official,
                    official_error=None,
                    official_configured=True,
                    futures_day=futures_day,
                    surface_day=None,
                    spot_meta={"status": "missing"},
                    spot_stale_days=None,
                )
                health["reasons"] = list(dict.fromkeys(["historical_backfill"] + (health.get("reasons") or [])))

                snapshot = {
                    "schema_version": SCHEMA_VERSION,
                    "symbol": sym,
                    "exchange": "DCE",
                    "asof": day,
                    "session": "eod",
                    "generated_at": iso_now(),
                    "quote_date": day,
                    "source_quote_date": day,
                    "quote_time": None,
                    "data_age_seconds": None,
                    "stale": False,
                    "health": health,
                    "spot": {
                        "price": None, "source": "unavailable", "asof": None,
                        "stale": True, "stale_days": None,
                    },
                    "main_contract": {
                        "code": main["code"],
                        "price": main.get("price"),
                        "settle": main.get("settle"),
                        "oi": main.get("oi"),
                        "volume": main.get("volume"),
                        "days_to_expiry": main.get("days_to_expiry"),
                        "is_liquid": main.get("is_liquid"),
                        "selection": "max_oi_liquid" if main.get("is_liquid") else "max_oi_fallback",
                    },
                    "contracts": contracts,
                    "spreads": spreads,
                    "basis": None,
                    "annualized_roll_yield": annualized_roll_yield,
                    "structure": structure,
                    "quality": {
                        "convention": {
                            "spread": "near - far（>0=Back，<0=Contango）",
                            "basis": "spot - main",
                            "annualized_roll_yield": "spread / far * 365 / days_gap * 100 (%)",
                        },
                        "liquidity_rule": {"oi_floor": OI_LIQUID_FLOOR, "volume_zero_illiquid": True},
                        "price_limit_rule": {
                            "mode": "heuristic",
                            "default_ratio": DEFAULT_PRICE_LIMIT_RATIO,
                            "overrides": PRICE_LIMIT_OVERRIDES,
                            "note": "上游未提供权威涨跌停价，采用相对昨结的启发式阈值过滤异常值",
                        },
                        "spread_input": "all_valid_price_contracts",
                        "session": "eod",
                        "official_source": "dce_api",
                        "oi_chg_source": "dce_api",
                        "contracts_total": len(contracts),
                        "liquid_contracts": sum(1 for c in contracts if c.get("is_liquid")),
                        "rejected": rejected,
                        "flags": ["historical_backfill", "spot_unavailable"],
                    },
                }
                validate_snapshot(snapshot)
                if save:
                    cache.save(snapshot, force=True)
                ok += 1
                log(f"[backfill] {sym} {day}: {len(contracts)}合约 {len(spreads)}月差")
            except Exception as exc:  # noqa: BLE001
                fail += 1
                log(f"[backfill] {sym} {day} 失败: {type(exc).__name__}: {exc}")

    log(f"[backfill] 完成 ok={ok} fail={fail} | {dates[0]} → {dates[-1]} | {len(wanted)} 品种")
    return 0 if fail == 0 else 1


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="期限结构统一数据管道（采集 + 校验 + 容灾）")
    parser.add_argument("--symbol", help="品种代码，多个用逗号分隔，如 RB,P,M")
    parser.add_argument("--all", action="store_true", help="构建当日曲面归档覆盖的全部品种")
    parser.add_argument("--asof", help="快照数据日期 YYYYMMDD 或 YYYY-MM-DD（默认取行情自身日期）")
    parser.add_argument("--workers", type=int, default=4, help="批量构建并发数（默认 4）")
    parser.add_argument("--no-save", action="store_true", help="不写 SQLite / 聚合文件，仅采集校验")
    parser.add_argument("--no-cache", action="store_true", help="禁止缓存兜底（上游失败直接报错）")
    parser.add_argument("--no-spot", action="store_true", help="跳过现货基差（spot/basis 置空）")
    parser.add_argument("--no-official", action="store_true", help="禁用大商所官方 API，仅用新浪/曲面")
    parser.add_argument("--shadow", action="store_true", help="构建后与旧 snapshots.js 做影子对比")
    parser.add_argument("--backfill-days", type=int, default=0,
                        help="回补最近 N 个交易日的 DCE 官方 EOD 快照（可与 --symbol 联用）")
    parser.add_argument("--json", action="store_true", help="输出完整快照 JSON")
    args = parser.parse_args(argv)

    if args.backfill_days and args.backfill_days > 0:
        syms = [s.strip().upper() for s in args.symbol.split(",") if s.strip()] if args.symbol else None
        return backfill_dce_history(
            args.backfill_days, syms, save=not args.no_save, log=print
        )

    log = print
    cache = SnapshotCache(log=log)
    if not args.no_save:
        cache.init()
    basis_provider = LocalBasisProvider(log=log)
    ts_history = TsHistoryProvider(log=log)
    dce_client = None if args.no_official else get_default_client(log=log)
    log(f"[pipeline] schema={SCHEMA_VERSION} cache={os.path.relpath(CACHE_DB, BASE_DIR)} "
        f"dce_official={'off' if dce_client is None else 'on'}")

    symbols: List[str] = []
    if args.symbol:
        symbols = [s.strip().upper() for s in args.symbol.split(",") if s.strip()]
    elif args.all:
        symbols = discover_symbols(args.asof, history=ts_history)
    if not symbols:
        parser.error("请指定 --symbol 或 --all（且当天有曲面归档）")

    def _run(sym: str) -> Tuple[str, Optional[dict], Optional[str]]:
        try:
            snap = build_snapshot(
                sym,
                asof=args.asof,
                with_spot=not args.no_spot,
                use_cache_on_error=not args.no_cache,
                save=not args.no_save,
                cache=cache,
                ts_history=ts_history,
                basis_provider=basis_provider,
                dce_client=dce_client,
                use_official=not args.no_official,
                log=log,
            )
            return sym, snap, None
        except Exception as exc:  # 单品种失败不阻断批量
            return sym, None, f"{type(exc).__name__}: {exc}"

    results: Dict[str, dict] = {}
    failures: Dict[str, str] = {}
    if len(symbols) == 1:
        sym, snap, err = _run(symbols[0])
        if snap:
            results[sym] = snap
        else:
            failures[sym] = err or "unknown"
    else:
        with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
            futures = {pool.submit(_run, sym): sym for sym in symbols}
            for future in as_completed(futures):
                sym, snap, err = future.result()
                if snap:
                    results[sym] = snap
                else:
                    failures[sym] = err or "unknown"
                    log(f"[fail] {sym}: {err}")

    # 控制台摘要
    print(f"\n{'品种':<6}{'asof':<12}{'健康度':<10}{'合约':>4}{'流动':>4}{'主力':>8}{'月差':>4}{'基差':>10}{'stale':>6}")
    print("-" * 78)
    for sym in symbols:
        snap = results.get(sym)
        if not snap:
            print(f"{sym:<6}{'-':<12}{'FAILED':<10}{failures.get(sym, '')[:40]}")
            continue
        h = snap.get("health") or {}
        basis = snap.get("basis")
        basis_txt = f"{basis['value']:.2f}" if basis else "--"
        print(
            f"{sym:<6}{snap.get('asof',''):<12}{h.get('status',''):<10}"
            f"{len(snap.get('contracts') or []):>4}"
            f"{sum(1 for c in snap.get('contracts') or [] if c.get('is_liquid')):>4}"
            f"{(snap.get('main_contract') or {}).get('code','--'):>8}"
            f"{len(snap.get('spreads') or []):>4}{basis_txt:>10}"
            f"{str(bool(snap.get('stale'))):>6}"
        )

    if args.json and results:
        print(json.dumps(results, ensure_ascii=False, indent=2))
    if args.no_save:
        log("[pipeline] --no-save：未写入缓存与聚合文件")
    else:
        _write_unified(results, args.asof, log=log)
    if args.shadow and results:
        compare_with_legacy(results, log=log)

    if failures:
        log(f"[pipeline] 失败 {len(failures)} 个品种: {', '.join(sorted(failures))}")
        return 2 if not results else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
