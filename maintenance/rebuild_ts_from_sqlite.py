# -*- coding: utf-8 -*-
"""从 SQLite 官方 EOD 单一事实源重建干净的前端资产。

产物：
    data/ts/snapshots.js   期限结构历史快照（OI 不再被成交量污染）
    data/ts/analysis.js    基于干净快照重建的七态结构 / 月差异动（兼容旧字段）
    data/ts/meta.json      覆盖日期、行数、品种数与缺口

用法：
    python maintenance/rebuild_ts_from_sqlite.py
    python maintenance/rebuild_ts_from_sqlite.py --no-analysis
    python maintenance/rebuild_ts_from_sqlite.py --max-dates 300
    python maintenance/rebuild_ts_from_sqlite.py --dry-run

口径：
- 只读取 exchange_sync_status.status IN ('completed','migrated') 且 is_eod=1 的行。
- price 优先收盘价，收盘缺失时用结算价（行内 price 已在入库时标准化）。
- 不写入任何盘中/Intraday 数据；若旧 snapshots.js 含 SQLite 最大日期之后的
  日期，会在 meta.droppedNewerDates 中记录并剔除（严格 EOD 隔离）。
- analysis.js 为兼容旧 UI 的派生文件，使用月差/分位计算，不涉及期权定价口径。
"""

from __future__ import annotations

import argparse
import glob
import json
import math
import os
import re
import shutil
import statistics
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))
MAINT_DIR = BASE_DIR / "maintenance"
if str(MAINT_DIR) not in sys.path:
    sys.path.insert(0, str(MAINT_DIR))

from core_common import exchange_store as store  # noqa: E402
from core_common import instrument_master as im  # noqa: E402

from safe_io import atomic_save_json, atomic_save_text  # noqa: E402

TS_DIR = BASE_DIR / "data" / "ts"
SNAPSHOTS_JS = TS_DIR / "snapshots.js"
ANALYSIS_JS = TS_DIR / "analysis.js"
META_JSON = TS_DIR / "meta.json"

DEFAULT_MAX_DATES = 120
ANALYSIS_WINDOW = 250
HOP_WINDOW = 90
HOP_MARKET_AGE = 2


def _configure_stdout() -> None:
    if sys.platform == "win32":
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    else:
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _float(value) -> Optional[float]:
    try:
        if value is None or value == "":
            return None
        f = float(value)
        return f if f == f and abs(f) != float("inf") else None
    except (TypeError, ValueError):
        return None


def load_official_data(max_dates: int) -> Tuple[List[str], Dict[str, Dict[str, List[dict]]]]:
    """读取官方 EOD，返回 (dates, snapshots[date][symbol] = rows)。"""
    conn = store.connect(readonly=True)
    try:
        dates_rows = conn.execute(
            """
            SELECT DISTINCT q.trade_date
            FROM exchange_daily_quotes q
            JOIN exchange_sync_status s
              ON s.exchange=q.exchange AND s.trade_date=q.trade_date
            WHERE s.status IN ('completed','migrated') AND q.is_eod=1
            ORDER BY q.trade_date
            """
        ).fetchall()
        all_dates = [str(r[0]) for r in dates_rows]
        if max_dates and len(all_dates) > max_dates:
            all_dates = all_dates[-max_dates:]

        rows = conn.execute(
            """
            SELECT q.symbol, q.trade_date, q.exp, q.dte, q.price, q.settle,
                   q.prev_settle, q.oi, q.volume, q.chg_pct, q.oi_chg
            FROM exchange_daily_quotes q
            JOIN exchange_sync_status s
              ON s.exchange=q.exchange AND s.trade_date=q.trade_date
            WHERE s.status IN ('completed','migrated') AND q.is_eod=1
            ORDER BY q.trade_date, q.symbol, q.dte, q.exp
            """
        ).fetchall()
    finally:
        conn.close()

    snapshots: Dict[str, Dict[str, List[dict]]] = defaultdict(lambda: defaultdict(list))
    date_pos = {d: i for i, d in enumerate(all_dates)}
    last_by_sym_exp: Dict[Tuple[str, str], Tuple[int, float, str]] = {}
    for r in rows:
        day = str(r["trade_date"])
        if day not in date_pos:
            continue
        sym = str(r["symbol"])
        exp = str(r["exp"])
        price = _float(r["price"])
        settle = _float(r["settle"])
        px = price if price is not None else settle
        if px is None:
            continue
        prev = _float(r["prev_settle"])
        oi = int(r["oi"] or 0)
        oi_prev = None
        key = (sym, exp)
        prior = last_by_sym_exp.get(key)
        adjacent_prev_day = (
            all_dates[date_pos[day] - 1] if date_pos[day] > 0 else None
        )
        if prior is not None and prior[2] == adjacent_prev_day:
            oi_prev = prior[0]
            if prev is None:
                prev = prior[1]
        snapshots[day][sym].append({
            "exp": exp,
            "dte": int(r["dte"]) if r["dte"] is not None else None,
            "price": round(px, 4),
            "prev": round(prev, 4) if prev is not None else None,
            "oi": oi,
            "oi_prev": oi_prev,
            "chg_pct": round(_float(r["chg_pct"]), 4) if _float(r["chg_pct"]) is not None else None,
            "oi_chg": int(r["oi_chg"]) if r["oi_chg"] is not None else (
                (oi - oi_prev) if oi_prev is not None else None
            ),
            "price_src": "exchange_eod_close" if price is not None else "exchange_eod_settle",
            "oi_src": "exchange_eod",
        })
        last_by_sym_exp[key] = (oi, settle if settle is not None else px, day)

    for day, sym_map in snapshots.items():
        for sym, arr in sym_map.items():
            arr.sort(key=lambda x: (x.get("dte") if x.get("dte") is not None else 9999,
                                    x.get("exp") or ""))

    return all_dates, {d: dict(v) for d, v in snapshots.items()}


def load_existing_snapshot_meta() -> dict:
    if not SNAPSHOTS_JS.is_file():
        return {}
    try:
        with open(SNAPSHOTS_JS, "r", encoding="utf-8") as f:
            text = f.read()
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            return {}
        data = json.loads(text[start:end + 1])
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def build_products() -> Dict[str, dict]:
    out: Dict[str, dict] = {}
    for sym, item in im.all_products().items():
        out[sym] = {
            "code": sym,
            "name": item.get("name") or sym,
            "exchange": item.get("exchange") or "",
            "sector": item.get("sectorEn") or "",
        }
    return out


def compute_gaps(dates: Sequence[str], threshold: int = 4) -> List[str]:
    gaps: List[str] = []
    for i in range(1, len(dates)):
        try:
            prev = datetime.strptime(dates[i - 1], "%Y-%m-%d").date()
            cur = datetime.strptime(dates[i], "%Y-%m-%d").date()
        except ValueError:
            continue
        span = (cur - prev).days
        if span > threshold:
            gaps.append(f"{dates[i - 1]}→{dates[i]}({span}天)")
    return gaps


# ---------------------------------------------------------------------------
# analysis.js（兼容旧字段的派生结构）
# ---------------------------------------------------------------------------

def _pct_rank(values: Sequence[float], target: float) -> float:
    if not values:
        return 50.0
    le = sum(1 for v in values if v <= target)
    return round(le / len(values) * 100.0, 1)


def _tag_for(pct: float) -> str:
    if pct >= 90:
        return "高分位"
    if pct <= 10:
        return "低分位"
    return "中性"


def _quantile(values: Sequence[float], q: float) -> Optional[float]:
    """线性插值分位数；用于月差历史区间，不改变现有分位排名口径。"""
    if not values:
        return None
    vals = sorted(float(v) for v in values if v is not None and math.isfinite(float(v)))
    if not vals:
        return None
    if len(vals) == 1:
        return round(vals[0], 4)
    q = max(0.0, min(1.0, float(q)))
    pos = (len(vals) - 1) * q
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return round(vals[lo], 4)
    return round(vals[lo] + (vals[hi] - vals[lo]) * (pos - lo), 4)


def build_analysis(
    dates: List[str],
    snapshots: Dict[str, Dict[str, List[dict]]],
) -> dict:
    latest_date = dates[-1] if dates else ""
    bd_candidates = dates[-ANALYSIS_WINDOW:] if len(dates) >= ANALYSIS_WINDOW else dates
    bd = (bd_candidates[0] if bd_candidates else "").replace("-", "")

    # 价格索引：symbol -> exp -> date -> price
    price_index: Dict[str, Dict[str, Dict[str, float]]] = {}
    for day in dates:
        for sym, rows in (snapshots.get(day) or {}).items():
            idx = price_index.setdefault(sym, {})
            for r in rows:
                exp = str(r.get("exp") or "")
                px = _float(r.get("price"))
                if exp and px is not None:
                    idx.setdefault(exp, {})[day] = px

    products: Dict[str, dict] = {}
    alerts: List[dict] = []
    active = 0
    finished = 0

    for sym in sorted((im.all_products() or {}).keys()):
        rows = (snapshots.get(latest_date) or {}).get(sym) or []
        if len(rows) < 2:
            continue
        meta = im.get_product(sym) or {}
        name = meta.get("name") or sym
        valid_rows = [r for r in rows if _float(r.get("price")) is not None]
        if len(valid_rows) < 2:
            continue
        near, far = valid_rows[0], valid_rows[-1]
        near_px = _float(near.get("price")) or 0.0
        far_px = _float(far.get("price")) or 0.0
        dte_gap = (far.get("dte") or 0) - (near.get("dte") or 0)

        if near_px > 0 and dte_gap > 0:
            ann = (far_px / near_px - 1.0) * 365.0 / dte_gap * 100.0
            rel = far_px / near_px - 1.0
        else:
            ann = 0.0
            rel = 0.0
        if rel > 0.0015:
            shape = "cont"
        elif rel < -0.0015:
            shape = "back"
        else:
            shape = "flat"

        hops: List[dict] = []
        signals: List[dict] = []
        for i in range(len(valid_rows) - 1):
            a, b = valid_rows[i], valid_rows[i + 1]
            ea, eb = str(a.get("exp") or ""), str(b.get("exp") or "")
            pa, pb = _float(a.get("price")), _float(b.get("price"))
            if pa is None or pb is None or not ea or not eb:
                continue
            spread = round(pa - pb, 4)
            hist_days = dates[-HOP_WINDOW:]
            hist_spreads: List[float] = []
            d14 = None
            for day in hist_days:
                va = (price_index.get(sym, {}).get(ea) or {}).get(day)
                vb = (price_index.get(sym, {}).get(eb) or {}).get(day)
                if va is not None and vb is not None:
                    hist_spreads.append(va - vb)
            if len(hist_spreads) >= 14:
                # 14 个交易日前的月差（只用 14 天前那一天的快照）
                day14 = hist_days[max(0, len(hist_days) - 15)] if len(hist_days) >= 15 else hist_days[0]
                va = (price_index.get(sym, {}).get(ea) or {}).get(day14)
                vb = (price_index.get(sym, {}).get(eb) or {}).get(day14)
                if va is not None and vb is not None:
                    d14 = round((va - vb) - spread, 4)
            pct = _pct_rank(hist_spreads, spread) if hist_spreads else 50.0
            mean = statistics.fmean(hist_spreads) if hist_spreads else spread
            std = statistics.pstdev(hist_spreads) if len(hist_spreads) > 1 else 0.0
            z = round((spread - mean) / std, 2) if std > 0 else 0.0
            tag = _tag_for(pct)
            hop = {
                "ea": ea,
                "eb": eb,
                "sp": spread,
                "d14": d14,
                "pct": pct,
                "pn": len(hist_spreads),
                "z": z,
                "pct0": pct,
                "n": len(hist_spreads),
                "m": HOP_MARKET_AGE,
                "valid": bool(pct >= 90 or pct <= 10),
                "tag": tag,
                # 近月−远月口径下的历史区间；供投顾交易计划与复盘使用
                "p5": _quantile(hist_spreads, 0.05),
                "p10": _quantile(hist_spreads, 0.10),
                "p25": _quantile(hist_spreads, 0.25),
                "p50": _quantile(hist_spreads, 0.50),
                "p75": _quantile(hist_spreads, 0.75),
                "p90": _quantile(hist_spreads, 0.90),
                "p95": _quantile(hist_spreads, 0.95),
                "mean": round(mean, 4),
                "std": round(std, 4),
                "px_a": round(pa, 4),
                "px_b": round(pb, 4),
                "oi_a": int(a.get("oi") or 0),
                "oi_b": int(b.get("oi") or 0),
                "dte_a": int(a.get("dte") or 0),
                "dte_b": int(b.get("dte") or 0),
            }
            hops.append(hop)
            if pct >= 90 or pct <= 10:
                sev = "high" if (pct >= 97 or pct <= 3) else "med"
                side = "高分位" if pct >= 90 else "低分位"
                signals.append({
                    "t": f"{ea}−{eb} 月差 {spread:+.2f}，同月龄分位 {pct:.0f}%（{len(hist_spreads)} 日样本，{side}）",
                    "short": f"{ea}−{eb} {side}",
                    "sev": sev,
                    "type": "hi" if pct >= 90 else "lo",
                    "hop": f"{ea}-{eb}",
                    "state": "active",
                    "since": latest_date[5:].replace("-", "-"),
                    "until": None,
                })
                active += 1
            if d14 is not None and ((spread > 0 > spread - d14) or (spread < 0 < spread - d14)):
                signals.append({
                    "t": f"{ea}−{eb} 月差 {spread - d14:+.2f} → {spread:+.2f} 翻{'正' if spread > 0 else '负'}（日历）",
                    "short": f"{ea}−{eb} 翻{'正' if spread > 0 else '负'}",
                    "sev": "high",
                    "type": "flip",
                    "hop": f"{ea}-{eb}",
                    "state": "active",
                    "since": latest_date[5:],
                    "until": None,
                })
                active += 1

        products[sym] = {
            "shape": shape,
            "ann": round(ann, 2),
            "bw": ANALYSIS_WINDOW,
            "bd": bd,
            "hops": hops,
            "signals": signals,
        }
        if signals:
            top = signals[0]
            alerts.append({
                "code": sym,
                "name": name,
                "sev": "high" if any(s.get("sev") == "high" for s in signals) else "med",
                "short": top.get("short"),
                "t": top.get("t"),
                "state": "active",
                "since": top.get("since"),
                "until": None,
            })

    alerts.sort(key=lambda a: (0 if a.get("sev") == "high" else 1, a.get("code") or ""))
    return {
        "date": latest_date,
        "gen": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
        "alertStat": {"act": active, "fin": finished},
        "products": products,
        "alerts": alerts,
    }


# ---------------------------------------------------------------------------
# 写盘
# ---------------------------------------------------------------------------

def write_js_variable(path: Path, variable: str, payload: dict, comment: str = "") -> bool:
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    text = (comment + "\n" if comment else "") + f"window.{variable}={body};\n"
    backup = path.with_suffix(path.suffix + ".bak")
    if path.is_file() and not backup.is_file():
        try:
            shutil.copy2(path, backup)
        except OSError:
            pass
    return atomic_save_text(path, text)


def update_meta(meta: dict, dates: List[str], snapshots: Dict[str, Dict[str, List[dict]]]) -> dict:
    existing = {}
    try:
        if META_JSON.is_file():
            existing = json.loads(META_JSON.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        existing = {}
    rows = sum(
        len(arr)
        for day_map in snapshots.values()
        for arr in day_map.values()
    )
    products = len({sym for day_map in snapshots.values() for sym in day_map})
    merged = dict(existing) if isinstance(existing, dict) else {}
    merged.update({
        "last_success_date": dates[-1] if dates else None,
        "first_date": dates[0] if dates else None,
        "source": "sqlite_exchange_eod_ssot",
        "generatedAt": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "stats": {
            "dates": len(dates),
            "rows": rows,
            "products": products,
            "no_expiry": [],
        },
        "gaps_over_4d": compute_gaps(dates),
        "ssot": {
            "db": str(store.DB_PATH),
            "windowDates": len(dates),
            "note": "snapshots.js 仅保留最近窗口；完整历史通过 GET /api/ts/hist/{sym} 读取",
        },
    })
    return merged


def run(
    *,
    dry_run: bool = False,
    max_dates: int = DEFAULT_MAX_DATES,
    build_analysis_file: bool = True,
) -> dict:
    # 全量读取用于 analysis（250 日窗口/分位），文件只保留最近 max_dates
    dates, snapshots = load_official_data(0)
    if not dates:
        return {"ok": False, "error": "no official EOD rows in SQLite"}
    file_dates = dates[-max_dates:] if max_dates else dates
    file_set = set(file_dates)
    file_snapshots = {d: snapshots[d] for d in file_dates if d in snapshots}
    products = build_products()
    existing = load_existing_snapshot_meta()
    old_dates = [d for d in (existing.get("dates") or []) if isinstance(d, str)]
    dropped_intraday = sorted(d for d in old_dates if d > file_dates[-1])
    dropped_outside_window = sorted(d for d in old_dates if d < file_dates[0])

    payload = {
        "dates": file_dates,
        "products": products,
        "snapshots": file_snapshots,
        "meta": {
            "last_success_date": file_dates[-1],
            "source": "sqlite_exchange_eod_ssot",
            "generatedAt": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "stats": {
                "dates": len(file_dates),
                "rows": sum(len(a) for m in file_snapshots.values() for a in m.values()),
                "products": len(products),
                "no_expiry": [],
            },
            "fullStats": {
                "dates": len(dates),
                "rows": sum(len(a) for m in snapshots.values() for a in m.values()),
                "firstDate": dates[0],
            },
            "gaps_over_4d": compute_gaps(file_dates),
            "droppedIntradayDates": dropped_intraday,
            "droppedOutsideWindow": dropped_outside_window,
            "windowDates": len(file_dates),
        },
    }

    analysis = build_analysis(dates, snapshots) if build_analysis_file else None
    meta = update_meta(payload["meta"], dates, snapshots)
    meta["stats"] = payload["meta"]["stats"]
    meta["fileWindow"] = {
        "dates": len(file_dates),
        "firstDate": file_dates[0],
        "lastDate": file_dates[-1],
    }

    result = {
        "ok": True,
        "dryRun": dry_run,
        "dates": len(file_dates),
        "fullDates": len(dates),
        "firstDate": file_dates[0],
        "lastDate": file_dates[-1],
        "products": len(products),
        "rows": payload["meta"]["stats"]["rows"],
        "droppedIntradayDates": dropped_intraday,
        "droppedOutsideWindowCount": len(dropped_outside_window),
        "analysisProducts": len(analysis.get("products") or {}) if analysis else 0,
        "analysisAlerts": len(analysis.get("alerts") or []) if analysis else 0,
        "snapshotsBytes": len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")),
    }

    if dry_run:
        return result

    if not write_js_variable(SNAPSHOTS_JS, "__TS_DATA__", payload):
        return {"ok": False, "error": "snapshots.js write failed"}
    if analysis is not None:
        if not write_js_variable(
            ANALYSIS_JS, "__TS_ANALYSIS__", analysis,
            comment="/* 由 maintenance/rebuild_ts_from_sqlite.py 自动生成，请勿手改 */",
        ):
            return {"ok": False, "error": "analysis.js write failed"}
    if not atomic_save_json(META_JSON, meta):
        return {"ok": False, "error": "meta.json write failed"}
    return result


def main(argv: Optional[Sequence[str]] = None) -> int:
    _configure_stdout()
    parser = argparse.ArgumentParser(description="SQLite 官方 EOD -> snapshots.js / analysis.js")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--no-analysis", action="store_true", help="不重建 analysis.js")
    parser.add_argument("--max-dates", type=int, default=DEFAULT_MAX_DATES,
                        help=f"snapshots.js 保留最近 N 个交易日（默认 {DEFAULT_MAX_DATES}）")
    parser.add_argument("--json-out", default="")
    args = parser.parse_args(argv)

    started = datetime.now()
    print("=" * 78)
    print("  SQLite 官方 EOD -> 派生前端资产")
    print(f"  开始：{started.strftime('%Y-%m-%d %H:%M:%S')} · 窗口={args.max_dates} 日")
    print("=" * 78)
    result = run(
        dry_run=args.dry_run,
        max_dates=max(1, int(args.max_dates)),
        build_analysis_file=not args.no_analysis,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if args.json_out:
        out = Path(args.json_out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
