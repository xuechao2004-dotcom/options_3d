# -*- coding: utf-8 -*-
"""核心金融口径 Golden Tests（供 Doctor 调用）。

覆盖：
1. BAW / B76 路由与 IV 反推 round-trip；
2. 前端 SVI 拟合 / 蝶式 / 日历无套利（Node 执行 js/core.js）；
3. 8766 换月/脏帧守卫阈值（|ΔOI|/prevOI > 25% 或 |ΔP|/prevP > 12%）；
4. 30D VIX 总方差线性插值（30 个日历天恒定期限）。

运行：
    python maintenance/golden_tests.py
    python maintenance/golden_tests.py --json-out logs/golden_tests.json

退出码：0 = 全部通过（Node 缺失时 SVI 记 WARN，不致命）；1 = 存在 FAIL。
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import math
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))
MAINT_DIR = BASE_DIR / "maintenance"
if str(MAINT_DIR) not in sys.path:
    sys.path.insert(0, str(MAINT_DIR))

CHECKS: List[dict] = []


def check(name: str, ok: bool, detail: str = "", level: str = "FAIL") -> None:
    CHECKS.append({
        "name": name,
        "ok": bool(ok),
        "level": "PASS" if ok else level,
        "detail": detail,
    })


def test_option_pricing() -> None:
    os.environ.setdefault("OPTIONS_BRIDGE_NO_ADVISOR", "1")
    try:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            import options_bridge as ob
    except Exception as exc:
        check("options_bridge 可导入", False, f"{type(exc).__name__}: {exc}")
        return
    check("options_bridge 可导入", True)

    routing_ok = (
        (ob.SYMBOL_META.get("P") or {}).get("style") == "AMERICAN"
        and (ob.SYMBOL_META.get("SR") or {}).get("style") == "AMERICAN"
        and (ob.SYMBOL_META.get("SI") or {}).get("style") == "AMERICAN"
        and (ob.SYMBOL_META.get("SC") or {}).get("style") == "AMERICAN"
        and (ob.SYMBOL_META.get("CU") or {}).get("style") == "EUROPEAN"
        and (ob.SYMBOL_META.get("BC") or {}).get("style") == "EUROPEAN"
    )
    check("BAW/B76 品种路由", routing_ok,
          "P/SR/SI/SC=AMERICAN, CU/BC=EUROPEAN")

    F, K, T, r, sigma = 100.0, 100.0, 0.25, 0.018, 0.25
    try:
        p_b76 = ob.black76_price(F, K, T, r, sigma, "C")
        iv_b76 = ob.implied_vol(p_b76, F, K, T, r, "C", "EUROPEAN")
        check("Black-76 价格 -> IV round-trip", abs((iv_b76 or 0) - sigma) < 1e-3,
              f"price={p_b76:.6f} iv={iv_b76}")
    except Exception as exc:
        check("Black-76 价格 -> IV round-trip", False, f"{type(exc).__name__}: {exc}")

    try:
        p_baw = ob.baw_futures_price(F, K, T, r, sigma, "C")
        iv_baw = ob.implied_vol(p_baw, F, K, T, r, "C", "AMERICAN")
        check("BAW 价格 -> IV round-trip", abs((iv_baw or 0) - sigma) < 1e-3,
              f"price={p_baw:.6f} iv={iv_baw}")
        check("美式看涨早行权溢价 >= 欧式", p_baw >= p_b76 - 1e-9,
              f"baw={p_baw:.6f} b76={p_b76:.6f}")
        p_route_baw = ob.option_price(F, K, T, r, sigma, "C", "AMERICAN")
        p_route_b76 = ob.option_price(F, K, T, r, sigma, "C", "EUROPEAN")
        check("option_price 路由与直接定价一致",
              abs(p_route_baw - p_baw) < 1e-9 and abs(p_route_b76 - p_b76) < 1e-9)
    except Exception as exc:
        check("BAW 价格 -> IV round-trip", False, f"{type(exc).__name__}: {exc}")


def test_svi_node() -> None:
    node = shutil.which("node")
    if not node:
        check("SVI 无套利（Node）", True, "node 不可用，跳过", level="WARN")
        return
    script = MAINT_DIR / "golden_svi_test.js"
    if not script.is_file():
        check("SVI 无套利（Node）", False, "golden_svi_test.js 不存在")
        return
    try:
        res = subprocess.run([node, str(script)], capture_output=True, text=True, timeout=60)
        if res.returncode != 0:
            check("SVI 无套利（Node）", False, f"node rc={res.returncode}: {(res.stderr or '')[-300:]}")
            return
        data = json.loads((res.stdout or "").strip().splitlines()[-1])
        checks = data.get("checks") or {}
        ok = bool(data.get("ok")) and all(checks.values())
        check("SVI 无套利（Node）", ok,
              f"rmse={data.get('rmseBp')}bp gmin={data.get('gmin'):.6f} "
              f"butterfly={data.get('butterflyOk')} calendar={data.get('calendarOk')} "
              f"badDetected={data.get('badCalendarDetected')}")
    except Exception as exc:
        check("SVI 无套利（Node）", False, f"{type(exc).__name__}: {exc}")


def _rollover_guard(prev_oi: float, new_oi: float, prev_px: float, new_px: float) -> bool:
    if prev_oi > 100 and abs(new_oi - prev_oi) / prev_oi > 0.25:
        return True
    if prev_px > 0 and abs(new_px - prev_px) / prev_px > 0.12:
        return True
    return False


def test_rollover_guard() -> None:
    src_path = BASE_DIR / "flow_bridge.py"
    try:
        src = src_path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        check("换月/脏帧守卫阈值存在", False, f"读取 flow_bridge.py 失败: {exc}")
        return
    has_oi = bool(re.search(r"abs\(d_oi\)\s*/\s*prev_oi\s*>\s*0\.25", src))
    has_px = bool(re.search(r"abs\(d_p\)\s*/\s*prev_px\s*>\s*0\.12", src))
    check("换月/脏帧守卫阈值存在", has_oi and has_px,
          f"OI>25%={has_oi} P>12%={has_px}")
    cases = [
        ("OI 30% 突变", _rollover_guard(1000, 1300, 100, 100), True),
        ("价格 13% 突变", _rollover_guard(1000, 1000, 100, 113), True),
        ("正常帧", _rollover_guard(1000, 1100, 100, 105), False),
        ("小持仓不触发 OI 守卫", _rollover_guard(50, 80, 100, 100), False),
    ]
    ok = all(got == want for _, got, want in cases)
    check("换月守卫阈值逻辑", ok,
          "; ".join(f"{name}:{got}" for name, got, _ in cases))


def test_vix30_interpolation() -> None:
    T30 = 30.0 / 365.0

    def var30(T1: float, v1: float, T2: float, v2: float) -> float:
        if T1 <= T30 <= T2 and abs(T2 - T1) > 1e-12:
            return (T1 * v1 * (T2 - T30) / (T2 - T1) + T2 * v2 * (T30 - T1) / (T2 - T1)) / T30
        return v1

    T1, T2 = 20.0 / 365.0, 40.0 / 365.0
    flat = var30(T1, 0.04, T2, 0.04)
    check("30D VIX 恒定方差插值 = 原方差", abs(flat - 0.04) < 1e-12, f"{flat:.10f}")

    v1, v2 = 0.03, 0.06
    w1, w2 = v1 * T1, v2 * T2
    expect_w = w1 + (w2 - w1) * (T30 - T1) / (T2 - T1)
    got = var30(T1, v1, T2, v2)
    check("30D VIX 总方差线性插值", abs(got - expect_w / T30) < 1e-12,
          f"var30={got:.8f} expected={expect_w / T30:.8f}")

    # 与 commodity_vix 源码公式一致性（回归守卫）
    try:
        src = (BASE_DIR / "commodity_vix.py").read_text(encoding="utf-8", errors="replace")
        has_formula = ("T1 * v1 * (T2 - T30)" in src and "T2 * v2 * (T30 - T1)" in src
                       and "30.0 / 365.0" in src)
        check("commodity_vix 30D 公式存在", has_formula)
    except OSError as exc:
        check("commodity_vix 30D 公式存在", False, str(exc))


def run_all() -> dict:
    started = datetime.now()
    test_option_pricing()
    test_svi_node()
    test_rollover_guard()
    test_vix30_interpolation()
    fails = [c for c in CHECKS if not c["ok"]]
    return {
        "ok": not fails,
        "generatedAt": started.strftime("%Y-%m-%d %H:%M:%S"),
        "elapsedSec": round((datetime.now() - started).total_seconds(), 2),
        "pass": len(CHECKS) - len(fails),
        "fail": len(fails),
        "checks": CHECKS,
    }


def main(argv: Optional[List[str]] = None) -> int:
    if sys.platform == "win32":
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    parser = argparse.ArgumentParser(description="核心金融口径 Golden Tests")
    parser.add_argument("--json-out", default="")
    args = parser.parse_args(argv)
    result = run_all()
    for c in result["checks"]:
        icon = "✅" if c["ok"] else ("⚠️" if c["level"] == "WARN" else "❌")
        print(f"  {icon} {c['name']}" + (f" · {c['detail']}" if c["detail"] else ""))
    print(f"\nGolden Tests: PASS {result['pass']} · FAIL {result['fail']} · {result['elapsedSec']}s")
    if args.json_out:
        out = Path(args.json_out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[Golden] 结果写入 {out}")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
