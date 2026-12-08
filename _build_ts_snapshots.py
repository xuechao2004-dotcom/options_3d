# -*- coding: utf-8 -*-
"""
补全 data/ts/snapshots.js 的最新交易日快照（期限结构曲线用）

背景：
  snapshots.js 原由旧版 openvlab.get_quote_history 生成，最后日期停更后会导致
  顶部日期胶囊（读 wr.js 的 last）显示 12-07，但曲线图最新只到 12-03。
  本脚本用本地 surface_snapshots/{SYM}_{YYYYMMDD}.json 的合约月份 / forward / dte，
  配合五所官方 EOD SQLite（exchange_daily_quotes）补齐最新交易日，不改变历史快照。

  Phase 1 切源说明（2026-12-08）：
    - 盘中高频（options_bridge /api/surface、flow_bridge 5s 轮询）仍用新浪；
    - 盘后归档（本脚本补期限结构快照 + HV 历史波动率）全部改用交易所官方口径；
    - 交易所官方 EOD 在收盘后 ~16:35 入库，price=settle、prev=prev_settle、oi 为交易所正式持仓；
    - 数据源为 core_common/exchange_store.py 单一事实源（SQLite，五所覆盖 + 就绪度门禁）。

用法：
  python _build_ts_snapshots.py            # 自动取今天（若今天有曲面归档）或最近归档日
  python _build_ts_snapshots.py 20261207   # 指定交易日
  python _build_ts_snapshots.py 20261207 --force

数据口径：
  price 优先取交易所官方 settle（结算价），缺失回退到曲面 forward；
  prev 优先取交易所官方 prev_settle，缺失回退到上一快照 price；
  oi 取交易所官方正式持仓量（非盘中估估值）；
  price_src / oi_src 标注 "exchange_eod" 或 "surface_forward"。
"""
import glob
import json
import os
import re
import shutil
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

BASE = os.path.dirname(os.path.abspath(__file__))
TS_DIR = os.path.join(BASE, "data", "ts")
SNAP_PATH = os.path.join(TS_DIR, "snapshots.js")
META_PATH = os.path.join(TS_DIR, "meta.json")
SURFACE_DIR = os.path.join(BASE, "surface_snapshots")

_OB = None


def _safe_float(v):
    try:
        f = float(v)
        return f if f == f else None
    except Exception:
        return None


def _surface_dates():
    out = set()
    for p in glob.glob(os.path.join(SURFACE_DIR, "*.json")):
        m = re.search(r"_(\d{8})\.json$", os.path.basename(p))
        if m:
            out.add(m.group(1))
    return sorted(out)


def _read_surface(sym, day):
    p = os.path.join(SURFACE_DIR, f"{sym}_{day}.json")
    if not os.path.exists(p):
        return None
    try:
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _build_one(sym, day, prev_rows, prev_day, day_key=None):
    """构建单品种单交易日的期限结构快照。

    Phase 1 切源：price/prev/oi 全部从 exchange_store SQLite 的五所官方 EOD 读取，
    不再依赖新浪盘中轮询数据。数据源优先级：
      1. exchange_store.read_symbol_history(sym) → 指定交易日的 exp→(settle/prev_settle/oi)
      2. 曲面 forward 兜底（仅当该合约在 SQLite 中缺失时）
      3. price_src / oi_src 标注 "exchange_eod" 或 "surface_forward"
    """
    try:
        surf = _read_surface(sym, day)
        prev_by_exp = {str(r.get("exp")): r for r in (prev_rows or []) if r.get("exp") is not None}
        if not surf and not prev_by_exp:
            return None

        days_between = 0
        if prev_day:
            try:
                days_between = (datetime.strptime(day, "%Y%m%d").date() -
                                datetime.strptime(prev_day, "%Y-%m-%d").date()).days
            except Exception:
                days_between = 0

        # 合约月份以"上一快照的完整合约列表"为主，避免 surface 只取前 6 个月导致最新曲线缺远端月份；
        # surface_snapshots 用于补充新挂牌月份与 forward 兜底。
        contract_meta = {}
        for y, row in prev_by_exp.items():
            old_dte = int(_safe_float(row.get("dte")) or 0)
            new_dte = old_dte - days_between
            if new_dte <= 0:
                continue  # 已到期合约
            contract_meta[y] = {"dte": new_dte, "forward": _safe_float(row.get("price"))}

        exps = (surf or {}).get("expiries") or []
        for e in exps:
            contract = str(e.get("contract") or "")
            m = re.search(r"(\d{3,4})$", contract)
            if not m:
                continue
            y = _OB.normalize_yymm(m.group(1))
            if not y:
                continue
            dte = int(_safe_float(e.get("dte")) or 0)
            if y in contract_meta:
                contract_meta[y]["forward"] = _safe_float(e.get("forward")) or contract_meta[y].get("forward")
            elif dte > 0:
                contract_meta[y] = {"dte": dte, "forward": _safe_float(e.get("forward"))}

        yymms = sorted(contract_meta.keys(), key=lambda y: (contract_meta[y]["dte"], y))
        if not yymms:
            return None

        # Phase 1 切源：从 exchange_store SQLite 读取交易所官方 EOD 数据
        # -----------------------------------------------------------------
        # 每个 exp 对应 {price, prev, oi}；exchange_store 已将 settle 映射为 price
        price_by_exp = {}      # exp → settle (交易所官方结算价)
        prev_by_exp_day = {}   # exp → prev_settle（本交易日）
        oi_by_exp = {}         # exp → oi（交易所正式持仓）
        if day_key:
            try:
                from core_common import exchange_store as store
                hist = store.read_symbol_history(sym)
                for row in hist.get("rows", {}).get(day_key, []):
                    exp = str(row.get("exp"))
                    if not exp:
                        continue
                    # 优先取 settle（结算价），兜底用 close price
                    s_px = _safe_float(row.get("settle"))
                    if s_px is None:
                        s_px = _safe_float(row.get("price"))
                    p_prev = _safe_float(row.get("prev"))
                    if s_px and s_px > 0:
                        price_by_exp[exp] = s_px
                    if p_prev and p_prev > 0:
                        prev_by_exp_day[exp] = p_prev
                    oi = int(_safe_float(row.get("oi")) or 0)
                    if oi > 0:
                        oi_by_exp[exp] = oi
            except Exception as db_err:
                print(f"    [WARN] SQLite {sym} EOD 读失败: {db_err}，将回退曲面 forward")

        rows = []
        for y in yymms:
            meta = contract_meta[y]
            # price 优先取交易所官方 settle（结算价）
            px = _safe_float(price_by_exp.get(y))
            price_src = "exchange_eod"
            if not px or px <= 0:
                px = _safe_float(meta.get("forward"))
                price_src = "surface_forward"
            if not px or px <= 0:
                continue

            # prev 优先取交易所官方 prev_settle
            prev = _safe_float(prev_by_exp_day.get(y))
            if not prev or prev <= 0:
                pr = prev_by_exp.get(str(y)) or {}
                prev = _safe_float(pr.get("price"))
            if not prev or prev <= 0:
                prev = px

            # oi 取交易所官方正式持仓量
            oi = oi_by_exp.get(y, 0)
            prior = prev_by_exp.get(str(y)) or {}
            prior_oi = _safe_float(prior.get("oi"))
            # 仅当前一快照确实是上一交易日时才写 oi_prev，否则留空避免伪造成"日增减"
            oi_prev = int(prior_oi) if (prior_oi is not None and prior.get("_is_prev_day")) else None

            rows.append({
                "exp": y,
                "dte": int(meta["dte"]),
                "price": round(px, 3),
                "prev": round(prev, 3),
                "oi": oi,
                "oi_prev": oi_prev,
                "chg_pct": round((px / prev - 1.0) * 100.0, 2) if prev else 0.0,
                "oi_chg": (oi - oi_prev) if oi_prev is not None else None,
                "price_src": price_src,
                "oi_src": "exchange_eod" if oi > 0 else "missing",
            })
        rows.sort(key=lambda r: (r["dte"], r["exp"]))
        return rows or None
    except Exception as e:
        print(f"  [SKIP] {sym}: {str(e)[:100]}")
        import traceback
        traceback.print_exc()
        return None


def _load_snapshots():
    with open(SNAP_PATH, "r", encoding="utf-8") as f:
        txt = f.read()
    i, j = txt.find("{"), txt.rfind("}")
    if i < 0 or j <= i:
        raise RuntimeError("snapshots.js 格式异常，无法解析 JSON")
    return txt[:i], json.loads(txt[i:j + 1]), txt[j + 1:]


def _write_snapshots(prefix, data, suffix):
    tmp = f"{SNAP_PATH}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(prefix)
        f.write(json.dumps(data, ensure_ascii=False, separators=(",", ":")))
        f.write(suffix)
    os.replace(tmp, SNAP_PATH)


def main():
    global _OB
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    force = "--force" in sys.argv
    day = args[0] if args else None
    dates_avail = _surface_dates()
    if not dates_avail:
        print("[TS快照] surface_snapshots/ 没有任何归档，无法补全")
        return 1
    if not day:
        today = datetime.now().strftime("%Y%m%d")
        day = today if today in dates_avail else dates_avail[-1]
    if not re.fullmatch(r"\d{8}", day):
        print(f"[TS快照] 非法日期: {day}，应为 YYYYMMDD")
        return 1
    iso_day = f"{day[:4]}-{day[4:6]}-{day[6:]}"

    prefix, snap, suffix = _load_snapshots()
    if iso_day in (snap.get("snapshots") or {}) and not force:
        print(f"[TS快照] {iso_day} 已存在，跳过（--force 可重写）")
        return 0

    os.environ["OPTIONS_BRIDGE_NO_ADVISOR"] = "1"
    import options_bridge as ob
    _OB = ob

    all_dates = sorted((snap.get("snapshots") or {}).keys())
    prev_dates = [d for d in all_dates if d < iso_day]
    prev_snap = (snap.get("snapshots") or {}).get(prev_dates[-1], {}) if prev_dates else {}
    prev_is_adjacent = False
    if prev_dates:
        try:
            prev_is_adjacent = ob.count_trading_days(
                datetime.strptime(prev_dates[-1], "%Y-%m-%d").date(),
                datetime.strptime(iso_day, "%Y-%m-%d").date(),
            ) <= 1
        except Exception:
            prev_is_adjacent = False
    print(f"[TS快照] 目标 {iso_day} | 前一快照 {prev_dates[-1] if prev_dates else '无'} "
          f"| 是否相邻交易日={prev_is_adjacent}")

    # 品种池 = 期权曲面品种 ∪ 上一快照品种（CY/PD/PL/PT 等无期权曲面但仍有期货期限结构）
    symbols = sorted(set((ob.SYMBOL_META or {}).keys()) | set(prev_snap.keys()))
    print(f"[TS快照] 从上一快照 + surface_snapshots 读取 {len(symbols)} 个品种的 {day} 期限结构...")

    # Phase 1 切源前置：提前校验 SQLite exchange_store 可用性
    try:
        from core_common import exchange_store as store_check
        test_hist = store_check.read_symbol_history("CU")
        print(f"[TS快照] exchange_store 就绪：source={test_hist.get('source')}, "
              f"dates={len(test_hist.get('dates', []))}")
    except Exception as e:
        print(f"[TS快照] ⚠ exchange_store 不可用: {e}，本脚本将全部回退曲面 forward")

    new_map = {}
    done = 0
    with ThreadPoolExecutor(max_workers=6) as pool:
        futs = {}
        for sym in symbols:
            rows = prev_snap.get(sym) or []
            decorated = [dict(r, _is_prev_day=prev_is_adjacent) for r in rows]
            futs[pool.submit(_build_one, sym, day, decorated,
                            prev_dates[-1] if prev_dates else None,
                            iso_day)] = sym
        for fut in as_completed(futs):
            sym = futs[fut]
            done += 1
            rows = fut.result()
            if rows:
                new_map[sym] = rows
            if done % 10 == 0 or done == len(futs):
                print(f"  [{done}/{len(futs)}] 已处理，有效品种 {len(new_map)}")

    if not new_map:
        print(f"[TS快照] {iso_day} 未构建出任何有效合约，检查曲面归档是否可用")
        return 2

    # 备份原文件（仅首次）
    bak = SNAP_PATH + ".bak"
    if not os.path.exists(bak):
        shutil.copy2(SNAP_PATH, bak)
        print(f"[TS快照] 已备份原文件 -> {os.path.basename(bak)}")

    snap.setdefault("snapshots", {})[iso_day] = new_map
    dates = snap.setdefault("dates", [])
    if iso_day not in dates:
        dates.append(iso_day)
    snap["dates"] = sorted(set(dates))
    snap["snapshots"] = dict(sorted(snap["snapshots"].items()))

    meta = snap.setdefault("meta", {})
    meta["last_success_date"] = iso_day
    stats = meta.setdefault("stats", {})
    stats["dates"] = len(snap["dates"])
    stats["rows"] = sum(
        len(rows or [])
        for day_map in snap["snapshots"].values()
        for rows in (day_map or {}).values()
    )
    meta["supplement"] = {
        "date": iso_day,
        "source": "surface_snapshots(forward/dte) + exchange_eod_sqlite(price=settle, prev=prev_settle, oi)",
        "phase": "phase1_exchange_eod",
        "symbols": len(new_map),
        "generatedAt": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    _write_snapshots(prefix, snap, suffix)

    # 同步 meta.json
    try:
        if os.path.exists(META_PATH):
            with open(META_PATH, "r", encoding="utf-8") as f:
                m = json.load(f)
            m["last_success_date"] = iso_day
            st = m.setdefault("stats", {})
            st["dates"] = stats["dates"]
            st["rows"] = stats["rows"]
            m["snapshots_supplement"] = meta["supplement"]
            with open(META_PATH, "w", encoding="utf-8") as f:
                json.dump(m, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[TS快照] meta.json 同步失败（不影响曲线）: {e}")

    print(f"[TS快照] ✅ 已写入 {iso_day}: {len(new_map)} 个品种 / "
          f"{sum(len(v) for v in new_map.values())} 个合约 | dates={len(snap['dates'])}")

    # 统计 price_src / oi_src 分布，验证切源效果
    src_cnt = {}
    for sym_rows in new_map.values():
        for r in sym_rows:
            src_cnt[r.get("price_src", "?")] = src_cnt.get(r.get("price_src", "?"), 0) + 1
    print(f"[TS快照] price_src 分布: {src_cnt}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
