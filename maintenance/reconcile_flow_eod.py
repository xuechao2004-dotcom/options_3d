# -*- coding: utf-8 -*-
"""盘后对账：8766 分时资金流日度汇总 vs 官方 EOD 全合约 ΔOI 资金流。

用法：
    python maintenance/reconcile_flow_eod.py
    python maintenance/reconcile_flow_eod.py --date 2026-12-07
    python maintenance/reconcile_flow_eod.py --date 2026-12-07 --json-out logs/flow_reconcile_20261207.json

口径说明：
- 8766：5s 真实 ΔOI 累加，逐合约当前保证金率，单边 dep1x，已剔除换月/脏帧；
- 官方 EOD：SQLite 官方日行情，收盘/结算价，ΔOI 相对上一官方交易日；
- 两者差异来源：盘中采集时点、换月守卫、新挂牌合约无前值、保证金率版本等。
  本脚本只输出偏差供巡检，不做自动改数，严禁把两套口径混算。
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from core_common import eod_flow  # noqa: E402

LOG_DIR = BASE_DIR / "logs"


def _read_json(path: Path) -> Optional[dict]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _fmt(v) -> str:
    try:
        return f"{float(v):+.2f}"
    except (TypeError, ValueError):
        return "--"


def reconcile(trade_date: Optional[str]) -> dict:
    official = eod_flow.compute_eod_flow(trade_date)
    if not official.get("ok"):
        return {
            "ok": False,
            "error": official.get("error") or "official_eod_failed",
            "official": official,
            "generatedAt": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
    day = official["tradeDate"]
    compact = day.replace("-", "")
    intraday_path = BASE_DIR / f"flow_daily_{compact}.json"
    intraday = _read_json(intraday_path)
    result = {
        "ok": True,
        "tradeDate": day,
        "prevTradeDate": official.get("prevTradeDate"),
        "intradayFile": str(intraday_path),
        "generatedAt": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "official": {
            "market": official.get("market"),
            "stats": official.get("stats"),
            "source": official.get("source"),
        },
        "intraday": None,
        "marketDiff": None,
        "sectors": [],
        "topDeviations": [],
        "notes": [
            "官方 EOD 使用 SQLite 官方日行情与 ΔOI；8766 使用 5s 真实 ΔOI 累加",
            "差异不作为改数依据，仅用于发现采集缺口/换月守卫/保证金率漂移",
        ],
    }
    if not intraday:
        result["ok"] = False
        result["error"] = "no_intraday_summary"
        result["note"] = f"缺少 {intraday_path.name}；无法对账 8766 分时汇总"
        return result

    if int(intraday.get("schemaVersion") or 0) != 2:
        result["ok"] = False
        result["error"] = "intraday_schema_mismatch"
        result["note"] = "8766 日度汇总不是 schemaVersion=2，拒绝与官方 EOD 混算"
        return result

    off_sectors = {s.get("sector"): s for s in (official.get("sectors") or [])}
    in_sectors = intraday.get("sectors") or {}
    sectors: List[dict] = []
    for sec, in_item in in_sectors.items():
        off_item = off_sectors.get(sec) or {}
        off_net = off_item.get("netFlowYi1x")
        in_net = (in_item or {}).get("dep1x")
        diff = None
        abs_diff = None
        diff_pct = None
        status = "unknown"
        if off_net is not None and in_net is not None:
            diff = round(float(off_net) - float(in_net), 4)
            abs_diff = round(abs(diff), 4)
            scale = max(abs(float(off_net)), abs(float(in_net)), 1.0)
            diff_pct = round(abs_diff / scale * 100, 2)
            if abs_diff <= max(1.0, scale * 0.10):
                status = "aligned"
            elif abs_diff <= max(3.0, scale * 0.25):
                status = "watch"
            else:
                status = "divergent"
        sectors.append({
            "sector": sec,
            "officialNetYi1x": off_net,
            "intradayNetYi1x": in_net,
            "diffOfficialMinusIntraday": diff,
            "absDiff": abs_diff,
            "diffPct": diff_pct,
            "status": status,
        })
    # 官方有、8766 无的板块
    for sec in off_sectors:
        if sec not in in_sectors:
            sectors.append({
                "sector": sec,
                "officialNetYi1x": off_sectors[sec].get("netFlowYi1x"),
                "intradayNetYi1x": None,
                "diffOfficialMinusIntraday": None,
                "absDiff": None,
                "diffPct": None,
                "status": "missing_intraday",
            })
    sectors.sort(key=lambda x: (x.get("absDiff") is None, -(x.get("absDiff") or 0)))

    # ---------- 品种级偏差（8766 flow_cache 逐品种分时桶） ----------
    cache_path = BASE_DIR / f"flow_cache_{compact}.json"
    cache = _read_json(cache_path)
    symbols_cmp: List[dict] = []
    intraday_symbol_map: Dict[str, dict] = {}
    if cache and int(cache.get("schemaVersion") or 0) == 2:
        for sym, sd in (cache.get("symbols") or {}).items():
            dep = 0.0
            d_oi = 0
            n = 0
            for b in (sd.get("buckets") or {}).values():
                if not isinstance(b, dict) or b.get("approx"):
                    continue
                try:
                    dep += float(b.get("depFlow") or 0.0)
                    d_oi += int(b.get("dOi") or 0)
                    n += 1
                except (TypeError, ValueError):
                    continue
            intraday_symbol_map[str(sym).upper()] = {
                "netFlowYi1x": round(dep, 4),
                "deltaOi": d_oi,
                "buckets": n,
            }
        for off in official.get("symbols") or []:
            sym = str(off.get("symbol") or "").upper()
            in_item = intraday_symbol_map.get(sym) or {}
            off_net = off.get("netFlowYi1x")
            in_net = in_item.get("netFlowYi1x")
            diff = None
            abs_diff = None
            diff_pct = None
            status = "missing_intraday"
            if off_net is not None and in_net is not None:
                diff = round(float(off_net) - float(in_net), 4)
                abs_diff = round(abs(diff), 4)
                scale = max(abs(float(off_net)), abs(float(in_net)), 0.2)
                diff_pct = round(abs_diff / scale * 100, 2)
                if abs_diff <= max(0.3, scale * 0.20):
                    status = "aligned"
                elif abs_diff <= max(1.0, scale * 0.60):
                    status = "watch"
                else:
                    status = "divergent"
            symbols_cmp.append({
                "symbol": sym,
                "name": off.get("name"),
                "sector": off.get("sector"),
                "officialNetYi1x": off_net,
                "intradayNetYi1x": in_net,
                "diffOfficialMinusIntraday": diff,
                "absDiff": abs_diff,
                "diffPct": diff_pct,
                "officialDeltaOi": off.get("deltaOi"),
                "intradayDeltaOi": in_item.get("deltaOi"),
                "status": status,
            })
        symbols_cmp.sort(key=lambda x: (x.get("absDiff") is None, -(x.get("absDiff") or 0)))

    off_market = (official.get("market") or {}).get("netFlowYi1x")
    in_market = ((intraday.get("market") or {}).get("dep1x"))
    market_diff = None
    if off_market is not None and in_market is not None:
        market_diff = round(float(off_market) - float(in_market), 4)

    result.update({
        "ok": True,
        "intraday": {
            "savedAt": intraday.get("savedAt"),
            "basis": intraday.get("basis"),
            "marginBasis": intraday.get("marginBasis"),
            "market": intraday.get("market"),
            "sectorCount": len(in_sectors),
            "flowCache": str(cache_path),
            "symbolCount": len(intraday_symbol_map),
        },
        "marketDiff": market_diff,
        "sectors": sectors,
        "topDeviations": sectors[:5],
        "symbols": symbols_cmp,
        "topSymbolDeviations": symbols_cmp[:5] if symbols_cmp else [],
    })
    return result


def main(argv: Optional[List[str]] = None) -> int:
    if sys.platform == "win32":
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    parser = argparse.ArgumentParser(description="8766 分时 vs 官方 EOD 资金流对账")
    parser.add_argument("--date", default="", help="YYYY-MM-DD，默认最新官方 EOD")
    parser.add_argument("--json-out", default="")
    args = parser.parse_args(argv)

    started = datetime.now()
    print("=" * 78)
    print("  资金流盘后对账：8766 分时日度 vs 官方 EOD")
    print(f"  {started.strftime('%Y-%m-%d %H:%M:%S')}")
    print("=" * 78)
    result = reconcile(args.date or None)
    if not result.get("ok"):
        print(json.dumps({k: result.get(k) for k in ("ok", "error", "note", "tradeDate")},
                         ensure_ascii=False, indent=2))
    else:
        print(f"交易日 {result['tradeDate']}（上一官方日 {result.get('prevTradeDate')}）")
        print(f"官方市场净流 {_fmt((result['official']['market'] or {}).get('netFlowYi1x'))} 亿元 · "
              f"8766 市场净流 {_fmt((result['intraday']['market'] or {}).get('dep1x'))} 亿元 · "
              f"偏差 {_fmt(result.get('marketDiff'))} 亿元")
        print("\n板块偏差 Top5：")
        print(f"  {'板块':<10} {'官方':>10} {'8766':>10} {'偏差':>10} {'偏差%':>8}  状态")
        for s in result.get("topDeviations") or []:
            print(f"  {s['sector']:<10} {_fmt(s['officialNetYi1x']):>10} "
                  f"{_fmt(s['intradayNetYi1x']):>10} {_fmt(s['diffOfficialMinusIntraday']):>10} "
                  f"{(str(s['diffPct'])+'%' if s['diffPct'] is not None else '--'):>8}  {s['status']}")
        tops = result.get("topSymbolDeviations") or []
        if tops:
            print("\n品种偏差 Top5：")
            print(f"  {'品种':<8} {'官方':>10} {'8766':>10} {'偏差':>10} {'偏差%':>8}  状态")
            for s in tops:
                print(f"  {s['symbol']:<8} {_fmt(s['officialNetYi1x']):>10} "
                      f"{_fmt(s['intradayNetYi1x']):>10} {_fmt(s['diffOfficialMinusIntraday']):>10} "
                      f"{(str(s['diffPct'])+'%' if s['diffPct'] is not None else '--'):>8}  {s['status']}")
        print(f"\n详细板块数：{len(result.get('sectors') or [])} · 品种数：{len(result.get('symbols') or [])}；结论：仅提示偏差，不改数")
    if args.json_out:
        out = Path(args.json_out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[对账] 结果写入 {out}")
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
