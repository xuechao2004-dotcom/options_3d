"""
从 data/ts/wr/*.jsonl + AKShare 期货价 重建 data/ts/wr.js
========================================
wr.js 当前 d[] 停在 2026-11-23，而 receipt.jsonl 已到 2026-12-02 —— 
差距因为 wr.js 是预生成静态文件，没人定期重建！
本脚本：读取所有 jsonl → 按品种构建 d/w/c/dv/ef 序列 → AKShare 拉 px → 写 wr.js

用法: python _build_wr_js.py
"""
import sys, os, json, time, argparse
from datetime import datetime, timedelta
from collections import defaultdict

BASE = os.path.dirname(os.path.abspath(__file__))
WR_DIR = os.path.join(BASE, "data", "ts", "wr")
WR_JS = os.path.join(BASE, "data", "ts", "wr.js")
HIST_DIR = os.path.join(BASE, "data", "ts", "history")

# 合约乘数（bridge.py 原始映射 + 补全）
K_MAP = {
    # SHFE 上期所
    "CU": 0.2, "AL": 0.2, "ZN": 0.2, "PB": 0.2, "SN": 1.0, "NI": 1.0,
    "AU": 1.0, "AG": 0.066667, "RB": 0.1, "HC": 0.1, "SS": 0.2, "BU": 0.1,
    "RU": 0.1, "NR": 0.1, "SC": 0.001, "FU": 0.1, "LU": 0.1, "BC": 0.2,
    "AO": 0.05, "OP": 0.05, "EC": 1.0, "AD": 0.1, "SP": 0.1, "WR": 0.1,
    "BR": 0.2,
    # DCE 大商所
    "I": 0.0005, "J": 0.001, "JM": 0.001, "M": 0.1, "Y": 0.1, "P": 0.1,
    "C": 0.1, "CS": 0.1, "A": 1.0, "B": 1.0, "JD": 1.0, "LH": 0.5,
    "L": 1.0, "V": 1.0, "PP": 1.0, "EG": 1.0, "EB": 0.5, "PG": 0.5,
    "PG": 0.5, "FG": None,
    # CZCE 郑商所
    "CF": 0.05, "SR": 0.1, "TA": 0.1, "MA": 0.1, "OI": 0.1, "CY": 0.1,
    "AP": 0.1, "CJ": 0.1, "SA": 0.1, "PF": 0.1, "PK": 0.1, "PM": 0.1,
    "RI": None, "RS": None, "RM": 0.1, "SF": None, "SH": 0.1, "SM": None,
    "SR": 0.1, "UR": 0.1, "WH": None, "ZC": None, "ZT": None, "ZR": None,
    "ZN": 0.2, "PL": None, "PX": None, "PR": None, "CY": None,
    # GFEX 广期所
    "LC": 1.0, "SI": 1.0, "PS": None, "PD": None, "PT": None,
}

SINA_MAP = {
    "P":"P0","M":"M0","Y":"Y0","C":"C0","CS":"CS0","A":"A0","B":"B0",
    "I":"I0","J":"J0","JM":"J0","EG":"EG0","EB":"EB0","PG":"PG0",
    "CU":"CU0","AL":"AL0","ZN":"ZN0","AU":"AU0","AG":"AG0","RB":"RB0",
    "HC":"HC0","BU":"BU0","RU":"RU0","SC":"SC0","FU":"FU0","LU":"LU0",
    "CF":"CF0","SR":"SR0","OI":"OI0","TA":"TA0","MA":"MA0","FG":"FG0",
    "IF":"IF0","IH":"IH0","IC":"IC0","IM":"IM0",
    "AO":"AO0","AP":"AP0","AD":"AD0","BC":"BC0","BR":"BR0","BZ":"BZ0",
    "CJ":"CJ0","CY":"CY0","JD":"JD0","LC":"LC0","LG":"LG0","LH":"LH0",
    "L":"L0","NI":"NI0","NR":"NR0","PB":"PB0","PD":"PD0","PF":"PF0",
    "PK":"PK0","PL":"PL0","PP":"PP0","PR":"PR0","PS":"PS0","PT":"PT0",
    "PX":"PX0","RM":"RM0","SA":"SA0","SF":"SF0","SH":"SH0","SI":"SI0",
    "SM":"SM0","SN":"SN0","SP":"SP0","SS":"SS0","UR":"UR0","V":"V0",
    "ZN":"ZN0",
}

# 交易所简写（前端显示用）
EX_SHORT = {"SHFE":"上","DCE":"大","CZCE":"郑","GFEX":"广","CFFEX":"金","INE":"能"}

def load_jsonl(path):
    rows = []
    if not os.path.exists(path): return rows
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                try: rows.append(json.loads(line))
                except: pass
    return rows

def fetch_px(sym, start_ymd, end_ymd):
    """AKShare 拉主力合约历史 → {date: close}"""
    sina = SINA_MAP.get(sym)
    if not sina: return {}
    try:
        import akshare as ak
        df = ak.futures_main_sina(symbol=sina, start_date=start_ymd, end_date=end_ymd)
        if df is None or len(df) == 0: return {}
        d_col, c_col = None, None
        for c in df.columns:
            cl = c.lower()
            if d_col is None and ("date" in cl or "日期" in c): d_col = c
            if c_col is None and ("close" in cl or "收盘" in c): c_col = c
        if d_col is None or c_col is None: return {}
        out = {}
        for _, row in df.iterrows():
            d = str(row[d_col])[:10].replace("/", "-")
            try: out[d] = float(row[c_col])
            except: continue
        return out
    except Exception as e:
        print(f"    AKShare {sym} 失败: {e}")
        return {}

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--skip-px", action="store_true", help="跳过 AKShare px 拉取（用历史文件补）")
    args = ap.parse_args()

    print(f"=== 重建 wr.js ===\nWR_DIR = {WR_DIR}")

    # 1. 读所有 jsonl
    manifest = json.load(open(os.path.join(WR_DIR, "manifest.json"), "r", encoding="utf-8"))
    receipts = load_jsonl(os.path.join(WR_DIR, "receipt.jsonl"))
    deliveries = load_jsonl(os.path.join(WR_DIR, "delivery.jsonl"))
    efps = load_jsonl(os.path.join(WR_DIR, "efp.jsonl"))

    print(f"receipt: {len(receipts)} 条  last={manifest['range']['receipt_last']}")
    print(f"delivery: {len(deliveries)} 条")
    print(f"efp: {len(efps)} 条")

    # 2. 按品种分组 receipt: {sym: [{d, q, ch, reg, ...}, ...]}
    rec_by = defaultdict(list)
    for r in receipts:
        sym = r.get("c", "?").upper()
        rec_by[sym].append(r)
    for sym in rec_by:
        rec_by[sym].sort(key=lambda x: x.get("d", ""))

    # 3. delivery 分组
    dl_daily = defaultdict(list)
    dl_monthly = defaultdict(list)
    for r in deliveries:
        sym = r.get("c", "?").upper()
        if "m" in r and "d" not in r:
            dl_monthly[sym].append(r)
        else:
            dl_daily[sym].append(r)
    for sym in dl_daily:
        dl_daily[sym].sort(key=lambda x: x.get("d", ""))

    # 4. efp 分组
    efp_by = defaultdict(list)
    for r in efps:
        sym = r.get("c", "?").upper()
        efp_by[sym].append(r)
    for sym in efp_by:
        efp_by[sym].sort(key=lambda x: x.get("d", ""))

    # 5. 构建品种数据
    P = {}
    all_syms = sorted(set(list(rec_by.keys()) + list(dl_daily.keys()) + list(efp_by.keys())))

    for sym in all_syms:
        recs = rec_by.get(sym, [])
        ex = (recs[0].get("ex") if recs else "?")

        # 日期序列（用 receipt 的 d 做基准，因为最全）
        dates = [r["d"] for r in recs] if recs else []
        if not dates: continue  # 没有 receipt 就跳过

        # w = receipt q (当日仓单量)，c = receipt ch (当日增减)
        w_arr = [r.get("q", 0) for r in recs]
        c_arr = [r.get("ch", 0) for r in recs]

        # dv (delivery) —— tuple 数组 [[date, contract, qty, amount], ...]
        # ef (efp) —— tuple 数组 [[date, contract, qty], ...]
        # 前端 renderDlvAll / windowFill 期望这种格式！
        dv_arr = [[r.get("d",""), r.get("con",""), r.get("q",0), r.get("a",0)] for r in dl_daily.get(sym, [])]
        ef_arr = [[r.get("d",""), r.get("con",""), r.get("q",0)] for r in efp_by.get(sym, [])]

        # k 系数
        k = K_MAP.get(sym, None) or 0.1

        # dm —— 月度交割汇总（CZCE 用），前端 renderDlvMonthly 期望 [[month, asOf, qty, amt], ...]
        exd_raw = dl_monthly.get(sym, [])
        dm_arr = [[r.get("m",""), r.get("src",""), r.get("q",0), r.get("a",0)] for r in exd_raw]

        P[sym] = {
            "ex": ex,
            "u": recs[0].get("u", "手") if recs else "手",
            "wu": "仓单",
            "du": "手",
            "k": k,
            "m": "吨" if ex in ("SHFE","DCE","CZCE","GFEX","INE","CFFEX") else "",
            "d": dates,
            "w": w_arr,
            "c": c_arr,
            "dv": dv_arr,
            "ef": ef_arr,
            # px 先占位空数组，后面统一补
            "px": [],
            "px0": None,
            "dm": dm_arr,
            "exd": dm_arr,  # 兼容旧字段名
            "exk": "",
            "exr": "",
            "exs": "",
        }

    print(f"\n品种数: {len(P)}")

    # 6. 统一拉 px（AKShare）
    if not args.skip_px:
        today = datetime.now()
        start_ymd = "20241028"
        end_ymd = today.strftime("%Y%m%d")
        total = len(P)
        done = 0
        for sym, ww in P.items():
            done += 1
            d_tail = ww["d"][-1] if ww["d"] else ""
            print(f"[{done}/{total}] {sym} ({ww['ex']}) dates={len(ww['d'])} last={d_tail}", end="")

            px_map = fetch_px(sym, start_ymd, end_ymd)
            print(f"  AKShare px={len(px_map)}", end="")

            # 按 ww["d"] 日期对齐
            new_px = []
            for d in ww["d"]:
                v = px_map.get(d)
                new_px.append(v)

            filled = sum(1 for v in new_px if v is not None)
            ww["px"] = new_px
            ww["px0"] = filled
            print(f"  对齐后 px 有效={filled}/{len(new_px)}")
            time.sleep(0.3)
    else:
        print("\n--skip-px: 保留现有 px")
        if os.path.exists(WR_JS):
            with open(WR_JS, "r", encoding="utf-8") as f:
                old_txt = f.read()
            try:
                old = json.loads(old_txt[old_txt.index("{"):old_txt.rindex("}")+1])
                old_p = old.get("p", {})
                for sym in P:
                    if sym in old_p and "px" in old_p[sym]:
                        P[sym]["px"] = old_p[sym]["px"]
            except Exception as e:
                print(f"  解析旧 wr.js 失败: {e}，跳过 px 保留")

    # 7. 写 wr.js
    today_str = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    last_date = ""
    first_date = ""
    for sym, ww in P.items():
        if ww["d"]:
            if not first_date or ww["d"][0] < first_date: first_date = ww["d"][0]
            if not last_date or ww["d"][-1] > last_date: last_date = ww["d"][-1]

    out = {
        "gen": today_str,
        "last": last_date,
        "first": first_date,
        "dmSrc": "receipt.jsonl + delivery.jsonl + efp.jsonl + AKShare px",
        "p": P,
    }

    with open(WR_JS, "w", encoding="utf-8") as f:
        f.write("window.__TS_WR__=")
        json.dump(out, f, ensure_ascii=False, separators=(",", ":"))
        f.write(";")

    print(f"\n✅ 已写入 {WR_JS}")
    print(f"  gen  = {today_str}")
    print(f"  first= {first_date}")
    print(f"  last = {last_date}")

    # 快速统计
    n_ok = sum(1 for s, w in P.items() if len(w["w"]) > 0)
    n_px = sum(1 for s, w in P.items() if sum(1 for v in w["px"] if v is not None) > 0)
    print(f"  有仓单品种: {n_ok}  有 px 品种: {n_px}/{len(P)}")

if __name__ == "__main__":
    main()
