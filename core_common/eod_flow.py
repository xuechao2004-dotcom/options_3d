# -*- coding: utf-8 -*-
"""官方 EOD 资金流（与 8766 分时 5s 资金流严格隔离）。

口径：
    逐合约 沉淀资金 = OI × 价格 × 合约乘数 × 该合约当前保证金率
    逐合约 日度净流 = ΔOI × 价格 × 合约乘数 × 该合约当前保证金率
    价格优先使用当日结算价，缺失时回退收盘价。
    保证金率优先使用 contract_margin_rates.json 的逐合约当前费率，
    缺失时回退 productRates.weighted / margin_rates.json 品种兜底。

严禁：
- 与 8766 分时 ΔOI 混算；
- 使用 approx / 回补热度；
- 对缺失乘数或保证金率的品种臆造数值（直接跳过并记录 errors）。
"""

from __future__ import annotations

import json
import os
import sys
import threading
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from core_common import exchange_store as store  # noqa: E402
from core_common import instrument_master as im  # noqa: E402

CONTRACT_MARGIN_PATH = BASE_DIR / "contract_margin_rates.json"
MARGIN_RATES_PATH = BASE_DIR / "margin_rates.json"

_MARGIN_CACHE = {"mtime": None, "rates": {}, "product": {}, "floor": {}}
_MARGIN_LOCK = threading.RLock()
_RESULT_CACHE: Dict[Tuple[str, str], dict] = {}
_RESULT_LOCK = threading.RLock()


def _read_json(path: Path) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def load_margins(force: bool = False) -> dict:
    """加载逐合约费率 + 品种兜底费率（按 mtime 自动热更新）。"""
    try:
        mtime = CONTRACT_MARGIN_PATH.stat().st_mtime_ns if CONTRACT_MARGIN_PATH.is_file() else 0
    except OSError:
        mtime = 0
    with _MARGIN_LOCK:
        if not force and _MARGIN_CACHE["mtime"] == mtime:
            return _MARGIN_CACHE
        contract = _read_json(CONTRACT_MARGIN_PATH)
        floor_data = _read_json(MARGIN_RATES_PATH)
        rates: Dict[str, float] = {}
        for key, value in (contract.get("rates") or {}).items():
            try:
                v = float(value)
                if 0 < v < 1:
                    rates[str(key).upper()] = v
            except (TypeError, ValueError):
                continue
        product: Dict[str, float] = {}
        for sym, item in (contract.get("productRates") or {}).items():
            if not isinstance(item, dict):
                continue
            for field in ("weighted", "main", "min"):
                try:
                    v = float(item.get(field))
                    if 0 < v < 1:
                        product[str(sym).upper()] = v
                        break
                except (TypeError, ValueError):
                    continue
        floor: Dict[str, float] = {}
        for sym, value in (floor_data.get("rates") or {}).items():
            try:
                v = float(value)
                if 0 < v < 1:
                    floor[str(sym).upper()] = v
            except (TypeError, ValueError):
                continue
        _MARGIN_CACHE.update({"mtime": mtime, "rates": rates, "product": product, "floor": floor})
        return _MARGIN_CACHE


def margin_rate_of(sym: str, exp: str) -> Tuple[Optional[float], str]:
    m = load_margins()
    for key in (f"{sym}{exp}".upper(), str(exp).upper()):
        if key in m["rates"]:
            return m["rates"][key], "contract_rate"
    if sym.upper() in m["product"]:
        return m["product"][sym.upper()], "product_weighted"
    if sym.upper() in m["floor"]:
        return m["floor"][sym.upper()], "product_floor"
    rate = im.margin_rate_of(sym)
    if rate is not None:
        return rate, "instrument_master"
    return None, "unavailable"


def _official_dates(conn, limit: int = 5) -> List[str]:
    rows = conn.execute(
        """
        SELECT DISTINCT trade_date FROM exchange_sync_status
        WHERE status IN ('completed','migrated')
        ORDER BY trade_date DESC LIMIT ?
        """,
        (int(limit),),
    ).fetchall()
    return [str(r[0]) for r in rows]


def _price(row: dict) -> Optional[float]:
    settle = row.get("settle")
    price = row.get("price")
    try:
        if settle is not None and float(settle) > 0:
            return float(settle)
    except (TypeError, ValueError):
        pass
    try:
        if price is not None and float(price) > 0:
            return float(price)
    except (TypeError, ValueError):
        pass
    return None


def compute_eod_flow(
    trade_date: Optional[str] = None,
    *,
    flow_products_only: bool = True,
    use_cache: bool = True,
) -> dict:
    """计算指定交易日（默认最新官方 EOD）的全品种资金流。"""
    db_sig = store.db_signature()
    cache_key = (db_sig, str(trade_date or "latest"))
    if use_cache:
        with _RESULT_LOCK:
            cached = _RESULT_CACHE.get(cache_key)
            if cached is not None:
                return cached

    conn = store.connect(readonly=True)
    try:
        dates = _official_dates(conn, 5)
        if not dates:
            return {"ok": False, "error": "no_official_eod", "source": "sqlite_exchange_eod"}
        day = str(trade_date or dates[0])
        if day not in dates:
            # 允许请求更早日期，但必须是已完成官方日期
            row = conn.execute(
                "SELECT 1 FROM exchange_sync_status WHERE trade_date=? AND status IN ('completed','migrated') LIMIT 1",
                (day,),
            ).fetchone()
            if not row:
                return {"ok": False, "error": f"not_completed_official_eod:{day}", "source": "sqlite_exchange_eod"}
        prev_rows = [d for d in dates if d < day]
        prev_day = prev_rows[0] if prev_rows else None

        def _load(day_value: Optional[str]) -> Dict[Tuple[str, str], dict]:
            if not day_value:
                return {}
            rows = conn.execute(
                """
                SELECT q.* FROM exchange_daily_quotes q
                JOIN exchange_sync_status s
                  ON s.exchange=q.exchange AND s.trade_date=q.trade_date
                WHERE q.trade_date=? AND s.status IN ('completed','migrated') AND q.is_eod=1
                """,
                (day_value,),
            ).fetchall()
            return {(str(r["symbol"]), str(r["contract"])): dict(r) for r in rows}

        cur = _load(day)
        prev = _load(prev_day)
    finally:
        conn.close()

    flow_products = set(im.FLOW_PRODUCTS)
    symbols: Dict[str, dict] = {}
    sectors: Dict[str, dict] = {}
    errors: List[str] = []
    skipped = 0
    new_contracts = 0
    compared = 0

    for (sym, contract), row in cur.items():
        if flow_products_only and sym not in flow_products:
            continue
        meta = im.get_product(sym) or {}
        mult = meta.get("multiplier")
        try:
            mult = float(mult) if mult is not None else None
        except (TypeError, ValueError):
            mult = None
        if not mult or mult <= 0:
            skipped += 1
            if len(errors) < 20:
                errors.append(f"{sym}: multiplier_unavailable")
            continue
        px = _price(row)
        if px is None:
            skipped += 1
            if len(errors) < 20:
                errors.append(f"{sym}{contract}: price_unavailable")
            continue
        rate, rate_src = margin_rate_of(sym, str(row.get("exp") or ""))
        if rate is None:
            skipped += 1
            if len(errors) < 20:
                errors.append(f"{sym}{contract}: margin_rate_unavailable")
            continue
        oi = int(row.get("oi") or 0)
        prev_row = prev.get((sym, contract))
        if prev_row is None:
            if prev_day:
                new_contracts += 1
            d_oi = 0
        else:
            d_oi = oi - int(prev_row.get("oi") or 0)
            compared += 1
        notional = px * mult
        deposit = oi * notional * rate
        net1x = d_oi * notional * rate

        slot = symbols.setdefault(sym, {
            "symbol": sym,
            "name": meta.get("name") or sym,
            "exchange": meta.get("exchange") or "",
            "sector": meta.get("sector") or "其他",
            "oi": 0,
            "deltaOi": 0,
            "depositYi1x": 0.0,
            "netFlowYi1x": 0.0,
            "contracts": 0,
            "marginRateWeighted": 0.0,
        })
        slot["oi"] += oi
        slot["deltaOi"] += d_oi
        slot["depositYi1x"] += deposit
        slot["netFlowYi1x"] += net1x
        slot["contracts"] += 1
        slot["marginRateWeighted"] += rate * deposit

        sec = slot["sector"]
        sslot = sectors.setdefault(sec, {
            "sector": sec,
            "depositYi1x": 0.0,
            "netFlowYi1x": 0.0,
            "deltaOi": 0,
            "symbols": 0,
        })
        sslot["depositYi1x"] += deposit
        sslot["netFlowYi1x"] += net1x
        sslot["deltaOi"] += d_oi

    SCALE = 1e8
    symbol_list = []
    for sym, slot in symbols.items():
        dep = slot["depositYi1x"] / SCALE
        net = slot["netFlowYi1x"] / SCALE
        avg_rate = (slot["marginRateWeighted"] / slot["depositYi1x"]) if slot["depositYi1x"] > 0 else None
        slot.update({
            "depositYi1x": round(dep, 4),
            "depositYi2x": round(dep * 2, 4),
            "netFlowYi1x": round(net, 4),
            "netFlowYi2x": round(net * 2, 4),
            "marginRateWeighted": round(avg_rate, 6) if avg_rate is not None else None,
        })
        symbol_list.append(slot)
    symbol_list.sort(key=lambda x: abs(x["netFlowYi1x"]), reverse=True)

    sector_list = []
    for sec, slot in sectors.items():
        dep = slot["depositYi1x"] / SCALE
        net = slot["netFlowYi1x"] / SCALE
        slot["symbols"] = sum(1 for s in symbol_list if s["sector"] == sec)
        slot.update({
            "depositYi1x": round(dep, 4),
            "depositYi2x": round(dep * 2, 4),
            "netFlowYi1x": round(net, 4),
            "netFlowYi2x": round(net * 2, 4),
        })
        sector_list.append(slot)
    sector_list.sort(key=lambda x: x["netFlowYi1x"], reverse=True)

    market_dep = sum(s["depositYi1x"] for s in symbol_list)
    market_net = sum(s["netFlowYi1x"] for s in symbol_list)
    payload = {
        "ok": True,
        "tradeDate": day,
        "prevTradeDate": prev_day,
        "source": "sqlite_exchange_eod_ssot",
        "metric": "eod_delta_oi_deposit1x",
        "formula": {
            "deposit": "OI × price × multiplier × margin_rate",
            "netFlow": "ΔOI × price × multiplier × margin_rate",
            "price": "settle 优先，缺失回退 close",
            "unit": "亿元",
        },
        "market": {
            "depositYi1x": round(market_dep, 4),
            "depositYi2x": round(market_dep * 2, 4),
            "netFlowYi1x": round(market_net, 4),
            "netFlowYi2x": round(market_net * 2, 4),
        },
        "sectors": sector_list,
        "symbols": symbol_list,
        "stats": {
            "contracts": sum(s["contracts"] for s in symbol_list),
            "contractsComparedToPrev": compared,
            "newContracts": new_contracts,
            "skippedRows": skipped,
            "products": len(symbol_list),
            "flowProductsOnly": flow_products_only,
        },
        "errors": errors,
        "note": (
            "官方 EOD 全合约 ΔOI 口径，与 8766 分时 5s 资金流严格隔离；"
            "不得与 approx/回补热度混算"
        ),
        "generatedAt": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    if use_cache:
        with _RESULT_LOCK:
            _RESULT_CACHE[cache_key] = payload
            if len(_RESULT_CACHE) > 8:
                for k in list(_RESULT_CACHE)[:-8]:
                    _RESULT_CACHE.pop(k, None)
    return payload


# ==================== 日度历史序列（SQLite 官方 EOD 全历史） ====================
# 仅用于「日度沉淀资金 / 同比」图表；口径与 compute_eod_flow 完全一致：
#   沉淀资金 = OI × price × multiplier × margin_rate
#   日净流   = ΔOI × price × multiplier × margin_rate
# 严禁与 8766 分时 5s 资金流混算。

EOD_SECTORS_ORDER = (
    "贵金属", "有色金属", "黑色系", "能源化工", "油脂油料", "农副软商", "新能源/建材",
)

_HIST_CACHE: Dict[str, Any] = {"key": None, "payload": None}
_HIST_LOCK = threading.RLock()


def _yoy_series(days: List[str], values: List[Optional[float]]) -> List[Optional[float]]:
    """前一年同比（%）：对齐去年同日或最近的更早交易日（窗口 31 个自然日）。"""
    from bisect import bisect_right

    out: List[Optional[float]] = []
    for d, v in zip(days, values):
        if v is None:
            out.append(None)
            continue
        try:
            y, m, dd = (int(x) for x in str(d).split("-"))
            target = date(y - 1, m, dd)
        except (TypeError, ValueError):
            out.append(None)
            continue
        j = bisect_right(days, target.isoformat()) - 1
        if j < 0:
            out.append(None)
            continue
        prev = values[j]
        try:
            gap = (target - date(*(int(x) for x in str(days[j]).split("-")))).days
        except (TypeError, ValueError):
            gap = 999
        if prev is None or float(prev) == 0.0 or gap < 0 or gap > 31:
            out.append(None)
            continue
        out.append(round((float(v) / float(prev) - 1.0) * 100.0, 2))
    return out


def _cum_series(values: List[Optional[float]]) -> List[float]:
    out: List[float] = []
    acc = 0.0
    for v in values:
        acc += float(v or 0.0)
        out.append(round(acc, 3))
    return out


def compute_eod_history(max_days: int = 600, *, use_cache: bool = True) -> dict:
    """返回官方 EOD 全历史的日度沉淀资金 / 净流 / 同比（全市场 + 7 大板块）。"""
    limit = max(2, min(int(max_days or 600), 700))
    db_sig = store.db_signature()
    margins = load_margins()
    cache_key = f"{db_sig}:{limit}:{margins.get('mtime')}"
    if use_cache:
        with _HIST_LOCK:
            if _HIST_CACHE.get("key") == cache_key and _HIST_CACHE.get("payload"):
                return _HIST_CACHE["payload"]

    empty = {
        "ok": False,
        "error": "no_official_eod",
        "source": "sqlite_exchange_eod_ssot",
        "days": [],
        "market": {"deposit": [], "netFlow": [], "cumNetFlow": [], "yoy": []},
        "sectors": [],
        "generatedAt": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }

    conn = store.connect(readonly=True)
    try:
        gated = conn.execute(
            """
            SELECT trade_date
            FROM exchange_sync_status
            WHERE status IN ('completed','migrated')
            GROUP BY trade_date
            HAVING COUNT(DISTINCT exchange) >= ?
            ORDER BY trade_date
            """,
            (len(store.EXCHANGES),),
        ).fetchall()
        all_days = [str(r["trade_date"]) for r in gated]
        if not all_days:
            return empty
        days = all_days[-limit:]
        placeholders = ",".join("?" for _ in days)
        cursor = conn.execute(
            f"""
            SELECT trade_date, symbol, contract, exp, oi, settle, price
            FROM exchange_daily_quotes
            WHERE trade_date IN ({placeholders}) AND is_eod=1
            ORDER BY trade_date, symbol, contract
            """,
            days,
        )
        rows = cursor.fetchall()
    finally:
        conn.close()

    flow_products = set(im.FLOW_PRODUCTS)
    prod_cache: Dict[str, Tuple[Optional[float], str]] = {}
    rate_cache: Dict[Tuple[str, str], Tuple[Optional[float], str]] = {}

    def _prod(sym: str) -> Tuple[Optional[float], str]:
        item = prod_cache.get(sym)
        if item is None:
            meta = im.get_product(sym) or {}
            try:
                mult = float(meta.get("multiplier"))
            except (TypeError, ValueError):
                mult = None
            item = (mult if mult and mult > 0 else None, str(meta.get("sector") or "其他"))
            prod_cache[sym] = item
        return item

    def _rate(sym: str, exp: str) -> Tuple[Optional[float], str]:
        key = (sym, exp)
        item = rate_cache.get(key)
        if item is None:
            # 复用单次加载的费率快照，避免逐合约重复 stat 费率文件
            rate: Optional[float] = None
            for rate_key in (f"{sym}{exp}".upper(), str(exp).upper()):
                if rate_key in margins["rates"]:
                    rate = margins["rates"][rate_key]
                    break
            if rate is None:
                rate = margins["product"].get(sym.upper())
            if rate is None:
                rate = margins["floor"].get(sym.upper())
            if rate is None:
                rate = im.margin_rate_of(sym)
            item = (rate, "resolved")
            rate_cache[key] = item
        return item

    def _blank() -> dict:
        return {
            "marketDep": 0.0,
            "marketNet": 0.0,
            "secDep": {s: 0.0 for s in EOD_SECTORS_ORDER},
            "secNet": {s: 0.0 for s in EOD_SECTORS_ORDER},
        }

    days_out: List[str] = []
    market_dep: List[float] = []
    market_net: List[float] = []
    sec_dep: Dict[str, List[float]] = {s: [] for s in EOD_SECTORS_ORDER}
    sec_net: Dict[str, List[float]] = {s: [] for s in EOD_SECTORS_ORDER}
    acc = _blank()
    cur_day = ""
    prev_oi: Dict[Tuple[str, str], int] = {}
    cur_oi: Dict[Tuple[str, str], int] = {}
    skipped_rows = 0
    skipped_oi = 0
    total_oi = 0
    products_seen = set()

    def _finalize(day_text: str, a: dict) -> None:
        scale = 1e8
        days_out.append(day_text)
        market_dep.append(round(a["marketDep"] / scale, 3))
        market_net.append(round(a["marketNet"] / scale, 3))
        for sec in EOD_SECTORS_ORDER:
            sec_dep[sec].append(round(a["secDep"][sec] / scale, 3))
            sec_net[sec].append(round(a["secNet"][sec] / scale, 3))

    for row in rows:
        day_text = str(row["trade_date"])
        if day_text != cur_day:
            if cur_day:
                _finalize(cur_day, acc)
                prev_oi = cur_oi
                cur_oi = {}
            cur_day = day_text
            acc = _blank()

        sym = str(row["symbol"]).upper()
        if sym not in flow_products:
            continue
        contracts = int(row["oi"] or 0)
        total_oi += contracts
        mult, sector = _prod(sym)
        px = None
        try:
            settle = float(row["settle"]) if row["settle"] is not None else None
            if settle is not None and settle > 0:
                px = settle
        except (TypeError, ValueError):
            px = None
        if px is None:
            try:
                close = float(row["price"]) if row["price"] is not None else None
                if close is not None and close > 0:
                    px = close
            except (TypeError, ValueError):
                px = None
        rate, _ = _rate(sym, str(row["exp"] or "")) if mult else (None, "unavailable")
        if mult is None or px is None or rate is None:
            skipped_rows += 1
            skipped_oi += contracts
            continue

        contract_key = (sym, str(row["contract"]).upper())
        prev_row_oi = prev_oi.get(contract_key)
        d_oi = 0 if prev_row_oi is None else contracts - prev_row_oi
        cur_oi[contract_key] = contracts

        sec = sector if sector in acc["secDep"] else "其他"
        notional = px * mult * rate
        dep_yuan = contracts * notional
        net_yuan = d_oi * notional
        acc["marketDep"] += dep_yuan
        acc["marketNet"] += net_yuan
        if sec in acc["secDep"]:
            acc["secDep"][sec] += dep_yuan
            acc["secNet"][sec] += net_yuan
        products_seen.add(sym)

    if cur_day:
        _finalize(cur_day, acc)

    if not days_out:
        return empty

    market_yoy = _yoy_series(days_out, market_dep)
    sectors_out: List[dict] = []
    for sec in EOD_SECTORS_ORDER:
        dep = sec_dep[sec]
        if not any(abs(v) > 1e-9 for v in dep):
            continue
        sectors_out.append({
            "sector": sec,
            "deposit": dep,
            "netFlow": sec_net[sec],
            "cumNetFlow": _cum_series(sec_net[sec]),
            "yoy": _yoy_series(days_out, dep),
        })

    try:
        margin_as_of = datetime.fromtimestamp(CONTRACT_MARGIN_PATH.stat().st_mtime).strftime(
            "%Y-%m-%d %H:%M"
        )
    except OSError:
        margin_as_of = None

    payload = {
        "ok": True,
        "source": "sqlite_exchange_eod_ssot",
        "basis": "eod_oi_price_multiplier_current_margin",
        "metric": "depositYi1x, netFlowYi1x (单边)",
        "unit": "亿元",
        "formula": {
            "deposit": "OI × price(settle优先) × multiplier × margin_rate",
            "netFlow": "ΔOI × price(settle优先) × multiplier × margin_rate",
            "yoy": "(deposit / 去年最近交易日 deposit - 1) × 100%",
        },
        "caveat": (
            "历史沉淀资金按当前逐合约保证金率同口径重算；同比对齐去年同日或最近的更早交易日；"
            "净流首日无前值记 0，不与 8766 分时资金流混算"
        ),
        "firstDate": days_out[0],
        "lastDate": days_out[-1],
        "count": len(days_out),
        "days": days_out,
        "market": {
            "deposit": market_dep,
            "netFlow": market_net,
            "cumNetFlow": _cum_series(market_net),
            "yoy": market_yoy,
        },
        "sectors": sectors_out,
        "stats": {
            "days": len(days_out),
            "products": len(products_seen),
            "skippedContracts": skipped_rows,
            "skippedOiSharePct": round(skipped_oi / total_oi * 100.0, 2) if total_oi else None,
            "olderDatesTrimmed": max(0, len(all_days) - len(days)),
            "marginAsOf": margin_as_of,
            "yoyCoveredDays": sum(1 for v in market_yoy if v is not None),
        },
        "generatedAt": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    if use_cache:
        with _HIST_LOCK:
            _HIST_CACHE["key"] = cache_key
            _HIST_CACHE["payload"] = payload
    return payload


if __name__ == "__main__":
    import argparse

    if sys.platform == "win32":
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    parser = argparse.ArgumentParser(description="官方 EOD 资金流")
    parser.add_argument("--date", default="")
    parser.add_argument("--history", action="store_true", help="输出日度历史序列（沉淀/净流/同比）")
    parser.add_argument("--max-days", type=int, default=600)
    parser.add_argument("--json-out", default="")
    args = parser.parse_args()
    result = compute_eod_history(args.max_days) if args.history else compute_eod_flow(args.date or None)
    if args.json_out:
        Path(args.json_out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.json_out).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    if args.history:
        print(json.dumps({
            "ok": result.get("ok"),
            "firstDate": result.get("firstDate"),
            "lastDate": result.get("lastDate"),
            "count": result.get("count"),
            "marketDepositLast": (result.get("market") or {}).get("deposit", [None])[-1] if result.get("days") else None,
            "marketYoyLast": (result.get("market") or {}).get("yoy", [None])[-1] if result.get("days") else None,
            "stats": result.get("stats"),
        }, ensure_ascii=False, indent=2))
    else:
        print(json.dumps({
            "ok": result.get("ok"),
            "tradeDate": result.get("tradeDate"),
            "prevTradeDate": result.get("prevTradeDate"),
            "market": result.get("market"),
            "stats": result.get("stats"),
            "errors": result.get("errors"),
        }, ensure_ascii=False, indent=2))
