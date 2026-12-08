"""
仓单刷新：大商所官方 API 优先（DCE） + 东方财富 futures_inventory_em 兜底
→ 补 receipt.jsonl → 重建 wr.js

返回 DataFrame 口径: ['日期', '库存', '增减'] —— 每天的库存总量

用法:
  python _refresh_wr_receipts.py
  WR_DCE_DUAL_CHECK=0 python _refresh_wr_receipts.py   # 关闭 DCE 官方/东财双写对比
"""
import sys, os, json, time
import subprocess
from datetime import datetime, timedelta
from collections import defaultdict

from maintenance import safe_io
from dce_api import get_default_client

BASE = os.path.dirname(os.path.abspath(__file__))
WR_DIR = os.path.join(BASE, "data", "ts", "wr")
DUAL_CHECK_PATH = os.path.join(WR_DIR, "dce_dual_check.json")

# 品种中文名 → (交易所代码, symbol code)
CN_TO_EX_SYM = {
    "沪铜": ("SHFE", "CU"), "沪铝": ("SHFE", "AL"), "沪锌": ("SHFE", "ZN"),
    "沪铅": ("SHFE", "PB"), "锡": ("SHFE", "SN"), "镍": ("SHFE", "NI"),
    "沪金": ("SHFE", "AU"), "沪银": ("SHFE", "AG"), "螺纹钢": ("SHFE", "RB"),
    "热卷": ("SHFE", "HC"), "不锈钢": ("SHFE", "SS"), "沥青": ("SHFE", "BU"),
    "橡胶": ("SHFE", "RU"), "20号胶": ("SHFE", "NR"), "燃油": ("SHFE", "FU"),
    "低硫燃料油": ("SHFE", "LU"), "纸浆": ("SHFE", "SP"), "氧化铝": ("SHFE", "AO"),
    "铸造铝合金": ("SHFE", "AD"), "丁二烯橡胶": ("SHFE", "BR"),
    "豆一": ("DCE", "A"), "豆二": ("DCE", "B"), "豆粕": ("DCE", "M"), "豆油": ("DCE", "Y"),
    "玉米": ("DCE", "C"), "玉米淀粉": ("DCE", "CS"), "鸡蛋": ("DCE", "JD"),
    "生猪": ("DCE", "LH"), "聚乙烯": ("DCE", "L"), "PVC": ("DCE", "V"),
    "聚丙烯": ("DCE", "PP"), "乙二醇": ("DCE", "EG"), "苯乙烯": ("DCE", "EB"),
    "液化石油气": ("DCE", "PG"), "粳米": ("DCE", "RR"), "纯苯": ("DCE", "BZ"),
    "铁矿石": ("DCE", "I"), "焦炭": ("DCE", "J"), "焦煤": ("DCE", "JM"),
    "棕榈": ("DCE", "P"), "原木": ("DCE", "LG"),
    "郑棉": ("CZCE", "CF"), "白糖": ("CZCE", "SR"), "PTA": ("CZCE", "TA"),
    "甲醇": ("CZCE", "MA"), "菜油": ("CZCE", "OI"), "菜粕": ("CZCE", "RM"),
    "棉纱": ("CZCE", "CY"), "苹果": ("CZCE", "AP"), "红枣": ("CZCE", "CJ"),
    "纯碱": ("CZCE", "SA"), "尿素": ("CZCE", "UR"), "对二甲苯": ("CZCE", "PX"),
    "玻璃": ("CZCE", "FG"), "烧碱": ("CZCE", "SH"), "硅铁": ("CZCE", "SF"),
    "锰硅": ("CZCE", "SM"), "花生": ("CZCE", "PK"), "菜籽": ("CZCE", "RS"),
    "瓶片": ("CZCE", "PR"), "丙烯": ("CZCE", "PL"), "短纤": ("CZCE", "PF"),
    "碳酸锂": ("GFEX", "LC"), "工业硅": ("GFEX", "SI"), "多晶硅": ("GFEX", "PS"),
    "上证50": ("CFFEX", "IH"), "中证1000": ("CFFEX", "IM"),
    "沪深300": ("CFFEX", "IF"), "中证500": ("CFFEX", "IC"),
}


def load_jsonl(path):
    rows = []
    if not os.path.exists(path):
        return rows
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    rows.append(json.loads(line))
                except Exception:
                    pass
    return rows


def save_jsonl(path, rows):
    # 原子写入：先拼完整文本，再 safe_io 写临时文件 + fsync + os.replace，
    # 进程中途崩溃不会留下半截 receipt.jsonl；写入失败时旧文件保留。
    text = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
    ok = safe_io.atomic_save_text(path, text)
    if not ok:
        print(f"[save_jsonl] 原子写入失败，旧文件保留: {path}")
    return ok


def _num(v):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return 0


def _em_rows_for_date(ak, cn, target_iso):
    """从东方财富历史中取指定日期的一行，用于 DCE 官方双写对比。"""
    df = ak.futures_inventory_em(symbol=cn)
    if df is None or len(df) == 0:
        return None
    for _, r in df.iterrows():
        d = str(r["日期"])[:10]
        if d == target_iso:
            return {"q": _num(r.get("库存")), "ch": _num(r.get("增减"))}
    return None


def main():
    import akshare as ak
    dry_run = "--dry-run" in sys.argv

    receipt_path = os.path.join(WR_DIR, "receipt.jsonl")
    manifest_path = os.path.join(WR_DIR, "manifest.json")

    receipts = load_jsonl(receipt_path)
    existing_keys = set((r.get("d"), r.get("ex"), r.get("c")) for r in receipts)
    existing_dates = set(r["d"] for r in receipts if "d" in r)
    last_covered = max(existing_dates) if existing_dates else "2026-12-02"
    print(f"当前 receipt: {len(receipts)} 条  last={last_covered}")

    # 大商所官方源（DCE 品种优先）
    dce_client = get_default_client()
    dce_td = None
    if dce_client is not None:
        try:
            dce_td = dce_client.get_max_trade_date()
            print(f"[DCE官方] 可用，当前交易日={dce_td}")
        except Exception as e:
            print(f"[DCE官方] 获取交易日失败，DCE 品种回退东财: {e}")
    else:
        print("[DCE官方] 未配置或已禁用，DCE 品种使用东财")

    dual_enabled = os.getenv("WR_DCE_DUAL_CHECK", "1") != "0"
    dual_rows = []

    # 1. 每个品种抓最新历史 → 补 last_covered 之后的日期
    print("\n--- 仓单增量抓取（DCE 官方优先） ---")
    new_rows = []
    done = 0
    for cn, (ex, sym) in CN_TO_EX_SYM.items():
        done += 1
        official_done = False
        report_iso = None
        official_q = official_ch = None

        # ---------- DCE 官方仓单 ----------
        if ex == "DCE" and dce_client is not None and dce_td:
            try:
                summ = dce_client.summarize_warehouse_receipts(sym.lower(), dce_td)
                rep = str(summ.get("report_date") or "")
                available = bool(summ.get("available")) and len(rep) == 8
                report_iso = f"{rep[:4]}-{rep[4:6]}-{rep[6:]}" if available else None
                official_q, official_ch = summ.get("total"), summ.get("diff")
                if not available:
                    print(f"  [{done}/{len(CN_TO_EX_SYM)}] {cn}({sym}): 官方仓单尚未发布，回退东财")
                elif not summ.get("total_consistent", True):
                    print(f"  [{done}/{len(CN_TO_EX_SYM)}] {cn}({sym}): 官方合计不一致，回退东财")
                elif report_iso and report_iso > last_covered:
                    key = (report_iso, ex, sym)
                    if key not in existing_keys:
                        new_rows.append({
                            "d": report_iso, "ex": ex, "c": sym,
                            "q": int(official_q or 0), "ch": int(official_ch or 0),
                            "reg": 0, "u": "手", "src": "dce_api",
                        })
                        existing_keys.add(key)
                    official_done = True
                    print(f"  [{done}/{len(CN_TO_EX_SYM)}] {cn}({sym}): 官方 {report_iso} q={official_q} ch={official_ch}")
                else:
                    # 官方最新报告日已覆盖；无需再抓东财补同一天
                    official_done = True
                    print(f"  [{done}/{len(CN_TO_EX_SYM)}] {cn}({sym}): 官方报告日 {report_iso} 已覆盖")
            except Exception as e:
                print(f"  [{done}/{len(CN_TO_EX_SYM)}] {cn}({sym}): 官方失败，回退东财 ({str(e)[:60]})")

        # ---------- DCE 官方/东财双写对比 ----------
        if ex == "DCE" and dual_enabled and report_iso and official_q is not None:
            try:
                em = _em_rows_for_date(ak, cn, report_iso)
                if em is None:
                    dual_rows.append({"date": report_iso, "symbol": sym, "cn": cn,
                                      "official_q": official_q, "official_ch": official_ch,
                                      "em": None, "status": "em_missing"})
                else:
                    dual_rows.append({
                        "date": report_iso, "symbol": sym, "cn": cn,
                        "official_q": official_q, "official_ch": official_ch,
                        "em_q": em["q"], "em_ch": em["ch"],
                        "q_equal": em["q"] == official_q,
                        "ch_equal": em["ch"] == official_ch,
                        "status": "ok" if em["q"] == official_q else "q_mismatch",
                    })
            except Exception as e:
                dual_rows.append({"date": report_iso, "symbol": sym, "cn": cn,
                                  "official_q": official_q, "error": str(e)[:200],
                                  "status": "em_error"})
            time.sleep(0.15)

        if official_done:
            continue

        # ---------- 东方财富兜底 ----------
        try:
            df = ak.futures_inventory_em(symbol=cn)
            if df is None or len(df) == 0:
                continue
            for _, r in df.iterrows():
                d = str(r["日期"])[:10]
                if d <= last_covered:
                    continue
                key = (d, ex, sym)
                if key in existing_keys:
                    continue
                q = _num(r.get("库存"))
                ch = _num(r.get("增减"))
                new_rows.append({"d": d, "ex": ex, "c": sym, "q": q, "ch": ch, "reg": 0, "u": "手"})
                existing_keys.add(key)
            print(f"  [{done}/{len(CN_TO_EX_SYM)}] {cn}({sym}): 东财 OK")
        except Exception as e:
            print(f"  [{done}/{len(CN_TO_EX_SYM)}] {cn}: 东财 SKIP ({str(e)[:50]})")
        time.sleep(0.15)

    print(f"\n新增 receipt 行: {len(new_rows)}")

    by_date = defaultdict(int)
    for r in new_rows:
        by_date[r["d"]] += 1
    for d, cnt in sorted(by_date.items()):
        print(f"  {d}: {cnt} 品种")

    # 2. 写入 receipt.jsonl + manifest
    if new_rows and not dry_run:
        receipts.extend(new_rows)
        receipts.sort(key=lambda r: (r.get("d", ""), r.get("ex", ""), r.get("c", "")))
        save_jsonl(receipt_path, receipts)

        all_dates = set(r["d"] for r in receipts if "d" in r)
        manifest = {}
        if os.path.exists(manifest_path):
            try:
                with open(manifest_path, "r", encoding="utf-8") as f:
                    manifest = json.load(f)
            except Exception:
                manifest = {}
        manifest["updated"] = datetime.now().strftime("%Y-%m-%d %H:%M")
        manifest["range"] = {
            "receipt_first": min(all_dates),
            "receipt_last": max(all_dates),
            "receipt_days": len(all_dates),
        }
        if safe_io.atomic_save_json(manifest_path, manifest):
            print(f"\n✅ receipt.jsonl 已追加  manifest.last={manifest['range']['receipt_last']}")
        else:
            print(f"\n⚠️ receipt.jsonl 已追加但 manifest.json 原子写入失败（旧 manifest 保留）: {manifest_path}")
    elif new_rows and dry_run:
        print("\n[DRY-RUN] 有新增行但未写入 receipt.jsonl")
    else:
        print("\n⚠️ 没有更新日期的新数据 —— 交易所仓单还没公布到最新交易日")

    # 3. DCE 官方/东财双写对比报告
    if dual_rows and not dry_run:
        ok = [r for r in dual_rows if r.get("status") == "ok"]
        mismatch = [r for r in dual_rows if r.get("status") == "q_mismatch"]
        errors = [r for r in dual_rows if r.get("status") in ("em_error", "em_missing")]
        payload = {
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "dce_trade_date": dce_td,
            "summary": {
                "checked": len(dual_rows),
                "ok": len(ok),
                "q_mismatch": len(mismatch),
                "errors": len(errors),
            },
            "rows": dual_rows,
        }
        try:
            os.makedirs(WR_DIR, exist_ok=True)
            if safe_io.atomic_save_json(DUAL_CHECK_PATH, payload):
                print(f"[DCE双写对比] checked={len(dual_rows)} ok={len(ok)} mismatch={len(mismatch)} errors={len(errors)} -> {DUAL_CHECK_PATH}")
            else:
                print(f"[DCE双写对比] 原子写入失败，旧文件保留: {DUAL_CHECK_PATH}")
        except Exception as e:
            print(f"[DCE双写对比] 写入失败: {e}")

    # 4. 重建 wr.js（check=True：重建失败抛异常，使本脚本以非零退出，父调度可捕获并告警）
    if not dry_run:
        print("\n--- 重建 wr.js ---")
        build_script = os.path.join(BASE, "_build_wr_js.py")
        try:
            subprocess.run([sys.executable, build_script], check=True, cwd=BASE)
        except subprocess.CalledProcessError as e:
            print(f"[重建 wr.js] 失败 rc={e.returncode} -> {build_script}")
            raise
    else:
        print("\n[DRY-RUN] 跳过 wr.js 重建")


if __name__ == "__main__":
    main()
