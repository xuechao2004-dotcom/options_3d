# -*- coding: utf-8 -*-
"""Phase 2 自动化验收：五所同步 / 门禁 / 三轮调度 / EOD 对账 / 告警 / 备份。

运行：
    python maintenance/verify_phase2.py --json-out logs/phase2_verify.json

退出码：0 = 全部通过；1 = 存在失败项。
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))
MAINT_DIR = BASE_DIR / "maintenance"
if str(MAINT_DIR) not in sys.path:
    sys.path.insert(0, str(MAINT_DIR))

import requests  # noqa: E402

from core_common import eod_flow  # noqa: E402
from core_common import exchange_store as store  # noqa: E402
from core_common import ops_alert  # noqa: E402

OPT = "http://127.0.0.1:8765"
SESSION = requests.Session()
SESSION.trust_env = False
RESULTS: List[dict] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append({"name": name, "ok": bool(ok), "detail": detail})
    print(f"  [{'✅' if ok else '❌'}] {name}" + (f" · {detail}" if detail else ""))


# ---------------------------------------------------------------------------
# 1. 就绪度门禁（内存 SQLite，不污染生产库）
# ---------------------------------------------------------------------------

def _gate_rows(n: int, settle_ok: int, anomaly: int) -> List[dict]:
    rows = []
    for i in range(n):
        rows.append({
            "exchange": "DCE", "symbol": "P", "contract": f"P27{i:02d}",
            "trade_date": "2026-12-08", "exp": f"27{i:02d}",
            "price": 8000.0, "settle": 8000.0 if i < settle_ok else None,
            "prev_settle": 7900.0, "oi": 1000 + i, "volume": 100 if i >= anomaly else 50,
            "data_source": "unit_test", "dte": 30, "dte_source": "unit_test",
        })
    # 让前 anomaly 个合约 OI==Volume
    for i in range(anomaly):
        rows[i]["volume"] = rows[i]["oi"]
    return rows


def verify_gate() -> None:
    print("\n[1] 就绪度门禁（4 项）")
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    try:
        store.ensure_schema(conn)
        for i in range(20):
            d = (date(2026, 11, 1) + timedelta(days=i)).isoformat()
            conn.execute(
                "INSERT OR REPLACE INTO exchange_sync_status"
                "(exchange, trade_date, status, contract_count, updated_at) VALUES(?,?,?,?,?)",
                ("DCE", d, "completed", 100, datetime.now().isoformat()),
            )
        conn.commit()

        ok, detail = store.evaluate_readiness(conn, "DCE", "2026-12-08", _gate_rows(100, 100, 4))
        check("正常数据通过门禁", ok, json.dumps(detail, ensure_ascii=False))

        ok, detail = store.evaluate_readiness(conn, "DCE", "2026-12-08", _gate_rows(100, 90, 0))
        check("结算价非空率 <98% 被拒绝", not ok and any("settle_ratio" in r for r in detail["reasons"]),
              "; ".join(detail["reasons"]))

        ok, detail = store.evaluate_readiness(conn, "DCE", "2026-12-08", _gate_rows(70, 70, 0))
        check("合约数 <80% 中位数被拒绝", not ok and any("contract_count" in r for r in detail["reasons"]),
              "; ".join(detail["reasons"]))

        ok, detail = store.evaluate_readiness(conn, "DCE", "2026-12-08", _gate_rows(100, 100, 6))
        check("OI==Volume >=5% 被拒绝", not ok and any("oi_eq_volume" in r for r in detail["reasons"]),
              "; ".join(detail["reasons"]))

        ok, detail = store.evaluate_readiness(conn, "DCE", "2026-12-08", _gate_rows(100, 100, 0),
                                              schema_ok=False, schema_error="missing columns")
        check("SchemaDrift 被拒绝", not ok and any("schema_drift" in r for r in detail["reasons"]),
              "; ".join(detail["reasons"]))
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 2. 解析器 / CZCE 3 位码
# ---------------------------------------------------------------------------

def verify_parsers() -> None:
    print("\n[2] 五所解析器与 SchemaDrift")
    import sync_exchange_history as sx

    for label, fn in (
        ("SHFE", lambda: sx.parse_shfe_ine({}, "SHFE", "2026-12-07")),
        ("GFEX", lambda: sx.parse_gfex({}, "2026-12-07")),
        ("CZCE", lambda: sx.parse_czce("not a czce file", "2026-12-07")),
    ):
        try:
            fn()
            check(f"{label} 空载荷抛 SchemaDriftError", False, "未抛异常")
        except sx.SchemaDriftError as exc:
            check(f"{label} 空载荷抛 SchemaDriftError", True, str(exc)[:80])
        except Exception as exc:
            check(f"{label} 空载荷抛 SchemaDriftError", False, f"{type(exc).__name__}: {exc}")

    text = (
        "                    郑州商品交易所期货每日行情表(2026-12-04)\n"
        "合约代码|昨结算|今开盘|最高价|最低价|今收盘|今结算|涨跌1|涨跌2|成交量(手)|持仓量|增减量|成交额(万元)|交割结算价\n"
        "AP612 |7283.00|6702.00|7050.00|6702.00|7050.00|6818.00|-233.00|-465.00|100|200|5|1000.00|7000.00\n"
        "SR605 |6000.00|6000.00|6000.00|6000.00|6000.00|6000.00|0|0|10|20|1|100.00|6000.00\n"
    )
    rows = sx.parse_czce(text, "2026-12-04")
    ap = [r for r in rows if r["symbol"] == "AP"]
    check("CZCE AP612 -> AP2612（trade_date 动态）",
          bool(ap) and ap[0]["exp"] == "2612" and ap[0]["contract"] == "AP2612",
          str(ap[0]["contract"]) if ap else "empty")

    payload = {
        "o_curinstrument": [{
            "PRODUCTID": "cu_f", "PRODUCTGROUPID": "cu", "DELIVERYMONTH": "2701",
            "CLOSEPRICE": 100, "SETTLEMENTPRICE": 101, "PRESETTLEMENTPRICE": 99,
            "OPENINTEREST": 1000, "VOLUME": 200, "OPENINTERESTCHG": 5,
        }]
    }
    rows = sx.parse_shfe_ine(payload, "SHFE", "2026-12-07")
    check("SHFE cu_f -> CU2701", bool(rows) and rows[0]["contract"] == "CU2701",
          rows[0]["contract"] if rows else "empty")


# ---------------------------------------------------------------------------
# 3. 三轮调度（monkeypatch，不联网）
# ---------------------------------------------------------------------------

def verify_scheduler() -> None:
    print("\n[3] 16:35 / 18:15 / 20:30 三轮幂等调度")
    os.environ.setdefault("OPTIONS_BRIDGE_NO_ADVISOR", "1")
    import contextlib
    import io
    with contextlib.redirect_stdout(io.StringIO()):
        import options_bridge as ob

    day = "20261207"
    for rnd in ("r1", "r2", "r3"):
        try:
            os.remove(ob._sync_round_marker(day, rnd))
        except OSError:
            pass
    try:
        os.remove(ob._sync_final_marker(day))
    except OSError:
        pass

    calls: List[tuple] = []
    final_calls: List[str] = []
    ob._run_exchange_sync_round = lambda d, r: calls.append((d, r)) or 0
    ob._sync_pending_exchanges = lambda iso: {}
    ob._run_reconcile_eod = lambda iso: final_calls.append("reconcile")
    ob._run_backup_assets = lambda iso: final_calls.append("backup")
    ob._run_doctor_job = lambda trigger="manual", reserved=False: final_calls.append("doctor") or True

    ob._ensure_sync_rounds(day, datetime(2026, 12, 7, 16, 0))
    check("16:00 不触发", calls == [], str(calls))
    ob._ensure_sync_rounds(day, datetime(2026, 12, 7, 16, 35))
    check("16:35 触发 r1", calls == [(day, "r1")], str(calls))
    ob._ensure_sync_rounds(day, datetime(2026, 12, 7, 18, 15))
    check("18:15 触发 r2", calls == [(day, "r1"), (day, "r2")], str(calls))
    ob._ensure_sync_rounds(day, datetime(2026, 12, 7, 20, 30))
    check("20:30 触发 r3 + 收尾", calls == [(day, "r1"), (day, "r2"), (day, "r3")]
          and final_calls == ["reconcile", "backup", "doctor"], f"calls={calls} final={final_calls}")
    ob._ensure_sync_rounds(day, datetime(2026, 12, 7, 20, 45))
    check("重复调用幂等（不重复同步/收尾）", len(calls) == 3 and len(final_calls) == 3,
          f"calls={calls} final={final_calls}")

    for rnd in ("r1", "r2", "r3"):
        try:
            os.remove(ob._sync_round_marker(day, rnd))
        except OSError:
            pass
    try:
        os.remove(ob._sync_final_marker(day))
    except OSError:
        pass


# ---------------------------------------------------------------------------
# 4. EOD 资金流 / 对账 / 备份
# ---------------------------------------------------------------------------

def verify_eod_and_backup() -> None:
    print("\n[4] 官方 EOD 资金流 / 对账 / 冷备份")
    flow = eod_flow.compute_eod_flow("2026-12-07")
    check("官方 EOD 资金流可计算", bool(flow.get("ok")) and flow.get("stats", {}).get("products") == 63,
          f"marketNet={flow.get('market', {}).get('netFlowYi1x')}亿元 "
          f"contracts={flow.get('stats', {}).get('contracts')}")

    rec_json = BASE_DIR / "logs" / "phase2_reconcile_test.json"
    try:
        res = subprocess.run(
            [sys.executable, str(MAINT_DIR / "reconcile_flow_eod.py"),
             "--date", "2026-12-07", "--json-out", str(rec_json)],
            cwd=str(BASE_DIR), capture_output=True, text=True, timeout=120,
        )
        data = json.loads(rec_json.read_text(encoding="utf-8")) if rec_json.is_file() else {}
        check("盘后对账产出 Top 偏差", res.returncode == 0 and data.get("ok")
              and len(data.get("topDeviations") or []) == 5
              and len(data.get("topSymbolDeviations") or []) == 5,
              f"rc={res.returncode} sectors={len(data.get('sectors') or [])} "
              f"symbols={len(data.get('symbols') or [])}")
    except Exception as exc:
        check("盘后对账产出 Top 偏差", False, f"{type(exc).__name__}: {exc}")

    try:
        res = subprocess.run(
            [sys.executable, str(MAINT_DIR / "backup_assets.py"), "--date", "2026-12-08"],
            cwd=str(BASE_DIR), capture_output=True, text=True, timeout=300,
        )
        manifest_path = BASE_DIR / "backups" / "20261208" / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.is_file() else {}
        check("冷备份 manifest.ok", res.returncode == 0 and manifest.get("ok") is True
              and len(manifest.get("archives") or []) >= 3,
              f"archives={len(manifest.get('archives') or [])} errors={manifest.get('errors')}")
    except Exception as exc:
        check("冷备份 manifest.ok", False, f"{type(exc).__name__}: {exc}")


# ---------------------------------------------------------------------------
# 5. 告警冷却去重（不发真实请求）
# ---------------------------------------------------------------------------

def verify_alert() -> None:
    print("\n[5] 飞书告警通道（mock HTTP）")
    import requests as _requests

    class _FakeResp:
        status_code = 200

        def json(self):
            return {"code": 0, "msg": "ok"}

    original = _requests.Session.post
    try:
        _requests.Session.post = lambda self, *a, **k: _FakeResp()
        first = ops_alert.send_ops_alert("unit_test", "Phase2 验收", "mock 发送，不产生真实消息", force=True)
        second = ops_alert.send_ops_alert("unit_test", "Phase2 验收", "mock 发送，不产生真实消息", force=False)
        check("告警 mock 发送成功", bool(first.get("ok")), json.dumps(first, ensure_ascii=False))
        check("2 小时冷却去重生效", bool(second.get("skipped")) and second.get("error") == "cooldown",
              json.dumps(second, ensure_ascii=False))
    finally:
        _requests.Session.post = original


# ---------------------------------------------------------------------------
# 6. 8765 新接口
# ---------------------------------------------------------------------------

def verify_api() -> None:
    print("\n[6] 8765 /api/system/health 与 /api/flow/eod")
    try:
        r = SESSION.get(OPT + "/api/system/health", timeout=20)
        j = r.json() if r.status_code == 200 else {}
        ex_ok = all((v or {}).get("ok") for k, v in (j.get("exchanges") or {}).items())
        check("system/health 200 + 三服务 + 五所 ok",
              r.status_code == 200 and j.get("ok") is True and ex_ok
              and len(j.get("exchanges") or {}) == 5,
              f"status={r.status_code} degraded={j.get('degradedServices')} eodOk={j.get('eodOk')}")
    except Exception as exc:
        check("system/health 200 + 三服务 + 五所 ok", False, f"{type(exc).__name__}: {exc}")

    try:
        r = SESSION.get(OPT + "/api/flow/eod?date=2026-12-07", timeout=30)
        j = r.json() if r.status_code == 200 else {}
        check("/api/flow/eod 200 + 63 品种",
              r.status_code == 200 and j.get("ok") is True and j.get("stats", {}).get("products") == 63,
              f"status={r.status_code} marketNet={j.get('market', {}).get('netFlowYi1x')}")
    except Exception as exc:
        check("/api/flow/eod 200 + 63 品种", False, f"{type(exc).__name__}: {exc}")


def main(argv: Optional[List[str]] = None) -> int:
    if sys.platform == "win32":
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    parser = argparse.ArgumentParser(description="Phase 2 自动化验收")
    parser.add_argument("--json-out", default="")
    args = parser.parse_args(argv)

    started = datetime.now()
    print("=" * 78)
    print("  Phase 2 验收：五所同步 / 门禁 / 调度 / 对账 / 告警 / 备份")
    print(f"  {started.strftime('%Y-%m-%d %H:%M:%S')}")
    print("=" * 78)
    verify_gate()
    verify_parsers()
    verify_scheduler()
    verify_eod_and_backup()
    verify_alert()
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
