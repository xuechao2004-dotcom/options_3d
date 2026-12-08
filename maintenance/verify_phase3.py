# -*- coding: utf-8 -*-
"""Phase 3 自动化验收：投顾 Data Quality Gate + 顶栏三通道健康灯。

运行：
    python maintenance/verify_phase3.py --json-out logs/phase3_verify.json
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

import requests  # noqa: E402

OPT = "http://127.0.0.1:8765"
SESSION = requests.Session()
SESSION.trust_env = False
RESULTS: List[dict] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append({"name": name, "ok": bool(ok), "detail": detail})
    print(f"  [{'✅' if ok else '❌'}] {name}" + (f" · {detail}" if detail else ""))


def _item(symbol: str, low: bool) -> dict:
    return {
        "symbol": symbol,
        "name": symbol,
        "sector": "能源化工",
        "exchange": "DCE",
        "score": 88.0,
        "qualified": True,
        "strategy": "vrp_sell",
        "strategyLabel": "高VRP收租",
        "strategyShort": "收租",
        "direction": "卖出宽跨式",
        "reasons": ["unit_test"],
        "rules": {"vrp_sell": 88.0},
        "dataAsOf": {"surface": "2026-12-08", "warehouse": "2026-12-07", "term": "2026-12-07"},
        "quality": {
            "ivRankDays": 5 if low else 60,
            "eodSynced": True,
            "eodDate": "2026-12-07",
            "surfaceRmseBp": 400.0 if low else 80.0,
            "lowConfidence": low,
            "label": "低置信" if low else "正常",
            "reasons": ["unit_low"] if low else [],
        },
    }


def _scan(items: List[dict]) -> dict:
    return {
        "ok": True,
        "generatedAt": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "elapsedMs": 1,
        "cached": False,
        "macro": {},
        "sentiment": {},
        "vix": {},
        "flowMeta": {},
        "dataFreshness": {},
        "stats": {"scanned": len(items), "qualified": sum(1 for x in items if x["qualified"])},
        "opportunities": items,
    }


def verify_push_filter() -> None:
    print("\n[1] 投顾质量门禁与飞书推送过滤")
    os.environ.pop("OPTIONS_BRIDGE_NO_ADVISOR", None)
    try:
        import options_bridge as ob
    except Exception as exc:
        check("advisor 引擎可导入", False, f"{type(exc).__name__}: {exc}")
        return
    eng = getattr(ob, "advisor_engine", None)
    check("advisor 引擎已初始化", eng is not None)
    if eng is None:
        return

    calls: List[dict] = []
    original_post = eng._feishu_post
    eng._feishu_post = lambda webhook, secret, card: (
        calls.append({"webhook": webhook, "card": card}) or
        {"ok": True, "httpStatus": 200, "code": 0, "message": "mock"}
    )
    try:
        # 1) 一个低置信 + 一个正常 -> 只推送正常的
        eng._scan_cache = (time.time(), _scan([_item("P", True), _item("MA", False)]))
        calls.clear()
        res = eng.push_to_feishu({"force": False})
        check("低置信被拦截、正常项可推送",
              bool(res.get("ok")) and res.get("pushedCount") == 1
              and res.get("blockedLowConfidence") == 1 and len(calls) == 1,
              f"ok={res.get('ok')} pushed={res.get('pushedCount')} "
              f"blocked={res.get('blockedLowConfidence')} posts={len(calls)}")

        # 2) 全部低置信 -> 不推送
        eng._scan_cache = (time.time(), _scan([_item("P", True)]))
        calls.clear()
        res = eng.push_to_feishu({"force": False})
        check("全部低置信 -> 阻止高优提醒",
              res.get("ok") is False and res.get("error") == "no_high_confidence_opportunity"
              and len(calls) == 0,
              f"error={res.get('error')} posts={len(calls)}")

        # 3) 指定低置信品种 -> 拒绝
        eng._scan_cache = (time.time(), _scan([_item("P", True)]))
        calls.clear()
        res = eng.push_to_feishu({"symbols": ["P"], "force": False})
        check("指定低置信品种 -> 拒绝推送",
              res.get("ok") is False and res.get("error") == "selected_symbols_low_confidence"
              and len(calls) == 0,
              f"error={res.get('error')} posts={len(calls)}")
    finally:
        eng._feishu_post = original_post


def verify_scan_api() -> None:
    print("\n[2] /api/advisor/scan 质量元信息")
    try:
        r = SESSION.get(OPT + "/api/advisor/scan?force=true", timeout=300)
        j = r.json() if r.status_code == 200 else {}
        items = j.get("opportunities") or []
        has_quality = bool(items) and all(
            isinstance(o.get("quality"), dict)
            and "ivRankDays" in o["quality"]
            and "eodSynced" in o["quality"]
            and "surfaceRmseBp" in o["quality"]
            and "lowConfidence" in o["quality"]
            for o in items
        )
        check("扫描结果每项含质量元信息",
              r.status_code == 200 and j.get("ok") and has_quality,
              f"status={r.status_code} scanned={j.get('stats', {}).get('scanned')} "
              f"low={j.get('stats', {}).get('quality', {}).get('lowConfidence')}")
        check("质量统计块完整",
              isinstance(j.get("stats", {}).get("quality"), dict)
              and "lowConfidence" in j["stats"]["quality"]
              and "rmseLimitBp" in j["stats"]["quality"],
              json.dumps(j.get("stats", {}).get("quality") or {}, ensure_ascii=False))
    except Exception as exc:
        check("扫描结果每项含质量元信息", False, f"{type(exc).__name__}: {exc}")


def verify_health_api() -> None:
    print("\n[3] /api/system/health 与前端健康灯")
    try:
        r = SESSION.get(OPT + "/api/system/health", timeout=20)
        j = r.json() if r.status_code == 200 else {}
        check("system/health 聚合 3 服务 + 5 所",
              r.status_code == 200 and len(j.get("services") or {}) == 3
              and len(j.get("exchanges") or {}) == 5 and bool(j.get("eodOk")),
              f"degraded={j.get('degradedServices')} eodOk={j.get('eodOk')} "
              f"expected={j.get('expectedEodDate')}")
    except Exception as exc:
        check("system/health 聚合 3 服务 + 5 所", False, f"{type(exc).__name__}: {exc}")

    html = (BASE_DIR / "index.html").read_text(encoding="utf-8", errors="replace")
    appjs = (BASE_DIR / "js" / "app.js").read_text(encoding="utf-8", errors="replace")
    advjs = (BASE_DIR / "js" / "module-advisor.js").read_text(encoding="utf-8", errors="replace")
    check("前端顶栏健康灯 DOM 存在",
          'id="sysHealthBadge"' in html and 'id="sysHealthDot"' in html and 'id="sysHealthText"' in html)
    check("前端健康灯轮询逻辑存在",
          "/api/system/health" in appjs and "setInterval(poll, 60000)" in appjs)
    check("投顾卡片低置信徽章存在",
          "quality.lowConfidence" in advjs and "IV样本" in advjs and "RMSE" in advjs)


def main(argv: Optional[List[str]] = None) -> int:
    if sys.platform == "win32":
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    parser = argparse.ArgumentParser(description="Phase 3 自动化验收")
    parser.add_argument("--json-out", default="")
    args = parser.parse_args(argv)

    started = datetime.now()
    print("=" * 78)
    print("  Phase 3 验收：投顾质量门禁 + 三通道健康灯")
    print(f"  {started.strftime('%Y-%m-%d %H:%M:%S')}")
    print("=" * 78)
    verify_push_filter()
    verify_scan_api()
    verify_health_api()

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
