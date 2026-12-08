# -*- coding: utf-8 -*-
"""把 data/opt_hist 官方期权归档导入 SQLite SSOT（Phase 2，2026-12-08）。

背景：
  项目已有 maintenance/opt_hist_download.py 盘后自动下载五所官方期权 EOD
  （data/opt_hist/YYYYMMDD/{EX}.json.gz，16:37 完成），本脚本只做「归档 → SQLite」
  的幂等导入，不发起任何网络请求、不重复抓取、不改变任何既有口径。

  导入目标：exchange_option_daily_quotes（与期货 EOD 表同库不同表）
  好处：SQLite 单表查询快于逐日遍历 490 个 gz 文件，供 /api/exchange/option-eod
        与 Phase 3 曲面重建直接使用。

用法：
  python maintenance/import_opt_hist_sqlite.py --date 2026-12-08
  python maintenance/import_opt_hist_sqlite.py --all
  python maintenance/import_opt_hist_sqlite.py --start 2026-12-01 --end 2026-12-08
  python maintenance/import_opt_hist_sqlite.py --date 2026-12-08 --dry-run
"""
from __future__ import annotations

import argparse
import gzip
import json
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Sequence

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from core_common import exchange_store as store  # noqa: E402

OPT_HIST_DIR = BASE_DIR / "data" / "opt_hist"
EXCHANGES = ("SHFE", "INE", "CZCE", "DCE", "GFEX")

_DRY_RUN = False


def _safe_float(v) -> Optional[float]:
    try:
        f = float(v)
        return f if f == f else None
    except (TypeError, ValueError):
        return None


def _safe_int(v) -> Optional[int]:
    f = _safe_float(v)
    return int(round(f)) if f is not None else None


def _iso_day(day: str) -> str:
    return f"{day[:4]}-{day[4:6]}-{day[6:]}"


def _load_archive(day: str, ex: str) -> Optional[List[dict]]:
    p = OPT_HIST_DIR / day / f"{ex}.json.gz"
    if not p.exists():
        return None
    try:
        with gzip.open(p, "rt", encoding="utf-8") as f:
            rows = json.load(f)
        return rows if isinstance(rows, list) else []
    except Exception as e:
        print(f"  [WARN] 读取 {p.name} 失败: {e}")
        return None


def _convert(rows: Sequence[dict], iso: str) -> List[dict]:
    out: List[dict] = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        contract = str(r.get("contract") or "").strip().upper()
        cp = str(r.get("cp") or "").strip().upper()
        if not contract or cp not in ("C", "P"):
            continue
        out.append({
            "exchange": str(r.get("exchange") or "").upper(),
            "symbol": str(r.get("symbol") or "").upper(),
            "contract": contract,
            "trade_date": iso,
            "exp": str(r.get("exp") or ""),
            "opt_type": cp,
            "strike": _safe_float(r.get("strike")),
            "price": _safe_float(r.get("close")),
            "settle": _safe_float(r.get("settle")),
            "prev_settle": _safe_float(r.get("prev_settle")),
            "oi": _safe_int(r.get("oi")),
            "volume": _safe_int(r.get("volume")),
            "oi_chg": _safe_int(r.get("oi_chg")),
            "delta": _safe_float(r.get("delta")),
            "iv": None,  # opt_hist 归档不含交易所 IV，留空不伪造
            "underlying_contract": str(r.get("underlying") or "").upper() or None,
            "underlying_price": None,  # 由期货 EOD 表 join 填充
            "data_source": str(r.get("source") or "opt_hist"),
            "is_eod": 1,
        })
    return out


def _enrich_underlying_price(conn, rows: Sequence[dict], iso: str) -> None:
    if not rows:
        return
    price_map: Dict[tuple, float] = {}
    for ex in {r["exchange"] for r in rows}:
        try:
            for f in conn.execute(
                "SELECT symbol, exp, price, settle FROM exchange_daily_quotes "
                "WHERE exchange=? AND trade_date=? AND is_eod=1",
                (ex, iso),
            ).fetchall():
                px = _safe_float(f["price"])
                if px is None:
                    px = _safe_float(f["settle"])
                if px and px > 0:
                    price_map[(str(f["symbol"]), str(f["exp"]))] = px
        except Exception:
            continue
    for r in rows:
        if r.get("underlying_price"):
            continue
        r["underlying_price"] = price_map.get((r["symbol"], str(r["exp"])))


def import_day(conn, day: str, ex_list: Sequence[str] = EXCHANGES) -> int:
    iso = _iso_day(day)
    total = 0
    for ex in ex_list:
        rows = _load_archive(day, ex)
        if rows is None:
            continue
        if not rows:
            if not _DRY_RUN:
                store.set_option_sync_status(conn, ex, iso, "completed", contract_count=0)
            continue
        conv = _convert(rows, iso)
        if not conv:
            continue
        _enrich_underlying_price(conn, conv, iso)
        if _DRY_RUN:
            print(f"  [{ex}] dry-run {len(conv)} 条")
            total += len(conv)
            continue
        deleted = store.delete_option_date(conn, ex, iso)
        n = store.insert_option_quotes(conn, conv)
        symbols = sorted({r["symbol"] for r in conv})
        store.set_option_sync_status(conn, ex, iso, "completed",
                                     contract_count=n, symbols=symbols)
        conn.commit()
        total += n
        print(f"  [{ex}] 导入 {n} 条（覆盖 {deleted}）| 品种 {len(symbols)}")
    return total


def _archive_days() -> List[str]:
    days = []
    for p in OPT_HIST_DIR.iterdir():
        if p.is_dir() and re.fullmatch(r"\d{8}", p.name):
            days.append(p.name)
    return sorted(days)


def main() -> int:
    global _DRY_RUN
    ap = argparse.ArgumentParser(description="opt_hist → SQLite 幂等导入")
    ap.add_argument("--date", default="", help="YYYYMMDD 或 YYYY-MM-DD")
    ap.add_argument("--start", default="", help="起始 YYYYMMDD")
    ap.add_argument("--end", default="", help="结束 YYYYMMDD")
    ap.add_argument("--all", action="store_true", help="全量导入所有归档日")
    ap.add_argument("--exchange", default="", help="逗号分隔：SHFE,INE,CZCE,DCE,GFEX")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    _DRY_RUN = args.dry_run
    ex_list = tuple(x.strip().upper() for x in args.exchange.split(",") if x.strip()) or EXCHANGES

    if args.all:
        days = _archive_days()
    elif args.start or args.end:
        start = (args.start or "00000000").replace("-", "")
        end = (args.end or "99999999").replace("-", "")
        days = [d for d in _archive_days() if start <= d <= end]
    elif args.date:
        d = args.date.replace("-", "")
        if not re.fullmatch(r"\d{8}", d):
            print(f"非法日期: {args.date}")
            return 1
        days = [d]
    else:
        days = [datetime.now().strftime("%Y%m%d")]

    if not days:
        print("[导入] 无匹配归档日")
        return 1
    print(f"[导入] 共 {len(days)} 个交易日 {days[0]} → {days[-1]} | dry_run={_DRY_RUN}")

    grand = 0
    with store.open_db() as conn:
        for i, day in enumerate(days, 1):
            n = import_day(conn, day, ex_list)
            grand += n
            if i % 50 == 0 or i == len(days):
                print(f"  [{i}/{len(days)}] 累计 {grand} 条")

    print(f"[导入] 完成：{len(days)} 个交易日 / 共 {grand} 条（dry_run={_DRY_RUN}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
