# -*- coding: utf-8 -*-
"""Phase 1 自动化验收：公共底座 + SQLite SSOT + 派生资产 + 8765 API。

运行：
    python maintenance/verify_phase1.py
    python maintenance/verify_phase1.py --json-out logs/phase1_verify.json

退出码：0 = 全部通过；1 = 存在失败项。
"""

from __future__ import annotations

import argparse
import gzip
import json
import sqlite3
import sys
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

import requests  # noqa: E402

from core_common import exchange_store as store  # noqa: E402
from core_common import instrument_master as im  # noqa: E402
from core_common import trading_calendar as cal  # noqa: E402

OPT = "http://127.0.0.1:8765"
TS_DIR = BASE_DIR / "data" / "ts"
SNAPSHOTS_JS = TS_DIR / "snapshots.js"
ANALYSIS_JS = TS_DIR / "analysis.js"

_SESSION = requests.Session()
_SESSION.trust_env = False

RESULTS: List[dict] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    level = "PASS" if ok else "FAIL"
    RESULTS.append({"name": name, "ok": bool(ok), "detail": detail})
    print(f"  [{'✅' if ok else '❌'}] {name}" + (f" · {detail}" if detail else ""))


def load_js_payload(path: Path) -> Any:
    text = path.read_text(encoding="utf-8", errors="replace")
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError(f"no JSON object in {path}")
    return json.loads(text[start:end + 1])


def verify_calendar() -> None:
    print("\n[1] 交易日历 / 郑商所码规则")
    check("2026-12-08 是交易日", cal.is_trading_day("2026-12-08"))
    check("2026-12-13 周日不是交易日", not cal.is_trading_day("2026-12-13"))
    check("夜盘 21:30 归属下一交易日",
          cal.get_trading_day(datetime(2026, 12, 8, 21, 30)) == date(2026, 12, 9),
          cal.get_trading_day(datetime(2026, 12, 8, 21, 30)).isoformat())
    check("周六 01:30 归属下周一",
          cal.get_trading_day(datetime(2026, 12, 12, 1, 30)) == date(2026, 12, 14),
          cal.get_trading_day(datetime(2026, 12, 12, 1, 30)).isoformat())
    cases = [
        ("612", "2026-12-04", "2612"),
        ("701", "2026-12-04", "2701"),
        ("601", "2025-01-02", "2601"),
        ("512", "2025-01-02", "2512"),
    ]
    ok = all(im.normalize_czce_code(c, d) == exp for c, d, exp in cases)
    check("郑商所 3 位码基于 trade_date 动态换算", ok,
          ", ".join(f"{c}@{d}->{im.normalize_czce_code(c, d)}" for c, d, _ in cases))
    master = im.load_master()
    check("Instrument Master 品种数 = 75", master.get("count") == 75, str(master.get("count")))
    p = im.get_product("P") or {}
    sr = im.get_product("SR") or {}
    check("P 行权方式 BAW / SR 郑商所规则",
          p.get("optionStyle") == "BAW" and (sr.get("czceCodeRule") or {}).get("anchor") == "trade_date",
          f"P={p.get('optionStyle')} SR_rule={(sr.get('czceCodeRule') or {}).get('type')}")


def verify_sqlite() -> None:
    print("\n[2] SQLite 单一事实源")
    conn = store.connect(readonly=True)
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        check("表 exchange_daily_quotes / exchange_sync_status 已建立",
              {"exchange_daily_quotes", "exchange_sync_status"}.issubset(tables),
              ",".join(sorted(tables)))
        total = conn.execute("SELECT COUNT(*) FROM exchange_daily_quotes").fetchone()[0]
        check("官方 EOD 行数 >= 333,000", total >= 333000, f"{total:,}")
        latest = store.latest_completed_dates(conn)
        check("五所最新官方 EOD 日期一致",
              len(latest) == 5 and len(set(latest.values())) == 1,
              json.dumps(latest, ensure_ascii=False))
        pending = conn.execute(
            "SELECT COUNT(*) FROM exchange_sync_status WHERE status IN ('pending_eod','failed','pending_review')"
        ).fetchone()[0]
        check("无 pending/failed 状态", pending == 0, f"pending={pending}")
        anom = conn.execute(
            """
            SELECT COUNT(*) FROM exchange_daily_quotes
            WHERE volume > 0 AND oi = volume
            """
        ).fetchone()[0]
        ratio = anom / max(1, total)
        check("SQLite 内 OI==Volume 行占比 < 0.5%", ratio < 0.005,
              f"{anom} / {total:,} = {ratio:.3%}")
    finally:
        conn.close()


def verify_derived() -> None:
    print("\n[3] 派生 snapshots.js / analysis.js")
    snap = load_js_payload(SNAPSHOTS_JS)
    dates = snap.get("dates") or []
    rows = snap.get("meta", {}).get("stats", {}).get("rows")
    check("snapshots.js 可解析且含 120 日窗口", len(dates) == 120,
          f"{dates[0] if dates else '-'} → {dates[-1] if dates else '-'}")
    check("snapshots.js 最新日期为 2026-12-07", dates and dates[-1] == "2026-12-07", str(dates[-1] if dates else None))
    check("snapshots.js 行数 > 70,000 且与 meta 一致",
          bool(rows) and rows > 70000 and rows == snap.get("meta", {}).get("stats", {}).get("rows"),
          f"{rows:,}")
    check("snapshots.js 品种数 = 75", len(snap.get("products") or {}) == 75)

    # 与 SQLite 逐行比对（抽样最近 3 个交易日 × P/SR/SI）
    conn = store.connect(readonly=True)
    mismatches = 0
    compared = 0
    try:
        for day in dates[-3:]:
            for sym in ("P", "SR", "SI"):
                arr = (snap.get("snapshots", {}).get(day, {}) or {}).get(sym) or []
                for r in arr:
                    db = conn.execute(
                        "SELECT price, settle, oi FROM exchange_daily_quotes "
                        "WHERE symbol=? AND exp=? AND trade_date=?",
                        (sym, r.get("exp"), day),
                    ).fetchone()
                    if not db:
                        mismatches += 1
                        continue
                    compared += 1
                    snap_px = r.get("price")
                    db_px = db["price"] if db["price"] is not None else db["settle"]
                    if abs(float(snap_px or 0) - float(db_px or 0)) > 1e-6:
                        mismatches += 1
                    if int(r.get("oi") or 0) != int(db["oi"] or 0):
                        mismatches += 1
        check("snapshots 抽样行与 SQLite 完全一致", mismatches == 0,
              f"compared={compared} mismatches={mismatches}")
    finally:
        conn.close()

    analysis = load_js_payload(ANALYSIS_JS)
    check("analysis.js 日期 = 2026-12-07", analysis.get("date") == "2026-12-07", str(analysis.get("date")))
    check("analysis.js 结构品种数 >= 67", len(analysis.get("products") or {}) >= 67,
          str(len(analysis.get("products") or {})))
    check("analysis.js 异动列表非空", len(analysis.get("alerts") or []) > 0,
          f"alerts={len(analysis.get('alerts') or [])}")
    sample = (analysis.get("products") or {}).get("A") or {}
    check("analysis.js 兼容字段 shape/ann/bw/bd/hops 完整",
          all(k in sample for k in ("shape", "ann", "bw", "bd", "hops")),
          json.dumps({k: sample.get(k) for k in ("shape", "ann", "bw", "bd")}, ensure_ascii=False))


def _get(path: str, **kwargs):
    return _SESSION.get(OPT + path, timeout=kwargs.pop("timeout", 60), **kwargs)


def verify_api() -> None:
    print("\n[4] 8765 API 实测")
    h = _get("/health", timeout=15)
    check("GET /health 200", h.status_code == 200 and h.json().get("status") == "ok",
          f"{h.status_code} tradingDay={h.json().get('tradingDay') if h.status_code == 200 else '-'}")

    t0 = time.time()
    r = _get("/api/ts/hist/P")
    elapsed = int((time.time() - t0) * 1000)
    j = r.json() if r.status_code == 200 else {}
    check("GET /api/ts/hist/P 200 + 467 日", r.status_code == 200 and len(j.get("dates") or []) == 467,
          f"{r.status_code} dates={len(j.get('dates') or [])} rows={j.get('rowCount')} {elapsed}ms")
    check("首末日期 2025-01-02 → 2026-12-07",
          j.get("first_trade_date") == "2025-01-02" and j.get("last_trade_date") == "2026-12-07",
          f"{j.get('first_trade_date')} → {j.get('last_trade_date')}")

    etag = r.headers.get("ETag")
    r304 = _get("/api/ts/hist/P", headers={"If-None-Match": etag or ""})
    check("ETag 条件请求返回 304", r304.status_code == 304, f"status={r304.status_code} etag={etag}")

    raw_len = len(r.content)
    with _SESSION.get(OPT + "/api/ts/hist/P", headers={"Accept-Encoding": "gzip"}, stream=True, timeout=60) as rgz:
        enc = rgz.headers.get("Content-Encoding")
        comp_len = len(rgz.raw.read(decode_content=False))
    check("Gzip 压缩生效且体积下降 >70%",
          enc == "gzip" and comp_len < raw_len * 0.3,
          f"raw={raw_len/1024:.0f}KB gzip={comp_len/1024:.0f}KB")

    ts = _get("/api/term-struct?symbol=P&history_days=30", timeout=120)
    tj = ts.json() if ts.status_code == 200 else {}
    check("GET /api/term-struct 历史源 = sqlite_exchange_eod",
          ts.status_code == 200 and (tj.get("source") or {}).get("historyCurves") == "sqlite_exchange_eod",
          f"{ts.status_code} src={(tj.get('source') or {}).get('historyCurves')}")

    tsd = _get("/api/term-struct?symbol=P&date=2026-12-04", timeout=60)
    tdj = tsd.json() if tsd.status_code == 200 else {}
    check("GET /api/term-struct?date= 走官方 EOD",
          tsd.status_code == 200 and tdj.get("date") == "2026-12-04"
          and (tdj.get("source") or {}).get("forwardPrices") == "sqlite_exchange_eod_ssot",
          f"{tsd.status_code} contracts={len(tdj.get('contracts') or [])}")

    wh = _get("/api/warehouse?symbol=P&days=30", timeout=60)
    wj = wh.json() if wh.status_code == 200 else {}
    check("GET /api/warehouse 仍正常", wh.status_code == 200 and bool(wj.get("ok"))
          and len(wj.get("history") or []) > 0,
          f"{wh.status_code} history={len(wj.get('history') or [])}")

    rc = _SESSION.post(OPT + "/api/admin/reload-cache", timeout=30)
    rcj = rc.json() if rc.status_code == 200 else {}
    check("POST /api/admin/reload-cache 200 + 版本递增",
          rc.status_code == 200 and bool(rcj.get("ok")) and int((rcj.get("tsCache") or {}).get("version") or 0) >= 2,
          f"{rc.status_code} version={(rcj.get('tsCache') or {}).get('version')}")

    d = _get("/data/ts/meta.json", timeout=30)
    check("/data 不再被强制 no-cache",
          "no-cache" not in (d.headers.get("Cache-Control") or ""),
          f"cc={d.headers.get('Cache-Control')}")
    js = _get("/js/ts-core.js", timeout=30)
    check("/js 仍强制 no-cache",
          "no-cache" in (js.headers.get("Cache-Control") or ""),
          f"cc={js.headers.get('Cache-Control')}")


def main(argv: Optional[List[str]] = None) -> int:
    if sys.platform == "win32":
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    parser = argparse.ArgumentParser(description="Phase 1 自动化验收")
    parser.add_argument("--json-out", default="")
    args = parser.parse_args(argv)

    started = datetime.now()
    print("=" * 78)
    print("  Phase 1 验收：SSOT 收敛 + 派生资产 + API")
    print(f"  {started.strftime('%Y-%m-%d %H:%M:%S')} · {BASE_DIR}")
    print("=" * 78)
    verify_calendar()
    verify_sqlite()
    verify_derived()
    verify_api()

    ok = sum(1 for r in RESULTS if r["ok"])
    fail = len(RESULTS) - ok
    print("\n" + "=" * 78)
    print(f"  汇总：PASS {ok} · FAIL {fail} · 耗时 {(datetime.now()-started).total_seconds():.1f}s")
    print("=" * 78)
    payload = {
        "ok": fail == 0,
        "generatedAt": started.strftime("%Y-%m-%d %H:%M:%S"),
        "pass": ok,
        "fail": fail,
        "checks": RESULTS,
    }
    if args.json_out:
        out = Path(args.json_out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[验收] 结果写入 {out}")
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
