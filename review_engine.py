# -*- coding: utf-8 -*-
"""
投顾机会留档 → 盘后收盘验证 → 飞书复盘推送

设计口径（V1）：
1. 留档：08:45 / 20:45 扫描结束后，把合格机会冻结写入 data/advisor_archive.db。
   - 20:45 批次 trade_date = 下一交易日，batch = "2045_night"
   - 08:45 批次 trade_date = 当日，batch = "0845_day"
2. 验证：T 日 15:10 拉取主力合约分钟行情。
   - 夜盘批次：T-1 夜盘 21:00 开盘 → T 日 15:00 收盘；无夜盘自动顺延 09:00 开盘
   - 早盘批次：T 日 09:00 开盘 → T 日 15:00 收盘
   - 分钟数据缺失时回退日线，并在 status_note 中明确标注近似口径。
3. 四类策略：
   - 宏观共振：按 LONG/SHORT 计算主力合约涨跌幅，收益 > 0 记胜
   - 结构极值：近月−远月价差，SPREAD_LONG 价差走强记胜，SPREAD_SHORT 价差走弱记胜
   - 高VRP：收盘落在 put_wall ~ call_wall 且日内振幅未突破日隐含波动阈值记胜
   - 负Gamma：价格突破 zero_gamma 且收盘相对开盘绝对波幅超过阈值记胜
   - 高VRP / 负Gamma 的 V1 不做期权组合盈亏估算，pnl 字段留空，避免伪造数据。

本模块不修改任何现有定价/资金流口径，只读取扫描结果并追加复盘数据。
"""

import io
import json
import math
import os
import sqlite3
import threading
import time
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

DB_NAME = "advisor_archive.db"

ARCHIVE_SLOTS = {"20:45": "2045_night", "08:45": "0845_day"}
REVIEW_SLOT = "15:10"

STRATEGY_CN = {
    "macro_resonance": "宏观共振",
    "term_extreme": "结构极值",
    "neg_gamma": "负Gamma",
    "vrp_sell": "高VRP",
}
STRATEGY_ORDER = ["宏观共振", "结构极值", "负Gamma", "高VRP"]

DIRECTION_CN = {
    "LONG": "做多",
    "SHORT": "做空",
    "SPREAD_LONG": "正套",
    "SPREAD_SHORT": "反套",
    "SHORT_VOL": "卖出波动",
    "LONG_VOL": "买入波动",
}

DIR_BADGE = {
    "LONG": "LONG",
    "SHORT": "SHORT",
    "SPREAD_LONG": "正套",
    "SPREAD_SHORT": "反套",
    "SHORT_VOL": "SELL VOL",
    "LONG_VOL": "BUY VOL",
    "RANGE": "RANGE",
}

BATCH_META = {
    "2045_night": {"label": "20:45 夜盘档", "tag": "[夜]", "short": "夜", "color": "#4BC5F4"},
    "0845_day": {"label": "08:45 早盘档", "tag": "[早]", "short": "早", "color": "#FBBF24"},
}

STRATEGY_COLOR = {
    "宏观共振": "#4BC5F4",
    "结构极值": "#FBBF24",
    "负Gamma": "#F87171",
    "高VRP": "#34D399",
}

TZ_NOW = datetime.now


def _safe_float(v: Any) -> Optional[float]:
    try:
        if v is None:
            return None
        f = float(v)
        return f if math.isfinite(f) else None
    except Exception:
        return None


def _safe_int(v: Any) -> Optional[int]:
    try:
        if v is None:
            return None
        return int(v)
    except Exception:
        return None


def _fmt_px(v: Optional[float]) -> str:
    if v is None:
        return "--"
    return f"{v:,.2f}"


def _fmt_pct(v: Optional[float], digits: int = 2, signed: bool = True) -> str:
    if v is None:
        return "--"
    return f"{v:+.{digits}f}%" if signed else f"{v:.{digits}f}%"


def _pct(num: float, den: float) -> Optional[float]:
    if not den:
        return None
    return round(num / den * 100.0, 2)


def _round(v: Optional[float], digits: int = 4) -> Optional[float]:
    if v is None:
        return None
    return round(float(v), digits)


def _fmt_money(v: Optional[float], digits: int = 2, signed: bool = True) -> str:
    """一手人民币金额：千分位，正数显式 + 号。"""
    if v is None:
        return "--"
    sign = "+" if signed and v > 0 else ""
    return f"{sign}{v:,.{digits}f}"


def _fmt_money_short(v: Optional[float], signed: bool = True) -> str:
    if v is None:
        return "--"
    a = abs(v)
    sign = ("+" if v > 0 else ("-" if v < 0 else "")) if signed else ("-" if v < 0 else "")
    if a >= 1e8:
        return f"{sign}{a / 1e8:.2f}亿"
    if a >= 1e4:
        return f"{sign}{a / 1e4:.2f}万"
    return f"{sign}{a:.0f}"


# 一手核算上下文：乘数（instrument_master）与保证金率（资金流 EOD 沉淀加权），
# 与前端「资金流向热力」模块读取同一份配置，不在此处硬编码任何品种参数。
_ONE_LOT_CTX = {"at": 0.0, "mults": {}, "rates": {}}
_ONE_LOT_LOCK = threading.RLock()


def _one_lot_context() -> Tuple[Dict[str, float], Dict[str, float]]:
    now = time.time()
    with _ONE_LOT_LOCK:
        if _ONE_LOT_CTX["at"] and (now - _ONE_LOT_CTX["at"]) < 300:
            return dict(_ONE_LOT_CTX["mults"]), dict(_ONE_LOT_CTX["rates"])
    mults: Dict[str, float] = {}
    rates: Dict[str, float] = {}
    try:
        from core_common import instrument_master as im
        for sym, meta in (im.all_products() or {}).items():
            mult = _safe_float((meta or {}).get("multiplier"))
            if mult and mult > 0:
                mults[str(sym).upper()] = mult
    except Exception:
        mults = {}
    try:
        from core_common import eod_flow
        payload = eod_flow.compute_eod_flow(None)
        if isinstance(payload, dict) and payload.get("ok"):
            for row in payload.get("symbols") or []:
                sym = str((row or {}).get("symbol") or "").upper()
                rate = _safe_float((row or {}).get("marginRateWeighted"))
                if sym and rate and 0 < rate < 1:
                    rates[sym] = rate
    except Exception:
        rates = {}
    if not rates:
        try:
            from core_common import eod_flow
            for sym, rate in (eod_flow.load_margins().get("product") or {}).items():
                r = _safe_float(rate)
                if r and 0 < r < 1:
                    rates[str(sym).upper()] = r
        except Exception:
            pass
    with _ONE_LOT_LOCK:
        _ONE_LOT_CTX.update({"at": time.time(), "mults": mults, "rates": rates})
    return dict(mults), dict(rates)


def normalize_trade_date(value: Any) -> str:
    """接受 20261207 / 2026-12-07 / date / datetime，统一返回 YYYYMMDD"""
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.strftime("%Y%m%d")
    if isinstance(value, date):
        return value.strftime("%Y%m%d")
    s = str(value).strip()
    if not s:
        return ""
    s = s.replace("/", "-")
    for fmt in ("%Y%m%d", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt).strftime("%Y%m%d")
        except Exception:
            continue
    digits = "".join(ch for ch in s if ch.isdigit())
    if len(digits) == 8:
        try:
            return datetime.strptime(digits, "%Y%m%d").strftime("%Y%m%d")
        except Exception:
            return ""
    return ""


def trade_date_to_date(value: Any) -> Optional[date]:
    td = normalize_trade_date(value)
    if not td:
        return None
    try:
        return datetime.strptime(td, "%Y%m%d").date()
    except Exception:
        return None


def trade_date_label(value: Any) -> str:
    td = normalize_trade_date(value)
    if not td:
        return "--"
    return f"{td[:4]}-{td[4:6]}-{td[6:]}"


def _next_trading_day(d: date, is_td) -> date:
    cur = d + timedelta(days=1)
    for _ in range(30):
        try:
            if is_td(cur):
                return cur
        except Exception:
            if cur.weekday() < 5:
                return cur
        cur += timedelta(days=1)
    return cur


def _prev_trading_day(d: date, is_td) -> date:
    cur = d - timedelta(days=1)
    for _ in range(30):
        try:
            if is_td(cur):
                return cur
        except Exception:
            if cur.weekday() < 5:
                return cur
        cur -= timedelta(days=1)
    return cur


def _session_implied_move_pct(scan_iv: Optional[float]) -> Optional[float]:
    """由年化 IV 折算到 1 个交易日的隐含波动幅度（百分比）"""
    if scan_iv is None or scan_iv <= 0:
        return None
    return scan_iv * math.sqrt(1.0 / 244.0) * 100.0


# ======================================================================
# SQLite 存储
# ======================================================================
class ArchiveStore:
    def __init__(self, base_dir: str, db_path: Optional[str] = None):
        self.base_dir = base_dir
        self.db_path = db_path or os.path.join(base_dir, "data", DB_NAME)
        self._lock = threading.RLock()
        folder = os.path.dirname(self.db_path)
        if folder:
            os.makedirs(folder, exist_ok=True)
        self.init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=15.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=8000")
            conn.execute("PRAGMA synchronous=NORMAL")
        except Exception:
            pass
        return conn

    def init_schema(self):
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    conn.executescript(
                        """
                        CREATE TABLE IF NOT EXISTS opportunity_snapshots (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            trade_date TEXT NOT NULL,
                            batch TEXT NOT NULL,
                            scan_time TEXT NOT NULL,
                            symbol TEXT NOT NULL,
                            name TEXT,
                            main_contract TEXT,
                            spread_legs TEXT,
                            strategy_type TEXT NOT NULL,
                            direction TEXT NOT NULL,
                            score REAL,
                            scan_price REAL,
                            put_wall REAL,
                            call_wall REAL,
                            zero_gamma REAL,
                            scan_iv REAL,
                            created_at TEXT DEFAULT CURRENT_TIMESTAMP
                        );
                        CREATE UNIQUE INDEX IF NOT EXISTS idx_opp_snap_uniq
                            ON opportunity_snapshots(trade_date, batch, symbol, strategy_type);
                        CREATE INDEX IF NOT EXISTS idx_opp_snap_date
                            ON opportunity_snapshots(trade_date);

                        CREATE TABLE IF NOT EXISTS opportunity_reviews (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            snapshot_id INTEGER NOT NULL UNIQUE,
                            trade_date TEXT NOT NULL,
                            review_time TEXT NOT NULL,
                            entry_price REAL,
                            exit_price REAL,
                            high_price REAL,
                            low_price REAL,
                            gap_pct REAL,
                            pnl_points REAL,
                            pnl_pct REAL,
                            mfe_pct REAL,
                            mae_pct REAL,
                            is_win INTEGER,
                            status_note TEXT,
                            FOREIGN KEY(snapshot_id) REFERENCES opportunity_snapshots(id)
                        );
                        CREATE INDEX IF NOT EXISTS idx_opp_review_date
                            ON opportunity_reviews(trade_date);
                        """
                    )
                    self._ensure_columns(conn, "opportunity_snapshots", {
                        "family": "TEXT",
                        "legs_json": "TEXT",
                        "scan_spread": "REAL",
                        "scan_pct": "REAL",
                        "scan_z": "REAL",
                        "plan_json": "TEXT",
                        "params_version": "INTEGER",
                    })
                    self._ensure_columns(conn, "opportunity_reviews", {
                        "legs_json": "TEXT",
                        "plan_status": "TEXT",
                        "plan_note": "TEXT",
                    })
            finally:
                conn.close()

    @staticmethod
    def _ensure_columns(conn: sqlite3.Connection, table: str, columns: dict):
        """轻量迁移：旧库缺列时自动补列，不破坏历史数据。"""
        existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        for name, ddl in columns.items():
            if name not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")


    def insert_snapshots(self, rows: List[dict]) -> Tuple[int, int]:
        if not rows:
            return 0, 0
        inserted = 0
        existing = 0
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    for r in rows:
                        cur = conn.execute(
                            """
                            INSERT INTO opportunity_snapshots
                            (trade_date, batch, scan_time, symbol, name, main_contract, spread_legs,
                             strategy_type, direction, score, scan_price, put_wall, call_wall,
                             zero_gamma, scan_iv, family, legs_json, scan_spread, scan_pct,
                             scan_z, plan_json, params_version)
                            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                            ON CONFLICT(trade_date, batch, symbol, strategy_type) DO NOTHING
                            """,
                            (
                                r.get("trade_date"), r.get("batch"), r.get("scan_time"),
                                r.get("symbol"), r.get("name"), r.get("main_contract"),
                                r.get("spread_legs"), r.get("strategy_type"), r.get("direction"),
                                r.get("score"), r.get("scan_price"), r.get("put_wall"),
                                r.get("call_wall"), r.get("zero_gamma"), r.get("scan_iv"),
                                r.get("family"), r.get("legs_json"), r.get("scan_spread"),
                                r.get("scan_pct"), r.get("scan_z"), r.get("plan_json"),
                                r.get("params_version"),
                            ),
                        )
                        if cur.rowcount:
                            inserted += 1
                        else:
                            existing += 1
            finally:
                conn.close()
        return inserted, existing

    def upsert_review(self, row: dict):
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    conn.execute(
                        """
                        INSERT INTO opportunity_reviews
                        (snapshot_id, trade_date, review_time, entry_price, exit_price,
                         high_price, low_price, gap_pct, pnl_points, pnl_pct, mfe_pct,
                         mae_pct, is_win, status_note, legs_json, plan_status, plan_note)
                        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                        ON CONFLICT(snapshot_id) DO UPDATE SET
                            trade_date=excluded.trade_date,
                            review_time=excluded.review_time,
                            entry_price=excluded.entry_price,
                            exit_price=excluded.exit_price,
                            high_price=excluded.high_price,
                            low_price=excluded.low_price,
                            gap_pct=excluded.gap_pct,
                            pnl_points=excluded.pnl_points,
                            pnl_pct=excluded.pnl_pct,
                            mfe_pct=excluded.mfe_pct,
                            mae_pct=excluded.mae_pct,
                            is_win=excluded.is_win,
                            status_note=excluded.status_note,
                            legs_json=excluded.legs_json,
                            plan_status=excluded.plan_status,
                            plan_note=excluded.plan_note
                        """,
                        (
                            row.get("snapshot_id"), row.get("trade_date"), row.get("review_time"),
                            row.get("entry_price"), row.get("exit_price"), row.get("high_price"),
                            row.get("low_price"), row.get("gap_pct"), row.get("pnl_points"),
                            row.get("pnl_pct"), row.get("mfe_pct"), row.get("mae_pct"),
                            row.get("is_win"), row.get("status_note"), row.get("legs_json"),
                            row.get("plan_status"), row.get("plan_note"),
                        ),
                    )
            finally:
                conn.close()

    def list_snapshots(self, trade_date: str) -> List[dict]:
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    """
                    SELECT * FROM opportunity_snapshots
                    WHERE trade_date=?
                    ORDER BY CASE batch WHEN '2045_night' THEN 0 ELSE 1 END,
                             score DESC, symbol
                    """,
                    (trade_date,),
                ).fetchall()
                return [dict(r) for r in rows]
            finally:
                conn.close()

    def list_reviews(self, trade_date: str) -> List[dict]:
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT * FROM opportunity_reviews WHERE trade_date=?", (trade_date,)
                ).fetchall()
                return [dict(r) for r in rows]
            finally:
                conn.close()

    def list_dates(self, limit: int = 180, end_date: Optional[str] = None) -> List[dict]:
        sql = "SELECT trade_date, COUNT(*) AS cnt FROM opportunity_snapshots"
        params: List[Any] = []
        if end_date:
            sql += " WHERE trade_date <= ?"
            params.append(end_date)
        sql += " GROUP BY trade_date ORDER BY trade_date DESC LIMIT ?"
        params.append(max(1, int(limit)))
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(sql, params).fetchall()
                return [{"date": r["trade_date"], "count": int(r["cnt"])} for r in rows]
            finally:
                conn.close()

    def stats_rows(self, dates: List[str]) -> List[Tuple[str, Optional[int], Optional[float], Optional[str]]]:
        if not dates:
            return []
        placeholders = ",".join("?" for _ in dates)
        sql = (
            "SELECT s.trade_date, r.is_win, r.pnl_pct, r.plan_status "
            "FROM opportunity_snapshots s "
            "LEFT JOIN opportunity_reviews r ON r.snapshot_id=s.id "
            f"WHERE s.trade_date IN ({placeholders})"
        )
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(sql, dates).fetchall()
                return [(r["trade_date"], r["is_win"], r["pnl_pct"], r["plan_status"]) for r in rows]
            finally:
                conn.close()

    def latest_review(self) -> Optional[dict]:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    """
                    SELECT trade_date, MAX(review_time) AS review_time, COUNT(*) AS cnt
                    FROM opportunity_reviews GROUP BY trade_date
                    ORDER BY trade_date DESC LIMIT 1
                    """
                ).fetchone()
                return dict(row) if row else None
            finally:
                conn.close()


# ======================================================================
# 复盘引擎
# ======================================================================
class ReviewEngine:
    """
    由 AdvisorEngine 持有：
      - host.scan_market_opportunities(force=...)
      - host.is_trading_day_fn
      - host.base_dir
      - host.config / host._cfg_lock
      - host._feishu_post / host._get_tenant_token / host._upload_image
      - host._log_run
    """

    def __init__(self, host):
        self.host = host
        self.base_dir = getattr(host, "base_dir", os.path.dirname(os.path.abspath(__file__)))
        self.is_td = getattr(host, "is_trading_day_fn", lambda d: d.weekday() < 5)
        db_override = os.environ.get("ADVISOR_ARCHIVE_DB") or None
        self.store = ArchiveStore(self.base_dir, db_path=db_override)
        self._bars_lock = threading.RLock()
        self._bars_cache: Dict[str, Tuple[float, Any, float]] = {}
        self._run_lock = threading.Lock()
        self._last_review: Optional[dict] = None
        try:
            latest = self.store.latest_review()
            if latest:
                self._last_review = {
                    "tradeDate": latest.get("trade_date"),
                    "reviewTime": latest.get("review_time"),
                    "reviewed": int(latest.get("cnt") or 0),
                    "source": "db",
                }
        except Exception:
            self._last_review = None

    # ------------------------------------------------------------------
    # 时间
    # ------------------------------------------------------------------
    def _is_trading_day(self, d: date) -> bool:
        try:
            return bool(self.is_td(d))
        except Exception:
            return d.weekday() < 5

    def next_review_run(self) -> Optional[str]:
        now = TZ_NOW()
        today = now.date()
        for offset in range(0, 12):
            d = today + timedelta(days=offset)
            if not self._is_trading_day(d):
                continue
            dt = datetime(d.year, d.month, d.day, 15, 10)
            if dt > now:
                return dt.strftime("%Y-%m-%d %H:%M")
        return None

    def default_review_date(self) -> str:
        now = TZ_NOW()
        today = now.date()
        if self._is_trading_day(today):
            if now.hour < 9:
                return _prev_trading_day(today, self.is_td).strftime("%Y%m%d")
            return today.strftime("%Y%m%d")
        return _prev_trading_day(today, self.is_td).strftime("%Y%m%d")

    def default_archive_plan(self, now: Optional[datetime] = None) -> Tuple[str, str]:
        now = now or TZ_NOW()
        today = now.date()
        hhmm = now.strftime("%H:%M")
        if hhmm >= "20:45":
            batch = "2045_night"
            td = _next_trading_day(today, self.is_td)
        elif hhmm < "08:45":
            batch = "0845_day"
            td = today if self._is_trading_day(today) else _next_trading_day(today, self.is_td)
        else:
            batch = "0845_day"
            td = today if self._is_trading_day(today) else _prev_trading_day(today, self.is_td)
        return td.strftime("%Y%m%d"), batch

    # ------------------------------------------------------------------
    # 留档
    # ------------------------------------------------------------------
    @staticmethod
    def _leg_code(symbol: str, ym: Any) -> str:
        s = str(ym or "").strip()
        if not s:
            return ""
        if s[:1].isalpha():
            return s.lower()
        return f"{symbol.lower()}{s}"

    def _direction_enum(self, item: dict) -> str:
        strategy = item.get("strategy")
        if strategy == "macro_resonance":
            rr = _safe_float(item.get("rr25"))
            if rr is not None:
                return "LONG" if rr > 0 else "SHORT"
            text = str(item.get("direction") or "")
            return "SHORT" if "空" in text else "LONG"
        if strategy == "term_extreme":
            term = item.get("term") or {}
            pct = _safe_float(term.get("pct"))
            if pct is None:
                return "SPREAD_LONG"
            return "SPREAD_LONG" if pct < 10 else "SPREAD_SHORT"
        if strategy == "neg_gamma":
            return "LONG_VOL"
        if strategy == "vrp_sell":
            return "SHORT_VOL"
        return ""

    def archive_scan(self, scan: dict, batch: str, trade_date: str,
                     scan_time: Optional[str] = None) -> dict:
        trade_date = normalize_trade_date(trade_date)
        if batch not in BATCH_META:
            raise ValueError(f"invalid batch: {batch}")
        if not trade_date:
            raise ValueError("invalid trade_date")
        scan_time = scan_time or TZ_NOW().strftime("%Y-%m-%d %H:%M:%S")
        items = (scan or {}).get("opportunities") or []
        rows: List[dict] = []
        skipped = 0
        for o in items:
            if not o.get("qualified"):
                continue
            strategy = str(o.get("strategy") or "")
            strategy_cn = STRATEGY_CN.get(strategy)
            if not strategy_cn:
                skipped += 1
                continue
            direction = self._direction_enum(o)
            if not direction:
                skipped += 1
                continue
            sym = str(o.get("symbol") or "").upper()
            term = o.get("term") or {}
            spread_legs = ""
            if strategy == "term_extreme" and term.get("near") and term.get("far"):
                near = self._leg_code(sym, term.get("near"))
                far = self._leg_code(sym, term.get("far"))
                if near and far:
                    spread_legs = f"{near},{far}"
            main_contract = str(o.get("mainContract") or "").lower()
            legs = o.get("legs") or []
            plan = o.get("tradePlan") or None
            rows.append({
                "trade_date": trade_date,
                "batch": batch,
                "scan_time": scan_time,
                "symbol": sym,
                "name": o.get("name") or sym,
                "main_contract": main_contract or None,
                "spread_legs": spread_legs or None,
                "strategy_type": strategy_cn,
                "direction": direction,
                "score": _safe_float(o.get("score")),
                "scan_price": _safe_float(o.get("price")),
                "put_wall": _safe_float(o.get("putWall")),
                "call_wall": _safe_float(o.get("callWall")),
                "zero_gamma": _safe_float(o.get("zeroGamma")),
                "scan_iv": _safe_float(o.get("atmIv")),
                "family": o.get("family"),
                "legs_json": json.dumps(legs, ensure_ascii=False) if legs else None,
                "scan_spread": _safe_float(o.get("scanSpread")),
                "scan_pct": _safe_float(o.get("scanPct")),
                "scan_z": _safe_float(o.get("scanZ")),
                "plan_json": json.dumps(plan, ensure_ascii=False) if plan else None,
                "params_version": _safe_int(o.get("paramsVersion")),
            })
        inserted, existing = self.store.insert_snapshots(rows)
        return {
            "ok": True,
            "tradeDate": trade_date,
            "tradeDateLabel": trade_date_label(trade_date),
            "batch": batch,
            "batchLabel": BATCH_META[batch]["label"],
            "scanTime": scan_time,
            "scanGeneratedAt": (scan or {}).get("generatedAt"),
            "qualified": len(rows),
            "archived": inserted,
            "existing": existing,
            "skipped": skipped,
        }

    def archive_current_scan(self, batch: Optional[str] = None,
                             trade_date: Optional[str] = None) -> dict:
        now = TZ_NOW()
        today = now.date()
        if batch not in BATCH_META:
            if batch:
                raise ValueError(f"invalid batch: {batch}")
            plan_date, batch = self.default_archive_plan(now)
            trade_date = trade_date or plan_date
        elif not trade_date:
            if batch == "2045_night":
                td = _next_trading_day(today, self.is_td) if now.strftime("%H:%M") >= "20:45" else today
            else:
                td = today if self._is_trading_day(today) else _prev_trading_day(today, self.is_td)
            trade_date = td.strftime("%Y%m%d")
        trade_date = normalize_trade_date(trade_date or self.default_archive_plan(now)[0])
        scan = self.host.scan_market_opportunities(force=True)
        res = self.archive_scan(scan, batch, trade_date)
        try:
            self.host._log_run(
                "archive", True,
                f"手动留档 {BATCH_META[batch]['label']} · {trade_date_label(trade_date)} · "
                f"{res.get('archived', 0)} 笔",
                res.get("archived", 0),
            )
        except Exception:
            pass
        return res

    # ------------------------------------------------------------------
    # 行情抓取（AKShare 新浪期货）
    # ------------------------------------------------------------------
    def _cache_get(self, key: str):
        now = time.time()
        with self._bars_lock:
            item = self._bars_cache.get(key)
            if item and now - item[0] <= item[2]:
                return item[1]
        return None

    def _cache_set(self, key: str, value: Any, ttl: float):
        with self._bars_lock:
            self._bars_cache[key] = (time.time(), value, ttl)

    def _fetch_minute(self, code: str):
        code = str(code or "").strip().upper()
        if not code:
            return None, "missing_contract"
        key = f"m:{code}"
        cached = self._cache_get(key)
        if cached is not None:
            return cached
        try:
            import akshare as ak
            import pandas as pd
        except Exception as e:
            self._cache_set(key, (None, f"akshare不可用: {e}"), 60)
            return None, f"akshare不可用: {e}"
        try:
            df = ak.futures_zh_minute_sina(symbol=code, period="1")
            if df is None or len(df) == 0:
                out = (None, "空数据")
            else:
                df = df.copy()
                df["datetime"] = pd.to_datetime(df["datetime"])
                for c in ("open", "high", "low", "close"):
                    df[c] = pd.to_numeric(df[c], errors="coerce")
                df = df.dropna(subset=["datetime", "open", "high", "low", "close"])
                df = df.sort_values("datetime").reset_index(drop=True)
                out = (df, "") if len(df) else (None, "空数据")
        except Exception as e:
            out = (None, f"{type(e).__name__}: {str(e)[:160]}")
        self._cache_set(key, out, 180.0 if out[0] is not None else 45.0)
        return out

    def _fetch_daily(self, code: str):
        code = str(code or "").strip().upper()
        if not code:
            return None, "missing_contract"
        key = f"d:{code}"
        cached = self._cache_get(key)
        if cached is not None:
            return cached
        try:
            import akshare as ak
            import pandas as pd
        except Exception as e:
            self._cache_set(key, (None, f"akshare不可用: {e}"), 60)
            return None, f"akshare不可用: {e}"
        try:
            df = ak.futures_zh_daily_sina(symbol=code)
            if df is None or len(df) == 0:
                out = (None, "空数据")
            else:
                df = df.copy()
                df["_date"] = pd.to_datetime(df["date"]).dt.date
                for c in ("open", "high", "low", "close"):
                    df[c] = pd.to_numeric(df[c], errors="coerce")
                df = df.dropna(subset=["_date", "open", "high", "low", "close"])
                df = df.sort_values("_date").reset_index(drop=True)
                out = (df, "") if len(df) else (None, "空数据")
        except Exception as e:
            out = (None, f"{type(e).__name__}: {str(e)[:160]}")
        self._cache_set(key, out, 1800.0 if out[0] is not None else 120.0)
        return out

    def _slice_minute(self, df, trade_date: str, batch: str):
        import pandas as pd
        T = trade_date_to_date(trade_date)
        if T is None:
            return None, "交易日无效", False
        day_start = datetime(T.year, T.month, T.day, 9, 0)
        day_end = datetime(T.year, T.month, T.day, 15, 0)
        day = df[(df["datetime"] >= day_start) & (df["datetime"] <= day_end)]
        notes: List[str] = []
        if batch == "2045_night":
            prev = _prev_trading_day(T, self.is_td)
            night_start = datetime(prev.year, prev.month, prev.day, 21, 0)
            night = df[(df["datetime"] >= night_start) & (df["datetime"] < day_start)]
            if len(night) > 0:
                hold = pd.concat([night, day], ignore_index=True).sort_values("datetime")
                notes.append("夜盘开盘入场")
            else:
                hold = day
                notes.append("夜盘无成交/无夜盘，顺延09:00开盘")
        else:
            hold = day
            notes.append("09:00开盘入场")
        if hold is None or len(hold) == 0:
            return None, "；".join(notes + ["无持仓时段行情"]), False
        complete = False
        if len(day) > 0:
            last_ts = day["datetime"].iloc[-1]
            try:
                complete = last_ts >= day_end - timedelta(minutes=1)
            except Exception:
                complete = False
        if not complete:
            notes.append("行情未收盘/数据不完整")
        return hold, "；".join(notes), complete

    def _daily_row(self, df, trade_date: str):
        T = trade_date_to_date(trade_date)
        if T is None:
            return None
        rows = df[df["_date"] == T]
        if len(rows) == 0:
            return None
        return rows.iloc[-1]

    def _load_series(self, code: str, trade_date: str, batch: str) -> dict:
        """返回 {kind, frame, note, complete}；kind = minute/daily/missing"""
        code = str(code or "").strip().upper()
        minute, m_err = self._fetch_minute(code) if code else (None, "missing_contract")
        notes: List[str] = []
        if minute is not None:
            hold, note, complete = self._slice_minute(minute, trade_date, batch)
            if hold is not None:
                return {
                    "kind": "minute", "frame": hold, "note": note,
                    "complete": complete, "error": "",
                }
            notes.append(note)
        elif m_err:
            notes.append(f"分钟拉取失败：{m_err}")

        daily, d_err = self._fetch_daily(code) if code else (None, "missing_contract")
        if daily is not None:
            row = self._daily_row(daily, trade_date)
            if row is not None:
                T = trade_date_to_date(trade_date)
                complete = True
                now = TZ_NOW()
                if T == now.date() and (now.hour < 15 or (now.hour == 15 and now.minute < 5)):
                    complete = False
                if batch == "2045_night":
                    note = "日线兜底：开盘=日线开盘（含夜盘开盘）"
                else:
                    note = "日线兜底：日盘09:00开盘无法拆分，以日线开盘近似；高低含夜盘"
                if not complete:
                    note += "；行情未收盘"
                prefix = "；".join([x for x in notes if x])
                return {
                    "kind": "daily", "frame": row,
                    "note": (prefix + "；" if prefix else "") + note,
                    "complete": complete, "error": "",
                }
            notes.append("日线无该交易日数据")
        else:
            notes.append(f"日线拉取失败：{d_err}")
        return {"kind": "missing", "frame": None, "note": "；".join(notes), "complete": False,
                "error": "；".join(notes)}

    def _load_daily_row(self, code: str, trade_date: str) -> dict:
        daily, err = self._fetch_daily(code)
        if daily is None:
            return {"kind": "missing", "frame": None, "note": f"日线拉取失败：{err}",
                    "complete": False, "error": err}
        row = self._daily_row(daily, trade_date)
        if row is None:
            return {"kind": "missing", "frame": None, "note": "日线无该交易日数据",
                    "complete": False, "error": "no_daily_row"}
        T = trade_date_to_date(trade_date)
        now = TZ_NOW()
        complete = not (T == now.date() and (now.hour < 15 or (now.hour == 15 and now.minute < 5)))
        return {"kind": "daily", "frame": row, "note": "日线兜底", "complete": complete, "error": ""}

    @staticmethod
    def _parse_json_field(snap: dict, key: str):
        raw = snap.get(key)
        if not raw:
            return None
        try:
            return json.loads(raw)
        except Exception:
            return None

    @staticmethod
    def _snapshot_legs(snap: dict) -> List[dict]:
        legs = ReviewEngine._parse_json_field(snap, "legs_json")
        if isinstance(legs, list) and legs:
            return legs
        codes = [x.strip() for x in str(snap.get("spread_legs") or "").split(",") if x.strip()]
        if len(codes) == 2:
            direction = str(snap.get("direction") or "")
            near_side = "long" if direction == "SPREAD_LONG" else "short"
            far_side = "short" if direction == "SPREAD_LONG" else "long"
            if not direction.startswith("SPREAD"):
                near_side = far_side = ""
            return [
                {"code": codes[0].upper(), "kind": "futures", "role": "near", "side": near_side},
                {"code": codes[1].upper(), "kind": "futures", "role": "far", "side": far_side},
            ]
        return []

    @staticmethod
    def _leg_side_cn(side: Any) -> str:
        return {"long": "多", "short": "空", "range": "区间"}.get(str(side or ""), "")

    @classmethod
    def _legs_display(cls, snap: dict) -> str:
        legs = cls._snapshot_legs(snap)
        if legs:
            parts = []
            for leg in legs:
                code = str(leg.get("code") or "")
                side = cls._leg_side_cn(leg.get("side"))
                parts.append(f"{side} {code}".strip())
            return " / ".join([p for p in parts if p])
        return str(snap.get("main_contract") or "").upper() or "--"

    @staticmethod
    def _one_lot_metrics(record: dict, mults: dict, rates: dict) -> dict:
        """按 1 手、开盘价进场核算人民币盈亏与保证金收益率。

        乘数取 instrument_master，保证金率取资金流 EOD marginRateWeighted
        （与前端「资金流向热力」同源）；缺失时字段留空，绝不预估。
        """
        s = record.get("snapshot") or {}
        r = record.get("review") or {}
        sym = str(s.get("symbol") or "").upper()
        strategy = str(s.get("strategy_type") or "")
        is_spread = strategy == "结构极值"
        is_vol = strategy in ("高VRP", "负Gamma")
        mult = _safe_float(mults.get(sym))
        rate = _safe_float(rates.get(sym))
        out = {
            "mult": mult, "rate": rate, "isSpread": is_spread, "isVol": is_vol,
            "entryRef": None, "marginYuan": None,
            "pnlPts": None, "pnlPct": None, "pnlYuan": None, "roe": None,
            "mfePct": None, "maePct": None, "mfeYuan": None, "maeYuan": None,
            "mfeRoe": None, "maeRoe": None,
        }
        if not r:
            return out
        out["pnlPts"] = _safe_float(r.get("pnl_points"))
        out["pnlPct"] = _safe_float(r.get("pnl_pct"))
        out["mfePct"] = _safe_float(r.get("mfe_pct"))
        out["maePct"] = _safe_float(r.get("mae_pct"))
        legs = ReviewEngine._parse_json_field(r, "legs_json")
        if not isinstance(legs, list) or not legs:
            legs = ReviewEngine._snapshot_legs(s)
        entries: List[float] = []
        for leg in legs or []:
            entry = _safe_float((leg or {}).get("entry"))
            if entry is not None and entry > 0:
                entries.append(entry)
        if is_spread:
            denom = entries[0] if entries else None
            # 跨期按单边大边优惠：取两腿中较大一腿，不重复累加
            margin_base = max(entries[:2]) if len(entries) >= 2 else denom
        else:
            denom = _safe_float(r.get("entry_price"))
            denom = denom if (denom is not None and denom > 0) else None
            margin_base = denom
        out["entryRef"] = denom
        if mult and not is_vol:
            if out["pnlPts"] is not None:
                out["pnlYuan"] = out["pnlPts"] * mult
            if denom is not None:
                if out["mfePct"] is not None:
                    out["mfeYuan"] = out["mfePct"] / 100.0 * denom * mult
                if out["maePct"] is not None:
                    out["maeYuan"] = out["maePct"] / 100.0 * denom * mult
        if mult and rate and margin_base:
            margin = margin_base * mult * rate
            out["marginYuan"] = margin
            if margin > 0:
                if out["pnlYuan"] is not None:
                    out["roe"] = out["pnlYuan"] / margin * 100.0
                if out["mfeYuan"] is not None:
                    out["mfeRoe"] = out["mfeYuan"] / margin * 100.0
                if out["maeYuan"] is not None:
                    out["maeRoe"] = out["maeYuan"] / margin * 100.0
        for key in ("pnlYuan", "mfeYuan", "maeYuan", "marginYuan"):
            if out[key] is not None:
                out[key] = round(out[key], 4)
        for key in ("roe", "mfeRoe", "maeRoe"):
            if out[key] is not None:
                out[key] = round(out[key], 4)
        return out

    @staticmethod
    def _aggregate_one_lot(records: List[dict]) -> dict:
        pnl_sum = roe_sum = mfe_sum = mae_sum = 0.0
        pnl_n = roe_n = mfe_n = mae_n = 0
        for rec in records or []:
            lot = ((rec.get("review") or {}).get("oneLot") or {})
            pnl = _safe_float(lot.get("pnlYuan"))
            roe = _safe_float(lot.get("roe"))
            mfe = _safe_float(lot.get("mfeYuan"))
            mae = _safe_float(lot.get("maeYuan"))
            if pnl is not None:
                pnl_sum += pnl
                pnl_n += 1
            if roe is not None:
                roe_sum += roe
                roe_n += 1
            if mfe is not None:
                mfe_sum += mfe
                mfe_n += 1
            if mae is not None:
                mae_sum += mae
                mae_n += 1
        return {
            "oneLotPnlYuan": round(pnl_sum, 2) if pnl_n else None,
            "oneLotCount": pnl_n,
            "oneLotAvgPnlYuan": round(pnl_sum / pnl_n, 2) if pnl_n else None,
            "oneLotAvgRoe": round(roe_sum / roe_n, 4) if roe_n else None,
            "oneLotRoeSample": roe_n,
            "oneLotMfeYuan": round(mfe_sum, 2) if mfe_n else None,
            "oneLotMaeYuan": round(mae_sum, 2) if mae_n else None,
            "oneLotMfeSample": mfe_n,
            "oneLotMaeSample": mae_n,
        }

    @staticmethod
    def _plan_hit_status(direction: str, bars: List[tuple],
                         target: Optional[float], stop: Optional[float],
                         entry_zone: Optional[list] = None) -> str:
        """按分钟顺序判断：先等进场区间触发，再判断止盈/止损谁先触及。"""
        if target is None and stop is None:
            return "no_plan"
        zl = _safe_float((entry_zone or [None, None])[0]) if entry_zone else None
        zh = _safe_float((entry_zone or [None, None])[1]) if entry_zone else None
        need_entry = zl is not None and zh is not None
        started = not need_entry
        first_t = first_s = first_entry = None
        both_same = False
        short_side = str(direction) in ("SHORT", "SPREAD_SHORT")
        for bar in bars or []:
            if not bar or len(bar) < 3:
                continue
            ts, hi, lo = bar[0], _safe_float(bar[1]), _safe_float(bar[2])
            if hi is None or lo is None:
                continue
            if not started:
                # 价格区间与进场区间有重叠即视为触发
                if hi >= zl and lo <= zh:
                    started = True
                    first_entry = ts
                else:
                    continue
            if short_side:
                hit_t = target is not None and lo <= target
                hit_s = stop is not None and hi >= stop
            else:
                hit_t = target is not None and hi >= target
                hit_s = stop is not None and lo <= stop
            if hit_t and hit_s:
                both_same = True
            if hit_t and first_t is None:
                first_t = ts
            if hit_s and first_s is None:
                first_s = ts
            if first_t is not None and first_s is not None:
                break
        if not started:
            return "entry_not_triggered"
        if first_t is not None and first_s is not None:
            if both_same and first_t == first_s:
                return "both_same_bar"
            return "target_first" if str(first_t) < str(first_s) else "stop_first"
        if first_t is not None:
            return "target_hit"
        if first_s is not None:
            return "stop_hit"
        return "neither"

    @staticmethod
    def _plan_status_cn(status: str) -> str:
        return {
            "target_first": "先触及止盈",
            "target_hit": "触及止盈",
            "stop_first": "先触及止损",
            "stop_hit": "触及止损",
            "both_same_bar": "同柱双触·需人工复核",
            "neither": "未触及止盈/止损",
            "entry_not_triggered": "未触发进场区间",
            "no_plan": "无交易计划",
            "range_hit": "区间内收盘",
            "range_break": "突破区间",
        }.get(str(status or ""), str(status or "--"))

    @staticmethod
    def _values_from_series(series: dict) -> Optional[dict]:
        if not series or series.get("kind") == "missing" or series.get("frame") is None:
            return None
        frame = series["frame"]
        try:
            if series["kind"] == "minute":
                first = frame.iloc[0]
                last = frame.iloc[-1]
                return {
                    "entry": _safe_float(first["open"]),
                    "exit": _safe_float(last["close"]),
                    "high": _safe_float(frame["high"].max()),
                    "low": _safe_float(frame["low"].min()),
                }
            return {
                "entry": _safe_float(frame["open"]),
                "exit": _safe_float(frame["close"]),
                "high": _safe_float(frame["high"]),
                "low": _safe_float(frame["low"]),
            }
        except Exception:
            return None

    # ------------------------------------------------------------------
    # 四类策略
    # ------------------------------------------------------------------
    @staticmethod
    def _bars_from_series(series: dict) -> List[tuple]:
        frame = series.get("frame")
        if frame is None:
            return []
        try:
            if series.get("kind") == "minute":
                return [
                    (r.datetime, _safe_float(r.high), _safe_float(r.low))
                    for r in frame.itertuples()
                ]
            return [("daily", _safe_float(frame.get("high")), _safe_float(frame.get("low")))]
        except Exception:
            return []

    def _calc_directional(self, snap: dict) -> dict:
        series = self._load_series(snap.get("main_contract"), snap.get("trade_date"), snap.get("batch"))
        legs_meta = self._snapshot_legs(snap)
        vals = self._values_from_series(series)
        if not vals:
            return {
                "entry_price": None, "exit_price": None, "high_price": None, "low_price": None,
                "pnl_points": None, "pnl_pct": None, "mfe_pct": None, "mae_pct": None,
                "is_win": -1, "status_note": f"行情缺失：{series.get('note') or 'unknown'}",
                "legs": legs_meta, "plan_status": "no_plan", "plan_note": "行情缺失，无法验证计划",
            }
        entry, exit_px = vals["entry"], vals["exit"]
        high, low = vals["high"], vals["low"]
        if not entry or entry <= 0 or exit_px is None:
            return {
                "entry_price": entry, "exit_price": exit_px, "high_price": high, "low_price": low,
                "pnl_points": None, "pnl_pct": None, "mfe_pct": None, "mae_pct": None,
                "is_win": -1, "status_note": "开盘/收盘价缺失，无法验证",
                "legs": legs_meta, "plan_status": "no_plan", "plan_note": "价格缺失，无法验证计划",
            }
        direction = snap.get("direction")
        if direction == "SHORT":
            pnl_points = entry - exit_px
            pnl_pct = (entry - exit_px) / entry * 100.0
            mfe_pct = (entry - low) / entry * 100.0 if low is not None else None
            mae_pct = (entry - high) / entry * 100.0 if high is not None else None
        else:
            pnl_points = exit_px - entry
            pnl_pct = (exit_px - entry) / entry * 100.0
            mfe_pct = (high - entry) / entry * 100.0 if high is not None else None
            mae_pct = (low - entry) / entry * 100.0 if low is not None else None
        is_win = 1 if pnl_pct > 0 else (0 if pnl_pct < 0 else -1)
        note = series.get("note") or ""
        if not series.get("complete"):
            is_win = -1
            note = (note + "；" if note else "") + "行情未收盘/数据不完整，暂不计入胜率"

        plan = self._parse_json_field(snap, "plan_json") or {}
        target = _safe_float((plan.get("target") or {}).get("value"))
        stop = _safe_float((plan.get("stop") or {}).get("value"))
        plan_zone = (plan.get("entry") or {}).get("zone") if plan else None
        plan_status = self._plan_hit_status(
            str(plan.get("direction") or direction or ""),
            self._bars_from_series(series), target, stop, plan_zone,
        ) if plan else "no_plan"
        plan_note = self._plan_status_cn(plan_status)
        if plan:
            plan_note = f"计划进场 {self._plan_entry_text(plan)}；止盈 {_fmt_px(target)} / 止损 {_fmt_px(stop)}；{plan_note}"

        return {
            "entry_price": _round(entry), "exit_price": _round(exit_px),
            "high_price": _round(high), "low_price": _round(low),
            "pnl_points": _round(pnl_points, 3), "pnl_pct": _round(pnl_pct, 4),
            "mfe_pct": _round(mfe_pct, 4), "mae_pct": _round(mae_pct, 4),
            "is_win": is_win, "status_note": note,
            "legs": legs_meta, "legs_json": json.dumps(legs_meta, ensure_ascii=False),
            "plan_status": plan_status, "plan_note": plan_note,
        }

    @staticmethod
    def _plan_entry_text(plan: dict) -> str:
        entry = plan.get("entry") or {}
        zone = entry.get("zone") or [None, None]
        if entry.get("type") == "spread":
            return f"价差 {_fmt_px(entry.get('ref'))}（{_fmt_px(zone[0])}~{_fmt_px(zone[1])}）"
        return f"{_fmt_px(zone[0])}~{_fmt_px(zone[1])}"

    def _calc_spread(self, snap: dict) -> dict:
        legs_meta = self._snapshot_legs(snap)
        codes = [x.strip() for x in str(snap.get("spread_legs") or "").split(",") if x.strip()]
        if len(codes) != 2:
            return {
                "entry_price": None, "exit_price": None, "high_price": None, "low_price": None,
                "pnl_points": None, "pnl_pct": None, "mfe_pct": None, "mae_pct": None,
                "is_win": -1, "status_note": "缺少近月/远月合约，无法验证价差",
                "legs": legs_meta, "plan_status": "no_plan", "plan_note": "无交易计划",
            }
        near = self._load_series(codes[0], snap.get("trade_date"), snap.get("batch"))
        far = self._load_series(codes[1], snap.get("trade_date"), snap.get("batch"))
        entry = exit_sp = high = low = near_entry = far_entry = near_exit = far_exit = None
        bars: List[tuple] = []
        complete = bool(near.get("complete")) and bool(far.get("complete"))
        notes: List[str] = []
        if near.get("kind") == "minute" and far.get("kind") == "minute":
            try:
                nmap = {r.datetime: r for r in near["frame"].itertuples()}
                fmap = {r.datetime: r for r in far["frame"].itertuples()}
                common = sorted(set(nmap.keys()) & set(fmap.keys()))
                if common:
                    first_n, first_f = nmap[common[0]], fmap[common[0]]
                    last_n, last_f = nmap[common[-1]], fmap[common[-1]]
                    near_entry = _safe_float(first_n.open)
                    far_entry = _safe_float(first_f.open)
                    near_exit = _safe_float(last_n.close)
                    far_exit = _safe_float(last_f.close)
                    entry = near_entry - far_entry
                    exit_sp = near_exit - far_exit
                    highs, lows = [], []
                    for ts in common:
                        n, f = nmap[ts], fmap[ts]
                        if None not in (n.high, f.low, n.low, f.high):
                            bh = float(n.high) - float(f.low)
                            bl = float(n.low) - float(f.high)
                            highs.append(bh)
                            lows.append(bl)
                            bars.append((ts, bh, bl))
                    high = max(highs) if highs else None
                    low = min(lows) if lows else None
                    notes.append("分钟价差（近月−远月）")
            except Exception:
                entry = exit_sp = high = low = near_entry = far_entry = near_exit = far_exit = None
                bars = []
        if entry is None:
            near_d = near if near.get("kind") == "daily" else self._load_daily_row(codes[0], snap.get("trade_date"))
            far_d = far if far.get("kind") == "daily" else self._load_daily_row(codes[1], snap.get("trade_date"))
            if near_d.get("kind") == "daily" and far_d.get("kind") == "daily":
                try:
                    near_entry = _safe_float(near_d["frame"]["open"])
                    far_entry = _safe_float(far_d["frame"]["open"])
                    near_exit = _safe_float(near_d["frame"]["close"])
                    far_exit = _safe_float(far_d["frame"]["close"])
                    entry = near_entry - far_entry
                    exit_sp = near_exit - far_exit
                    bh = _safe_float(near_d["frame"]["high"]) - _safe_float(far_d["frame"]["low"])
                    bl = _safe_float(near_d["frame"]["low"]) - _safe_float(far_d["frame"]["high"])
                    high, low = bh, bl
                    bars = [("daily", bh, bl)]
                    complete = bool(near_d.get("complete")) and bool(far_d.get("complete"))
                    notes.append("日线兜底价差（开盘可能含夜盘，存在近似）")
                except Exception:
                    entry = exit_sp = high = low = near_entry = far_entry = near_exit = far_exit = None
                    bars = []
        if entry is None or exit_sp is None:
            return {
                "entry_price": None, "exit_price": None, "high_price": None, "low_price": None,
                "pnl_points": None, "pnl_pct": None, "mfe_pct": None, "mae_pct": None,
                "is_win": -1,
                "status_note": f"价差行情缺失：{near.get('note') or ''}；{far.get('note') or ''}",
                "legs": legs_meta, "plan_status": "no_plan", "plan_note": "行情缺失，无法验证计划",
            }
        # 价差百分比统一以近月入场价为分母，避免价差接近 0 时收益率被放大失真
        denom = abs(near_entry) if (near_entry is not None and abs(near_entry) > 1e-9) else None
        direction = snap.get("direction")
        if direction == "SPREAD_SHORT":
            pnl_points = entry - exit_sp
            pnl_pct = (entry - exit_sp) / denom * 100.0 if denom else None
            mfe_pct = (entry - low) / denom * 100.0 if (low is not None and denom) else None
            mae_pct = (entry - high) / denom * 100.0 if (high is not None and denom) else None
        else:
            pnl_points = exit_sp - entry
            pnl_pct = (exit_sp - entry) / denom * 100.0 if denom else None
            mfe_pct = (high - entry) / denom * 100.0 if (high is not None and denom) else None
            mae_pct = (low - entry) / denom * 100.0 if (low is not None and denom) else None
        is_win = 1 if pnl_points > 0 else (0 if pnl_points < 0 else -1)
        if denom is None:
            notes.append("近月入场价缺失，收益率无法计算，按点数判定胜负")
        if not complete:
            is_win = -1
            notes.append("行情未收盘/数据不完整，暂不计入胜率")

        plan = self._parse_json_field(snap, "plan_json") or {}
        target = _safe_float((plan.get("target") or {}).get("value"))
        stop = _safe_float((plan.get("stop") or {}).get("value"))
        plan_zone = (plan.get("entry") or {}).get("zone") if plan else None
        plan_status = self._plan_hit_status(direction or "", bars, target, stop, plan_zone) if plan else "no_plan"
        plan_note = self._plan_status_cn(plan_status)
        if plan:
            plan_note = (
                f"计划止盈 {_fmt_px(target)} / 止损 {_fmt_px(stop)}；{plan_note}"
            )

        legs_out = []
        for i, leg in enumerate(legs_meta[:2]):
            item = dict(leg)
            item["entry"] = _round(near_entry if i == 0 else far_entry)
            item["exit"] = _round(near_exit if i == 0 else far_exit)
            legs_out.append(item)
        notes.append("价差策略不适用开盘跳空口径；价差=近月−远月，收益率/MFE/MAE均以近月入场价为分母")
        return {
            "entry_price": _round(entry), "exit_price": _round(exit_sp),
            "high_price": _round(high), "low_price": _round(low),
            "pnl_points": _round(pnl_points, 3), "pnl_pct": _round(pnl_pct, 4),
            "mfe_pct": _round(mfe_pct, 4), "mae_pct": _round(mae_pct, 4),
            "is_win": is_win, "status_note": "；".join([x for x in notes if x]),
            "legs": legs_out, "legs_json": json.dumps(legs_out, ensure_ascii=False),
            "plan_status": plan_status, "plan_note": plan_note,
        }

    def _calc_vol(self, snap: dict) -> dict:
        series = self._load_series(snap.get("main_contract"), snap.get("trade_date"), snap.get("batch"))
        legs_meta = self._snapshot_legs(snap)
        vals = self._values_from_series(series)
        if not vals:
            return {
                "entry_price": None, "exit_price": None, "high_price": None, "low_price": None,
                "pnl_points": None, "pnl_pct": None, "mfe_pct": None, "mae_pct": None,
                "is_win": -1, "status_note": f"行情缺失：{series.get('note') or 'unknown'}",
                "legs": legs_meta, "plan_status": "no_plan", "plan_note": "行情缺失，无法验证计划",
            }
        entry, exit_px = vals["entry"], vals["exit"]
        high, low = vals["high"], vals["low"]
        if not entry or exit_px is None:
            return {
                "entry_price": entry, "exit_price": exit_px, "high_price": high, "low_price": low,
                "pnl_points": None, "pnl_pct": None, "mfe_pct": None, "mae_pct": None,
                "is_win": -1, "status_note": "开盘/收盘价缺失，无法验证",
                "legs": legs_meta, "plan_status": "no_plan", "plan_note": "价格缺失，无法验证计划",
            }
        mfe_pct = (high - entry) / entry * 100.0 if high is not None else None
        mae_pct = (low - entry) / entry * 100.0 if low is not None else None
        sigma = _session_implied_move_pct(_safe_float(snap.get("scan_iv")))
        notes: List[str] = [series.get("note") or ""]
        notes.append("MFE/MAE为标的日内最大上行/下行幅度，非期权组合盈亏")
        is_win = -1
        strategy = snap.get("strategy_type")
        plan = self._parse_json_field(snap, "plan_json") or {}
        target = _safe_float((plan.get("target") or {}).get("value"))
        stop = _safe_float((plan.get("stop") or {}).get("value"))
        plan_status = "no_plan"
        plan_note = "无交易计划"
        if strategy == "高VRP":
            put_wall = _safe_float(snap.get("put_wall"))
            call_wall = _safe_float(snap.get("call_wall"))
            if put_wall is None or call_wall is None:
                notes.append("缺少 Put/Call Wall，无法执行区间验证")
            else:
                inside = put_wall <= exit_px <= call_wall
                amp = (high - low) / entry * 100.0 if (high is not None and low is not None) else None
                threshold = max(1.0, 1.5 * sigma) if sigma is not None else 3.0
                rule_win = bool(inside and amp is not None and amp <= threshold)
                is_win = 1 if rule_win else 0
                plan_status = "range_hit" if inside else "range_break"
                plan_note = f"收盘{'位于' if inside else '突破'}区间 [{_fmt_px(put_wall)}, {_fmt_px(call_wall)}]"
                notes.append(
                    f"高VRP区间规则：收盘 {_fmt_px(exit_px)} {'∈' if inside else '∉'} "
                    f"[{_fmt_px(put_wall)}, {_fmt_px(call_wall)}]；日内振幅 "
                    f"{amp:.2f}% {'≤' if (amp is not None and amp <= threshold) else '>'} 阈值 {threshold:.2f}%"
                    if amp is not None else
                    f"高VRP区间规则：收盘 {_fmt_px(exit_px)}；振幅缺失"
                )
        elif strategy == "负Gamma":
            zg = _safe_float(snap.get("zero_gamma"))
            if zg is None:
                notes.append("缺少零Gamma，无法执行突破验证")
            else:
                scan_price = _safe_float(snap.get("scan_price"))
                gapped = (scan_price is not None and entry is not None
                          and ((scan_price < zg and entry >= zg) or (scan_price > zg and entry <= zg)))
                if gapped:
                    breakout = True
                    side = "开盘跳空越过"
                elif entry < zg:
                    breakout = high is not None and high > zg
                    side = "下方"
                elif entry > zg:
                    breakout = low is not None and low < zg
                    side = "上方"
                else:
                    breakout = ((high is not None and high > zg)
                                or (low is not None and low < zg))
                    side = "附近"
                move = abs(exit_px - entry) / entry * 100.0
                threshold = max(0.5, 0.8 * sigma) if sigma is not None else 1.5
                rule_win = bool(breakout and move >= threshold)
                is_win = 1 if rule_win else 0
                notes.append(
                    f"负Gamma突破规则：入场价 {_fmt_px(entry)} 位于零Gamma {_fmt_px(zg)} {side}；"
                    f"{'已突破' if breakout else '未突破'}，收盘相对开盘 {move:.2f}% "
                    f"{'≥' if move >= threshold else '<'} 阈值 {threshold:.2f}%"
                )
                plan_status = self._plan_hit_status(
                    str(plan.get("direction") or "SHORT"),
                    self._bars_from_series(series), target, stop,
                    (plan.get("entry") or {}).get("zone") if plan else None,
                ) if plan else "no_plan"
                plan_note = self._plan_status_cn(plan_status)
                if plan:
                    plan_note = f"计划进场 {self._plan_entry_text(plan)}；止盈 {_fmt_px(target)} / 止损 {_fmt_px(stop)}；{plan_note}"
        if not series.get("complete"):
            is_win = -1
            notes.append("行情未收盘/数据不完整，暂不计入胜率")
        return {
            "entry_price": _round(entry), "exit_price": _round(exit_px),
            "high_price": _round(high), "low_price": _round(low),
            "pnl_points": None, "pnl_pct": None,
            "mfe_pct": _round(mfe_pct, 4), "mae_pct": _round(mae_pct, 4),
            "is_win": is_win, "status_note": "；".join([x for x in notes if x]),
            "legs": legs_meta, "legs_json": json.dumps(legs_meta, ensure_ascii=False),
            "plan_status": plan_status, "plan_note": plan_note,
        }

    def _review_one(self, snap: dict) -> dict:
        now = TZ_NOW()
        base = {
            "snapshot_id": snap.get("id"),
            "trade_date": snap.get("trade_date"),
            "review_time": now.strftime("%Y-%m-%d %H:%M:%S"),
            "entry_price": None, "exit_price": None, "high_price": None, "low_price": None,
            "gap_pct": None, "pnl_points": None, "pnl_pct": None,
            "mfe_pct": None, "mae_pct": None, "is_win": -1, "status_note": "",
            "legs_json": None, "plan_status": "no_plan", "plan_note": "无交易计划",
        }
        try:
            strategy = snap.get("strategy_type")
            if strategy == "结构极值":
                res = self._calc_spread(snap)
            elif strategy in ("高VRP", "负Gamma"):
                res = self._calc_vol(snap)
            else:
                res = self._calc_directional(snap)
            base.update(res)
            scan_price = _safe_float(snap.get("scan_price"))
            entry = _safe_float(base.get("entry_price"))
            if strategy != "结构极值" and scan_price and entry is not None:
                base["gap_pct"] = _round((entry - scan_price) / scan_price * 100.0, 4)
        except Exception as e:
            base["is_win"] = -1
            base["status_note"] = f"复盘异常：{type(e).__name__}: {str(e)[:160]}"
        if base.get("status_note"):
            base["status_note"] = str(base["status_note"])[:600]
        return base

    # ------------------------------------------------------------------
    # 统计
    # ------------------------------------------------------------------
    @staticmethod
    def _summarize(records: List[dict]) -> dict:
        total = len(records)
        reviewed = wins = losses = flats = 0
        pnl_vals: List[float] = []
        win_vals: List[float] = []
        loss_vals: List[float] = []
        plan_eval = plan_target = plan_stop = plan_neither = plan_ambiguous = plan_not_triggered = 0
        for r in records:
            rev = r.get("review")
            if not rev:
                continue
            reviewed += 1
            ps = str(rev.get("plan_status") or "")
            not_triggered = (ps == "entry_not_triggered")
            if not_triggered:
                plan_not_triggered += 1
            iw = _safe_int(rev.get("is_win"))
            # 审计 P0-4：只有「已触发进场」的计划才计入方向胜率与收益统计，
            # 未触发进场的计划（entry_not_triggered）不应虚增胜率样本。
            if not not_triggered:
                if iw == 1:
                    wins += 1
                elif iw == 0:
                    losses += 1
                else:
                    flats += 1
                # 仅把已判定胜负（1/0）的完整记录纳入平均收益与盈亏比，
                # 避免盘中未收盘/数据缺失的临时 pnl 污染盘后统计
                if iw in (0, 1):
                    p = _safe_float(rev.get("pnl_pct"))
                    if p is not None:
                        pnl_vals.append(p)
                        if p > 0:
                            win_vals.append(p)
                        elif p < 0:
                            loss_vals.append(p)
            if not_triggered:
                continue
            if ps and ps not in ("no_plan", "range_hit", "range_break"):
                plan_eval += 1
                if ps in ("target_first", "target_hit"):
                    plan_target += 1
                elif ps in ("stop_first", "stop_hit"):
                    plan_stop += 1
                elif ps == "both_same_bar":
                    plan_ambiguous += 1
                elif ps == "neither":
                    plan_neither += 1
        denom = wins + losses
        win_rate = _pct(wins, denom) if denom else None
        avg_pnl = round(sum(pnl_vals) / len(pnl_vals), 4) if pnl_vals else None
        avg_win = round(sum(win_vals) / len(win_vals), 4) if win_vals else None
        avg_loss = round(sum(loss_vals) / len(loss_vals), 4) if loss_vals else None
        gross_win = sum(win_vals)
        gross_loss = abs(sum(loss_vals))
        profit_factor = round(gross_win / gross_loss, 2) if gross_loss > 1e-12 else None
        plan_denom = plan_target + plan_stop + plan_neither
        return {
            "total": total,
            "reviewed": reviewed,
            "wins": wins,
            "losses": losses,
            "flats": flats,
            "winRate": win_rate,
            "avgPnlPct": avg_pnl,
            "avgWinPct": avg_win,
            "avgLossPct": avg_loss,
            "profitFactor": profit_factor,
            "pnlSample": len(pnl_vals),
            "grossWinPct": round(gross_win, 2),
            "grossLossPct": round(-gross_loss, 2),
            "planEvaluated": plan_eval,
            "planTargetHits": plan_target,
            "planStopHits": plan_stop,
            "planNeither": plan_neither,
            "planAmbiguous": plan_ambiguous,
            "planNotTriggered": plan_not_triggered,
            "planHitRate": _pct(plan_target, plan_denom) if plan_denom else None,
            # 可执行计划胜率：仅统计真正触发进场且见分晓（先止盈/先止损）的计划
            "execWinRate": _pct(plan_target, plan_target + plan_stop) if (plan_target + plan_stop) else None,
            "winRateBasis": "entry_triggered",
        }

    def _trend(self, end_date: str, days: int) -> List[dict]:
        date_rows = self.store.list_dates(limit=days, end_date=end_date)
        date_rows.reverse()
        dates = [x["date"] for x in date_rows]
        if not dates:
            return []
        rows = self.store.stats_rows(dates)
        by_date: Dict[str, dict] = {
            d: {"total": 0, "reviewed": 0, "wins": 0, "losses": 0, "flats": 0, "pnl": []}
            for d in dates
        }
        for d, is_win, pnl, ps in rows:
            bucket = by_date.get(d)
            if not bucket:
                continue
            bucket["total"] += 1
            # 审计 P0-4：未触发进场区间的计划不计入胜率/收益（与汇总口径一致）
            if str(ps or "") == "entry_not_triggered":
                continue
            iw = _safe_int(is_win)
            if iw is None:
                continue
            bucket["reviewed"] += 1
            if iw == 1:
                bucket["wins"] += 1
            elif iw == 0:
                bucket["losses"] += 1
            else:
                bucket["flats"] += 1
            if iw in (0, 1):
                p = _safe_float(pnl)
                if p is not None:
                    bucket["pnl"].append(p)

        out: List[dict] = []
        cum_wins = cum_losses = 0
        cum_pnl_sum = 0.0
        cum_pnl_n = 0
        for d in dates:
            b = by_date[d]
            day_den = b["wins"] + b["losses"]
            day_wr = _pct(b["wins"], day_den) if day_den else None
            cum_wins += b["wins"]
            cum_losses += b["losses"]
            cum_den = cum_wins + cum_losses
            cum_wr = _pct(cum_wins, cum_den) if cum_den else None
            if b["pnl"]:
                cum_pnl_sum += sum(b["pnl"])
                cum_pnl_n += len(b["pnl"])
            out.append({
                "date": d,
                "label": f"{d[4:6]}-{d[6:]}",
                "total": b["total"],
                "reviewed": b["reviewed"],
                "wins": b["wins"],
                "losses": b["losses"],
                "flats": b["flats"],
                "winRate": day_wr,
                "cumWinRate": cum_wr,
                "avgPnlPct": round(sum(b["pnl"]) / len(b["pnl"]), 4) if b["pnl"] else None,
                "cumAvgPnlPct": round(cum_pnl_sum / cum_pnl_n, 4) if cum_pnl_n else None,
            })
        return out

    def build_payload(self, trade_date: Optional[str] = None) -> dict:
        dates = self.store.list_dates(limit=180)
        td = normalize_trade_date(trade_date)
        if not td:
            td = dates[0]["date"] if dates else self.default_review_date()
        snaps = self.store.list_snapshots(td)
        reviews = {r["snapshot_id"]: r for r in self.store.list_reviews(td)}
        records = [{"snapshot": s, "review": reviews.get(s["id"])} for s in snaps]
        # 一手人民币核算：乘数与保证金率复用资金流热力同源配置
        mults, rates = _one_lot_context()
        for rec in records:
            if rec.get("review"):
                rec["review"]["oneLot"] = self._one_lot_metrics(rec, mults, rates)
        summary = self._summarize(records)
        summary.update(self._aggregate_one_lot(records))

        batch_stats = []
        for batch in ("2045_night", "0845_day"):
            group = [r for r in records if r["snapshot"].get("batch") == batch]
            item = self._summarize(group)
            item.update(self._aggregate_one_lot(group))
            meta = BATCH_META[batch]
            batch_stats.append({
                "batch": batch,
                "label": meta["label"],
                "tag": meta["tag"],
                **item,
            })

        strategy_stats = []
        for name in STRATEGY_ORDER:
            group = [r for r in records if r["snapshot"].get("strategy_type") == name]
            item = self._summarize(group)
            item.update(self._aggregate_one_lot(group))
            strategy_stats.append({"strategy": name, **item})

        return {
            "ok": True,
            "tradeDate": td,
            "tradeDateLabel": trade_date_label(td),
            "generatedAt": TZ_NOW().strftime("%Y-%m-%d %H:%M:%S"),
            "summary": summary,
            "batchStats": batch_stats,
            "strategyStats": strategy_stats,
            "records": records,
            "availableDates": [d["date"] for d in dates],
            "dateCounts": {d["date"]: d["count"] for d in dates},
            "trend": {
                "7": self._trend(td, 7),
                "30": self._trend(td, 30),
            },
        }

    # ------------------------------------------------------------------
    # 复盘执行
    # ------------------------------------------------------------------
    def _prefetch(self, codes: List[str]):
        uniq = sorted({c.strip().upper() for c in codes if c and c.strip()})
        if not uniq:
            return
        try:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=3) as pool:
                list(pool.map(lambda c: (self._fetch_minute(c), self._fetch_daily(c)), uniq))
        except Exception:
            for c in uniq:
                try:
                    self._fetch_minute(c)
                    self._fetch_daily(c)
                except Exception:
                    pass

    def run_review(self, trade_date: Optional[str] = None, push: bool = False,
                   force: bool = True) -> dict:
        td = normalize_trade_date(trade_date) or self.default_review_date()
        with self._run_lock:
            t0 = time.time()
            snaps = self.store.list_snapshots(td)
            if not snaps:
                payload = self.build_payload(td)
                return {
                    "ok": True, "tradeDate": td, "reviewed": 0, "missing": 0,
                    "skipped": 0, "elapsedMs": 0, "payload": payload, "push": None,
                    "message": "该交易日暂无留档机会",
                }
            codes: List[str] = []
            for s in snaps:
                if s.get("spread_legs"):
                    codes.extend(x.strip() for x in str(s["spread_legs"]).split(",") if x.strip())
                elif s.get("main_contract"):
                    codes.append(str(s["main_contract"]))
            self._prefetch(codes)

            reviewed = missing = 0
            errors: List[str] = []
            for s in snaps:
                try:
                    rev = self._review_one(s)
                    self.store.upsert_review(rev)
                    reviewed += 1
                    if rev.get("is_win") == -1:
                        missing += 1
                except Exception as e:
                    errors.append(f"{s.get('symbol')}: {str(e)[:80]}")
                    self.store.upsert_review({
                        "snapshot_id": s.get("id"), "trade_date": td,
                        "review_time": TZ_NOW().strftime("%Y-%m-%d %H:%M:%S"),
                        "entry_price": None, "exit_price": None, "high_price": None,
                        "low_price": None, "gap_pct": None, "pnl_points": None,
                        "pnl_pct": None, "mfe_pct": None, "mae_pct": None,
                        "is_win": -1, "status_note": f"复盘异常：{str(e)[:200]}",
                    })
                    reviewed += 1
                    missing += 1
            payload = self.build_payload(td)
            summary = payload.get("summary") or {}
            self._last_review = {
                "tradeDate": td,
                "reviewTime": TZ_NOW().strftime("%Y-%m-%d %H:%M:%S"),
                "reviewed": reviewed,
                "winRate": summary.get("winRate"),
                "source": "run",
            }
            push_res = None
            if push:
                push_res = self._push_payload(payload)
            return {
                "ok": True,
                "tradeDate": td,
                "reviewed": reviewed,
                "missing": missing,
                "skipped": 0,
                "elapsedMs": int((time.time() - t0) * 1000),
                "errors": errors[:8],
                "payload": payload,
                "push": push_res,
                "message": f"复盘完成：{reviewed} 笔，胜率 "
                           f"{_fmt_pct(summary.get('winRate'), 2, False)}",
            }

    # ------------------------------------------------------------------
    # 飞书卡片
    # ------------------------------------------------------------------
    @staticmethod
    def _review_legs_detail(record: dict) -> str:
        r = record.get("review") or {}
        legs = ReviewEngine._parse_json_field(r, "legs_json")
        if not isinstance(legs, list) or not legs:
            s = record.get("snapshot") or {}
            legs = ReviewEngine._snapshot_legs(s)
        parts = []
        for leg in legs or []:
            code = str(leg.get("code") or "")
            side = ReviewEngine._leg_side_cn(leg.get("side"))
            entry = _safe_float(leg.get("entry"))
            exit_px = _safe_float(leg.get("exit"))
            if entry is not None and exit_px is not None:
                parts.append(f"{side} {code} {_fmt_px(entry)}→{_fmt_px(exit_px)}".strip())
            elif code:
                parts.append(f"{side} {code}".strip())
        return "；".join([p for p in parts if p])

    @staticmethod
    def _record_line(idx: int, record: dict) -> str:
        """极简指令单：仅保留合约、方向、价格轨迹、一手盈亏/ROE/MFE/MAE 与胜负。"""
        s = record.get("snapshot") or {}
        r = record.get("review") or {}
        batch = BATCH_META.get(s.get("batch"), {})
        iw = _safe_int(r.get("is_win"))
        result = "WAIT" if r.get("is_win") is None else (
            "WIN" if iw == 1 else ("LOSS" if iw == 0 else "FLAT")
        )
        direction = str(s.get("direction") or "")
        dir_badge = DIR_BADGE.get(direction, direction or "--")
        contract = ReviewEngine._legs_display(s)
        head = (f"**{idx}. {s.get('name')} {s.get('symbol')}｜{batch.get('tag', '')} "
                f"{s.get('strategy_type') or '--'}｜{dir_badge}｜{result}**")
        if r.get("is_win") is None:
            return f"{head}\n`{contract}`　待 15:10 验证"
        entry = _safe_float(r.get("entry_price"))
        exit_px = _safe_float(r.get("exit_price"))
        if s.get("strategy_type") == "结构极值":
            price_line = f"价差 {_fmt_px(entry)} → {_fmt_px(exit_px)}"
        else:
            price_line = f"开盘 {_fmt_px(entry)} → 收盘 {_fmt_px(exit_px)}"
        lot = r.get("oneLot") or {}
        if s.get("strategy_type") in ("高VRP", "负Gamma"):
            money_line = (
                "收盘盈亏 --（规则验证）｜ROE --"
                f"｜标的 MFE {_fmt_pct(_safe_float(lot.get('mfePct')))}"
                f" / MAE {_fmt_pct(_safe_float(lot.get('maePct')))}"
            )
        else:
            money_line = (
                f"一手收盘盈亏 **{_fmt_money(_safe_float(lot.get('pnlYuan')))}**"
                f"（{_fmt_px(_safe_float(lot.get('pnlPts')))} 点）"
                f"｜保证金收益率 **{_fmt_pct(_safe_float(lot.get('roe')))}**"
                f"｜一手 MFE {_fmt_money(_safe_float(lot.get('mfeYuan')))}"
                f" / MAE {_fmt_money(_safe_float(lot.get('maeYuan')))}"
            )
        return f"{head}\n`{contract}`　{price_line}\n{money_line}"

    def build_card(self, payload: dict) -> dict:
        summary = payload.get("summary") or {}
        wr = _safe_float(summary.get("winRate"))
        template = "green" if (wr is not None and wr >= 50) else ("red" if wr is not None else "blue")
        title = f"《商品期货/期权 · 盘后复盘验证 · {payload.get('tradeDateLabel')}》"
        pf = summary.get("profitFactor")
        pf_txt = "∞" if (pf is None and (summary.get("wins") or 0) > 0 and (summary.get("losses") or 0) == 0) \
            else (f"{pf:.2f}" if pf is not None else "--")
        avg_pnl = _safe_float(summary.get("avgPnlPct"))
        plan_eval = int(summary.get("planEvaluated") or 0)
        plan_line = ""
        if plan_eval:
            plan_line = (
                f"\n**计划命中**：{_fmt_pct(summary.get('planHitRate'), 2, False)}"
                f"（目标 {summary.get('planTargetHits', 0)} / 止损 {summary.get('planStopHits', 0)}"
                f" / 未触及 {summary.get('planNeither', 0)}"
                + (f" / 未触发进场 {summary.get('planNotTriggered', 0)}" if summary.get('planNotTriggered') else "")
                + (f" / 同柱双触 {summary.get('planAmbiguous', 0)}" if summary.get('planAmbiguous') else "")
                + f"，已评估 {plan_eval} 笔）"
            )
        overview = (
            f"**验证总览**\n"
            f"**验证** {summary.get('total', 0)} 笔（已复盘 {summary.get('reviewed', 0)}）"
            f"　**总胜率** {_fmt_pct(summary.get('winRate'), 2, False)}"
            f"（{summary.get('wins', 0)}胜 / {summary.get('losses', 0)}负 / {summary.get('flats', 0)}平）"
            f"　**盈亏比** {pf_txt}\n"
            f"**平均保证金收益率** {_fmt_pct(_safe_float(summary.get('oneLotAvgRoe')))}"
            f"　**1手收盘盈亏** {_fmt_money(_safe_float(summary.get('oneLotPnlYuan')))}"
            f"（可核算 {summary.get('oneLotCount', 0)} 笔）"
            f"　**价格均值** {_fmt_pct(avg_pnl)}（{summary.get('pnlSample', 0)} 笔）\n"
            f"**1手MFE / MAE** {_fmt_money(_safe_float(summary.get('oneLotMfeYuan')))}"
            f" / {_fmt_money(_safe_float(summary.get('oneLotMaeYuan')))}"
            f"{plan_line}"
        )
        elements: List[dict] = [
            {"tag": "div", "text": {"tag": "lark_md", "content": overview}},
            {"tag": "hr"},
        ]
        batch_lines = ["**分批对比**"]
        for b in payload.get("batchStats") or []:
            batch_lines.append(
                f"{b.get('tag')} **{b.get('label')}**：胜率 {_fmt_pct(b.get('winRate'), 2, False)}"
                f"（{b.get('wins', 0)}胜/{b.get('losses', 0)}负/{b.get('flats', 0)}平）"
                f"　均ROE {_fmt_pct(_safe_float(b.get('oneLotAvgRoe')))}"
                f"　1手合计 {_fmt_money(_safe_float(b.get('oneLotPnlYuan')))}"
                f"　样本 {b.get('total', 0)}"
            )
        elements.append({"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(batch_lines)}})
        strat_lines = ["**分类统计**"]
        for s in payload.get("strategyStats") or []:
            strat_lines.append(
                f"**{s.get('strategy')}**：胜率 {_fmt_pct(s.get('winRate'), 2, False)}"
                f"（{s.get('wins', 0)}胜/{s.get('losses', 0)}负/{s.get('flats', 0)}平）"
                f"　均ROE {_fmt_pct(_safe_float(s.get('oneLotAvgRoe')))}"
                f"　1手合计 {_fmt_money(_safe_float(s.get('oneLotPnlYuan')))}"
                f"　样本 {s.get('total', 0)}"
            )
        elements.append({"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(strat_lines)}})
        elements.append({"tag": "hr"})

        records = payload.get("records") or []
        elements.append({"tag": "div", "text": {"tag": "lark_md", "content": "**逐笔明细**"}})
        shown = records[:30]
        for i, rec in enumerate(shown, 1):
            elements.append({"tag": "div", "text": {"tag": "lark_md", "content": self._record_line(i, rec)}})
            if i < len(shown):
                elements.append({"tag": "hr"})
        if len(records) > len(shown):
            elements.append({
                "tag": "div",
                "text": {"tag": "lark_md",
                         "content": f"其余 {len(records) - len(shown)} 笔请在「投顾机会扫描 → 盘后复盘」查看。"},
            })
        elements.append({
            "tag": "note",
            "elements": [{
                "tag": "plain_text",
                "content": "口径：一手按开盘价进场、收盘价平仓；收盘盈亏=点数×合约乘数；"
                           "MFE/MAE=盘中最大有利/不利点数×合约乘数；保证金收益率=一手收盘盈亏÷一手占用保证金；"
                           "单腿保证金=开盘价×乘数×保证金率，跨期套利取两腿中较大一腿单边保证金；"
                           "乘数与保证金率取自资金流热力同源配置。高VRP/负Gamma 为规则验证，不折算期权一手盈亏。"
                           "本内容仅供内部研究参考，不构成投资建议。",
            }],
        })
        return {
            "msg_type": "interactive",
            "card": {
                "config": {"wide_screen_mode": True},
                "header": {"template": template, "title": {"tag": "plain_text", "content": title}},
                "elements": elements,
            },
        }

    # ------------------------------------------------------------------
    # 9:16 长图（1080×1920）
    # ------------------------------------------------------------------
    @staticmethod
    def _font_path(bold: bool = False) -> Optional[str]:
        candidates = [
            r"C:\Windows\Fonts\msyhbd.ttc" if bold else r"C:\Windows\Fonts\msyh.ttc",
            r"C:\Windows\Fonts\msyh.ttc",
            r"C:\Windows\Fonts\simhei.ttf",
            "/System/Library/Fonts/PingFang.ttc",
            "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
        ]
        for p in candidates:
            if os.path.exists(p):
                return p
        return None

    def _load_font(self, size: int, bold: bool = False):
        from PIL import ImageFont
        path = self._font_path(bold)
        if path:
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                pass
        return ImageFont.load_default()

    @staticmethod
    def _mono_path(bold: bool = False) -> Optional[str]:
        candidates = [
            r"C:\Windows\Fonts\consolab.ttf" if bold else r"C:\Windows\Fonts\consola.ttf",
            r"C:\Windows\Fonts\consola.ttf",
            "/System/Library/Fonts/Menlo.ttc",
            "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
        ]
        for p in candidates:
            if os.path.exists(p):
                return p
        return None

    def _load_mono(self, size: int, bold: bool = False):
        from PIL import ImageFont
        path = self._mono_path(bold)
        if path:
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                pass
        return self._load_font(size, bold)

    @staticmethod
    def _text_w(draw, text: str, font) -> int:
        try:
            box = draw.textbbox((0, 0), str(text), font=font)
            return int(box[2] - box[0])
        except Exception:
            return len(str(text)) * 10

    def _truncate(self, draw, text: str, font, max_w: int) -> str:
        s = str(text or "")
        if self._text_w(draw, s, font) <= max_w:
            return s
        while len(s) > 1 and self._text_w(draw, s + "…", font) > max_w:
            s = s[:-1]
        return s + "…"

    def _fit_font(self, draw, text: str, max_w: int, base_size: int, bold: bool = True):
        size = base_size
        while size > 14:
            font = self._load_font(size, bold)
            if self._text_w(draw, text, font) <= max_w:
                return font
            size -= 2
        return self._load_font(size, bold)

    def build_review_image(self, payload: dict) -> Tuple[Optional[bytes], str]:
        try:
            from PIL import Image, ImageDraw
        except Exception as e:
            return None, f"Pillow 未安装：{e}"
        try:
            W, H = 1080, 1920
            BG = (11, 14, 18)
            ROW_ALT = (17, 20, 25)
            LINE = (38, 43, 51)
            LINE_STRONG = (64, 70, 82)
            TEXT = (230, 237, 243)
            MUTED = (139, 148, 158)
            DIM = (110, 118, 129)
            ACCENT = (214, 168, 75)
            GREEN = (63, 185, 80)
            RED = (248, 81, 73)
            BLUE = (88, 166, 255)
            AMBER = (210, 153, 34)
            DIR_COLOR = {
                "LONG": GREEN, "SHORT": RED, "SPREAD_LONG": BLUE,
                "SPREAD_SHORT": AMBER, "RANGE": MUTED,
                "SHORT_VOL": MUTED, "LONG_VOL": MUTED,
            }

            # 机构终端风格：纯深灰底 + 1px 细线 + 单一金色强调，无渐变无发光
            img = Image.new("RGB", (W, H), BG)
            draw = ImageDraw.Draw(img)
            X, RIGHT = 56, 1024

            f_brand = self._load_mono(16, True)
            f_title = self._load_font(44, True)
            f_right = self._load_mono(17, False)
            f_head = self._load_font(14, False)
            f_kpi_k = self._load_font(14, False)
            f_kpi_v = self._load_mono(28, True)
            f_kpi_s = self._load_font(12, False)
            f_name = self._load_font(23, True)
            f_meta = self._load_font(15, False)
            f_tag = self._load_font(17, True)
            f_badge = self._load_font(13, True)
            f_val = self._load_mono(18, True)
            f_price = self._load_font(16, False)
            f_sub = self._load_font(12, False)
            f_lot = self._load_mono(13, False)
            f_lot_cn = self._load_font(12, False)
            f_foot = self._load_font(12, False)
            f_foot_s = self._load_mono(11, False)

            def right_text(x, y, s, font, fill):
                draw.text((x, y), str(s), font=font, fill=fill, anchor="rt")

            def draw_badge(x, y, label, color, width=48):
                draw.rectangle([x, y, x + width, y + 22], outline=color, width=1)
                draw.text((x + width / 2, y + 11), str(label), font=f_badge, fill=color, anchor="mm")
                return width

            records = payload.get("records") or []
            summary = payload.get("summary") or {}
            total = int(summary.get("total") or 0)
            reviewed = int(summary.get("reviewed") or 0)
            wins = int(summary.get("wins") or 0)
            losses = int(summary.get("losses") or 0)
            flats = int(summary.get("flats") or 0)
            wr = _safe_float(summary.get("winRate"))
            avg_roe = _safe_float(summary.get("oneLotAvgRoe"))
            lot_pnl = _safe_float(summary.get("oneLotPnlYuan"))
            lot_count = int(summary.get("oneLotCount") or 0)
            mfe_sum = _safe_float(summary.get("oneLotMfeYuan"))
            mae_sum = _safe_float(summary.get("oneLotMaeYuan"))
            pf = summary.get("profitFactor")
            pf_txt = "∞" if (pf is None and wins > 0 and losses == 0) else (f"{pf:.2f}" if pf is not None else "--")

            # 顶部：终端标识 + 标题
            draw.text((X, 34), "QUANT v6 / REVIEW DESK", font=f_brand, fill=MUTED, anchor="lt")
            right_text(RIGHT, 34, payload.get("generatedAt") or "", f_brand, MUTED)
            draw.text((X, 82), "盘后复盘验证", font=f_title, fill=TEXT, anchor="lt")
            right_text(RIGHT, 82,
                       f"{payload.get('tradeDateLabel') or ''} · {len(records)} RECORDS · 1 LOT · CNY",
                       f_right, MUTED)
            draw.line([(X, 138), (X + 64, 138)], fill=ACCENT, width=2)
            draw.line([(X + 72, 139), (RIGHT, 139)], fill=LINE, width=1)

            # 汇总条：4 项核心指标
            kpis = [
                ("验证总数", str(total), f"已复盘 {reviewed}", TEXT),
                ("总胜率", _fmt_pct(wr, 1, False), f"{wins}胜 / {losses}负 / {flats}平",
                 GREEN if (wr or 0) >= 50 else RED),
                ("平均保证金收益率", _fmt_pct(avg_roe), f"{lot_count} 笔可核算",
                 GREEN if (avg_roe or 0) >= 0 else RED),
                ("1手收盘盈亏 (¥)", _fmt_money(lot_pnl),
                 f"均 {_fmt_money(_safe_float(summary.get('oneLotAvgPnlYuan')))}",
                 GREEN if (lot_pnl or 0) >= 0 else RED),
            ]
            ky0, kh = 160, 104
            kw = int((RIGHT - X) / 4)
            draw.rectangle([X, ky0, RIGHT, ky0 + kh], outline=LINE, width=1)
            for i, (label, value, sub, color) in enumerate(kpis):
                kx = X + i * kw
                if i:
                    draw.line([(kx, ky0 + 12), (kx, ky0 + kh - 12)], fill=LINE, width=1)
                draw.text((kx + 16, ky0 + 14), label, font=f_kpi_k, fill=MUTED, anchor="lt")
                draw.text((kx + 16, ky0 + 40), value, font=f_kpi_v, fill=color, anchor="lt")
                draw.text((kx + 16, ky0 + 78), self._truncate(draw, sub, f_kpi_s, kw - 32),
                          font=f_kpi_s, fill=DIM, anchor="lt")

            meta_bits = [
                f"1手MFE / MAE {_fmt_money(mfe_sum)} / {_fmt_money(mae_sum)}",
                f"盈亏比 {pf_txt}",
                f"价格均值 {_fmt_pct(_safe_float(summary.get('avgPnlPct')))}",
            ]
            plan_eval = int(summary.get("planEvaluated") or 0)
            if plan_eval:
                meta_bits.append(f"计划命中 {_fmt_pct(summary.get('planHitRate'), 1, False)}")
            draw.text((X, 284), self._truncate(draw, "　｜　".join(meta_bits), f_kpi_s, RIGHT - X),
                      font=f_kpi_s, fill=MUTED, anchor="lt")

            # 表格列头
            cols = {"sym": X, "tag": 300, "dir": 404, "price": 690, "pnl": 800, "roe": 900, "mfe": RIGHT}
            head_y = 318
            draw.text((cols["sym"], head_y), "品种 / 合约", font=f_head, fill=DIM, anchor="lt")
            draw.text((cols["tag"], head_y), "策略 / 方向", font=f_head, fill=DIM, anchor="lt")
            right_text(cols["price"], head_y, "开盘 → 收盘", f_head, DIM)
            right_text(cols["pnl"], head_y, "收盘盈亏(¥)", f_head, DIM)
            right_text(cols["roe"], head_y, "保证金收益率", f_head, DIM)
            right_text(cols["mfe"], head_y, "1手MFE/MAE", f_head, DIM)
            draw.line([(X, head_y + 26), (RIGHT, head_y + 26)], fill=LINE_STRONG, width=1)

            reviewed_records = [r for r in records if r.get("review")]
            shown = reviewed_records[:8]
            row_top = head_y + 34
            footer_y = 1774
            n = max(1, len(shown))
            row_h = min(196, (footer_y - row_top) / n)
            if not shown:
                draw.text((W / 2, 900), "暂无已复盘记录", font=self._load_font(26, True), fill=MUTED, anchor="mm")
            for i, rec in enumerate(shown):
                s = rec.get("snapshot") or {}
                r = rec.get("review") or {}
                lot = r.get("oneLot") or {}
                strategy = str(s.get("strategy_type") or "--")
                is_vol = strategy in ("高VRP", "负Gamma")
                iw = _safe_int(r.get("is_win"))
                y = row_top + i * row_h
                dy = max(0, min(48, (row_h - 100) / 2))
                if i % 2 == 1:
                    draw.rectangle([X, y, RIGHT, y + row_h - 1], fill=ROW_ALT)
                draw.line([(X, y + row_h - 1), (RIGHT, y + row_h - 1)], fill=LINE, width=1)

                # 序号 + 品种 / 合约 + 胜负徽章
                draw.text((X, y + dy + 26), f"{i + 1:02d}", font=self._load_mono(17, False), fill=DIM, anchor="lt")
                nx = X + 34
                name = f"{s.get('name') or s.get('symbol')} {s.get('symbol') or ''}"
                name_max = cols["tag"] - nx - 58
                draw.text((nx, y + dy + 24), self._truncate(draw, name, f_name, name_max),
                          font=f_name, fill=TEXT, anchor="lt")
                res = "WAIT" if r.get("is_win") is None else (
                    "WIN" if iw == 1 else ("LOSS" if iw == 0 else "FLAT")
                )
                res_color = GREEN if res == "WIN" else (RED if res == "LOSS" else MUTED)
                name_w = min(self._text_w(draw, name, f_name), name_max)
                draw_badge(nx + name_w + 8, y + dy + 28, res, res_color)
                contract = self._legs_display(s)
                draw.text((nx, y + dy + 58), self._truncate(draw, contract, f_meta, cols["tag"] - nx - 10),
                          font=f_meta, fill=MUTED, anchor="lt")

                # 策略标签 + 方向徽章
                tag_color = STRATEGY_COLOR.get(strategy, BLUE)
                draw.rectangle([cols["tag"], y + dy + 29, cols["tag"] + 7, y + dy + 36], fill=tag_color)
                draw.text((cols["tag"] + 14, y + dy + 25), strategy, font=f_tag, fill=TEXT, anchor="lt")
                direction = str(s.get("direction") or "")
                dir_label = DIR_BADGE.get(direction, direction or "--")
                draw_badge(cols["dir"], y + dy + 50, dir_label, DIR_COLOR.get(direction, MUTED), width=64)

                # 开盘 → 收盘（价差 / 标的价格）
                entry = _safe_float(r.get("entry_price"))
                exit_px = _safe_float(r.get("exit_price"))
                if strategy == "结构极值":
                    price_line = f"价差 {_fmt_px(entry)} → {_fmt_px(exit_px)}"
                else:
                    price_line = f"{_fmt_px(entry)} → {_fmt_px(exit_px)}"
                right_text(cols["price"], y + dy + 32, self._truncate(draw, price_line, f_price, 220),
                           f_price, TEXT)

                # 一手收盘盈亏 + 保证金收益率
                pnl_val = _safe_float(lot.get("pnlYuan"))
                roe_val = _safe_float(lot.get("roe"))
                pnl_pts = _safe_float(lot.get("pnlPts"))
                if r.get("is_win") is None:
                    right_text(cols["pnl"], y + dy + 28, "--", f_val, DIM)
                    right_text(cols["pnl"], y + dy + 54, "待验证", f_sub, DIM)
                    right_text(cols["roe"], y + dy + 28, "--", f_val, DIM)
                    right_text(cols["roe"], y + dy + 54, "保证金 --", f_sub, DIM)
                elif is_vol:
                    right_text(cols["pnl"], y + dy + 28, "--", f_val, DIM)
                    right_text(cols["pnl"], y + dy + 54, "规则验证", f_sub, DIM)
                    right_text(cols["roe"], y + dy + 28, "--", f_val, DIM)
                    right_text(cols["roe"], y + dy + 54, "规则验证", f_sub, DIM)
                else:
                    pnl_color = GREEN if (pnl_val or 0) > 0 else (RED if (pnl_val or 0) < 0 else MUTED)
                    right_text(cols["pnl"], y + dy + 26, _fmt_money(pnl_val), f_val, pnl_color)
                    right_text(cols["pnl"], y + dy + 52, f"{_fmt_px(pnl_pts)} 点", f_sub, DIM)
                    roe_color = GREEN if (roe_val or 0) > 0 else (RED if (roe_val or 0) < 0 else MUTED)
                    right_text(cols["roe"], y + dy + 26, _fmt_pct(roe_val), f_val, roe_color)
                    margin = _safe_float(lot.get("marginYuan"))
                    right_text(cols["roe"], y + dy + 52,
                               f"保证金 {_fmt_money_short(margin, False)}" if margin else "保证金 --",
                               f_sub, DIM)

                # 一手 MFE / MAE
                if is_vol:
                    right_text(cols["mfe"], y + dy + 24,
                               f"标的 {_fmt_pct(_safe_float(lot.get('mfePct')))}", f_lot_cn, MUTED)
                    right_text(cols["mfe"], y + dy + 46,
                               f"标的 {_fmt_pct(_safe_float(lot.get('maePct')))}", f_lot_cn, MUTED)
                else:
                    mfe_val = _safe_float(lot.get("mfeYuan"))
                    mae_val = _safe_float(lot.get("maeYuan"))
                    right_text(cols["mfe"], y + dy + 24, f"MFE {_fmt_money(mfe_val)}", f_lot,
                               GREEN if (mfe_val or 0) > 0 else MUTED)
                    right_text(cols["mfe"], y + dy + 46, f"MAE {_fmt_money(mae_val)}", f_lot,
                               RED if (mae_val or 0) < 0 else MUTED)
            if len(reviewed_records) > len(shown):
                draw.text((X, footer_y + 2), f"其余 {len(reviewed_records) - len(shown)} 笔请在投顾工作台查看",
                          font=f_sub, fill=DIM, anchor="lt")

            # Footer：口径与合规
            draw.line([(X, 1800), (RIGHT, 1800)], fill=LINE_STRONG, width=1)
            draw.text((X, 1818), self._truncate(draw,
                      "一手 = 开盘价进场 / 收盘价平仓；收盘盈亏 = 点数 × 合约乘数；MFE/MAE = 盘中最大有利/不利点数 × 合约乘数。",
                      f_foot, 900), font=f_foot, fill=MUTED, anchor="lt")
            draw.text((X, 1842), self._truncate(draw,
                      "保证金收益率 = 一手收盘盈亏 ÷ 一手占用保证金；单腿保证金 = 开盘价 × 乘数 × 保证金率；跨期套利取两腿较大一腿单边保证金。",
                      f_foot, 900), font=f_foot, fill=MUTED, anchor="lt")
            draw.text((X, 1868), self._truncate(draw,
                      "保证金率与乘数取自资金流热力同源配置；高VRP/负Gamma 为规则验证。本报告仅供内部研究参考，不构成投资建议。",
                      f_foot, 820), font=f_foot, fill=DIM, anchor="lt")
            right_text(RIGHT, 1868, "QUANT v6 / REVIEW", f_foot_s, ACCENT)

            buf = io.BytesIO()
            img.save(buf, format="PNG", optimize=True)
            return buf.getvalue(), ""
        except Exception as e:
            return None, f"长图生成失败：{type(e).__name__}: {str(e)[:200]}"

    # ------------------------------------------------------------------
    # 飞书推送
    # ------------------------------------------------------------------
    def _push_payload(self, payload: dict) -> dict:
        try:
            with self.host._cfg_lock:
                cfg = dict(self.host.config)
        except Exception:
            cfg = {}
        webhook = str(cfg.get("webhook") or "").strip()
        secret = str(cfg.get("secret") or "").strip()
        if not webhook:
            res = {"ok": False, "error": "未配置飞书 Webhook URL"}
            try:
                self.host._log_run("review_push", False, "复盘推送失败：未配置 Webhook", 0)
            except Exception:
                pass
            return res
        try:
            if not self.host._is_feishu_url(webhook):
                return {"ok": False, "error": "Webhook URL 非法"}
        except Exception:
            pass
        if int((payload.get("summary") or {}).get("total") or 0) <= 0:
            return {"ok": False, "error": "该交易日无留档机会，未推送"}
        card = self.build_card(payload)
        res = self.host._feishu_post(webhook, secret, card)
        image_result = {"attempted": False, "ok": False, "note": ""}
        if res.get("ok"):
            app_id = str(cfg.get("app_id") or "").strip()
            app_secret = str(cfg.get("app_secret") or "").strip()
            if app_id and app_secret:
                image_result["attempted"] = True
                png, note = self.build_review_image(payload)
                if not png:
                    image_result["note"] = note or "长图生成失败"
                else:
                    try:
                        token = self.host._get_tenant_token(app_id, app_secret)
                        if not token:
                            raise ValueError("tenant_access_token 获取失败")
                        image_key = self.host._upload_image(token, png)
                        if not image_key:
                            raise ValueError("im/v1/images 上传失败")
                        img_payload = {"msg_type": "image", "content": {"image_key": image_key}}
                        img_res = self.host._feishu_post(webhook, secret, img_payload)
                        image_result.update({"ok": bool(img_res.get("ok")),
                                             "note": img_res.get("message") or ""})
                    except Exception as e:
                        image_result["note"] = str(e)[:200]
            else:
                image_result["note"] = "未配置 app_id/app_secret，已跳过 9:16 长图"
        summary = payload.get("summary") or {}
        out = {
            "ok": bool(res.get("ok")),
            "tradeDate": payload.get("tradeDate"),
            "tradeDateLabel": payload.get("tradeDateLabel"),
            "httpStatus": res.get("httpStatus"),
            "code": res.get("code"),
            "message": res.get("message"),
            "image": image_result,
            "summary": summary,
        }
        try:
            msg = (f"复盘推送成功 · {payload.get('tradeDateLabel')} · "
                   f"{summary.get('reviewed', 0)} 笔 · 胜率 {_fmt_pct(summary.get('winRate'), 2, False)}"
                   if out["ok"] else f"复盘推送失败 · {res.get('message') or res.get('error') or 'unknown'}")
            self.host._log_run("review_push", out["ok"], msg, int(summary.get("reviewed") or 0))
        except Exception:
            pass
        return out

    def push_review(self, trade_date: Optional[str] = None) -> dict:
        td = normalize_trade_date(trade_date) or self.default_review_date()
        payload = self.build_payload(td)
        summary = payload.get("summary") or {}
        if int(summary.get("reviewed") or 0) <= 0:
            run = self.run_review(td, push=False)
            payload = run.get("payload") or payload
        return self._push_payload(payload)

    def status(self) -> dict:
        return {
            "reviewSlot": REVIEW_SLOT,
            "nextRun": self.next_review_run(),
            "lastRun": self._last_review,
            "archiveSlots": list(ARCHIVE_SLOTS.keys()),
            "dbPath": self.store.db_path,
        }
