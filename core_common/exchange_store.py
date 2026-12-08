# -*- coding: utf-8 -*-
"""五所官方 EOD 行情 SQLite 单一事实源（SSOT）。

数据库：data/ts/ts_snapshots.sqlite3（与统一快照共用同一文件，不同表）
表：
    exchange_daily_quotes  官方全合约日行情（五所）
    exchange_sync_status   按交易所 × 交易日记录同步状态与门禁结果

设计要点：
- 开启 WAL，允许 8765 读请求与盘后同步写入并存。
- 主键 (exchange, symbol, contract, trade_date)，天然幂等。
- 只提供通用读写与就绪度门禁，不包含任何定价/资金流口径。
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import statistics
import time
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

BASE_DIR = Path(__file__).resolve().parent.parent
DB_PATH = BASE_DIR / "data" / "ts" / "ts_snapshots.sqlite3"

SCHEMA_VERSION = 1
EXCHANGES = ("SHFE", "INE", "CZCE", "DCE", "GFEX")
VALID_STATUS = ("completed", "migrated", "pending_eod", "pending_review", "failed")

READY_SETTLE_RATIO = 0.98
READY_CONTRACT_RATIO = 0.80
READY_OI_VOL_RATIO = 0.05
BASELINE_DAYS = 20

_DDL = """
CREATE TABLE IF NOT EXISTS exchange_daily_quotes (
    exchange      TEXT NOT NULL,
    symbol        TEXT NOT NULL,
    contract      TEXT NOT NULL,
    trade_date    TEXT NOT NULL,
    exp           TEXT NOT NULL,
    dte           INTEGER,
    price         REAL,
    settle        REAL,
    prev_settle   REAL,
    oi            INTEGER,
    volume        INTEGER,
    chg_pct       REAL,
    oi_chg        INTEGER,
    dte_source    TEXT,
    is_traded     INTEGER NOT NULL DEFAULT 0,
    data_source   TEXT NOT NULL DEFAULT '',
    is_eod        INTEGER NOT NULL DEFAULT 1,
    updated_at    TEXT NOT NULL,
    PRIMARY KEY (exchange, symbol, contract, trade_date)
);

CREATE INDEX IF NOT EXISTS idx_edq_symbol_date
    ON exchange_daily_quotes(symbol, trade_date);

CREATE INDEX IF NOT EXISTS idx_edq_date_exchange
    ON exchange_daily_quotes(trade_date, exchange);

CREATE TABLE IF NOT EXISTS exchange_sync_status (
    exchange            TEXT NOT NULL,
    trade_date          TEXT NOT NULL,
    status              TEXT NOT NULL,
    contract_count      INTEGER,
    settle_nonnull_ratio REAL,
    oi_eq_vol_ratio     REAL,
    checksum            TEXT,
    error               TEXT,
    updated_at          TEXT NOT NULL,
    PRIMARY KEY (exchange, trade_date)
);

CREATE TABLE IF NOT EXISTS exchange_schema_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- Phase 2（2026-12-08）：五所官方期权 EOD 结算数据（与期货表分离，互不影响）
CREATE TABLE IF NOT EXISTS exchange_option_daily_quotes (
    exchange      TEXT NOT NULL,
    symbol        TEXT NOT NULL,
    contract      TEXT NOT NULL,
    trade_date    TEXT NOT NULL,
    exp           TEXT NOT NULL,
    opt_type      TEXT NOT NULL,
    strike        REAL,
    price         REAL,
    settle        REAL,
    prev_settle   REAL,
    oi            INTEGER,
    volume        INTEGER,
    oi_chg        INTEGER,
    delta         REAL,
    iv            REAL,
    underlying_contract TEXT,
    underlying_price REAL,
    data_source   TEXT NOT NULL DEFAULT '',
    is_eod        INTEGER NOT NULL DEFAULT 1,
    updated_at    TEXT NOT NULL,
    PRIMARY KEY (exchange, contract, trade_date)
);

CREATE INDEX IF NOT EXISTS idx_eodq_symbol_date
    ON exchange_option_daily_quotes(symbol, trade_date);

CREATE INDEX IF NOT EXISTS idx_eodq_date_exchange
    ON exchange_option_daily_quotes(trade_date, exchange);

CREATE TABLE IF NOT EXISTS exchange_option_sync_status (
    exchange            TEXT NOT NULL,
    trade_date          TEXT NOT NULL,
    status              TEXT NOT NULL,
    contract_count      INTEGER,
    symbols             TEXT,
    error               TEXT,
    updated_at          TEXT NOT NULL,
    PRIMARY KEY (exchange, trade_date)
);
"""


def _now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def connect(readonly: bool = False, timeout: float = 20.0) -> sqlite3.Connection:
    """打开数据库；默认开启 WAL 与 NORMAL 同步级别。"""
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    if readonly:
        uri = f"file:{DB_PATH.as_posix()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=timeout)
    else:
        conn = sqlite3.connect(str(DB_PATH), timeout=timeout)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=20000")
        except sqlite3.Error:
            pass
    conn.row_factory = sqlite3.Row
    return conn


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(_DDL)
    # 增量列迁移：dte_source 用于标注 DTE 是“前日递推”还是“月末估算”
    try:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(exchange_daily_quotes)")}
        if "dte_source" not in cols:
            conn.execute("ALTER TABLE exchange_daily_quotes ADD COLUMN dte_source TEXT")
    except sqlite3.Error:
        pass
    # 增量列迁移：期权表 underlying_contract（标的期货合约代码）
    try:
        ocols = {row[1] for row in conn.execute("PRAGMA table_info(exchange_option_daily_quotes)")}
        if "underlying_contract" not in ocols:
            conn.execute("ALTER TABLE exchange_option_daily_quotes ADD COLUMN underlying_contract TEXT")
    except sqlite3.Error:
        pass
    conn.execute(
        "INSERT OR REPLACE INTO exchange_schema_meta(key, value) VALUES(?, ?)",
        ("schema_version", str(SCHEMA_VERSION)),
    )
    conn.commit()


@contextmanager
def open_db(readonly: bool = False, ensure: bool = True):
    conn = connect(readonly=readonly)
    try:
        if ensure and not readonly:
            ensure_schema(conn)
        yield conn
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 写入
# ---------------------------------------------------------------------------

_REQUIRED_FIELDS = (
    "exchange", "symbol", "contract", "trade_date", "exp",
    "price", "settle", "prev_settle", "oi", "volume", "data_source",
)


def normalize_quote_row(row: dict) -> Optional[dict]:
    """把一行行情标准化为表字段；非法价格返回 None。"""
    try:
        exchange = str(row.get("exchange") or "").upper()
        symbol = str(row.get("symbol") or "").upper()
        contract = str(row.get("contract") or "").upper()
        trade_date = str(row.get("trade_date") or "")
        exp = str(row.get("exp") or "")
        if not (exchange and symbol and contract and trade_date and exp):
            return None
        price = _float(row.get("price"))
        settle = _float(row.get("settle"))
        prev_settle = _float(row.get("prev_settle"))
        if price is not None and price <= 0:
            price = None
        if settle is not None and settle <= 0:
            settle = None
        if prev_settle is not None and prev_settle <= 0:
            prev_settle = None
        if price is None and settle is None:
            return None
        oi = _int(row.get("oi"))
        volume = _int(row.get("volume"))
        if oi is None or oi < 0:
            oi = 0
        if volume is None or volume < 0:
            volume = 0
        return {
            "exchange": exchange,
            "symbol": symbol,
            "contract": contract,
            "trade_date": trade_date,
            "exp": exp,
            "dte": _int(row.get("dte")),
            "price": price,
            "settle": settle,
            "prev_settle": prev_settle,
            "oi": oi,
            "volume": volume,
            "chg_pct": _float(row.get("chg_pct")),
            "oi_chg": _int(row.get("oi_chg")),
            "dte_source": row.get("dte_source") or ("exchange" if row.get("dte") is not None else None),
            "is_traded": 1 if volume > 0 else 0,
            "data_source": str(row.get("data_source") or "unknown"),
            "is_eod": 1 if row.get("is_eod", 1) else 0,
            "updated_at": str(row.get("updated_at") or _now_text()),
        }
    except (TypeError, ValueError):
        return None


def insert_quotes(conn: sqlite3.Connection, rows: Iterable[dict]) -> int:
    sql = """
    INSERT OR REPLACE INTO exchange_daily_quotes
    (exchange, symbol, contract, trade_date, exp, dte, price, settle, prev_settle,
     oi, volume, chg_pct, oi_chg, dte_source, is_traded, data_source, is_eod, updated_at)
    VALUES (:exchange, :symbol, :contract, :trade_date, :exp, :dte, :price, :settle,
            :prev_settle, :oi, :volume, :chg_pct, :oi_chg, :dte_source, :is_traded,
            :data_source, :is_eod, :updated_at)
    """
    payload = [r for r in rows if r]
    if not payload:
        return 0
    conn.executemany(sql, payload)
    return len(payload)


def delete_exchange_date(conn: sqlite3.Connection, exchange: str, trade_date: str) -> int:
    cur = conn.execute(
        "DELETE FROM exchange_daily_quotes WHERE exchange=? AND trade_date=?",
        (exchange.upper(), trade_date),
    )
    return cur.rowcount or 0


# ---------------------------------------------------------------------------
# Phase 2：期权 EOD 写入 / 读取 / 主力合约
# ---------------------------------------------------------------------------

def insert_option_quotes(conn: sqlite3.Connection, rows: Iterable[dict]) -> int:
    """幂等写入期权 EOD；行内必须有 exchange/symbol/contract/trade_date/exp/opt_type。"""
    sql = """
    INSERT OR REPLACE INTO exchange_option_daily_quotes
    (exchange, symbol, contract, trade_date, exp, opt_type, strike, price, settle,
     prev_settle, oi, volume, oi_chg, delta, iv, underlying_contract, underlying_price,
     data_source, is_eod, updated_at)
    VALUES (:exchange, :symbol, :contract, :trade_date, :exp, :opt_type, :strike,
            :price, :settle, :prev_settle, :oi, :volume, :oi_chg, :delta, :iv,
            :underlying_contract, :underlying_price, :data_source, :is_eod, :updated_at)
    """
    payload = []
    for r in rows:
        if not r:
            continue
        try:
            payload.append({
                "exchange": str(r.get("exchange") or "").upper(),
                "symbol": str(r.get("symbol") or "").upper(),
                "contract": str(r.get("contract") or "").upper(),
                "trade_date": str(r.get("trade_date") or ""),
                "exp": str(r.get("exp") or ""),
                "opt_type": str(r.get("opt_type") or "").upper(),
                "strike": _float(r.get("strike")),
                "price": _float(r.get("price")),
                "settle": _float(r.get("settle")),
                "prev_settle": _float(r.get("prev_settle")),
                "oi": max(0, _int(r.get("oi")) or 0),
                "volume": max(0, _int(r.get("volume")) or 0),
                "oi_chg": _int(r.get("oi_chg")),
                "delta": _float(r.get("delta")),
                "iv": _float(r.get("iv")),
                "underlying_contract": (
                    str(r.get("underlying_contract") or "").upper() or None
                ),
                "underlying_price": _float(r.get("underlying_price")),
                "data_source": str(r.get("data_source") or "unknown"),
                "is_eod": 1 if r.get("is_eod", 1) else 0,
                "updated_at": str(r.get("updated_at") or _now_text()),
            })
        except (TypeError, ValueError):
            continue
    if not payload:
        return 0
    conn.executemany(sql, payload)
    return len(payload)


def delete_option_date(conn: sqlite3.Connection, exchange: str, trade_date: str) -> int:
    cur = conn.execute(
        "DELETE FROM exchange_option_daily_quotes WHERE exchange=? AND trade_date=?",
        (exchange.upper(), trade_date),
    )
    return cur.rowcount or 0


def set_option_sync_status(
    conn: sqlite3.Connection,
    exchange: str,
    trade_date: str,
    status: str,
    *,
    contract_count: Optional[int] = None,
    symbols: Optional[Sequence[str]] = None,
    error: Optional[str] = None,
    commit: bool = True,
) -> None:
    if status not in VALID_STATUS:
        raise ValueError(f"非法同步状态: {status}")
    conn.execute(
        """
        INSERT OR REPLACE INTO exchange_option_sync_status
        (exchange, trade_date, status, contract_count, symbols, error, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            exchange.upper(), trade_date, status, contract_count,
            ",".join(sorted(set(symbols or []))) or None,
            (error or "")[:2000] or None, _now_text(),
        ),
    )
    if commit:
        conn.commit()


def read_option_date(
    conn: sqlite3.Connection, exchange: str, trade_date: str
) -> List[dict]:
    rows = conn.execute(
        "SELECT * FROM exchange_option_daily_quotes "
        "WHERE exchange=? AND trade_date=? ORDER BY symbol, exp, strike, opt_type",
        (exchange.upper(), trade_date),
    ).fetchall()
    return [dict(r) for r in rows]


def read_option_symbol_history(
    sym: str, conn: Optional[sqlite3.Connection] = None,
    last_n_days: Optional[int] = None,
) -> dict:
    """返回某品种官方期权 EOD 历史，按交易日分组。

    last_n_days: 仅取最近 N 个交易日（API/前端按需查询用，避免全量 23 万行）。
    """
    sym = str(sym or "").upper()
    own = conn is None
    if own:
        conn = connect(readonly=True)
    try:
        if last_n_days:
            rows = conn.execute(
                """
                SELECT * FROM exchange_option_daily_quotes
                WHERE symbol=? AND is_eod=1 AND trade_date IN (
                    SELECT DISTINCT trade_date FROM exchange_option_daily_quotes
                    WHERE symbol=? ORDER BY trade_date DESC LIMIT ?
                )
                ORDER BY trade_date, exp, strike, opt_type
                """,
                (sym, sym, int(last_n_days)),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT * FROM exchange_option_daily_quotes
                WHERE symbol=? AND is_eod=1
                ORDER BY trade_date, exp, strike, opt_type
                """,
                (sym,),
            ).fetchall()
    except sqlite3.Error:
        rows = []
    finally:
        if own:
            conn.close()

    by_date: Dict[str, List[dict]] = {}
    exchange = ""
    for r in rows:
        d = str(r["trade_date"])
        exchange = exchange or str(r["exchange"])
        by_date.setdefault(d, []).append({
            "contract": str(r["contract"]),
            "exp": str(r["exp"]),
            "opt_type": str(r["opt_type"]),
            "strike": _float(r["strike"]),
            "price": _float(r["price"]),
            "settle": _float(r["settle"]),
            "prev_settle": _float(r["prev_settle"]),
            "oi": _int(r["oi"]) or 0,
            "volume": _int(r["volume"]) or 0,
            "oi_chg": _int(r["oi_chg"]),
            "delta": _float(r["delta"]),
            "iv": _float(r["iv"]),
            "underlying_contract": (
                str(r["underlying_contract"]) if "underlying_contract" in r.keys() and r["underlying_contract"] else None
            ),
            "underlying_price": _float(r["underlying_price"]),
            "data_source": str(r["data_source"]),
        })
    dates = sorted(by_date.keys())
    return {
        "symbol": sym,
        "exchange": exchange,
        "first_trade_date": dates[0] if dates else None,
        "last_trade_date": dates[-1] if dates else None,
        "dates": dates,
        "rows": by_date,
        "source": "sqlite_exchange_option_eod",
        "generated_at": _now_text(),
    }


def get_main_contracts(
    trade_date: Optional[str] = None, conn: Optional[sqlite3.Connection] = None
) -> dict:
    """官方主力合约口径：每品种取该交易日期货 EOD 持仓量最大的合约。

    返回 {"trade_date": "...", "symbols": {"CU": {"contract": "CU2701",
          "exp": "2701", "oi": 193653, "exchange": "SHFE"}, ...}}
    未指定 trade_date 时取全库最新完成交易日。
    """
    own = conn is None
    if own:
        conn = connect(readonly=True)
    try:
        if not trade_date:
            row = conn.execute(
                "SELECT MAX(trade_date) FROM exchange_daily_quotes WHERE is_eod=1"
            ).fetchone()
            trade_date = str(row[0]) if row and row[0] else ""
        if not trade_date:
            return {"trade_date": None, "symbols": {}, "source": "sqlite_exchange_eod"}
        rows = conn.execute(
            """
            SELECT q.symbol, q.exchange, q.contract, q.exp, q.oi, q.settle, q.price
            FROM exchange_daily_quotes q
            JOIN exchange_sync_status s
              ON s.exchange=q.exchange AND s.trade_date=q.trade_date
            WHERE q.trade_date=? AND q.is_eod=1
              AND s.status IN ('completed','migrated')
            ORDER BY q.symbol, q.oi DESC
            """,
            (trade_date,),
        ).fetchall()
    except sqlite3.Error:
        rows = []
    finally:
        if own:
            conn.close()

    out: Dict[str, dict] = {}
    for r in rows:
        sym = str(r["symbol"])
        if sym in out:
            continue  # 已按 oi DESC 排序，首条即最大
        oi = _int(r["oi"]) or 0
        if oi <= 0:
            continue
        out[sym] = {
            "contract": str(r["contract"]),
            "exp": str(r["exp"]),
            "oi": oi,
            "exchange": str(r["exchange"]),
            "settle": _float(r["settle"]),
            "close": _float(r["price"]),
        }
    return {
        "trade_date": trade_date,
        "symbols": out,
        "source": "sqlite_exchange_eod",
        "generated_at": _now_text(),
    }


def checksum_rows(rows: Sequence[dict]) -> str:
    """按合约排序后的稳定校验和，用于检测同一交易日数据漂移。"""
    parts = []
    for r in sorted(rows, key=lambda x: (str(x.get("contract")), str(x.get("trade_date")))):
        parts.append("|".join(str(r.get(k)) for k in (
            "contract", "price", "settle", "oi", "volume", "trade_date"
        )))
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()


def set_sync_status(
    conn: sqlite3.Connection,
    exchange: str,
    trade_date: str,
    status: str,
    *,
    contract_count: Optional[int] = None,
    settle_nonnull_ratio: Optional[float] = None,
    oi_eq_vol_ratio: Optional[float] = None,
    checksum: Optional[str] = None,
    error: Optional[str] = None,
    commit: bool = True,
) -> None:
    if status not in VALID_STATUS:
        raise ValueError(f"非法同步状态: {status}")
    conn.execute(
        """
        INSERT OR REPLACE INTO exchange_sync_status
        (exchange, trade_date, status, contract_count, settle_nonnull_ratio,
         oi_eq_vol_ratio, checksum, error, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            exchange.upper(), trade_date, status, contract_count,
            settle_nonnull_ratio, oi_eq_vol_ratio, checksum,
            (error or "")[:2000] or None, _now_text(),
        ),
    )
    if commit:
        conn.commit()


def save_exchange_date(
    conn: sqlite3.Connection,
    exchange: str,
    trade_date: str,
    rows: Sequence[dict],
    *,
    status: str = "completed",
    settle_ratio: Optional[float] = None,
    oi_vol_ratio: Optional[float] = None,
    error: Optional[str] = None,
) -> str:
    """单所单日事务写入：删旧行 -> 写新行 -> 写状态。返回 checksum。"""
    payload = [r for r in rows if r]
    checksum = checksum_rows(payload)
    try:
        conn.execute("BEGIN IMMEDIATE")
        delete_exchange_date(conn, exchange, trade_date)
        insert_quotes(conn, payload)
        set_sync_status(
            conn, exchange, trade_date, status,
            contract_count=len(payload),
            settle_nonnull_ratio=settle_ratio,
            oi_eq_vol_ratio=oi_vol_ratio,
            checksum=checksum,
            error=error,
            commit=False,
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return checksum


# ---------------------------------------------------------------------------
# 读取
# ---------------------------------------------------------------------------

def get_sync_status(
    conn: sqlite3.Connection,
    exchange: Optional[str] = None,
    trade_date: Optional[str] = None,
) -> List[dict]:
    sql = "SELECT * FROM exchange_sync_status WHERE 1=1"
    args: List[str] = []
    if exchange:
        sql += " AND exchange=?"
        args.append(exchange.upper())
    if trade_date:
        sql += " AND trade_date=?"
        args.append(trade_date)
    sql += " ORDER BY trade_date DESC, exchange"
    return [dict(r) for r in conn.execute(sql, args).fetchall()]


def latest_status_by_exchange(conn: sqlite3.Connection) -> Dict[str, dict]:
    out: Dict[str, dict] = {}
    for ex in EXCHANGES:
        row = conn.execute(
            "SELECT * FROM exchange_sync_status WHERE exchange=? ORDER BY trade_date DESC LIMIT 1",
            (ex,),
        ).fetchone()
        if row:
            out[ex] = dict(row)
    return out


def latest_completed_dates(conn: sqlite3.Connection) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for ex in EXCHANGES:
        row = conn.execute(
            """
            SELECT trade_date FROM exchange_sync_status
            WHERE exchange=? AND status IN ('completed','migrated')
            ORDER BY trade_date DESC LIMIT 1
            """,
            (ex,),
        ).fetchone()
        if row:
            out[ex] = row["trade_date"]
    return out


def read_exchange_date(
    conn: sqlite3.Connection, exchange: str, trade_date: str
) -> List[dict]:
    rows = conn.execute(
        "SELECT * FROM exchange_daily_quotes WHERE exchange=? AND trade_date=? ORDER BY symbol, exp",
        (exchange.upper(), trade_date),
    ).fetchall()
    return [dict(r) for r in rows]


def read_symbol_history(sym: str, conn: Optional[sqlite3.Connection] = None) -> dict:
    """返回某品种的官方 EOD 历史，结构对齐前端 hist.js。

    {
      "symbol": "P", "exchange": "DCE",
      "first_trade_date": "...", "last_trade_date": "...",
      "dates": [...],
      "rows": {"2025-01-02": [{exp, dte, price, prev, oi, oi_prev, chg_pct,
                               oi_chg, settle, volume, is_traded}, ...]},
      "source": "sqlite_exchange_eod"
    }
    """
    sym = str(sym or "").upper()
    own = conn is None
    if own:
        conn = connect(readonly=True)
    try:
        rows = conn.execute(
            """
            SELECT q.* FROM exchange_daily_quotes q
            JOIN exchange_sync_status s
              ON s.exchange=q.exchange AND s.trade_date=q.trade_date
            WHERE q.symbol=?
              AND s.status IN ('completed','migrated')
              AND q.is_eod=1
            ORDER BY q.trade_date, q.exp
            """,
            (sym,),
        ).fetchall()
    except sqlite3.Error:
        rows = []
    finally:
        if own:
            conn.close()

    by_date: Dict[str, List[dict]] = {}
    exchange = ""
    prev_close: Dict[str, float] = {}
    prev_oi: Dict[str, int] = {}
    prev_date = ""
    for r in rows:
        d = str(r["trade_date"])
        if d != prev_date:
            prev_date = d
        exchange = exchange or str(r["exchange"])
        exp = str(r["exp"])
        settle = _float(r["settle"])
        price = _float(r["price"])
        px = price if price is not None else settle
        prev = _float(r["prev_settle"])
        if prev is None:
            prev = prev_close.get(exp)
        oi = _int(r["oi"]) or 0
        oi_prev = prev_oi.get(exp)
        row = {
            "exp": exp,
            "dte": _int(r["dte"]),
            "price": px,
            "prev": prev,
            "oi": oi,
            "oi_prev": oi_prev,
            "chg_pct": _float(r["chg_pct"]),
            "oi_chg": _int(r["oi_chg"]) if r["oi_chg"] is not None else (
                (oi - oi_prev) if oi_prev is not None else None
            ),
            "settle": settle,
            "volume": _int(r["volume"]) or 0,
            "is_traded": bool(r["is_traded"]),
            "dte_src": r["dte_source"] if "dte_source" in r.keys() else None,
        }
        by_date.setdefault(d, []).append(row)
        if settle is not None:
            prev_close[exp] = settle
        prev_oi[exp] = oi

    dates = sorted(by_date.keys())
    for arr in by_date.values():
        arr.sort(key=lambda x: (x.get("dte") if x.get("dte") is not None else 9999, x.get("exp") or ""))
    return {
        "symbol": sym,
        "exchange": exchange,
        "first_trade_date": dates[0] if dates else None,
        "last_trade_date": dates[-1] if dates else None,
        "dates": dates,
        "rows": by_date,
        "source": "sqlite_exchange_eod",
        "generated_at": _now_text(),
    }


def read_symbol_dates(sym: str) -> List[str]:
    try:
        with open_db(readonly=True, ensure=False) as conn:
            rows = conn.execute(
                "SELECT DISTINCT trade_date FROM exchange_daily_quotes WHERE symbol=? ORDER BY trade_date",
                (str(sym or "").upper(),),
            ).fetchall()
        return [str(r[0]) for r in rows]
    except sqlite3.Error:
        return []


def contract_count_median(
    conn: sqlite3.Connection, exchange: str, before_date: str, n: int = BASELINE_DAYS
) -> Tuple[Optional[float], List[int]]:
    rows = conn.execute(
        """
        SELECT trade_date, MAX(contract_count) AS cnt
        FROM exchange_sync_status
        WHERE exchange=? AND trade_date < ? AND status IN ('completed','migrated')
        GROUP BY trade_date
        ORDER BY trade_date DESC LIMIT ?
        """,
        (exchange.upper(), before_date, int(n)),
    ).fetchall()
    counts = [int(r["cnt"]) for r in rows if r["cnt"] is not None]
    if not counts:
        return None, []
    return float(statistics.median(counts)), counts


# ---------------------------------------------------------------------------
# 就绪度门禁
# ---------------------------------------------------------------------------

def evaluate_readiness(
    conn: sqlite3.Connection,
    exchange: str,
    trade_date: str,
    rows: Sequence[dict],
    *,
    schema_ok: bool = True,
    schema_error: str = "",
    settle_ratio_min: float = READY_SETTLE_RATIO,
    contract_ratio_min: float = READY_CONTRACT_RATIO,
    oi_vol_ratio_max: float = READY_OI_VOL_RATIO,
) -> Tuple[bool, dict]:
    """四项就绪度校验；任一不通过返回 ok=False 与失败原因。"""
    total = len(rows)
    settle_ok = sum(1 for r in rows if _float(r.get("settle")) and _float(r.get("settle")) > 0)
    settle_ratio = (settle_ok / total) if total else 0.0

    nonzero = [r for r in rows if (_int(r.get("volume")) or 0) > 0]
    anomalies = sum(
        1 for r in nonzero
        if (_int(r.get("oi")) or 0) == (_int(r.get("volume")) or 0)
    )
    oi_vol_ratio = (anomalies / len(nonzero)) if nonzero else 0.0

    median, sample = contract_count_median(conn, exchange, trade_date)
    contract_ok = True
    if median is not None and median > 0:
        contract_ok = total >= median * contract_ratio_min

    reasons: List[str] = []
    if not schema_ok:
        reasons.append(f"schema_drift: {schema_error or '字段不完整'}")
    if total <= 0:
        reasons.append("no_rows")
    if settle_ratio < settle_ratio_min:
        reasons.append(f"settle_ratio {settle_ratio:.1%} < {settle_ratio_min:.0%}")
    if not contract_ok:
        reasons.append(f"contract_count {total} < {contract_ratio_min:.0%} x median {median:.1f}")
    if oi_vol_ratio >= oi_vol_ratio_max:
        reasons.append(f"oi_eq_volume_ratio {oi_vol_ratio:.2%} >= {oi_vol_ratio_max:.0%}")

    details = {
        "exchange": exchange.upper(),
        "tradeDate": trade_date,
        "contractCount": total,
        "settleRatio": round(settle_ratio, 6),
        "oiEqVolRatio": round(oi_vol_ratio, 6),
        "baselineMedian": round(median, 2) if median is not None else None,
        "baselineSample": sample,
        "schemaOk": bool(schema_ok),
        "reasons": reasons,
    }
    return (not reasons), details


# ---------------------------------------------------------------------------
# 数据库签名（供 8765 ETag / 缓存失效）
# ---------------------------------------------------------------------------

def db_signature() -> str:
    parts: List[str] = []
    for suffix in ("", "-wal"):
        path = Path(str(DB_PATH) + suffix)
        try:
            st = path.stat()
            parts.append(f"{suffix}:{st.st_mtime_ns}:{st.st_size}")
        except OSError:
            parts.append(f"{suffix}:missing")
    return hashlib.sha1("|".join(parts).encode("utf-8")).hexdigest()


def _float(value) -> Optional[float]:
    try:
        f = float(value)
        return f if f == f and abs(f) != float("inf") else None
    except (TypeError, ValueError):
        return None


def _int(value) -> Optional[int]:
    try:
        if value is None or value == "":
            return None
        return int(round(float(value)))
    except (TypeError, ValueError):
        return None


def status_summary() -> dict:
    """数据库概览：各交易所最新日期、行数、待处理状态。"""
    with open_db(readonly=True, ensure=False) as conn:
        try:
            total = conn.execute("SELECT COUNT(*) FROM exchange_daily_quotes").fetchone()[0]
            symbols = conn.execute(
                "SELECT COUNT(DISTINCT symbol) FROM exchange_daily_quotes"
            ).fetchone()[0]
            latest = latest_completed_dates(conn)
            pending = conn.execute(
                "SELECT COUNT(*) FROM exchange_sync_status WHERE status IN ('pending_eod','failed','pending_review')"
            ).fetchone()[0]
        except sqlite3.Error:
            return {"ok": False, "error": "schema_missing"}
    return {
        "ok": True,
        "db": str(DB_PATH),
        "rows": int(total),
        "symbols": int(symbols),
        "latestByExchange": latest,
        "pendingCount": int(pending),
        "schemaVersion": SCHEMA_VERSION,
    }


if __name__ == "__main__":
    import sys

    if sys.platform == "win32":
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    print(json.dumps(status_summary(), ensure_ascii=False, indent=2))
