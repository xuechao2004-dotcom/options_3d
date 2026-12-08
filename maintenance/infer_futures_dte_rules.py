# -*- coding: utf-8 -*-
"""从官方历史 DTE 反推每个品种的期货到期日规则。

用法：
    python maintenance/infer_futures_dte_rules.py
    python maintenance/infer_futures_dte_rules.py --threshold 0.90 --dry-run

原理：
- SQLite 中已迁移的官方 EOD 行包含 hist/*.js 的 dte（自然日到期货最后交易日）；
- 对每个品种枚举候选规则（交割月第 N 个交易日、交割月第 D 个日历日、
  交割月前一月最后交易日、交割月最后交易日）；
- 选择与历史 DTE 精确匹配率最高的规则；
- 匹配率 >= threshold 的规则写入 data/futures_dte_rules.json 并合并到
  data/instrument_master.json 的 futuresDteRule 字段；
- 未达到阈值的品种保留 unresolved，由同步脚本回退月末估算，Doctor 继续告警。

该脚本只影响 DTE 展示/排序，不涉及任何期权定价或资金流口径。
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))
MAINT_DIR = BASE_DIR / "maintenance"
if str(MAINT_DIR) not in sys.path:
    sys.path.insert(0, str(MAINT_DIR))

from core_common import exchange_store as store  # noqa: E402
from core_common import instrument_master as im  # noqa: E402
from safe_io import atomic_save_json  # noqa: E402

RULES_PATH = BASE_DIR / "data" / "futures_dte_rules.json"
MASTER_PATH = BASE_DIR / "data" / "instrument_master.json"


def candidate_rules() -> List[dict]:
    out: List[dict] = []
    # 首选默认规则，匹配率相同时优先选择更简单的规则
    out.append({"type": "nth_trading_day", "n": 10})
    out.append({"type": "calendar_day", "day": 15})
    out.append({"type": "nth_trading_day", "n": 5})
    out.append({"type": "prev_month_last_trading_day"})
    out.append({"type": "month_last_trading_day"})
    for n in range(1, 23):
        rule = {"type": "nth_trading_day", "n": n}
        if rule not in out:
            out.append(rule)
    for d in range(10, 26):
        rule = {"type": "calendar_day", "day": d}
        if rule not in out:
            out.append(rule)
    return out


def _exchange_default_rule(sym: str) -> dict:
    """历史规则不可信时的交易所标准兜底规则。"""
    ex = im.exchange_of(sym)
    if sym.upper() in ("FU", "SC", "LU"):
        return {"type": "prev_month_last_trading_day"}
    if ex in ("SHFE", "INE"):
        return {"type": "calendar_day", "day": 15}
    return {"type": "nth_trading_day", "n": 10}


def _parse_day(text: str) -> Optional[date]:
    try:
        return datetime.strptime(str(text)[:10], "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return None


def infer(threshold: float = 0.90) -> dict:
    conn = store.connect(readonly=True)
    try:
        rows = conn.execute(
            "SELECT symbol, exp, trade_date, dte FROM exchange_daily_quotes "
            "WHERE dte IS NOT NULL"
        ).fetchall()
    finally:
        conn.close()

    grouped: Dict[Tuple[str, str], List[Tuple[date, int]]] = defaultdict(list)
    total_by_sym: Counter = Counter()
    implied: Dict[Tuple[str, str], Counter] = defaultdict(Counter)
    skipped = 0
    for r in rows:
        sym = str(r["symbol"]).upper()
        exp = str(r["exp"] or "")
        d = _parse_day(r["trade_date"])
        if not d or len(exp) != 4:
            skipped += 1
            continue
        try:
            dte = int(r["dte"])
        except (TypeError, ValueError):
            skipped += 1
            continue
        grouped[(sym, exp)].append((d, dte))
        implied[(sym, exp)][(d + timedelta(days=dte)).isoformat()] += 1
        total_by_sym[sym] += 1

    rules = candidate_rules()
    rule_keys = [json.dumps(r, sort_keys=True, ensure_ascii=False) for r in rules]
    matches: Dict[str, Counter] = defaultdict(Counter)
    matches_year: Dict[Tuple[str, str], Counter] = defaultdict(Counter)
    totals_year: Counter = Counter()
    exp_cache: Dict[Tuple[str, str], Optional[date]] = {}

    for (sym, exp), items in grouped.items():
        year_key = exp[:2]
        totals_year[(sym, year_key)] += len(items)
        for key, rule in zip(rule_keys, rules):
            cache_key = (exp, key)
            if cache_key not in exp_cache:
                exp_cache[cache_key] = im.compute_rule_expiry(rule, exp, date.today())
            expiry = exp_cache[cache_key]
            if expiry is None:
                continue
            cnt = 0
            for d, dte in items:
                if (expiry - d).days == dte:
                    cnt += 1
            matches[sym][key] += cnt
            matches_year[(sym, year_key)][key] += cnt

    resolved: Dict[str, dict] = {}
    unresolved: Dict[str, dict] = {}
    for sym, total in total_by_sym.items():
        if not total:
            continue
        overall_key = max(rule_keys, key=lambda k: matches[sym][k])
        overall_rate = matches[sym][overall_key] / total

        year_rules: Dict[str, dict] = {}
        weighted_rate = 0.0
        considered = 0
        all_years_high = True
        for (s, year_key), year_total in totals_year.items():
            if s != sym or not year_total:
                continue
            considered += year_total
            best_key = max(rule_keys, key=lambda k: matches_year[(s, year_key)][k])
            rate = matches_year[(s, year_key)][best_key] / year_total
            if rate >= threshold:
                year_rule = json.loads(best_key)
                year_rule.update({
                    "matchRate": round(rate, 6),
                    "rows": int(year_total),
                })
                weighted_rate += rate * year_total
            else:
                all_years_high = False
                year_rule = json.loads(overall_key)
                year_rule.update({
                    "matchRate": round(overall_rate, 6),
                    "rows": int(year_total),
                    "fallback": True,
                })
                weighted_rate += overall_rate * year_total
            year_rules[year_key] = year_rule

        latest_year = max(year_rules) if year_rules else None
        if latest_year:
            default_rule = dict(year_rules[latest_year])
            default_rule.pop("rows", None)
            default_rule.pop("fallback", None)
        else:
            default_rule = json.loads(overall_key)
            default_rule["matchRate"] = round(overall_rate, 6)

        entry = {
            "type": "by_year",
            "default": default_rule,
            "years": year_rules,
            "matchRate": round(weighted_rate / max(1, considered), 6),
            "rows": int(total),
            "threshold": threshold,
        }
        if entry["matchRate"] >= threshold and all_years_high:
            entry["source"] = "inferred_from_hist"
            resolved[sym] = entry
        else:
            entry["source"] = "unresolved"
            entry["defaultRule"] = _exchange_default_rule(sym)
            unresolved[sym] = entry

    # 每个 (symbol, exp) 的历史隐含到期日（trade_date + dte 的众数），比规则更精确。
    # 只信任：样本 >=5、到期日在交割月内、日期 <=25（排除月末占位与月份错位）。
    expiry_map: Dict[str, Dict[str, dict]] = defaultdict(dict)
    expiry_rejected: List[dict] = []
    for (sym, exp), counter in implied.items():
        expiry, hits = counter.most_common(1)[0]
        total = sum(counter.values())
        entry = {
            "expiry": expiry,
            "hits": int(hits),
            "samples": int(total),
            "confidence": round(hits / max(1, total), 6),
        }
        try:
            d = date.fromisoformat(expiry)
            same_month = d.year == 2000 + int(exp[:2]) and d.month == int(exp[2:])
            trusted = total >= 5 and d.day <= 27 and same_month
        except (ValueError, IndexError):
            trusted = False
        if trusted:
            expiry_map[sym][exp] = entry
        else:
            expiry_rejected.append({"symbol": sym, "exp": exp, **entry,
                                    "reason": "low_sample_or_month_shift_or_month_end"})

    safe_expiry_map = {sym: dict(sorted(m.items())) for sym, m in sorted(expiry_map.items())}

    return {
        "generatedAt": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "threshold": threshold,
        "totalRows": sum(total_by_sym.values()),
        "skippedRows": skipped,
        "products": len(total_by_sym),
        "rules": dict(sorted(resolved.items())),
        "unresolved": dict(sorted(unresolved.items())),
        "expiryMap": safe_expiry_map,
        "expiryMapRejected": expiry_rejected[:500],
        "expiryMapRejectedCount": len(expiry_rejected),
    }


def merge_master(result: dict, *, write: bool = True) -> dict:
    master = im.load_master(force=True)
    products = master.get("products") or {}
    for sym, item in products.items():
        rule = (result.get("rules") or {}).get(sym)
        if rule:
            item["futuresDteRule"] = rule
            item["futuresDteRuleSource"] = "inferred_from_hist"
        else:
            unresolved = (result.get("unresolved") or {}).get(sym) or {}
            default_rule = unresolved.get("defaultRule")
            if default_rule:
                default_rule = dict(default_rule)
                default_rule["source"] = "default_exchange_rule"
                default_rule["inferredBestRate"] = unresolved.get("matchRate")
            item["futuresDteRule"] = default_rule
            item["futuresDteRuleSource"] = "default_exchange_rule" if default_rule else "unresolved"
        item["futuresExpiryMap"] = (result.get("expiryMap") or {}).get(sym) or {}
    master["futuresDteRuleUpdatedAt"] = result.get("generatedAt")
    master["futuresDteRuleMeta"] = {
        "threshold": result.get("threshold"),
        "resolved": len(result.get("rules") or {}),
        "unresolved": len(result.get("unresolved") or {}),
        "expiryMapProducts": len(result.get("expiryMap") or {}),
        "expiryMapRejected": result.get("expiryMapRejectedCount", 0),
        "source": "data/ts/ts_snapshots.sqlite3 official EOD dte",
    }
    if write:
        atomic_save_json(MASTER_PATH, master)
        atomic_save_json(RULES_PATH, result)
    return master


def main(argv: Optional[Sequence[str]] = None) -> int:
    if sys.platform == "win32":
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    parser = argparse.ArgumentParser(description="从官方历史反推期货到期日规则")
    parser.add_argument("--threshold", type=float, default=0.80)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--json-out", default="")
    args = parser.parse_args(argv)

    started = datetime.now()
    print("=" * 78)
    print("  期货到期日规则反推（仅影响 DTE 展示/排序）")
    print(f"  {started.strftime('%Y-%m-%d %H:%M:%S')} · threshold={args.threshold}")
    print("=" * 78)
    result = infer(max(0.5, min(1.0, float(args.threshold))))
    if not args.dry_run:
        merge_master(result, write=True)

    print(f"品种 {result['products']} · 行 {result['totalRows']:,} · 跳过 {result['skippedRows']} · "
          f"已解析 {len(result['rules'])} · 未解析 {len(result['unresolved'])}")
    print("\n规则示例：")
    for sym in ("P", "CU", "SR", "SC", "EB", "FU", "ZC", "SI", "LH", "PD"):
        rule = (result.get("rules") or {}).get(sym) or (result.get("unresolved") or {}).get(sym)
        if rule:
            print(f"  {sym}: {json.dumps(rule, ensure_ascii=False)}")
    if result["unresolved"]:
        print("\n未达阈值品种：")
        for sym, rule in result["unresolved"].items():
            print(f"  {sym}: best={rule.get('matchRate')} rows={rule.get('rows')} "
                  f"rule={json.dumps({k: v for k, v in rule.items() if k not in ('matchRate', 'rows', 'threshold', 'source')}, ensure_ascii=False)}")

    if args.json_out:
        out = Path(args.json_out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[DTE] 结果写入 {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
