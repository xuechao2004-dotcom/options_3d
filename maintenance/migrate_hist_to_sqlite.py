# -*- coding: utf-8 -*-
"""把 data/ts/hist/*.js 官方全合约历史无损迁移到 SQLite。

用法：
    python maintenance/migrate_hist_to_sqlite.py
    python maintenance/migrate_hist_to_sqlite.py --dry-run
    python maintenance/migrate_hist_to_sqlite.py --replace

口径：
- hist/*.js 是五所官方 EOD 全合约行情（price/settle/prev/oi/volume/dte）。
- 迁移只做无损搬运与基础质检，不重新计算任何价格或持仓。
- 拦截三类脏数据：重复行、非法价格（price/settle 均空或 <=0）、
  OI == Volume 异常行。异常行会被跳过并计数，不写入 SQLite。
- 按 (exchange, trade_date) 写入 exchange_sync_status：
    migrated        全部当天数据；OI==Volume 异常行已在逐行层面拦截，
                    若该日异常占比 >= 5%，在 error 字段写 advisory，但不整日排除。
- 重复执行是幂等的：默认 INSERT OR REPLACE，--replace 会先删除该日该所旧行。
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from core_common import exchange_store as store  # noqa: E402
from core_common import instrument_master as im  # noqa: E402

HIST_DIR = BASE_DIR / "data" / "ts" / "hist"
DB_PATH = store.DB_PATH


def _configure_stdout() -> None:
    if sys.platform == "win32":
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def load_hist_payload(path: Path, sym: str) -> Optional[dict]:
    """解析 window.__TS_HISTORY__["SYM"]={...} 形式的 JS 载荷。"""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        print(f"  [读取失败] {path.name}: {exc}")
        return None
    m = re.search(r'window\.__TS_HISTORY__\["' + re.escape(sym) + r'"\]\s*=\s*', text)
    start = text.find("{", m.end()) if m else text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        print(f"  [解析失败] {path.name}: 未找到 JSON 对象")
        return None
    try:
        data = json.loads(text[start:end + 1])
    except ValueError as exc:
        print(f"  [解析失败] {path.name}: {exc}")
        return None
    return data if isinstance(data, dict) else None


def _float(value) -> Optional[float]:
    try:
        if value is None or value == "":
            return None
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


def normalize_hist_row(
    sym: str, exchange: str, day: str, raw: dict
) -> Tuple[Optional[dict], str]:
    """返回 (标准化行, 拒绝原因)。"""
    if not isinstance(raw, dict):
        return None, "invalid_row"
    exp = im.infer_contract_exp(raw.get("exp") or raw.get("contract"), day, exchange)
    if not exp or len(exp) != 4:
        return None, "invalid_exp"
    price = _float(raw.get("price"))
    settle = _float(raw.get("settle"))
    if (price is None or price <= 0) and (settle is None or settle <= 0):
        return None, "invalid_price"
    oi = _int(raw.get("oi"))
    volume = _int(raw.get("volume"))
    if oi is not None and oi == volume and volume and volume > 0:
        return None, "oi_eq_volume"
    row = {
        "exchange": exchange,
        "symbol": sym,
        "contract": f"{sym}{exp}",
        "trade_date": day,
        "exp": exp,
        "dte": _int(raw.get("dte")),
        "price": price,
        "settle": settle,
        "prev_settle": _float(raw.get("prev")),
        "oi": oi if oi is not None else 0,
        "volume": volume if volume is not None else 0,
        "chg_pct": _float(raw.get("chg_pct")),
        "oi_chg": _int(raw.get("oi_chg")),
        "is_traded": 1 if (volume or 0) > 0 else 0,
        "data_source": "hist_js_migration",
        "is_eod": 1,
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    return row, ""


def migrate(
    hist_dir: Path = HIST_DIR,
    *,
    dry_run: bool = False,
    replace: bool = False,
    only_symbol: str = "",
) -> dict:
    files = sorted(glob.glob(str(hist_dir / "*.js")))
    if only_symbol:
        files = [p for p in files if Path(p).stem.upper() == only_symbol.upper()]
    if not files:
        return {"ok": False, "error": f"no hist files under {hist_dir}"}

    stats = {
        "files": 0,
        "inputRows": 0,
        "acceptedRows": 0,
        "skippedInvalidPrice": 0,
        "skippedOiEqVolume": 0,
        "skippedInvalidExp": 0,
        "skippedDuplicate": 0,
        "dates": set(),
        "exchanges": Counter(),
        "perExchange": defaultdict(lambda: {"rows": 0, "dates": set()}),
    }

    # 先按 (exchange, trade_date) 聚合，保证单日单所一个事务
    grouped: Dict[Tuple[str, str], List[dict]] = defaultdict(list)
    seen = set()
    # 单日单所异常统计（被跳过的 OI==Volume 行也计入分母，避免门禁失真）
    anomalies_by_day: Counter = Counter()
    nonzero_by_day: Counter = Counter()

    for path in files:
        sym = Path(path).stem.upper()
        exchange = im.exchange_of(sym)
        if not exchange:
            print(f"  [跳过] {sym}: instrument_master 无交易所信息")
            continue
        payload = load_hist_payload(Path(path), sym)
        if not payload:
            continue
        stats["files"] += 1
        stats["exchanges"][exchange] += 1
        dates = payload.get("dates") or []
        rows_by_date = payload.get("rows") or {}
        for day in dates:
            if not isinstance(day, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
                continue
            stats["dates"].add(day)
            arr = rows_by_date.get(day) or []
            for raw in arr:
                stats["inputRows"] += 1
                raw_vol = _int(raw.get("volume")) if isinstance(raw, dict) else None
                raw_oi = _int(raw.get("oi")) if isinstance(raw, dict) else None
                if raw_vol and raw_vol > 0:
                    nonzero_by_day[(exchange, day)] += 1
                    if raw_oi == raw_vol:
                        anomalies_by_day[(exchange, day)] += 1
                row, reason = normalize_hist_row(sym, exchange, day, raw)
                if row is None:
                    if reason == "invalid_price":
                        stats["skippedInvalidPrice"] += 1
                    elif reason == "oi_eq_volume":
                        stats["skippedOiEqVolume"] += 1
                    elif reason == "invalid_exp":
                        stats["skippedInvalidExp"] += 1
                    continue
                key = (row["exchange"], row["symbol"], row["contract"], row["trade_date"])
                if key in seen:
                    stats["skippedDuplicate"] += 1
                    continue
                seen.add(key)
                grouped[(exchange, day)].append(row)
                stats["acceptedRows"] += 1
                stats["perExchange"][exchange]["rows"] += 1
                stats["perExchange"][exchange]["dates"].add(day)

    # 写入 SQLite
    written = 0
    statuses: Counter = Counter()
    pending_review: List[dict] = []
    if not dry_run:
        conn = store.connect()
        try:
            store.ensure_schema(conn)
            for (exchange, day), rows in sorted(grouped.items()):
                if not rows:
                    continue
                # 单所单日异常占比（分母包含被跳过的异常行，避免门禁失真）
                nonzero_cnt = nonzero_by_day.get((exchange, day), 0)
                anomaly_cnt = anomalies_by_day.get((exchange, day), 0)
                ratio = (anomaly_cnt / nonzero_cnt) if nonzero_cnt else 0.0
                settle_ok = sum(1 for r in rows if (r.get("settle") or 0) > 0)
                settle_ratio = settle_ok / len(rows) if rows else 0.0
                status = "migrated"
                checksum = store.checksum_rows(rows)
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    if replace:
                        store.delete_exchange_date(conn, exchange, day)
                    store.insert_quotes(conn, rows)
                    store.set_sync_status(
                        conn, exchange, day, status,
                        contract_count=len(rows),
                        settle_nonnull_ratio=settle_ratio,
                        oi_eq_vol_ratio=ratio,
                        checksum=checksum,
                        error=(f"advisory: oi_eq_volume_ratio={ratio:.2%}" if ratio >= store.READY_OI_VOL_RATIO else ""),
                        commit=False,
                    )
                    conn.commit()
                    written += len(rows)
                    statuses[status] += 1
                    if ratio >= store.READY_OI_VOL_RATIO:
                        pending_review.append(
                            {"exchange": exchange, "tradeDate": day,
                             "contracts": len(rows), "oiEqVolRatio": round(ratio, 6),
                             "action": "异常行已逐行拦截，剩余数据正常入库"}
                        )
                except Exception as exc:
                    conn.rollback()
                    print(f"  [写入失败] {exchange} {day}: {exc}")
        finally:
            conn.close()

    return {
        "ok": True,
        "dryRun": dry_run,
        "db": str(DB_PATH),
        "files": stats["files"],
        "inputRows": stats["inputRows"],
        "acceptedRows": stats["acceptedRows"],
        "writtenRows": written,
        "skippedInvalidPrice": stats["skippedInvalidPrice"],
        "skippedOiEqVolume": stats["skippedOiEqVolume"],
        "skippedInvalidExp": stats["skippedInvalidExp"],
        "skippedDuplicate": stats["skippedDuplicate"],
        "dates": len(stats["dates"]),
        "dateFirst": min(stats["dates"]) if stats["dates"] else None,
        "dateLast": max(stats["dates"]) if stats["dates"] else None,
        "exchanges": {
            ex: {
                "files": stats["exchanges"].get(ex, 0),
                "rows": stats["perExchange"][ex]["rows"],
                "dates": len(stats["perExchange"][ex]["dates"]),
            }
            for ex in store.EXCHANGES
        },
        "statusCounts": dict(statuses),
        "pendingReview": pending_review[:20],
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    _configure_stdout()
    parser = argparse.ArgumentParser(description="hist/*.js -> SQLite 官方 EOD 单一事实源")
    parser.add_argument("--dry-run", action="store_true", help="只解析与质检，不写数据库")
    parser.add_argument("--replace", action="store_true", help="写入前删除该所该日旧行")
    parser.add_argument("--symbol", default="", help="只迁移指定品种")
    parser.add_argument("--json-out", default="", help="把迁移摘要写入 JSON 文件")
    args = parser.parse_args(argv)

    started = datetime.now()
    print("=" * 78)
    print("  hist/*.js -> SQLite 迁移")
    print(f"  开始：{started.strftime('%Y-%m-%d %H:%M:%S')} · DB={DB_PATH}")
    print("=" * 78)
    result = migrate(
        dry_run=args.dry_run,
        replace=args.replace,
        only_symbol=args.symbol,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if args.json_out:
        out = Path(args.json_out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[迁移] 摘要已写入 {out}")
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
