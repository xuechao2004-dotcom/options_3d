# -*- coding: utf-8 -*-
"""历史期权归档验收：原始数据完整性 + 曲面口径 + API 历史切换。

检查项：
  1. 原始日文件：五所行数、重复合约、缺失价格、行权价非法。
  2. 曲面文件：到期日/DTE/交易日DTE/timeYears 重算一致；行权价升序唯一；
     IV ∈ [0.02, 2.50]；forward > 0；is_main 唯一；front ATM IV 与 iv_daily 一致。
  3. API：/api/surface?date= 历史回看 200，到期日与行权价轴随日期变化。
  4. IV 分位样本：iv_daily 覆盖天数（目标 ~490 天）。

用法：
  python maintenance/verify_opt_hist.py
  python maintenance/verify_opt_hist.py --sample-dates 20241202,20250602,20251201,20260601,20261207
"""

from __future__ import annotations

import argparse
import gzip
import json
import math
import sqlite3
import sys
from collections import Counter
from datetime import date, datetime
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import requests

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from core_common import trading_calendar as cal  # noqa: E402
from maintenance import safe_io  # noqa: E402

OPT_HIST_DIR = BASE_DIR / "data" / "opt_hist"
SURFACE_HIST_DIR = BASE_DIR / "surface_hist"
OPT_DB = BASE_DIR / "data" / "ts" / "option_hist.sqlite3"
EXCHANGES = ("SHFE", "INE", "CZCE", "DCE", "GFEX")
DEFAULT_SAMPLE_DATES = ("20241202", "20250603", "20251201", "20260601", "20261207")
DEFAULT_SYMBOLS = ("P", "CU", "SR", "SI", "SC")
API = "http://127.0.0.1:8765"


def _parse_day(day: str) -> date:
    return datetime.strptime(day, "%Y%m%d").date()


def check_raw(days: Sequence[str]) -> dict:
    result = {"days": 0, "rows": 0, "dups": 0, "noPrice": 0, "badStrike": 0, "missingFiles": [], "emptyDays": 0}
    for day in days:
        result["days"] += 1
        manifest = {}
        mp = OPT_HIST_DIR / day / "_manifest.json"
        if mp.exists():
            try:
                with open(mp, "r", encoding="utf-8") as f:
                    manifest = (json.load(f) or {}).get("exchanges") or {}
            except Exception:
                manifest = {}
        for ex in EXCHANGES:
            p = OPT_HIST_DIR / day / f"{ex}.json.gz"
            if not p.exists():
                st = str((manifest.get(ex) or {}).get("status") or "")
                if st == "empty":
                    result["emptyDays"] += 1
                    continue
                result["missingFiles"].append(f"{day}/{ex}")
                continue
            try:
                with gzip.open(p, "rt", encoding="utf-8") as f:
                    rows = json.load(f)
            except Exception:
                result["missingFiles"].append(f"{day}/{ex}:corrupt")
                continue
            result["rows"] += len(rows)
            keys = [(r.get("exchange"), r.get("contract")) for r in rows]
            dup = len(keys) - len(set(keys))
            result["dups"] += dup
            for r in rows:
                if r.get("close") is None and r.get("settle") is None:
                    result["noPrice"] += 1
                try:
                    if float(r.get("strike") or 0) <= 0:
                        result["badStrike"] += 1
                except (TypeError, ValueError):
                    result["badStrike"] += 1
    return result


def _load_iv_db() -> Dict[Tuple[str, str], dict]:
    out: Dict[Tuple[str, str], dict] = {}
    if not OPT_DB.exists():
        return out
    try:
        conn = sqlite3.connect(f"file:{OPT_DB.as_posix()}?mode=ro", uri=True)
        try:
            for row in conn.execute(
                "SELECT symbol, trade_date, front_contract, front_dte, front_atm_iv, "
                "main_contract, main_dte, main_atm_iv FROM iv_daily"
            ):
                out[(row[0], row[1])] = {
                    "front_contract": row[2], "front_dte": row[3], "front_atm_iv": row[4],
                    "main_contract": row[5], "main_dte": row[6], "main_atm_iv": row[7],
                }
        finally:
            conn.close()
    except sqlite3.Error:
        pass
    return out


def check_surfaces(days: Sequence[str], symbols: Sequence[str], iv_db: Dict[Tuple[str, str], dict]) -> dict:
    result = {"checked": 0, "missing": [], "errors": [], "axisSamples": {}}
    for day in days:
        for sym in symbols:
            p = SURFACE_HIST_DIR / day / f"{sym}.json"
            if not p.exists():
                result["missing"].append(f"{day}/{sym}")
                continue
            try:
                with open(p, "r", encoding="utf-8") as f:
                    surf = json.load(f)
            except Exception as exc:  # noqa: BLE001
                result["errors"].append(f"{day}/{sym}: 解析失败 {exc}")
                continue
            result["checked"] += 1
            expiries = surf.get("expiries") or []
            if not expiries:
                result["errors"].append(f"{day}/{sym}: 无到期月")
                continue
            if surf.get("tradingDay") != day:
                result["errors"].append(f"{day}/{sym}: tradingDay 错位 {surf.get('tradingDay')}")
            mains = [e for e in expiries if e.get("is_main")]
            if len(mains) != 1:
                result["errors"].append(f"{day}/{sym}: is_main 数量 {len(mains)}")
            day_d = _parse_day(day)
            prev_exp = ""
            for e in expiries:
                exp_s = str(e.get("expiryDate") or "")
                try:
                    exp_d = date.fromisoformat(exp_s)
                except ValueError:
                    result["errors"].append(f"{day}/{sym}/{e.get('contract')}: expiryDate 非法 {exp_s}")
                    continue
                dte = (exp_d - day_d).days
                tdte = cal.count_trading_days(day_d, exp_d)
                if dte != int(e.get("dte") or -1):
                    result["errors"].append(f"{day}/{sym}/{e.get('contract')}: dte {e.get('dte')} != {dte}")
                if tdte != int(e.get("tradingDte") or -1):
                    result["errors"].append(f"{day}/{sym}/{e.get('contract')}: tradingDte {e.get('tradingDte')} != {tdte}")
                ty = float(e.get("timeYears") or 0)
                if abs(ty - round(tdte / 244.0, 6)) > 1e-9:
                    result["errors"].append(f"{day}/{sym}/{e.get('contract')}: timeYears {ty} != {round(tdte/244.0,6)}")
                if not e.get("forward") or float(e["forward"]) <= 0:
                    result["errors"].append(f"{day}/{sym}/{e.get('contract')}: forward 非法")
                strikes = [float(s.get("strike") or 0) for s in e.get("strikes") or []]
                if not strikes:
                    result["errors"].append(f"{day}/{sym}/{e.get('contract')}: 无行权价")
                if strikes != sorted(strikes) or len(strikes) != len(set(strikes)):
                    result["errors"].append(f"{day}/{sym}/{e.get('contract')}: 行权价未升序/有重复")
                for s in e.get("strikes") or []:
                    iv = s.get("iv")
                    if iv is None:
                        continue
                    if not (0.02 <= float(iv) <= 2.50):
                        result["errors"].append(f"{day}/{sym}/{e.get('contract')} K={s.get('strike')}: IV 越界 {iv}")
                if exp_s < prev_exp:
                    result["errors"].append(f"{day}/{sym}: 到期日未升序")
                prev_exp = exp_s
            row = iv_db.get((sym, day))
            if not row:
                result["errors"].append(f"{day}/{sym}: iv_daily 缺行")
            else:
                front = expiries[0]
                F = float(front.get("forward") or 0)
                best = min(front.get("strikes") or [], key=lambda s: abs(float(s.get("strike") or 0) - F))
                if row.get("front_atm_iv") is not None and best.get("iv") is not None:
                    if abs(float(row["front_atm_iv"]) - float(best["iv"])) > 1e-9:
                        result["errors"].append(f"{day}/{sym}: iv_daily 与曲面不一致")
            result["axisSamples"][f"{day}/{sym}"] = {
                "expiries": [e.get("contract") for e in expiries],
                "expiryDates": [e.get("expiryDate") for e in expiries],
                "strikeRange": [
                    min(float(s.get("strike") or 0) for e in expiries for s in e.get("strikes") or []),
                    max(float(s.get("strike") or 0) for e in expiries for s in e.get("strikes") or []),
                ],
            }
    return result


def check_api(days: Sequence[str], symbols: Sequence[str]) -> dict:
    s = requests.Session()
    s.trust_env = False
    result = {"calls": 0, "ok": 0, "errors": [], "axes": {}}
    for day in days:
        for sym in symbols:
            p = SURFACE_HIST_DIR / day / f"{sym}.json"
            snap = BASE_DIR / "surface_snapshots" / f"{sym}_{day}.json"
            if not p.exists() and not snap.exists():
                continue
            result["calls"] += 1
            try:
                r = s.get(f"{API}/api/surface", params={"symbol": sym, "date": day, "nocache": "true"}, timeout=60)
                if r.status_code != 200:
                    result["errors"].append(f"{day}/{sym}: HTTP {r.status_code}")
                    continue
                j = r.json()
                exps = j.get("expiries") or []
                if not exps:
                    result["errors"].append(f"{day}/{sym}: API 无到期月")
                    continue
                if str(j.get("tradingDay")) != day:
                    result["errors"].append(f"{day}/{sym}: API tradingDay={j.get('tradingDay')}")
                if j.get("dataSource") not in ("surface_hist_archive", "surface_snapshot_archive"):
                    result["errors"].append(f"{day}/{sym}: dataSource={j.get('dataSource')}")
                result["ok"] += 1
                result["axes"][f"{day}/{sym}"] = {
                    "expiryDates": [e.get("expiryDate") for e in exps],
                    "strikeMin": min(float(x.get("strike") or 0) for e in exps for x in e.get("strikes") or []),
                    "strikeMax": max(float(x.get("strike") or 0) for e in exps for x in e.get("strikes") or []),
                }
            except Exception as exc:  # noqa: BLE001
                result["errors"].append(f"{day}/{sym}: {type(exc).__name__}: {exc}")
    return result


def main(argv: Optional[Sequence[str]] = None) -> int:
    if sys.platform == "win32":
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    parser = argparse.ArgumentParser(description="历史期权归档验收")
    parser.add_argument("--start", default="2024-12-02")
    parser.add_argument("--end", default="2026-12-07")
    parser.add_argument("--sample-dates", default=",".join(DEFAULT_SAMPLE_DATES))
    parser.add_argument("--symbols", default=",".join(DEFAULT_SYMBOLS))
    parser.add_argument("--skip-api", action="store_true")
    parser.add_argument("--skip-raw", action="store_true")
    parser.add_argument("--json-out", default="")
    args = parser.parse_args(argv)

    all_days = sorted(
        p.name for p in OPT_HIST_DIR.iterdir()
        if p.is_dir() and p.name.isdigit() and len(p.name) == 8
    ) if OPT_HIST_DIR.is_dir() else []
    if not all_days:
        print("[验收] data/opt_hist 无数据")
        return 2

    sample_days = [d.strip() for d in args.sample_dates.split(",") if d.strip()]
    symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]

    iv_db = _load_iv_db()
    report: Dict[str, object] = {
        "generatedAt": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "optHistDays": len(all_days),
        "optHistRange": [all_days[0], all_days[-1]],
        "ivDailyRows": len(iv_db),
        "ivDailySymbols": len({k[0] for k in iv_db}),
    }

    if not args.skip_raw:
        report["raw"] = check_raw(all_days)
    report["surfaces"] = check_surfaces(sample_days, symbols, iv_db)
    if not args.skip_api:
        report["api"] = check_api(sample_days, symbols)

    # 轴变化校验：同一品种不同日期，到期日与行权价区间必须不同
    axes = report["surfaces"].get("axisSamples") or {}
    for sym in symbols:
        rows = [v for k, v in axes.items() if k.endswith(f"/{sym}")]
        if len(rows) >= 2:
            exp_sets = {tuple(r["expiryDates"]) for r in rows}
            strike_sets = {tuple(r["strikeRange"]) for r in rows}
            if len(exp_sets) == 1 or len(strike_sets) == 1:
                report["surfaces"]["errors"].append(f"{sym}: 多日期轴未变化（到期日/行权价）")

    ok = (
        not report["surfaces"]["errors"]
        and not report["surfaces"]["missing"]
        and (args.skip_api or not report["api"]["errors"])
        and (args.skip_raw or (
            report["raw"]["dups"] == 0
            and report["raw"]["noPrice"] == 0
            and report["raw"]["badStrike"] == 0
            and not report["raw"]["missingFiles"]
        ))
    )
    report["ok"] = bool(ok)

    print(json.dumps({
        "ok": report["ok"],
        "optHistDays": report["optHistDays"],
        "optHistRange": report["optHistRange"],
        "ivDailyRows": report["ivDailyRows"],
        "ivDailySymbols": report["ivDailySymbols"],
        "raw": report.get("raw"),
        "surfacesChecked": report["surfaces"]["checked"],
        "surfaceMiss": len(report["surfaces"]["missing"]),
        "surfaceErrors": report["surfaces"]["errors"][:20],
        "apiOk": (report.get("api") or {}).get("ok"),
        "apiCalls": (report.get("api") or {}).get("calls"),
        "apiErrors": (report.get("api") or {}).get("errors", [])[:10],
    }, ensure_ascii=False, indent=2))

    if args.json_out:
        safe_io.atomic_save_json(args.json_out, report)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
