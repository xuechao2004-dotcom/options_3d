# -*- coding: utf-8 -*-
"""历史期权曲面构建器：原始日行情 -> surface_hist/YYYYMMDD/{SYM}.json + IV 日表。

输入：
  data/opt_hist/YYYYMMDD/{SHFE,INE,CZCE,DCE,GFEX}.json.gz（opt_hist_download.py 产物）
  data/ts/ts_snapshots.sqlite3 -> exchange_daily_quotes（期货 EOD，用于 forward）

输出：
  surface_hist/YYYYMMDD/{SYM}.json          与 surface_snapshots/{SYM}_{DATE}.json 同构
  surface_hist/YYYYMMDD/_build.json         当日构建清单
  data/ts/option_hist.sqlite3               contract_meta / iv_daily / build_status

口径（与实盘 options_bridge 完全一致，禁止改动）：
  - 到期日：合约在两年归档中最后一次出现日（已到期）；期末仍在挂牌的用交易所规则推算。
  - DTE：dte=自然日；tradingDte=交易日；timeYears=tradingDte/244。
  - forward：优先期货 EOD 收盘价（缺失用结算价），再退化到 Put-Call Parity（标注来源）。
  - IV：OTM 侧（K>=F 用 Call，K<F 用 Put），收盘价优先、缺失用结算价，BAW/B76 反推 [0.02,2.50]。
  - 行权价只用当日真实挂牌；bid/ask 历史缺失写 null，不伪造。

用法：
  python maintenance/build_opt_surfaces.py --start 2024-12-02 --end 2026-12-07
  python maintenance/build_opt_surfaces.py --date 2026-12-07 --force
  python maintenance/build_opt_surfaces.py --symbol P,M,SR
"""

from __future__ import annotations

import argparse
import calendar as _calendar
import glob as _glob
import gzip
import json
import math
import os
import sqlite3
import sys
import time
from collections import defaultdict
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from core_common import instrument_master as im  # noqa: E402
from core_common import option_pricing as pricing  # noqa: E402
from core_common import trading_calendar as cal  # noqa: E402
from maintenance import safe_io  # noqa: E402

OPT_HIST_DIR = BASE_DIR / "data" / "opt_hist"
SURFACE_HIST_DIR = BASE_DIR / "surface_hist"
FUTURES_DB = BASE_DIR / "data" / "ts" / "ts_snapshots.sqlite3"
OPT_DB = BASE_DIR / "data" / "ts" / "option_hist.sqlite3"
LOG_DIR = BASE_DIR / "logs"
LOG_PATH = LOG_DIR / "build_opt_surfaces.log"

EXCHANGES = ("SHFE", "INE", "CZCE", "DCE", "GFEX")
RISK_FREE = 0.018
ANNUAL_BASIS = 244
MAX_EXPIRIES = 6
MIN_STRIKES = 3

STYLE_BY_SYMBOL: Dict[str, str] = {}
EXCHANGE_BY_SYMBOL: Dict[str, str] = {}
NAME_BY_SYMBOL: Dict[str, str] = {}
for _sym, _name, _ex, _mult, _style in im.OPTION_PRODUCTS:
    STYLE_BY_SYMBOL[_sym] = _style
    EXCHANGE_BY_SYMBOL[_sym] = _ex
    NAME_BY_SYMBOL[_sym] = _name


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class Logger:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)

    def log(self, msg: str, level: str = "INFO") -> None:
        line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] [{level}] {msg}"
        print(line, flush=True)
        try:
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass


# ---------------------------------------------------------------------------
# 交易日 / 到期日
# ---------------------------------------------------------------------------

def _parse_day(text: str) -> date:
    t = str(text or "").strip()
    for fmt in ("%Y-%m-%d", "%Y%m%d", "%Y/%m/%d"):
        try:
            return datetime.strptime(t, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"非法日期: {text!r}")


def estimate_expiry(exp: str, exchange: str, symbol: str) -> date:
    """按交易所规则推算到期日；与 options_bridge.estimate_expiry_info 保持同一规则。"""
    yr = 2000 + int(exp[:2])
    mo = int(exp[2:4])
    exp_mo = mo - 1 if mo > 1 else 12
    exp_yr = yr if mo > 1 else yr - 1
    last_day = _calendar.monthrange(exp_yr, exp_mo)[1]
    tdays = [
        date(exp_yr, exp_mo, day)
        for day in range(1, last_day + 1)
        if cal.is_trading_day(date(exp_yr, exp_mo, day))
    ]
    if not tdays:
        return date(exp_yr, exp_mo, min(7, last_day))
    ex = str(exchange).upper()
    prod = str(symbol).upper()
    if ex == "DCE":
        return tdays[min(11, len(tdays) - 1)]
    if ex == "CZCE":
        early = [d for d in tdays if d.day <= 15]
        pool = early or tdays
        return pool[max(0, len(pool) - 3)]
    if ex == "GFEX":
        return tdays[min(4, len(tdays) - 1)]
    if ex == "INE":
        if prod == "SC":
            return tdays[max(0, len(tdays) - 13)]
        if prod == "LU":
            return tdays[max(0, len(tdays) - 10)]
        return tdays[max(0, len(tdays) - 5)]
    if ex == "SHFE":
        return tdays[max(0, len(tdays) - 5)]
    return tdays[min(4, len(tdays) - 1)]


# ---------------------------------------------------------------------------
# 原始数据扫描
# ---------------------------------------------------------------------------

def list_days() -> List[str]:
    if not OPT_HIST_DIR.is_dir():
        return []
    days = []
    for p in OPT_HIST_DIR.iterdir():
        if not p.is_dir() or not (p.name.isdigit() and len(p.name) == 8):
            continue
        if any((p / f"{ex}.json.gz").exists() for ex in EXCHANGES):
            days.append(p.name)
    return sorted(days)


def load_day(day: str, exchanges: Sequence[str] = EXCHANGES) -> List[dict]:
    rows: List[dict] = []
    for ex in exchanges:
        p = OPT_HIST_DIR / day / f"{ex}.json.gz"
        if not p.exists():
            continue
        try:
            with gzip.open(p, "rt", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list):
                rows.extend(data)
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"读取 {p} 失败: {exc}") from exc
    return rows


def load_exchange_last_day(days: Sequence[str]) -> Dict[str, str]:
    """每个交易所最后一个有数据的交易日（用于判断合约是否仍在挂牌）。"""
    last: Dict[str, str] = {}
    for day in days:
        for ex in EXCHANGES:
            p = OPT_HIST_DIR / day / f"{ex}.json.gz"
            if p.exists() and p.stat().st_size > 20:
                last[ex] = day
    return last


def load_official_expiry_map() -> Dict[Tuple[str, str, str], str]:
    """读取 options_bridge 落盘的 CTP 官方到期日缓存（最新一份）。

    键: (EXCHANGE, SYMBOL, exp4) -> 'YYYY-MM-DD'；缺失时返回空 dict，调用方回退规则推算。
    仅用于期末仍在挂牌的合约，已到期合约仍以 last_seen 为准。
    """
    files = sorted(_glob.glob(str(BASE_DIR / "macro_cache" / "ctp_expiry_map_*.json")))
    if not files:
        return {}
    try:
        with open(files[-1], "r", encoding="utf-8") as f:
            raw = json.load(f)
    except Exception:
        return {}
    out: Dict[Tuple[str, str, str], str] = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            parts = str(k).split("|", 2)
            if len(parts) == 3 and v:
                out[(parts[0].upper(), parts[1].upper(), parts[2])] = str(v)
    return out


def build_contract_meta(days: Sequence[str], log: Logger) -> Dict[Tuple[str, str], dict]:
    """扫描全部原始日文件，产出合约元数据与到期日。"""
    meta: Dict[Tuple[str, str], dict] = {}
    last_day_by_ex = load_exchange_last_day(days)
    official_map = load_official_expiry_map()
    if official_map:
        log.log(f"[元数据] 已加载 CTP 官方到期日 {len(official_map)} 条（最新缓存）")
    t0 = time.time()

    for i, day in enumerate(days, 1):
        rows = load_day(day)
        for r in rows:
            ex = str(r.get("exchange") or "").upper()
            contract = str(r.get("contract") or "").upper()
            if not ex or not contract:
                continue
            key = (ex, contract)
            m = meta.get(key)
            if m is None:
                meta[key] = {
                    "exchange": ex,
                    "symbol": str(r.get("symbol") or "").upper(),
                    "contract": contract,
                    "exp": str(r.get("exp") or ""),
                    "cp": str(r.get("cp") or ""),
                    "strike": float(r.get("strike") or 0.0),
                    "underlying": str(r.get("underlying") or "").upper(),
                    "first_seen": day,
                    "last_seen": day,
                }
            else:
                if day < m["first_seen"]:
                    m["first_seen"] = day
                if day > m["last_seen"]:
                    m["last_seen"] = day
        if i % 50 == 0 or i == len(days):
            log.log(f"[元数据] {i}/{len(days)} 日 · 合约 {len(meta)} 个 · {time.time() - t0:.1f}s")

    last_day_all = days[-1] if days else ""
    rule_mismatch = 0
    official_used = 0
    for (ex, contract), m in meta.items():
        sym = m["symbol"]
        exp = m["exp"]
        rule_exp = estimate_expiry(exp, ex, sym) if len(exp) == 4 else None
        ex_last = last_day_by_ex.get(ex, last_day_all)
        if m["last_seen"] < ex_last:
            expiry = _parse_day(m["last_seen"])
            source = "last_seen"
            if rule_exp and abs((expiry - rule_exp).days) > 7:
                rule_mismatch += 1
        else:
            official = official_map.get((ex, sym, exp))
            if official:
                try:
                    expiry = _parse_day(official)
                    source = "official"
                    official_used += 1
                except ValueError:
                    expiry = rule_exp or _parse_day(m["last_seen"])
                    source = "rule" if rule_exp else "last_seen"
            else:
                expiry = rule_exp or _parse_day(m["last_seen"])
                source = "rule" if rule_exp else "last_seen"
        m["expiry_date"] = expiry.isoformat()
        m["expiry_source"] = source

    if rule_mismatch:
        log.log(f"[元数据] 提示：{rule_mismatch} 个已到期合约的 last_seen 与规则推算相差 >7 天"
                f"（可能为提前摘牌/数据缺口，已按 last_seen 为准）", "WARN")
    log.log(f"[元数据] 完成：{len(meta)} 个合约（期末在挂 official={official_used}），用时 {time.time() - t0:.1f}s")
    return meta


# ---------------------------------------------------------------------------
# 期货 forward
# ---------------------------------------------------------------------------

def load_futures_day(day: str, conn: sqlite3.Connection) -> Dict[Tuple[str, str], dict]:
    iso = f"{day[:4]}-{day[4:6]}-{day[6:8]}"
    out: Dict[Tuple[str, str], dict] = {}
    try:
        cur = conn.execute(
            "SELECT exchange, contract, price, settle, oi FROM exchange_daily_quotes "
            "WHERE trade_date = ?",
            (iso,),
        )
        for ex, contract, price, settle, oi in cur:
            out[(str(ex).upper(), str(contract).upper())] = {
                "price": price, "settle": settle, "oi": oi,
            }
    except sqlite3.Error:
        return {}
    return out


def _px(row: Optional[dict]) -> Optional[float]:
    if not row:
        return None
    for key in ("close", "settle"):
        v = row.get(key)
        if v is not None and float(v) > 0:
            return float(v)
    return None


# ---------------------------------------------------------------------------
# 曲面构建
# ---------------------------------------------------------------------------

def build_symbol_surface(
    day: str,
    symbol: str,
    rows: List[dict],
    fut_map: Dict[Tuple[str, str], dict],
    meta: Dict[Tuple[str, str], dict],
) -> Optional[dict]:
    style = STYLE_BY_SYMBOL.get(symbol, "AMERICAN")
    r = RISK_FREE
    day_d = _parse_day(day)

    # 按 underlying（期货合约）分组
    by_exp: Dict[str, List[dict]] = defaultdict(list)
    for row in rows:
        und = str(row.get("underlying") or "").upper()
        if und:
            by_exp[und].append(row)
    if not by_exp:
        return None

    expiries: List[dict] = []
    fwd_sources: Dict[str, int] = defaultdict(int)

    for und, items in by_exp.items():
        m0 = meta.get((str(items[0].get("exchange") or "").upper(), str(items[0].get("contract") or "").upper()))
        if not m0:
            continue
        exp_date = _parse_day(m0["expiry_date"])
        dte = (exp_date - day_d).days
        trd_dte = cal.count_trading_days(day_d, exp_date)
        if dte < 0 or trd_dte <= 0:
            continue
        time_years = round(trd_dte / ANNUAL_BASIS, 6)

        fut = fut_map.get((m0["exchange"], und))
        forward = None
        fwd_source = ""
        if fut:
            if fut.get("price") and float(fut["price"]) > 0:
                forward = float(fut["price"])
                fwd_source = "exchange_eod_futures"
            elif fut.get("settle") and float(fut["settle"]) > 0:
                forward = float(fut["settle"])
                fwd_source = "exchange_eod_futures_settle"

        # 同一行权价的 Call/Put 合并
        strikes: Dict[float, dict] = {}
        for row in items:
            k = float(row.get("strike") or 0)
            if k <= 0:
                continue
            cp = str(row.get("cp") or "").upper()
            if cp not in ("C", "P"):
                continue
            slot = strikes.setdefault(k, {"C": None, "P": None})
            slot[cp] = row

        if forward is None:
            cands = []
            for k, slot in strikes.items():
                c_px = _px(slot["C"])
                p_px = _px(slot["P"])
                if c_px and p_px:
                    cands.append((abs(c_px - p_px), k + (c_px - p_px) * math.exp(r * time_years)))
            if cands:
                cands.sort(key=lambda x: x[0])
                forward = round(float(sorted(v for _, v in cands[:3])[len(cands[:3]) // 2]), 2)
                fwd_source = "put_call_parity"

        if not forward or forward <= 0:
            continue
        fwd_sources[fwd_source] += 1

        out_strikes: List[dict] = []
        for k in sorted(strikes):
            slot = strikes[k]
            cp = "C" if k >= forward else "P"
            row = slot.get(cp)
            if not row:
                continue
            px = _px(row)
            if not px:
                continue
            iv = pricing.implied_vol(px, forward, k, time_years, r, cp, style)
            if iv is None:
                continue
            c_row, p_row = slot.get("C"), slot.get("P")
            call_oi = int(c_row.get("oi") or 0) if c_row else 0
            put_oi = int(p_row.get("oi") or 0) if p_row else 0
            vol = int((c_row.get("volume") or 0) if c_row else 0) + int((p_row.get("volume") or 0) if p_row else 0)
            px_source = "close" if (row.get("close") is not None and float(row["close"]) > 0) else "settle"
            out_strikes.append({
                "strike": k,
                "cp": cp,
                "callOI": call_oi,
                "putOI": put_oi,
                "vol": vol,
                "iv": iv,
                "bidIv": None,
                "askIv": None,
                "spreadIv": None,
                "bidPx": None,
                "askPx": None,
                "lastPx": px,
                "pxSource": px_source,
                "vega": pricing.compute_vega_b76(forward, k, time_years, r, iv),
            })

        if len(out_strikes) < MIN_STRIKES:
            continue

        fut_oi = int(fut.get("oi") or 0) if fut else 0
        expiries.append({
            "contract": und,
            "expiryDate": m0["expiry_date"],
            "dte": dte,
            "tradingDte": trd_dte,
            "timeYears": time_years,
            "forward": forward,
            "forwardSource": fwd_source,
            "optionStyle": style,
            "strikes": out_strikes,
            "_fut_oi": fut_oi,
            "_expiry_source": m0.get("expiry_source", ""),
        })

    if not expiries:
        return None

    expiries.sort(key=lambda e: (e["dte"], e["contract"]))
    expiries = expiries[:MAX_EXPIRIES]

    # 主力：优先期货 OI 最大；缺失时用期权总持仓最大
    def _oi_rank(e: dict) -> Tuple[int, int]:
        opt_oi = sum(s["callOI"] + s["putOI"] for s in e["strikes"])
        return (e.get("_fut_oi") or 0, opt_oi)

    main_idx = max(range(len(expiries)), key=lambda i: _oi_rank(expiries[i]))
    for i, e in enumerate(expiries):
        e["is_main"] = i == main_idx

    total_points = sum(len(e["strikes"]) for e in expiries)
    return {
        "symbol": symbol,
        "name": NAME_BY_SYMBOL.get(symbol, symbol),
        "exchange": EXCHANGE_BY_SYMBOL.get(symbol, ""),
        "tradingDay": day,
        "kind": "eod_hist",
        "savedAt": _now(),
        "riskFreeRate": r,
        "optionStyle": style,
        "annualBasis": ANNUAL_BASIS,
        "expiries": expiries,
        "meta": {
            "source": "exchange_option_eod",
            "pxPolicy": "close_first_settle_fallback",
            "forwardSources": dict(fwd_sources),
            "expiries": len(expiries),
            "points": total_points,
        },
    }


def _clean_for_output(surface: dict) -> dict:
    """移除内部字段（_fut_oi/_expiry_source），保持与实盘归档同构。"""
    out = dict(surface)
    expiries = []
    for e in surface.get("expiries") or []:
        e2 = {k: v for k, v in e.items() if not k.startswith("_")}
        expiries.append(e2)
    out["expiries"] = expiries
    return out


def front_atm_iv(expiries: List[dict]) -> Optional[float]:
    if not expiries:
        return None
    front = expiries[0]
    f = front.get("forward")
    strikes = front.get("strikes") or []
    if not f or not strikes:
        return None
    best = min(strikes, key=lambda s: abs(float(s.get("strike") or 0) - float(f)))
    return best.get("iv")


def main_atm_iv(expiries: List[dict]) -> Optional[float]:
    for e in expiries:
        if e.get("is_main"):
            f = e.get("forward")
            strikes = e.get("strikes") or []
            if not f or not strikes:
                return None
            best = min(strikes, key=lambda s: abs(float(s.get("strike") or 0) - float(f)))
            return best.get("iv")
    return None


# ---------------------------------------------------------------------------
# SQLite
# ---------------------------------------------------------------------------

_DDL = """
CREATE TABLE IF NOT EXISTS contract_meta (
    exchange      TEXT NOT NULL,
    contract      TEXT NOT NULL,
    symbol        TEXT NOT NULL,
    exp           TEXT NOT NULL,
    cp            TEXT,
    strike        REAL,
    underlying    TEXT,
    first_seen    TEXT,
    last_seen     TEXT,
    expiry_date   TEXT,
    expiry_source TEXT,
    PRIMARY KEY (exchange, contract)
);

CREATE TABLE IF NOT EXISTS iv_daily (
    symbol           TEXT NOT NULL,
    trade_date       TEXT NOT NULL,
    front_contract   TEXT,
    front_dte        INTEGER,
    front_atm_iv     REAL,
    main_contract    TEXT,
    main_dte         INTEGER,
    main_atm_iv      REAL,
    updated_at       TEXT NOT NULL,
    PRIMARY KEY (symbol, trade_date)
);

CREATE TABLE IF NOT EXISTS build_status (
    trade_date    TEXT NOT NULL,
    symbol        TEXT NOT NULL,
    status        TEXT NOT NULL,
    expiries      INTEGER,
    points        INTEGER,
    error         TEXT,
    updated_at    TEXT NOT NULL,
    PRIMARY KEY (trade_date, symbol)
);

CREATE INDEX IF NOT EXISTS idx_iv_daily_symbol ON iv_daily(symbol, trade_date);
CREATE INDEX IF NOT EXISTS idx_build_status_date ON build_status(trade_date);
"""


def open_opt_db() -> sqlite3.Connection:
    OPT_DB.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(OPT_DB), timeout=20.0)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=20000")
    conn.executescript(_DDL)
    conn.commit()
    return conn


def write_contract_meta(conn: sqlite3.Connection, meta: Dict[Tuple[str, str], dict]) -> None:
    # 增量 upsert：单日构建不应删除其他月份仍在沿用的合约元数据
    conn.executemany(
        "INSERT OR REPLACE INTO contract_meta (exchange, contract, symbol, exp, cp, strike, underlying, "
        "first_seen, last_seen, expiry_date, expiry_source) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        [
            (m["exchange"], m["contract"], m["symbol"], m["exp"], m["cp"], m["strike"],
             m["underlying"], m["first_seen"], m["last_seen"], m["expiry_date"], m["expiry_source"])
            for m in meta.values()
        ],
    )
    conn.commit()


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

def _default_days(start: str, end: str) -> List[str]:
    all_days = list_days()
    if not all_days:
        return []
    s = _parse_day(start) if start else _parse_day(all_days[0])
    e = _parse_day(end) if end else _parse_day(all_days[-1])
    return [d for d in all_days if s.strftime("%Y%m%d") <= d <= e.strftime("%Y%m%d")]


def run(
    days: Sequence[str],
    symbols: Sequence[str],
    *,
    force: bool = False,
    skip_existing: bool = False,
    limit_days: int = 0,
    rebuild_meta: bool = True,
    log: Optional[Logger] = None,
) -> dict:
    log = log or Logger(LOG_PATH)
    if not days:
        return {"ok": False, "reason": "no_days", "days": 0, "symbols": 0, "points": 0, "errors": 0}
    todo_days = list(days[:limit_days] if limit_days and limit_days > 0 else days)

    if rebuild_meta or not OPT_DB.exists():
        meta = build_contract_meta(todo_days, log)
    else:
        meta = {}
        log.log("[元数据] 跳过重建（--reuse-meta），仅使用 SQLite 现有 contract_meta")

    conn = open_opt_db()
    if meta:
        write_contract_meta(conn, meta)
    else:
        meta = {}
        try:
            for row in conn.execute(
                "SELECT exchange, contract, symbol, exp, cp, strike, underlying, first_seen, last_seen, "
                "expiry_date, expiry_source FROM contract_meta"
            ):
                meta[(row[0], row[1])] = {
                    "exchange": row[0], "contract": row[1], "symbol": row[2], "exp": row[3],
                    "cp": row[4], "strike": row[5] or 0.0, "underlying": row[6] or "",
                    "first_seen": row[7], "last_seen": row[8],
                    "expiry_date": row[9], "expiry_source": row[10],
                }
        except sqlite3.Error:
            meta = {}

    fut_conn = None
    if FUTURES_DB.exists():
        fut_conn = sqlite3.connect(f"file:{FUTURES_DB.as_posix()}?mode=ro", uri=True, timeout=20.0)

    symbol_set = {s.upper() for s in symbols} if symbols else None
    stats = {
        "ok": True, "days": 0, "symbols": 0, "points": 0, "errors": 0,
        "skipped": 0, "noData": 0, "startedAt": _now(), "elapsedSec": 0,
    }
    t_all = time.time()

    try:
        for idx, day in enumerate(todo_days, 1):
            t0 = time.time()
            try:
                rows = load_day(day)
            except Exception as exc:  # noqa: BLE001
                stats["errors"] += 1
                log.log(f"[构建] {day} 读取失败: {exc}", "ERROR")
                continue

            fut_map = load_futures_day(day, fut_conn) if fut_conn else {}
            by_sym: Dict[str, List[dict]] = defaultdict(list)
            for r in rows:
                sym = str(r.get("symbol") or "").upper()
                if not sym or (symbol_set and sym not in symbol_set):
                    continue
                by_sym[sym].append(r)

            day_dir = SURFACE_HIST_DIR / day
            day_dir.mkdir(parents=True, exist_ok=True)
            day_manifest: Dict[str, dict] = {}
            day_points = 0
            ok_cnt = 0

            for sym in sorted(by_sym):
                out_path = day_dir / f"{sym}.json"
                if skip_existing and not force and out_path.exists() and out_path.stat().st_size > 100:
                    stats["skipped"] += 1
                    day_manifest[sym] = {"status": "cached", "expiries": 0, "points": 0}
                    continue
                try:
                    surf = build_symbol_surface(day, sym, by_sym[sym], fut_map, meta)
                    if not surf or not surf.get("expiries"):
                        stats["noData"] += 1
                        day_manifest[sym] = {"status": "no_data", "expiries": 0, "points": 0}
                        conn.execute(
                            "INSERT OR REPLACE INTO build_status VALUES (?,?,?,?,?,?,?)",
                            (day, sym, "no_data", 0, 0, "", _now()),
                        )
                        continue
                    clean = _clean_for_output(surf)
                    ok = safe_io.atomic_save_json(
                        out_path, clean,
                        validator=safe_io.make_validator(required_keys=("symbol", "tradingDay", "expiries")),
                        indent=None,
                    )
                    if not ok:
                        raise RuntimeError(f"atomic_save_json 失败: {out_path}")
                    n_exp = len(clean["expiries"])
                    n_pts = int(clean["meta"]["points"])
                    day_points += n_pts
                    ok_cnt += 1
                    stats["points"] += n_pts
                    day_manifest[sym] = {"status": "ok", "expiries": n_exp, "points": n_pts}
                    iv_front = front_atm_iv(clean["expiries"])
                    iv_main = main_atm_iv(clean["expiries"])
                    fexp = clean["expiries"][0]
                    mexp = next((e for e in clean["expiries"] if e.get("is_main")), fexp)
                    conn.execute(
                        "INSERT OR REPLACE INTO iv_daily VALUES (?,?,?,?,?,?,?,?,?)",
                        (sym, day, fexp.get("contract"), int(fexp.get("tradingDte") or 0), iv_front,
                         mexp.get("contract"), int(mexp.get("tradingDte") or 0), iv_main, _now()),
                    )
                    conn.execute(
                        "INSERT OR REPLACE INTO build_status VALUES (?,?,?,?,?,?,?)",
                        (day, sym, "ok", n_exp, n_pts, "", _now()),
                    )
                except Exception as exc:  # noqa: BLE001
                    stats["errors"] += 1
                    day_manifest[sym] = {"status": "error", "error": f"{type(exc).__name__}: {exc}"}
                    conn.execute(
                        "INSERT OR REPLACE INTO build_status VALUES (?,?,?,?,?,?,?)",
                        (day, sym, "error", 0, 0, f"{type(exc).__name__}: {exc}", _now()),
                    )
                    log.log(f"[构建] {day} {sym} 失败: {type(exc).__name__}: {exc}", "ERROR")
            conn.commit()

            safe_io.atomic_save_json(
                day_dir / "_build.json",
                {
                    "trade_date": day,
                    "generatedAt": _now(),
                    "symbolsOk": ok_cnt,
                    "symbolsTotal": len(by_sym),
                    "points": day_points,
                    "detail": day_manifest,
                },
            )
            stats["days"] += 1
            stats["symbols"] += ok_cnt
            log.log(f"[构建] {day} {ok_cnt}/{len(by_sym)} 品种 · {day_points} 点 · {time.time() - t0:.1f}s")
            if idx % 20 == 0:
                log.log(f"[构建] 进度 {idx}/{len(todo_days)} · 累计 {stats['points']} 点 · "
                        f"{time.time() - t_all:.0f}s")
    finally:
        try:
            conn.execute("PRAGMA optimize")
            conn.commit()
        except sqlite3.Error:
            pass
        conn.close()
        if fut_conn is not None:
            fut_conn.close()

    stats["elapsedSec"] = round(time.time() - t_all, 1)
    stats["finishedAt"] = _now()
    stats["ok"] = stats["errors"] == 0
    return stats


def main(argv: Optional[Sequence[str]] = None) -> int:
    if sys.platform == "win32":
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    parser = argparse.ArgumentParser(description="历史期权曲面构建器")
    parser.add_argument("--start", default="", help="起始 YYYY-MM-DD（默认最早原始日）")
    parser.add_argument("--end", default="", help="结束 YYYY-MM-DD（默认最晚原始日）")
    parser.add_argument("--date", default="", help="单日 YYYY-MM-DD")
    parser.add_argument("--symbol", default="", help="逗号分隔品种，如 P,M,SR（默认全部）")
    parser.add_argument("--force", action="store_true", help="已存在曲面也重建")
    parser.add_argument("--skip-existing", action="store_true", help="跳过已存在曲面文件")
    parser.add_argument("--reuse-meta", action="store_true", help="复用 SQLite 中 contract_meta（不重扫原始数据）")
    parser.add_argument("--limit-days", type=int, default=0, help="最多处理 N 个交易日（试跑）")
    parser.add_argument("--json-out", default="", help="结果 JSON 输出路径")
    args = parser.parse_args(argv)

    if args.date:
        days = [_parse_day(args.date).strftime("%Y%m%d")]
    else:
        days = _default_days(args.start, args.end)
    if not days:
        print("[构建] 没有可用的原始日数据（先运行 maintenance/opt_hist_download.py）")
        return 2

    symbols = [s.strip().upper() for s in args.symbol.split(",") if s.strip()]
    log = Logger(LOG_PATH)
    log.log("=" * 72)
    log.log(f"历史曲面构建开始 · {days[0]} → {days[-1]} · {len(days)} 日 · 品种={','.join(symbols) or 'ALL'} "
            f"force={args.force} skipExisting={args.skip_existing}")
    log.log("=" * 72)

    stats = run(
        days, symbols,
        force=args.force,
        skip_existing=args.skip_existing,
        limit_days=args.limit_days,
        rebuild_meta=not args.reuse_meta,
        log=log,
    )
    log.log(f"构建结束 · {stats['days']} 日 / {stats['symbols']} 个品种日 / {stats['points']} 点 / "
            f"noData={stats['noData']} errors={stats['errors']} skipped={stats['skipped']} / "
            f"{stats['elapsedSec']}s")
    if args.json_out:
        safe_io.atomic_save_json(args.json_out, stats)
        print(json.dumps(stats, ensure_ascii=False, indent=2))
    return 0 if stats["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
