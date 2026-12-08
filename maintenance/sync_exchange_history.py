# -*- coding: utf-8 -*-
"""五所官方 EOD 增量同步引擎。

用法：
    python maintenance/sync_exchange_history.py --date 2026-12-08
    python maintenance/sync_exchange_history.py --backfill 2026-12-01 2026-12-08
    python maintenance/sync_exchange_history.py --date 2026-12-07 --dry-run --force
    python maintenance/sync_exchange_history.py --date 2026-12-08 --exchange SHFE,CZCE

数据源：
    SHFE  https://www.shfe.com.cn/data/tradedata/future/dailydata/kxYYYYMMDD.dat
    INE   https://www.ine.cn/data/tradedata/future/dailydata/kxYYYYMMDD.dat
    CZCE  http://www.czce.com.cn/cn/DFSStaticFiles/Future/YYYY/YYYYMMDD/FutureDataDaily.txt
    DCE   官方鉴权 API（dce_api.py，varietyId=all；失败回退逐品种 + Checkpoint）
    GFEX  http://www.gfex.com.cn/u/interfacesWebTiDayQuotes/loadList (POST)

就绪度门禁（任一不通过 -> 回滚 / pending_eod，不写半残数据）：
    (a) 结算价非空率 >= 98%
    (b) 有效合约数 >= 该所近 20 个已入库交易日中位数的 80%
    (c) 表头 / Schema 字段完整（缺失抛 SchemaDriftError）
    (d) 非零成交合约中 OI == Volume 占比 < 5%

DTE 口径：
    - 若上一官方交易日存在同一合约，则 dte = prev_dte - 自然日间隔（carry_forward）；
    - 新挂牌合约使用交割月月末估算（estimate_month_end），明确标注 dte_source。
"""

from __future__ import annotations

import argparse
import calendar
import json
import os
import re
import subprocess
import sys
import time
import traceback
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))
MAINT_DIR = BASE_DIR / "maintenance"
if str(MAINT_DIR) not in sys.path:
    sys.path.insert(0, str(MAINT_DIR))

import requests  # noqa: E402

from core_common import exchange_store as store  # noqa: E402
from core_common import instrument_master as im  # noqa: E402
from core_common import ops_alert  # noqa: E402
from core_common import trading_calendar as cal  # noqa: E402

CHECKPOINT_PATH = BASE_DIR / "data" / "ts" / "sync_checkpoint.json"
RETRY_QUEUE_PATH = BASE_DIR / "data" / "ts" / "sync_retry_queue.json"
LOG_DIR = BASE_DIR / "logs"
REBUILD_SCRIPT = BASE_DIR / "maintenance" / "rebuild_ts_from_sqlite.py"
BRIDGE_RELOAD_URL = "http://127.0.0.1:8765/api/admin/reload-cache"

EXCHANGES = ("SHFE", "INE", "CZCE", "DCE", "GFEX")
_DRY_RUN = False
SHFE_URL = "https://www.shfe.com.cn/data/tradedata/future/dailydata/kx{day}.dat"
INE_URL = "https://www.ine.cn/data/tradedata/future/dailydata/kx{day}.dat"
CZCE_URL = "http://www.czce.com.cn/cn/DFSStaticFiles/Future/{yyyy}/{day}/FutureDataDaily.txt"
GFEX_URL = "http://www.gfex.com.cn/u/interfacesWebTiDayQuotes/loadList"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

PRODUCT_EXCHANGE = {
    sym: str((im.get_product(sym) or {}).get("exchange") or "").upper()
    for sym in (im.all_products() or {})
}
EXCHANGE_PRODUCTS: Dict[str, set] = {
    ex: {sym for sym, e in PRODUCT_EXCHANGE.items() if e == ex}
    for ex in EXCHANGES
}
GFEX_PRODUCTS = EXCHANGE_PRODUCTS["GFEX"]
DCE_PRODUCTS = EXCHANGE_PRODUCTS["DCE"]
CZCE_PRODUCTS = EXCHANGE_PRODUCTS["CZCE"]
SHFE_PRODUCTS = EXCHANGE_PRODUCTS["SHFE"]
INE_PRODUCTS = EXCHANGE_PRODUCTS["INE"]


# ---------------------------------------------------------------------------
# 日志与异常分类
# ---------------------------------------------------------------------------

class SyncError(Exception):
    category = "unknown"


class FetchError(SyncError):
    def __init__(self, message: str, category: str = "network"):
        super().__init__(message)
        self.category = category


class SchemaDriftError(SyncError):
    category = "schema"


class SyncLogger:
    def __init__(self, tag: str):
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        self.path = LOG_DIR / f"sync_exchange_{tag}.log"
        self.lines: List[str] = []

    def _emit(self, level: str, text: str) -> None:
        line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] [{level}] {text}"
        print(line)
        self.lines.append(line)
        try:
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass

    def info(self, text: str) -> None:
        self._emit("INFO", text)

    def warn(self, text: str) -> None:
        self._emit("WARN", text)

    def error(self, text: str) -> None:
        self._emit("ERROR", text)


def _session() -> requests.Session:
    s = requests.Session()
    s.trust_env = False
    s.headers.update({
        "User-Agent": USER_AGENT,
        "Accept": "application/json, text/plain, */*",
    })
    return s


_HTTP = _session()


def fetch_with_retry(
    fn: Callable[[], Any],
    label: str,
    log: SyncLogger,
    attempts: int = 3,
    backoff: Sequence[float] = (2.0, 5.0, 10.0),
) -> Any:
    last: Optional[Exception] = None
    for attempt in range(1, attempts + 1):
        try:
            return fn()
        except SchemaDriftError:
            raise
        except FetchError as exc:
            last = exc
            log.warn(f"{label} 第 {attempt}/{attempts} 次失败 [{exc.category}]: {exc}")
            if exc.category in ("auth", "not_found"):
                break
        except requests.RequestException as exc:
            last = FetchError(f"{type(exc).__name__}: {exc}", "network")
            log.warn(f"{label} 第 {attempt}/{attempts} 次网络失败: {exc}")
        except Exception as exc:
            last = exc
            log.warn(f"{label} 第 {attempt}/{attempts} 次未知失败: {type(exc).__name__}: {exc}")
        if attempt < attempts:
            time.sleep(backoff[min(attempt - 1, len(backoff) - 1)])
    if isinstance(last, SyncError):
        raise last
    raise FetchError(f"{type(last).__name__}: {last}" if last else "fetch_failed", "unknown")


def _http_get_json(url: str, label: str) -> Any:
    resp = _HTTP.get(url, timeout=30)
    if resp.status_code in (401, 403):
        raise FetchError(f"HTTP {resp.status_code} 鉴权失败", "auth")
    if resp.status_code == 404:
        raise FetchError(f"HTTP 404 数据未发布", "not_found")
    if resp.status_code == 429:
        raise FetchError("HTTP 429 限流", "rate_limit")
    if resp.status_code >= 500:
        raise FetchError(f"HTTP {resp.status_code}", "server")
    resp.raise_for_status()
    try:
        return resp.json()
    except ValueError as exc:
        raise SchemaDriftError(f"{label} 返回非 JSON: {exc}") from exc


# ---------------------------------------------------------------------------
# 解析器
# ---------------------------------------------------------------------------

def _float(value) -> Optional[float]:
    try:
        if value is None:
            return None
        if isinstance(value, str):
            value = value.replace(",", "").strip()
            if not value or value in ("-", "--"):
                return None
        f = float(value)
        return f if f == f and abs(f) != float("inf") else None
    except (TypeError, ValueError):
        return None


def _int(value) -> Optional[int]:
    f = _float(value)
    return int(round(f)) if f is not None else None


def _row(
    exchange: str, sym: str, exp: str, trade_date: str,
    price: Optional[float], settle: Optional[float], prev: Optional[float],
    oi: Optional[int], volume: Optional[int], oi_chg: Optional[int],
    source: str,
) -> Optional[dict]:
    if not exp or len(exp) != 4:
        return None
    if (price is None or price <= 0) and (settle is None or settle <= 0):
        return None
    oi = max(0, oi or 0)
    volume = max(0, volume or 0)
    chg_pct = None
    if price and prev and price > 0 and prev > 0:
        chg_pct = round((price / prev - 1.0) * 100.0, 4)
    return {
        "exchange": exchange,
        "symbol": sym,
        "contract": f"{sym}{exp}",
        "trade_date": trade_date,
        "exp": exp,
        "dte": None,
        "dte_source": None,
        "price": price if price and price > 0 else None,
        "settle": settle if settle and settle > 0 else None,
        "prev_settle": prev if prev and prev > 0 else None,
        "oi": oi,
        "volume": volume,
        "chg_pct": chg_pct,
        "oi_chg": oi_chg,
        "is_traded": 1 if volume > 0 else 0,
        "data_source": source,
        "is_eod": 1,
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }


def _require_keys(rows: Sequence[dict], keys: Sequence[str], label: str) -> None:
    if not rows:
        return
    probe = rows[:200]
    missing = sorted({k for k in keys if any(k not in r for r in probe)})
    if missing:
        raise SchemaDriftError(f"{label} 缺少字段 {missing}")


def parse_shfe_ine(payload: Any, exchange: str, trade_date: str) -> List[dict]:
    if not isinstance(payload, dict) or not isinstance(payload.get("o_curinstrument"), list):
        raise SchemaDriftError(f"{exchange} 返回结构缺少 o_curinstrument")
    raw_rows = payload["o_curinstrument"]
    _require_keys(raw_rows, (
        "PRODUCTID", "DELIVERYMONTH", "CLOSEPRICE", "SETTLEMENTPRICE",
        "PRESETTLEMENTPRICE", "OPENINTEREST", "VOLUME",
    ), exchange)
    products = SHFE_PRODUCTS if exchange == "SHFE" else INE_PRODUCTS
    out: List[dict] = []
    for raw in raw_rows:
        pid = str(raw.get("PRODUCTID") or "").strip()
        if not pid or pid in ("总计", "小计") or "&" in pid:
            continue
        group = str(raw.get("PRODUCTGROUPID") or "").strip().upper()
        sym = group or re.sub(r"_[FO]$", "", pid.upper())
        sym = re.sub(r"[^A-Z]", "", sym)
        if sym not in products:
            continue
        month = re.sub(r"\D", "", str(raw.get("DELIVERYMONTH") or ""))
        if len(month) != 4:
            continue
        row = _row(
            exchange, sym, month, trade_date,
            _float(raw.get("CLOSEPRICE")),
            _float(raw.get("SETTLEMENTPRICE")),
            _float(raw.get("PRESETTLEMENTPRICE")),
            _int(raw.get("OPENINTEREST")),
            _int(raw.get("VOLUME")),
            _int(raw.get("OPENINTERESTCHG")),
            f"{exchange.lower()}_kx",
        )
        if row:
            out.append(row)
    return out


def parse_czce(text: str, trade_date: str) -> List[dict]:
    lines = [ln for ln in text.splitlines() if ln.strip()]
    header_idx = -1
    header_cols: List[str] = []
    for i, ln in enumerate(lines):
        if "合约代码" in ln and "今结算" in ln and "持仓量" in ln:
            header_idx = i
            header_cols = [c.strip() for c in ln.split("|")]
            break
    if header_idx < 0:
        raise SchemaDriftError("CZCE FutureDataDaily 缺少表头（合约代码/今结算/持仓量）")
    required = ("合约代码", "昨结算", "今收盘", "今结算", "成交量(手)", "持仓量", "增减量")
    missing = [k for k in required if not any(k in c for c in header_cols)]
    if missing:
        raise SchemaDriftError(f"CZCE 表头字段缺失 {missing}")

    out: List[dict] = []
    for ln in lines[header_idx + 1:]:
        cols = [c.strip() for c in ln.split("|")]
        if len(cols) < 13:
            continue
        code = cols[0].replace(" ", "")
        if not code or "&" in code:
            continue
        m = re.fullmatch(r"([A-Za-z]{1,3})(\d{3})", code)
        if not m:
            continue
        sym = m.group(1).upper()
        if sym not in CZCE_PRODUCTS:
            continue
        exp = im.normalize_czce_code(m.group(2), trade_date)
        if not exp:
            continue
        row = _row(
            "CZCE", sym, exp, trade_date,
            _float(cols[5]),
            _float(cols[6]),
            _float(cols[1]),
            _int(cols[10]),
            _int(cols[9]),
            _int(cols[11]),
            "czce_daily_txt",
        )
        if row:
            out.append(row)
    return out


def parse_gfex(payload: Any, trade_date: str) -> List[dict]:
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        raise SchemaDriftError("GFEX 返回结构缺少 data")
    raw_rows = payload["data"]
    _require_keys(raw_rows, (
        "varietyOrder", "delivMonth", "close", "clearPrice", "lastClear",
        "openInterest", "volumn",
    ), "GFEX")
    out: List[dict] = []
    for raw in raw_rows:
        sym = str(raw.get("varietyOrder") or "").strip().upper()
        if sym not in GFEX_PRODUCTS:
            continue
        exp = re.sub(r"\D", "", str(raw.get("delivMonth") or ""))
        if len(exp) != 4:
            continue
        row = _row(
            "GFEX", sym, exp, trade_date,
            _float(raw.get("close")),
            _float(raw.get("clearPrice")),
            _float(raw.get("lastClear")),
            _int(raw.get("openInterest")),
            _int(raw.get("volumn")),
            _int(raw.get("diffI")),
            "gfex_day_quotes",
        )
        if row:
            out.append(row)
    return out


def parse_dce_quotes(quotes: Dict[str, dict], trade_date: str) -> List[dict]:
    out: List[dict] = []
    for code, row in (quotes or {}).items():
        m = re.fullmatch(r"([A-Z]{1,2})(\d{4})", str(code).upper())
        if not m:
            continue
        sym = m.group(1)
        if sym not in DCE_PRODUCTS:
            continue
        exp = m.group(2)
        item = _row(
            "DCE", sym, exp, trade_date,
            _float(row.get("price")),
            _float(row.get("settle")),
            _float(row.get("prev_settle")),
            _int(row.get("oi")),
            _int(row.get("volume")),
            _int(row.get("oi_chg")),
            str(row.get("source") or "dce_api_all"),
        )
        if item:
            out.append(item)
    return out


# ---------------------------------------------------------------------------
# 抓取
# ---------------------------------------------------------------------------

def fetch_shfe_ine(exchange: str, trade_date: str, log: SyncLogger) -> Tuple[List[dict], dict]:
    day = trade_date.replace("-", "")
    url = (SHFE_URL if exchange == "SHFE" else INE_URL).format(day=day)
    payload = fetch_with_retry(lambda: _http_get_json(url, exchange), f"{exchange} {day}", log)
    rows = parse_shfe_ine(payload, exchange, trade_date)
    return rows, {"source": f"{exchange.lower()}_kx", "schemaOk": True}


def fetch_czce(trade_date: str, log: SyncLogger) -> Tuple[List[dict], dict]:
    day = trade_date.replace("-", "")
    url = CZCE_URL.format(yyyy=day[:4], day=day)
    def _do():
        resp = _HTTP.get(url, timeout=30)
        if resp.status_code == 404:
            raise FetchError("HTTP 404 数据未发布", "not_found")
        if resp.status_code == 429:
            raise FetchError("HTTP 429 限流", "rate_limit")
        if resp.status_code >= 500:
            raise FetchError(f"HTTP {resp.status_code}", "server")
        resp.raise_for_status()
        return resp.content
    content = fetch_with_retry(_do, f"CZCE {day}", log)
    try:
        text = content.decode("gbk")
    except UnicodeDecodeError:
        text = content.decode("utf-8", errors="replace")
    rows = parse_czce(text, trade_date)
    return rows, {"source": "czce_daily_txt", "schemaOk": True}


def fetch_gfex(trade_date: str, log: SyncLogger) -> Tuple[List[dict], dict]:
    day = trade_date.replace("-", "")
    headers = {
        "Referer": "http://www.gfex.com.cn/gfex/rihq/hqsj_tjsj.shtml",
        "X-Requested-With": "XMLHttpRequest",
    }
    def _do():
        resp = _HTTP.post(
            GFEX_URL,
            data={"trade_date": day, "trade_type": "0"},
            headers=headers,
            timeout=30,
        )
        if resp.status_code == 429:
            raise FetchError("HTTP 429 限流", "rate_limit")
        if resp.status_code == 404:
            raise FetchError("HTTP 404 数据未发布", "not_found")
        if resp.status_code >= 500:
            raise FetchError(f"HTTP {resp.status_code}", "server")
        resp.raise_for_status()
        try:
            return resp.json()
        except ValueError as exc:
            raise SchemaDriftError(f"GFEX 返回非 JSON: {exc}") from exc
    payload = fetch_with_retry(_do, f"GFEX {day}", log)
    rows = parse_gfex(payload, trade_date)
    return rows, {"source": "gfex_day_quotes", "schemaOk": True}


def _load_checkpoint() -> dict:
    try:
        with open(CHECKPOINT_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_checkpoint(data: dict) -> None:
    if _DRY_RUN:
        return
    from safe_io import atomic_save_json  # type: ignore
    CHECKPOINT_PATH.parent.mkdir(parents=True, exist_ok=True)
    atomic_save_json(CHECKPOINT_PATH, data)


def fetch_dce(trade_date: str, log: SyncLogger) -> Tuple[List[dict], dict]:
    import dce_api

    cfg = dce_api.DceConfig.load()
    if cfg is None:
        raise FetchError("dce_config.json / DCE_API_KEY 未配置", "auth")
    client = dce_api.DceApiClient(cfg, log=log.info)
    day = trade_date.replace("-", "")

    # 1) 优先 varietyId=all（官方全品种一次性返回）
    all_error: Optional[Exception] = None
    try:
        quotes = fetch_with_retry(lambda: client.get_day_quotes("all", day), f"DCE all {day}", log)
        rows = parse_dce_quotes(quotes, trade_date)
        if len(rows) >= 50:
            return rows, {"source": "dce_api_all", "schemaOk": True, "varieties": "all"}
        log.warn(f"DCE all 返回 {len(rows)} 行，低于阈值，回退逐品种")
    except Exception as exc:
        all_error = exc
        if isinstance(exc, FetchError) and exc.category == "auth":
            raise
        log.warn(f"DCE all 失败，回退逐品种: {type(exc).__name__}: {exc}")

    # 2) 逐品种回退 + Checkpoint
    checkpoint = _load_checkpoint()
    done = set(((checkpoint.get("DCE") or {}).get(day) or []))
    varieties = fetch_with_retry(lambda: client.get_variety_list(), "DCE varietyList", log)
    ids: List[str] = []
    for item in varieties:
        vid = str(item.get("varietyId") or item.get("variety") or item.get("varietyOrder") or "").strip().lower()
        if vid and vid.upper() in DCE_PRODUCTS and vid not in ids:
            ids.append(vid)
    if not ids:
        raise SchemaDriftError("DCE varietyList 为空或字段漂移")

    merged: Dict[str, dict] = {}
    for vid in ids:
        if vid in done:
            continue
        try:
            quotes = fetch_with_retry(
                lambda v=vid: client.get_day_quotes(v, day), f"DCE {vid} {day}", log, attempts=2
            )
            if quotes:
                merged.update(quotes)
                done.add(vid)
                checkpoint.setdefault("DCE", {}).setdefault(day, sorted(done))
                _save_checkpoint(checkpoint)
            else:
                log.warn(f"DCE 品种 {vid} 返回 0 行，保留待重试")
            time.sleep(2.0)  # 单线程 2s 退避，避免触发官方限流
        except Exception as exc:
            log.error(f"DCE 品种 {vid} 失败: {type(exc).__name__}: {exc}")
            if isinstance(exc, (FetchError, SchemaDriftError)) and getattr(exc, "category", "") == "auth":
                raise
    rows = parse_dce_quotes(merged, trade_date)
    if not rows and all_error:
        raise all_error if isinstance(all_error, SyncError) else FetchError(str(all_error), "unknown")
    return rows, {"source": "dce_api_by_variety", "schemaOk": True, "varieties": len(ids)}


def fetch_exchange(exchange: str, trade_date: str, log: SyncLogger) -> Tuple[List[dict], dict]:
    if exchange == "SHFE":
        return fetch_shfe_ine("SHFE", trade_date, log)
    if exchange == "INE":
        return fetch_shfe_ine("INE", trade_date, log)
    if exchange == "CZCE":
        return fetch_czce(trade_date, log)
    if exchange == "DCE":
        return fetch_dce(trade_date, log)
    if exchange == "GFEX":
        return fetch_gfex(trade_date, log)
    raise ValueError(f"unknown exchange {exchange}")


# ---------------------------------------------------------------------------
# DTE / 重试队列 / 下游
# ---------------------------------------------------------------------------

def _parse_day(value: str) -> date:
    text = str(value or "").strip()
    for fmt in ("%Y-%m-%d", "%Y%m%d"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"非法日期: {value!r}")


def _prev_completed_date(conn, exchange: str, trade_date: str) -> Optional[str]:
    row = conn.execute(
        """
        SELECT MAX(trade_date) FROM exchange_sync_status
        WHERE exchange=? AND trade_date < ? AND status IN ('completed','migrated')
        """,
        (exchange, trade_date),
    ).fetchone()
    return str(row[0]) if row and row[0] else None


def _month_end_dte(exp: str, trade_date: str) -> int:
    try:
        year = 2000 + int(exp[:2])
        month = int(exp[2:])
        last = calendar.monthrange(year, month)[1]
        d = date(year, month, last)
        cur = datetime.strptime(trade_date, "%Y-%m-%d").date()
        return max(0, (d - cur).days)
    except (ValueError, IndexError):
        return 0


def _history_dte(conn, exchange: str, contract: str, trade_date: str) -> Optional[Tuple[int, str]]:
    """查该合约在更早历史中的最近一次 DTE，用于远月新出现合约的精确外推。"""
    symbol = re.sub(r"\d", "", contract).upper()
    try:
        row = conn.execute(
            """
            SELECT dte, trade_date FROM exchange_daily_quotes
            WHERE exchange=? AND symbol=? AND contract=? AND trade_date < ? AND dte IS NOT NULL
            ORDER BY trade_date DESC LIMIT 1
            """,
            (exchange, symbol, contract, trade_date),
        ).fetchone()
    except Exception:
        return None
    if not row or row["dte"] is None:
        return None
    return int(row["dte"]), str(row["trade_date"])


def _carry_expiry_ok(sym: str, exp: str, implied_expiry: date) -> bool:
    """校验前日 DTE 递推得到的到期日是否可信（月份/月末占位检查）。"""
    try:
        ey = 2000 + int(exp[:2])
        em = int(exp[2:])
    except (ValueError, IndexError):
        return False
    rule = (im.get_product(sym) or {}).get("futuresDteRule") or {}
    typ = rule.get("type")
    if typ == "by_year":
        sub = (rule.get("years") or {}).get(exp[:2]) or rule.get("default") or {}
        typ = sub.get("type")
    if implied_expiry.year == ey and implied_expiry.month == em and implied_expiry.day <= 27:
        return True
    if typ == "prev_month_last_trading_day":
        py, pm = (ey - 1, 12) if em == 1 else (ey, em - 1)
        if implied_expiry.year == py and implied_expiry.month == pm:
            return True
    return False


def enrich_dte(conn, exchange: str, trade_date: str, rows: List[dict]) -> dict:
    prev_date = _prev_completed_date(conn, exchange, trade_date)
    prev_map: Dict[str, int] = {}
    gap = 0
    if prev_date:
        try:
            gap = max(0, (datetime.strptime(trade_date, "%Y-%m-%d").date()
                          - datetime.strptime(prev_date, "%Y-%m-%d").date()).days)
        except ValueError:
            gap = 0
        if gap <= 30:  # 超过 30 天的缺口不递推，避免把过期合约 DTE 算歪
            for r in store.read_exchange_date(conn, exchange, prev_date):
                if r.get("dte") is not None:
                    prev_map[str(r["contract"])] = int(r["dte"])
    carried = 0
    extrapolated = 0
    explicit = 0
    rule_based = 0
    estimated = 0
    cur_day = datetime.strptime(trade_date, "%Y-%m-%d").date()
    for r in rows:
        prev_dte = prev_map.get(r["contract"])
        if prev_dte is not None and prev_date:
            try:
                implied = datetime.strptime(prev_date, "%Y-%m-%d").date() + timedelta(days=prev_dte)
            except ValueError:
                implied = None
            if implied is not None and _carry_expiry_ok(r["symbol"], r["exp"], implied):
                r["dte"] = max(0, prev_dte - gap)
                r["dte_source"] = "carry_forward"
                carried += 1
                continue
        # 历史反推的明确到期日（最精确，尤其解决 2027 节假日表差异）
        explicit_expiry = im.futures_expiry_for(r["symbol"], r["exp"])
        if explicit_expiry:
            try:
                exp_date = datetime.strptime(explicit_expiry, "%Y-%m-%d").date()
                r["dte"] = max(0, (exp_date - cur_day).days)
                r["dte_source"] = "explicit_expiry_from_hist"
                explicit += 1
                continue
            except ValueError:
                pass
        # 品种级到期日规则（历史反推 / 交易所标准兜底）；优先于旧 hist 外推，
        # 因为旧 hist 远月 DTE 存在月份错位或月末占位，不能直接信。
        rule = (im.get_product(r["symbol"]) or {}).get("futuresDteRule") or {}
        rule_expiry = im.compute_rule_expiry(rule, r["exp"], cur_day)
        if rule_expiry is not None:
            r["dte"] = max(0, (rule_expiry - cur_day).days)
            r["dte_source"] = (
                "default_rule_estimate"
                if str(rule.get("source") or "") == "default_exchange_rule"
                else "product_rule"
            )
            rule_based += 1
            continue
        # 兜底：用该合约更早历史中的 DTE 外推
        hist = _history_dte(conn, exchange, r["contract"], trade_date)
        if hist is not None:
            hist_dte, hist_day = hist
            try:
                hist_gap = max(0, (cur_day - datetime.strptime(hist_day, "%Y-%m-%d").date()).days)
            except ValueError:
                hist_gap = 0
            r["dte"] = max(0, hist_dte - hist_gap)
            r["dte_source"] = "history_extrapolation"
            extrapolated += 1
            continue
        r["dte"] = _month_end_dte(r["exp"], trade_date)
        r["dte_source"] = "estimate_month_end"
        estimated += 1
    return {
        "prevDate": prev_date,
        "gapDays": gap,
        "carried": carried,
        "extrapolated": extrapolated,
        "explicit": explicit,
        "ruleBased": rule_based,
        "estimated": estimated,
    }


def _load_retry_queue() -> dict:
    try:
        with open(RETRY_QUEUE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {"updatedAt": None, "queue": {}}


def _save_retry_queue(data: dict) -> None:
    if _DRY_RUN:
        return
    from safe_io import atomic_save_json  # type: ignore
    data["updatedAt"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    RETRY_QUEUE_PATH.parent.mkdir(parents=True, exist_ok=True)
    atomic_save_json(RETRY_QUEUE_PATH, data)


def _queue_failure(date_key: str, exchange: str, error: str) -> None:
    q = _load_retry_queue()
    queue = q.setdefault("queue", {})
    day_q = queue.setdefault(date_key, {})
    item = day_q.setdefault(exchange, {"attempts": 0})
    item["attempts"] = int(item.get("attempts") or 0) + 1
    item["lastError"] = error[:500]
    item["lastAttempt"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    _save_retry_queue(q)


def _clear_failure(date_key: str, exchange: str) -> None:
    q = _load_retry_queue()
    queue = q.setdefault("queue", {})
    if date_key in queue and exchange in queue[date_key]:
        queue[date_key].pop(exchange, None)
        if not queue[date_key]:
            queue.pop(date_key, None)
        _save_retry_queue(q)


def run_downstream(log: SyncLogger) -> dict:
    """同步成功后重建前端派生资产并热重载 8765 缓存。"""
    result = {"rebuild": None, "reload": None}
    if not REBUILD_SCRIPT.is_file():
        log.warn("派生构建器不存在，跳过 rebuild")
        return result
    try:
        res = subprocess.run(
            [sys.executable, str(REBUILD_SCRIPT)],
            cwd=str(BASE_DIR), capture_output=True, text=True, timeout=900,
        )
        result["rebuild"] = {"rc": res.returncode}
        if res.returncode == 0:
            log.info("派生资产重建完成 snapshots.js / analysis.js")
        else:
            log.error(f"派生资产重建失败 rc={res.returncode}: {(res.stderr or '')[-400:]}")
    except Exception as exc:
        result["rebuild"] = {"error": f"{type(exc).__name__}: {exc}"}
        log.error(f"派生资产重建异常: {exc}")

    try:
        resp = _HTTP.post(BRIDGE_RELOAD_URL, timeout=30)
        result["reload"] = {"status": resp.status_code}
        if resp.status_code == 200:
            log.info("8765 缓存热重载成功")
        else:
            log.warn(f"8765 缓存热重载返回 HTTP {resp.status_code}")
    except Exception as exc:
        result["reload"] = {"error": f"{type(exc).__name__}: {exc}"}
        log.warn(f"8765 未运行或热重载失败（不影响入库）: {exc}")
    return result


# ---------------------------------------------------------------------------
# 单日同步
# ---------------------------------------------------------------------------

def _existing_status(conn, exchange: str, trade_date: str) -> Optional[str]:
    row = conn.execute(
        "SELECT status FROM exchange_sync_status WHERE exchange=? AND trade_date=?",
        (exchange, trade_date),
    ).fetchone()
    return str(row[0]) if row else None


def _dedupe(rows: Sequence[dict]) -> List[dict]:
    """同一 (exchange, symbol, contract, trade_date) 只保留 OI 最大的一行。"""
    best: Dict[Tuple[str, str, str, str], dict] = {}
    for r in rows:
        key = (r["exchange"], r["symbol"], r["contract"], r["trade_date"])
        cur = best.get(key)
        if cur is None or int(r.get("oi") or 0) > int(cur.get("oi") or 0):
            best[key] = r
    return list(best.values())


def sync_exchange_date(
    conn,
    exchange: str,
    trade_date: str,
    *,
    dry_run: bool,
    force: bool,
    log: SyncLogger,
) -> dict:
    status = _existing_status(conn, exchange, trade_date)
    if status in ("completed", "migrated") and not force:
        return {"exchange": exchange, "tradeDate": trade_date, "skipped": True, "status": status}

    t0 = time.time()
    try:
        rows, meta = fetch_exchange(exchange, trade_date, log)
    except SchemaDriftError as exc:
        log.error(f"{exchange} {trade_date} SchemaDriftError: {exc}")
        ops_alert.schema_drift_alert(exchange, trade_date, str(exc))
        if not dry_run and status not in ("completed", "migrated"):
            store.set_sync_status(conn, exchange, trade_date, "failed", error=f"schema_drift: {exc}")
        _queue_failure(trade_date, exchange, f"schema_drift: {exc}")
        return {"exchange": exchange, "tradeDate": trade_date, "ok": False,
                "error": str(exc), "category": "schema"}
    except SyncError as exc:
        log.error(f"{exchange} {trade_date} 抓取失败 [{exc.category}]: {exc}")
        if not dry_run and status not in ("completed", "migrated"):
            store.set_sync_status(conn, exchange, trade_date, "failed", error=f"{exc.category}: {exc}")
        _queue_failure(trade_date, exchange, f"{exc.category}: {exc}")
        return {"exchange": exchange, "tradeDate": trade_date, "ok": False,
                "error": str(exc), "category": exc.category}
    except Exception as exc:
        log.error(f"{exchange} {trade_date} 未分类异常: {type(exc).__name__}: {exc}\n{traceback.format_exc()}")
        if not dry_run and status not in ("completed", "migrated"):
            store.set_sync_status(conn, exchange, trade_date, "failed", error=f"unknown: {exc}")
        _queue_failure(trade_date, exchange, f"unknown: {exc}")
        return {"exchange": exchange, "tradeDate": trade_date, "ok": False,
                "error": str(exc), "category": "unknown"}

    rows = _dedupe(rows)
    dte_meta = enrich_dte(conn, exchange, trade_date, rows)
    ok, gate = store.evaluate_readiness(conn, exchange, trade_date, rows, schema_ok=True)
    base = {
        "exchange": exchange,
        "tradeDate": trade_date,
        "rows": len(rows),
        "source": meta.get("source"),
        "elapsedMs": int((time.time() - t0) * 1000),
        "gate": gate,
        "dte": dte_meta,
    }
    if not ok:
        reason = "; ".join(gate.get("reasons") or [])
        log.error(f"{exchange} {trade_date} 就绪度门禁未通过: {reason}")
        if not dry_run:
            if status in ("completed", "migrated"):
                # 强制重采失败时保留原有已验收数据，仅记录告警
                store.set_sync_status(
                    conn, exchange, trade_date, status,
                    contract_count=gate.get("contractCount"),
                    settle_nonnull_ratio=gate.get("settleRatio"),
                    oi_eq_vol_ratio=gate.get("oiEqVolRatio"),
                    error=f"refetch_gate_failed: {reason}",
                )
            else:
                store.save_exchange_date(
                    conn, exchange, trade_date, [],
                    status="pending_eod",
                    settle_ratio=gate.get("settleRatio"),
                    oi_vol_ratio=gate.get("oiEqVolRatio"),
                    error=reason,
                )
        _queue_failure(trade_date, exchange, f"gate: {reason}")
        base.update({"ok": False, "category": "gate", "error": reason})
        return base

    if dry_run:
        base.update({"ok": True, "dryRun": True})
        return base

    try:
        checksum = store.save_exchange_date(
            conn, exchange, trade_date, rows,
            status="completed",
            settle_ratio=gate.get("settleRatio"),
            oi_vol_ratio=gate.get("oiEqVolRatio"),
        )
        _clear_failure(trade_date, exchange)
        base.update({"ok": True, "checksum": checksum})
        log.info(
            f"{exchange} {trade_date} 入库 {len(rows)} 行 · settle={gate.get('settleRatio'):.2%} "
            f"oiEqVol={gate.get('oiEqVolRatio'):.2%} · dte carry={dte_meta['carried']} "
            f"explicit={dte_meta.get('explicit', 0)} hist={dte_meta.get('extrapolated', 0)} "
            f"rule={dte_meta.get('ruleBased', 0)} est={dte_meta['estimated']}"
        )
    except Exception as exc:
        log.error(f"{exchange} {trade_date} 入库事务失败: {type(exc).__name__}: {exc}")
        _queue_failure(trade_date, exchange, f"db: {exc}")
        base.update({"ok": False, "category": "db", "error": str(exc)})
    return base


def sync_date(
    trade_date: str,
    *,
    exchanges: Sequence[str] = EXCHANGES,
    dry_run: bool = False,
    force: bool = False,
    log: SyncLogger,
) -> List[dict]:
    day = _parse_day(trade_date)
    if not cal.is_trading_day(day):
        log.info(f"{day.isoformat()} 非交易日，跳过")
        return []
    iso = day.isoformat()
    conn = store.connect()
    try:
        store.ensure_schema(conn)
        out = []
        for ex in exchanges:
            out.append(sync_exchange_date(
                conn, ex, iso, dry_run=dry_run, force=force, log=log,
            ))
        return out
    finally:
        conn.close()


def pending_exchanges(trade_date: str) -> Dict[str, str]:
    iso = _parse_day(trade_date).isoformat()
    conn = store.connect(readonly=True)
    try:
        rows = conn.execute(
            "SELECT exchange, status, error FROM exchange_sync_status WHERE trade_date=?",
            (iso,),
        ).fetchall()
    except Exception:
        rows = []
    finally:
        conn.close()
    got = {str(r["exchange"]): str(r["status"]) for r in rows}
    pending = {}
    for ex in EXCHANGES:
        st = got.get(ex)
        if st not in ("completed", "migrated"):
            pending[ex] = st or "missing"
    return pending


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _trading_days_between(start: str, end: str) -> List[date]:
    s = _parse_day(start)
    e = _parse_day(end)
    if e < s:
        return []
    return cal.list_trading_days(s, e)


def main(argv: Optional[Sequence[str]] = None) -> int:
    if sys.platform == "win32":
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    parser = argparse.ArgumentParser(description="五所官方 EOD 增量同步")
    parser.add_argument("--date", default="", help="单日增量 YYYY-MM-DD")
    parser.add_argument("--backfill", nargs=2, metavar=("START", "END"), help="缺口追补区间")
    parser.add_argument("--exchange", default="", help="逗号分隔：SHFE,INE,CZCE,DCE,GFEX")
    parser.add_argument("--dry-run", action="store_true", help="只抓取/门禁，不写数据库")
    parser.add_argument("--force", action="store_true", help="已完成日期也重新抓取")
    parser.add_argument("--no-downstream", action="store_true", help="不重建 snapshots/analysis，不热重载 8765")
    parser.add_argument("--json-out", default="")
    args = parser.parse_args(argv)

    if not args.date and not args.backfill:
        today = cal.get_trading_day()
        args.date = today.isoformat()

    global _DRY_RUN
    _DRY_RUN = bool(args.dry_run)

    tag = datetime.now().strftime("%Y%m%d")
    log = SyncLogger(tag)
    exchanges = EXCHANGES
    if args.exchange:
        wanted = {x.strip().upper() for x in args.exchange.split(",") if x.strip()}
        exchanges = tuple(x for x in EXCHANGES if x in wanted)
        if not exchanges:
            print(f"[同步] 非法 --exchange: {args.exchange}")
            return 2

    started = datetime.now()
    log.info("=" * 70)
    log.info(f"五所 EOD 同步开始 · dry_run={args.dry_run} force={args.force} ex={','.join(exchanges)}")
    log.info("=" * 70)

    if args.backfill:
        days = _trading_days_between(args.backfill[0], args.backfill[1])
        log.info(f"Backfill {args.backfill[0]} → {args.backfill[1]} · {len(days)} 个交易日")
    else:
        days = [_parse_day(args.date)]

    results: List[dict] = []
    any_success = False
    for d in days:
        day_results = sync_date(
            d.isoformat(), exchanges=exchanges,
            dry_run=args.dry_run, force=args.force, log=log,
        )
        results.extend(day_results)
        any_success = any_success or any(r.get("ok") for r in day_results)

    # 20:30 之类场景：汇总当日仍 pending 的交易所
    pending = {}
    if days and not args.dry_run:
        pending = pending_exchanges(days[-1].isoformat())
        if pending:
            log.warn(f"{days[-1].isoformat()} 仍有未就绪交易所: {pending}")

    downstream = None
    if any_success and not args.dry_run and not args.no_downstream:
        downstream = run_downstream(log)

    summary = {
        "ok": all(r.get("ok") or r.get("skipped") for r in results) if results else False,
        "dryRun": args.dry_run,
        "startedAt": started.strftime("%Y-%m-%d %H:%M:%S"),
        "elapsedSec": round((datetime.now() - started).total_seconds(), 1),
        "days": len(days),
        "exchanges": list(exchanges),
        "results": results,
        "pending": pending,
        "downstream": downstream,
        "logFile": str(log.path),
    }
    log.info("-" * 70)
    log.info(f"同步结束 · 成功写入 {sum(1 for r in results if r.get('ok') and not r.get('dryRun'))} 个交易所-日")
    if args.json_out:
        out = Path(args.json_out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        log.info(f"摘要写入 {out}")
    print(json.dumps({k: summary[k] for k in ("ok", "dryRun", "days", "pending", "elapsedSec")}, ensure_ascii=False, indent=2))
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
