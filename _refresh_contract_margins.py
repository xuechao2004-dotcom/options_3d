"""刷新各合约当前交易所保证金率，生成 contract_margin_rates.json。

数据源：openctp 期货交易费用参照表（AKShare futures_fees_info）。
仅保留 options_3d 覆盖的 63 个品种；合约代码统一为 4 位年月（CZCE 3 位自动换算）。
"""
import json
import os
import re
from datetime import date

import akshare as ak
import pandas as pd

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
OUT_PATH = os.path.join(BASE_DIR, "contract_margin_rates.json")
MARGIN_RATES_PATH = os.path.join(BASE_DIR, "margin_rates.json")


def canonical_code(code: str):
    """把交易所合约代码统一为 品种+YYMM（4 位年份）。

    CZCE 使用 3 位 YMM（如 TA701），按当前日期换算到最近的合理年份；
    SHFE/INE/DCE/GFEX 已是 4 位 YYMM，直接保留。
    """
    m = re.match(r"([A-Za-z]+)(\d+)$", str(code).strip())
    if not m:
        return None
    sym = m.group(1).upper()
    digits = m.group(2)
    if len(digits) == 4:
        return f"{sym}{digits}"
    if len(digits) == 3:
        y_digit = int(digits[0])
        mm = int(digits[1:])
        if not (1 <= mm <= 12):
            return None
        today = date.today()
        best = None
        best_diff = None
        for y in range(today.year - 1, today.year + 4):
            if y % 10 != y_digit:
                continue
            diff = (y - today.year) * 12 + (mm - today.month)
            if -3 <= diff <= 24 and (best_diff is None or abs(diff) < abs(best_diff)):
                best = f"{sym}{y % 100:02d}{mm:02d}"
                best_diff = diff
        return best
    return None


def main():
    with open(MARGIN_RATES_PATH, "r", encoding="utf-8") as f:
        symbols = {str(s).upper() for s in json.load(f).get("rates", {})}

    df = ak.futures_fees_info()
    df["品种代码"] = df["品种代码"].astype(str).str.upper()
    df["合约代码"] = df["合约代码"].astype(str)
    df["做多保证金率"] = pd.to_numeric(df["做多保证金率"], errors="coerce")
    df["持仓量"] = pd.to_numeric(df["持仓量"], errors="coerce")

    df = df[df["品种代码"].isin(symbols)].copy()
    df = df[df["做多保证金率"].between(0.01, 0.50)]

    rows = []
    for _, r in df.iterrows():
        code = canonical_code(r["合约代码"])
        if not code:
            continue
        rows.append({
            "code": code,
            "sym": str(r["品种代码"]).upper(),
            "rate": float(r["做多保证金率"]),
            "oi": float(r["持仓量"]) if pd.notna(r["持仓量"]) else 0.0,
            "rawCode": str(r["合约代码"]),
            "updatedAt": str(r.get("更新时间", "")),
        })

    rates = {}
    conflicts = []
    for r in rows:
        code = r["code"]
        if code in rates and abs(rates[code]["rate"] - r["rate"]) > 1e-9:
            conflicts.append((code, rates[code]["rate"], r["rate"]))
            # 同一标准化合约出现不同费率时，保留持仓更大的那条
            if r["oi"] <= rates[code]["oi"]:
                continue
        if code not in rates or r["oi"] >= rates[code]["oi"]:
            rates[code] = {"rate": r["rate"], "oi": r["oi"]}

    product_rates = {}
    for sym in sorted(symbols):
        sub = [r for r in rows if r["sym"] == sym]
        if not sub:
            product_rates[sym] = None
            continue
        by_code = {}
        for r in sub:
            if r["code"] not in by_code or r["oi"] >= by_code[r["code"]]["oi"]:
                by_code[r["code"]] = r
        vals = list(by_code.values())
        main = max(vals, key=lambda x: x["oi"])
        oi_sum = sum(v["oi"] for v in vals)
        weighted = sum(v["oi"] * v["rate"] for v in vals) / oi_sum if oi_sum > 0 else main["rate"]
        product_rates[sym] = {
            "min": round(min(v["rate"] for v in vals), 6),
            "max": round(max(v["rate"] for v in vals), 6),
            "main": round(main["rate"], 6),
            "weighted": round(weighted, 6),
            "mainContract": main["code"],
        }

    as_of = ""
    if "更新时间" in df.columns and not df.empty:
        as_of = str(df["更新时间"].dropna().max())

    payload = {
        "schemaVersion": 1,
        "basis": "exchange_current_general_margin",
        "asOf": as_of,
        "source": "openctp.cn 期货交易费用参照表（AKShare futures_fees_info）",
        "description": (
            "交易所当前执行的一般持仓交易保证金比例，逐合约整理；"
            "仅覆盖 options_3d 的 63 个品种，CZCE 3 位合约代码已统一换算为 4 位 YYMM。"
        ),
        "rates": {k: round(v["rate"], 6) for k, v in sorted(rates.items())},
        "productRates": product_rates,
    }

    tmp_path = OUT_PATH + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, OUT_PATH)

    missing = [s for s, v in product_rates.items() if v is None]
    print(f"[合约保证金] 写入 {OUT_PATH}")
    print(f"[合约保证金] 合约数={len(payload['rates'])} 品种数={len(symbols)} 缺失品种={missing}")
    print(f"[合约保证金] 数据时间={as_of} 代码冲突={len(conflicts)}")
    if conflicts:
        for c in conflicts[:10]:
            print("  冲突:", c)


if __name__ == "__main__":
    main()
