"""
真实数据源适配器 —— 封装所有 AKShare / 东方财富 / 新浪财经 调用
拿不到数据时诚实返回 unavailable，绝不伪造

缓存目录 macro_cache/：
  akshare_rates_latest.json     —— bond_zh_us_rate 最近一次缓存
  akshare_fed_latest.json       —— macro_bank_usa_interest_rate 缓存
  akshare_ppi_latest.json       —— macro_china_ppi 缓存
  akshare_gdp_latest.json       —— macro_china_gdp 缓存
  akshare_m2_latest.json        —— macro_china_money_supply 缓存
  akshare_invent_latest.json    —— macro_usa_business_inventories + gyzjz 缓存
  akshare_shrzgm_latest.json    —— macro_china_shrzgm 社融缓存
  forex_snapshot.json           —— DXY 快照（合成）
"""
import os, sys, json, math, time, csv, io, re
from datetime import datetime, date, timedelta
from concurrent.futures import ThreadPoolExecutor
from typing import Optional, List, Dict, Tuple, Any

import requests

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CACHE_DIR = os.path.join(BASE_DIR, "macro_cache")
os.makedirs(CACHE_DIR, exist_ok=True)

# 代理屏蔽（全局）
for _k in ("HTTP_PROXY","HTTPS_PROXY","ALL_PROXY","http_proxy","https_proxy","all_proxy"):
    os.environ.pop(_k, None)
import urllib.request
urllib.request.getproxies = lambda: {}

_AK = None
def get_ak():
    """延迟导入 AKShare（首次 import 约 1s），失败返回 None"""
    global _AK
    if _AK is not None: return _AK
    try:
        import akshare as ak
        _AK = ak
        return _AK
    except ImportError:
        _AK = "NO_AKSHARE"
        return None
    except Exception as e:
        _AK = f"ERR:{e}"
        return None


def _json_dump(path, payload):
    """安全 JSON 序列化：仅对 datetime/date 转 ISO 字符串，其他原样保留"""
    tmp = path + ".tmp"
    try:
        def _safe(obj):
            if isinstance(obj, (datetime, date)): return obj.strftime("%Y-%m-%d")
            raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, default=_safe)
        os.replace(tmp, path)
    except Exception as e:
        print(f"[real_data] 缓存写 {os.path.basename(path)} 失败: {e}")


def _json_load(path):
    if not os.path.exists(path): return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _cache_age_hours(path):
    if not os.path.exists(path): return 10**9
    return (time.time() - os.path.getmtime(path)) / 3600


def _date_str(dt_or_date):
    if dt_or_date is None: return None
    try: return dt_or_date.strftime("%Y-%m-%d")
    except: return str(dt_or_date)[:10]


# ============================================================
# 0. 通用 DataFrame → list[dict] + 中文字段映射
# ============================================================

def _ak_to_rows(df, col_map: Dict[str, str] = None):
    """把 AKShare DataFrame 转成 list[dict]，并把中文列名映射成英文 key"""
    if df is None or len(df) == 0: return []
    rows = []
    for _, r in df.iterrows():
        d = {}
        for cn, en in (col_map or {}).items():
            if cn in r.index:
                v = r[cn]
                if isinstance(v, float) and math.isnan(v): continue
                if hasattr(v, 'strftime'): v = _date_str(v)
                d[en] = v
            else:
                d[cn] = r[cn] if cn in r.index else None
        rows.append(d)
    return rows


# ============================================================
# 1. FRED 官方免 Key 数据：全期限美债 / TIPS / 信用 OAS / 广义美元
# ============================================================

_FRED_LOCAL = __import__('threading').local()


def _fred_http():
    sess = getattr(_FRED_LOCAL, "session", None)
    if sess is None:
        sess = requests.Session()
        sess.trust_env = False
        _FRED_LOCAL.session = sess
    return sess


def _fred_series(series_id: str, max_age: float = 24) -> Optional[List[dict]]:
    """读取 FRED 历史 CSV；失败时沿用最近缓存，绝不合成数值。"""
    path = os.path.join(CACHE_DIR, f"fred_{series_id.lower()}.json")
    if _cache_age_hours(path) < max_age:
        cached = _json_load(path)
        if cached and cached.get("rows"):
            return cached["rows"]
    start = (date.today() - timedelta(days=365 * 4 + 30)).strftime("%Y-%m-%d")
    try:
        url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}&cosd={start}"
        r = _fred_http().get(url, timeout=(5, 16))
        if r.status_code != 200:
            raise RuntimeError(f"HTTP {r.status_code}")
        rows = []
        for row in csv.reader(io.StringIO(r.text)):
            if len(row) < 2 or row[0] in ("observation_date", "DATE", "date"):
                continue
            try:
                value = float(row[1])
                if math.isfinite(value):
                    rows.append({"date": row[0], "value": value})
            except (ValueError, TypeError):
                continue
        if not rows:
            raise RuntimeError("空序列")
        _json_dump(path, {"rows": rows, "fetchedAt": datetime.now().isoformat()})
        return rows
    except Exception as e:
        print(f"[real_data] FRED {series_id} 失败: {e}")
        cached = _json_load(path)
        return cached.get("rows") if cached else None


def _valid_num(v):
    return isinstance(v, (int, float)) and math.isfinite(v)


def _monthly_history(rows: List[dict], months: int = 12) -> List[dict]:
    """每个月保留最后一个有效观测，显示真实历史日期。"""
    out = {}
    for r in rows or []:
        if _valid_num(r.get("value")) and r.get("date"):
            out[r["date"][:7]] = {"month": r["date"][:7], "value": round(r["value"], 3)}
    return list(out.values())[-months:]


FRED_TENORS = [
    ("1M", "DGS1MO"), ("3M", "DGS3MO"), ("6M", "DGS6MO"),
    ("1Y", "DGS1"), ("2Y", "DGS2"), ("3Y", "DGS3"),
    ("5Y", "DGS5"), ("7Y", "DGS7"), ("10Y", "DGS10"),
    ("20Y", "DGS20"), ("30Y", "DGS30"),
]


def _build_fred_rates(series_map: Dict[str, List[dict]], compare_window: str) -> dict:
    tenors = [t for t, _ in FRED_TENORS]
    history_map = {t: _monthly_history(series_map.get(s) or [], 24) for t, s in FRED_TENORS}
    current = [history_map[t][-1]["value"] if history_map[t] else None for t in tenors]
    if current[tenors.index("10Y")] is None or current[tenors.index("2Y")] is None:
        return {}
    days = {"1W": 7, "1M": 31, "3M": 92, "1Y": 365}.get(compare_window, 31)
    baseline = []
    for t, _sid in FRED_TENORS:
        target = date.today() - timedelta(days=days)
        eligible = [r for r in (series_map.get(_sid) or []) if r.get("date") <= target.isoformat()]
        baseline.append(eligible[-1]["value"] if eligible else None)
    common = [d for d in (series_map.get("DGS10") or []) if d.get("date")]
    as_of = common[-1]["date"] if common else date.today().isoformat()
    valid_pairs = [(c, b) for c, b in zip(current, baseline) if _valid_num(c) and _valid_num(b)]
    delta_bp = [round((c - b) * 100, 1) if _valid_num(c) and _valid_num(b) else None for c, b in zip(current, baseline)]
    hist_10, hist_2 = history_map["10Y"], history_map["2Y"]
    hist_3 = history_map["3M"]
    spread_10y2y = [{"month": a["month"], "value": round(a["value"] - b["value"], 3)} for a, b in zip(hist_10, hist_2) if a["month"] == b["month"]][-12:]
    spread_10y3m = [{"month": a["month"], "value": round(a["value"] - b["value"], 3)} for a, b in zip(hist_10, hist_3) if a["month"] == b["month"]][-12:]
    real_hist = _monthly_history(series_map.get("DFII10") or [])
    bei_hist = _monthly_history(series_map.get("T10YIE") or [])
    i10, i2, i3 = tenors.index("10Y"), tenors.index("2Y"), tenors.index("3M")
    return {
        "source": "real_fred_treasury_tips",
        "asOf": as_of,
        "tenors": tenors,
        "current": current,
        "baseline": baseline,
        "deltaBp": delta_bp,
        "spread10y2y": round(current[i10] - current[i2], 3),
        "spread10y3m": round(current[i10] - current[i3], 3) if current[i3] is not None else None,
        "real10y": real_hist[-1]["value"] if real_hist else None,
        "breakeven10y": bei_hist[-1]["value"] if bei_hist else None,
        "history": {"spread10y2y": spread_10y2y, "spread10y3m": spread_10y3m, "real10y": real_hist, "breakeven10y": bei_hist},
        "note": "FRED 美国国债固定期限收益率；实际利率为 DFII10，盈亏平衡通胀为 T10YIE（非中国 PPI 代理）",
    }


def real_rates(compare_window="1M"):
    """FRED 全期限真实曲线 + 同窗口真实基准 + 真实 TIPS / BEI。"""
    jobs = {sid for _, sid in FRED_TENORS} | {"DFII10", "T10YIE"}
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = dict(zip(jobs, pool.map(_fred_series, jobs)))
    payload = _build_fred_rates(results, compare_window)
    if payload:
        return payload
    # FRED 临时失败时只保留 AKShare 的四个真实期限点，不插值冒充真实期限。
    ak = get_ak()
    if ak is None:
        return {"source": "unavailable", "tenors": [t for t, _ in FRED_TENORS], "current": [], "note": "美债数据源暂不可用"}
    try:
        path = os.path.join(CACHE_DIR, "akshare_rates_latest.json")
        cached = _json_load(path)
        rows = cached.get("rows") if cached else None
        if not rows or _cache_age_hours(path) >= 24:
            rows = ak.bond_zh_us_rate().to_dict("records")
            _json_dump(path, {"rows": rows, "fetchedAt": datetime.now().isoformat()})
        latest = next((r for r in reversed(rows) if _valid_num(r.get("美国国债收益率10年")) and _valid_num(r.get("美国国债收益率2年"))), None)
        if latest:
            tenors = ["2Y", "5Y", "10Y", "30Y"]
            cur = [latest.get(f"美国国债收益率{t.replace('Y', '年')}") for t in tenors]
            return {"source": "real_akshare_partial", "asOf": _date_str(latest.get("日期")), "tenors": tenors, "current": cur, "baseline": [None] * 4, "deltaBp": [None] * 4, "spread10y2y": round(cur[2] - cur[0], 3), "spread10y3m": None, "real10y": None, "breakeven10y": None, "history": {}, "note": "FRED 暂不可用，仅显示 AKShare 可验证的四个期限点"}
    except Exception as e:
        print(f"[real_data] 美债备用源失败: {e}")
    return {"source": "unavailable", "tenors": [t for t, _ in FRED_TENORS], "current": [], "note": "美债数据源暂不可用"}


# ============================================================
# 2. 中国 PPI（仅用于中国工业价格，不再代理美国通胀预期）
# ============================================================


def _fetch_ak_ppi_latest():
    ak = get_ak()
    if ak is None:
        return None
    path = os.path.join(CACHE_DIR, "akshare_ppi_latest.json")
    if _cache_age_hours(path) < 48:
        cached = _json_load(path)
        if cached and "latestYoY" in cached:
            return cached["latestYoY"]
    try:
        df = ak.macro_china_ppi()
        latest = None
        for _, r in df.iterrows():
            yoy = r.get("当月同比增长")
            if _valid_num(yoy):
                latest = float(yoy)
                break
        _json_dump(path, {"latestYoY": latest, "fetchedAt": datetime.now().isoformat()})
        return latest
    except Exception as e:
        print(f"[real_data] macro_china_ppi 失败: {e}")
        cached = _json_load(path)
        return cached.get("latestYoY") if cached else None


# ============================================================
# 3. 美联储利率决议 / 美国核心宏观（东方财富经 AKShare）
# ============================================================

FOMC_MEETINGS_2026_2027 = [
    {"date": "2026-01-28", "name": "Jan FOMC"},
    {"date": "2026-03-18", "name": "Mar FOMC"},
    {"date": "2026-05-06", "name": "May FOMC"},
    {"date": "2026-06-17", "name": "Jun FOMC"},
    {"date": "2026-07-29", "name": "Jul FOMC"},
    {"date": "2026-09-16", "name": "Sep FOMC"},
    {"date": "2026-11-04", "name": "Nov FOMC"},
    {"date": "2026-12-16", "name": "Dec FOMC"},
    {"date": "2027-01-27", "name": "Jan FOMC"},
    {"date": "2027-03-17", "name": "Mar FOMC"},
]


def _ak_macro_rows(key: str, func_name: str, max_age: float = 48) -> List[dict]:
    """缓存东方财富宏观发布数据，保存最近有效记录而不是伪造预测值。"""
    path = os.path.join(CACHE_DIR, f"akshare_{key}.json")
    cached = _json_load(path)
    if cached and cached.get("rows") and _cache_age_hours(path) < max_age:
        return cached["rows"]
    ak = get_ak()
    if ak is None:
        return (cached or {}).get("rows", [])
    try:
        df = getattr(ak, func_name)()
        rows = df.to_dict("records")
        if rows:
            _json_dump(path, {"rows": rows, "fetchedAt": datetime.now().isoformat()})
        return rows
    except Exception as e:
        print(f"[real_data] {func_name} 失败: {e}")
        return (cached or {}).get("rows", [])


def _num(v):
    try:
        f = float(v)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


# 美国核心经济数据：事件名匹配（百度经济日历口径，含公布/预期/前值/日期/时间）
_ECON_MATCHERS = [
    ("非农就业 NFP", "万人", lambda ev: ("非农就业人口变动" in ev and "季调后" in ev)),
    ("失业率", "%", lambda ev: ("失业率:U3:季调" in ev)),
    ("核心 CPI MoM", "%", lambda ev: ("核心CPI" in ev and "季调:环比" in ev)),
    ("ISM 制造业 PMI", "", lambda ev: bool(re.fullmatch(r"美国\d+月ISM制造业PMI", ev))),
    ("零售销售 MoM", "%", lambda ev: bool(re.fullmatch(r"美国\d+月零售销售月率\(%\)", ev))),
]


def _baidu_fetch_day(d: date) -> List[dict]:
    ak = get_ak()
    if ak is None:
        return []
    try:
        df = ak.news_economic_baidu(date=d.strftime("%Y%m%d"))
        return df.to_dict("records") if df is not None else []
    except Exception as e:
        print(f"[real_data] baidu_calendar {d} 失败: {e}")
        return []


def _baidu_econ_releases() -> Tuple[List[dict], Optional[str], Optional[str]]:
    """美国核心数据从百度经济日历抓取"最近一次已公布"与"下一次日程"。
    只使用日历原始记录（公布/预期/前值/日期/时间），不做插值或推算；整轮结果缓存 8 小时。"""
    path = os.path.join(CACHE_DIR, "baidu_econ_scan.json")
    cached = _json_load(path)
    if cached and _cache_age_hours(path) < 8 and cached.get("releases"):
        return cached["releases"], cached.get("fetchedAt"), None

    today = date.today()
    days = []
    for k in range(0, 41):
        d = today - timedelta(days=k)
        if d.weekday() < 5:
            days.append(d)
    for k in range(1, 41):
        d = today + timedelta(days=k)
        if d.weekday() < 5:
            days.append(d)

    all_rows = []
    try:
        with ThreadPoolExecutor(max_workers=8) as pool:
            for part in pool.map(_baidu_fetch_day, days):
                if part:
                    all_rows.extend(part)
    except Exception as e:
        print(f"[real_data] baidu scan 失败: {e}")

    releases = []
    for name, unit, match in _ECON_MATCHERS:
        hits = []
        seen = set()
        for r in all_rows:
            if "美国" not in str(r.get("地区", "")):
                continue
            ev = str(r.get("事件", "")).strip()
            if not match(ev):
                continue
            ds = _date_str(r.get("日期"))
            if not ds:
                continue
            tm = str(r.get("时间") or "")[:5]
            key = (ds, tm, ev)
            if key in seen:
                continue
            seen.add(key)
            hits.append({
                "date": ds, "time": tm, "event": ev,
                "actual": _num(r.get("公布")),
                "consensus": _num(r.get("预期")),
                "previous": _num(r.get("前值")),
            })
        hits.sort(key=lambda x: (x["date"], x["time"]))
        released = [h for h in hits if h["actual"] is not None and h["date"] <= today.isoformat()]
        upcoming = [h for h in hits if h["date"] > today.isoformat()]
        last = released[-1] if released else None
        nxt = upcoming[0] if upcoming else None
        if not last:
            releases.append({
                "name": name, "unit": unit, "event": None, "note": "日历源暂未返回该指标",
                "lastReleaseDate": None, "lastReleaseTime": None,
                "nextReleaseDate": nxt["date"] if nxt else None,
                "nextReleaseTime": nxt["time"] if nxt else None,
                "nextConsensus": nxt["consensus"] if nxt else None,
                "previous": None, "consensus": None, "actual": None,
                "surprise": None, "staleDays": None, "hawkish": None,
            })
            continue
        surprise = round(last["actual"] - last["consensus"], 2) if last["consensus"] is not None else None
        try:
            stale_days = (today - date.fromisoformat(last["date"])).days
        except Exception:
            stale_days = None
        releases.append({
            "name": name, "unit": unit, "event": last["event"],
            "lastReleaseDate": last["date"], "lastReleaseTime": last["time"],
            "nextReleaseDate": nxt["date"] if nxt else None,
            "nextReleaseTime": nxt["time"] if nxt else None,
            "nextConsensus": nxt["consensus"] if nxt else None,
            "previous": last["previous"], "consensus": last["consensus"], "actual": last["actual"],
            "surprise": surprise,
            "hawkish": (surprise < 0 if name == "失业率" else surprise > 0) if surprise is not None else None,
            "staleDays": stale_days,
            "source": "baidu_econ_calendar",
        })

    fetched_at = datetime.now().isoformat()
    if all_rows:
        _json_dump(path, {"releases": releases, "fetchedAt": fetched_at})
        return releases, fetched_at, None
    if cached:
        return cached.get("releases", []), cached.get("fetchedAt"), "日历源不可用，沿用上次缓存"
    return releases, fetched_at, "日历源暂不可用"


def _fed_funds_history() -> List[dict]:
    """FRED DFEDTARU：联邦基金目标区间上限（日频，按变动去重为阶梯）。"""
    rows = _fred_series("DFEDTARU") or []
    out, prev = [], None
    for r in rows:
        v = r.get("value")
        if not isinstance(v, (int, float)) or not math.isfinite(v):
            continue
        if prev is None or abs(v - prev) > 1e-9:
            out.append({"date": r["date"], "rate": round(float(v), 2)})
            prev = v
    return out[-30:]


def real_fed(rates_real=None):
    """广义美元指数、真实政策利率与经济数据；无期货隐含概率时不猜测。"""
    fed_hist = _fed_funds_history()
    current_ffr = fed_hist[-1]["rate"] if fed_hist else None
    usd_rows = _fred_series("DTWEXBGS") or []
    usd_rows = [r for r in usd_rows if r.get("date") >= (date.today() - timedelta(days=110)).isoformat()]
    dxy_series = [{"date": r["date"], "dxy": round(r["value"], 3)} for r in usd_rows]
    usd_current = dxy_series[-1]["dxy"] if dxy_series else None
    usd_week = round(dxy_series[-1]["dxy"] - dxy_series[-6]["dxy"], 3) if len(dxy_series) > 5 else None
    tenors = (rates_real or {}).get("tenors") or []
    current = (rates_real or {}).get("current") or []
    current_2y = current[tenors.index("2Y")] if "2Y" in tenors and tenors.index("2Y") < len(current) else None

    today = date.today()
    fomc_out = [{"date": m["date"], "name": m["name"], "daysTo": (date.fromisoformat(m["date"]) - today).days, "impliedRateTargetPct": None, "hikeProbPct": None, "cutProbPct": None, "holdProbPct": None, "confidence": "calendar_only_no_cme_feed"} for m in FOMC_MEETINGS_2026_2027 if date.fromisoformat(m["date"]) >= today]
    releases, feed_at, econ_note = _baidu_econ_releases()
    return {
        "source": "real_fred_broad_usd_baidu_calendar",
        "asOf": dxy_series[-1]["date"] if dxy_series else datetime.now().strftime("%Y-%m-%d"),
        "econFeedFetchedAt": feed_at,
        "econNote": econ_note,
        "dxyCurrent": usd_current,
        "dxyChange1W": usd_week,
        "dxyDriver": "广义贸易加权美元 · 非 ICE DXY",
        "usdLabel": "FRED 广义美元指数",
        "dxySeries": dxy_series,
        "eur2ySpreadSeries": [],
        "current2yPct": current_2y,
        "fomcMeetings": fomc_out,
        "nextFomcDays": fomc_out[0]["daysTo"] if fomc_out else None,
        "econReleases": releases,
        "fedFundsRateLatest": current_ffr,
        "fedHistory": fed_hist[-16:],
        "fedHistoryCount": len(fed_hist),
        "note": "美元为 FRED DTWEXBGS 广义指数；政策利率为 FRED DFEDTARU 目标区间上限；经济数据来自百度经济日历(公布/预期/前值)，发布日与下期时间均为日历原始记录；未接 CME FedWatch，故不提供虚构隐含概率",
    }


# ============================================================
# 4. ICE BofA 信用 OAS（FRED 官方数据，单位由 % 转为 bp）
# ============================================================

CREDIT_SERIES = [
    ("BBB", "BAMLC0A4CBBB"), ("BB", "BAMLH0A1HYBB"),
    ("B", "BAMLH0A2HYB"), ("CCC", "BAMLH0A3HYC"),
    ("IG", "BAMLC0A0CM"), ("HY", "BAMLH0A0HYM2"),
]


def real_credit(compare_window="1M"):
    days = {"1W": 7, "1M": 31, "3M": 92, "1Y": 365}.get(compare_window, 31)
    with ThreadPoolExecutor(max_workers=5) as pool:
        rows = list(pool.map(_fred_series, [sid for _, sid in CREDIT_SERIES]))
    buckets = []
    for (bucket, _sid), hist in zip(CREDIT_SERIES, rows):
        if not hist:
            continue
        latest = hist[-1]
        target = (date.today() - timedelta(days=days)).isoformat()
        past = [r for r in hist if r["date"] <= target]
        base = past[-1]["value"] if past else None
        cutoff = (date.today() - timedelta(days=365 * 3)).isoformat()
        pool3 = [r["value"] * 100 for r in hist if r["date"] >= cutoff]
        pct = round(sum(v <= latest["value"] * 100 for v in pool3) / len(pool3) * 100, 1) if len(pool3) >= 30 else None
        buckets.append({"bucket": bucket, "currentBp": round(latest["value"] * 100, 1), "deltaBpVsCompare": round((latest["value"] - base) * 100, 1) if base is not None else None, "percentile3y": pct, "severity": "stress" if (pct or 0) >= 75 else ("warn" if (pct or 0) >= 50 else "safe"), "asOf": latest["date"]})
    if not buckets:
        return {"source": "unavailable", "creditState": "数据暂不可用", "buckets": [], "issuers": []}
    hy = next((b for b in buckets if b["bucket"] == "HY"), None)
    pct = (hy or {}).get("percentile3y")
    state = "高收益利差高位 · 控风险" if (pct or 0) >= 75 else ("信用利差温和 · 常规风险预算" if (pct or 0) < 50 else "信用中性 · 关注低评级")
    return {"source": "real_fred_ice_bofa_oas", "asOf": buckets[0]["asOf"], "creditState": state, "buckets": buckets, "issuers": [], "note": "FRED / ICE BofA 美国公司债期权调整利差；指数为评级组合，不是单一发行人债券"}


# ============================================================
# 5. 中国需求动能 + 交易所库存 / 仓单（不使用合成行业轨迹）
# ============================================================

def _fetch_ak_gyzjz():
    rows = _ak_macro_rows("china_industry", "macro_china_gyzjz")
    out = []
    for r in rows:
        if _valid_num(r.get("同比增长")):
            out.append({"month": str(r.get("月份", "")), "yoy": float(r["同比增长"]), "cum": float(r["累计增长"]) if _valid_num(r.get("累计增长")) else None})
    return out


def real_china_cycle():
    """中国需求、价格、信用：月度真实序列，最新值优先而非末行。"""
    with ThreadPoolExecutor(max_workers=4) as pool:
        f_pmi = pool.submit(_ak_macro_rows, "china_pmi", "macro_china_pmi")
        f_cpi = pool.submit(_ak_macro_rows, "china_cpi", "macro_china_cpi")
        f_credit = pool.submit(_ak_macro_rows, "china_credit", "macro_china_shrzgm")
        f_g = pool.submit(_fetch_ak_gyzjz)
        pmi, cpi, credit, gyzjz = f_pmi.result(), f_cpi.result(), f_credit.result(), f_g.result()
    pmi_hist = []
    for r in pmi:
        if _valid_num(r.get("制造业-指数")):
            m = str(r.get("月份", "")).replace("年", "-").replace("月份", "")
            pmi_hist.append({"month": m, "value": float(r["制造业-指数"]), "nonManufacturing": float(r["非制造业-指数"]) if _valid_num(r.get("非制造业-指数")) else None})
    pmi_hist = sorted(pmi_hist, key=lambda x: x["month"])[-24:]
    cpi_latest = next((float(r["全国-同比增长"]) for r in cpi if _valid_num(r.get("全国-同比增长"))), None)
    credit_hist = []
    for r in credit:
        m = str(r.get("月份", ""))
        if len(m) == 6 and _valid_num(r.get("社会融资规模增量")):
            credit_hist.append({"month": m[:4] + "-" + m[4:], "value": float(r["社会融资规模增量"]) / 10000})
    credit_hist = credit_hist[-24:]
    credit_yoy = None
    if len(credit_hist) >= 13 and credit_hist[-13]["value"]:
        credit_yoy = round((credit_hist[-1]["value"] / credit_hist[-13]["value"] - 1) * 100, 2)
    return {"source": "real_akshare_china_macro", "asOf": pmi_hist[-1]["month"] if pmi_hist else None, "pmi": pmi_hist[-1]["value"] if pmi_hist else None, "pmiPrev": pmi_hist[-2]["value"] if len(pmi_hist) > 1 else None, "pmiHistory": pmi_hist, "cpiYoY": cpi_latest, "socialFinancingYi": credit_hist[-1]["value"] if credit_hist else None, "socialFinancingYoY": credit_yoy, "creditHistory": credit_hist, "industrialProductionYoY": gyzjz[-1]["yoy"] if gyzjz else None, "ppiYoY": _fetch_ak_ppi_latest()}


INVENTORY_SYMBOLS = [
    ("CU", "沪铜", "有色金属"), ("AL", "沪铝", "有色金属"),
    ("RB", "螺纹钢", "黑色系"), ("I", "铁矿石", "黑色系"),
    ("TA", "PTA", "能源化工"), ("MA", "甲醇", "能源化工"),
    ("M", "豆粕", "油脂油料"), ("Y", "豆油", "油脂油料"),
    ("C", "玉米", "农副软商"), ("SR", "白糖", "农副软商"),
    ("SA", "纯碱", "新能源/建材"), ("LC", "碳酸锂", "新能源/建材"),
]


def _warehouse_inventory(symbol: str, name: str) -> Optional[dict]:
    """
    优先读 data/ts/wr/receipt.jsonl (每天 16:30 自动刷新，单一可信源)
    receipt.jsonl 没有时再 fallback AKShare futures_inventory_em
    最后 fallback 旧 macro_cache/warehouse_*.json (已废弃)
    """
    WR_DIR = os.path.join(BASE_DIR, "data", "ts", "wr")
    receipt_path = os.path.join(WR_DIR, "receipt.jsonl")

    # 方案 A: receipt.jsonl 新数据源
    if os.path.exists(receipt_path):
        rows = []
        try:
            with open(receipt_path, "r", encoding="utf-8") as f:
                last_q = None
                for line in f:
                    line = line.strip()
                    if not line: continue
                    try:
                        r = json.loads(line)
                    except: continue
                    if r.get("c", "").upper() != symbol.upper(): continue
                    d = r.get("d", "")
                    q = r.get("q")
                    ch = r.get("ch", 0)
                    if d and q is not None:
                        rows.append({"date": d, "value": float(q), "change": float(ch) if ch is not None else None})
                        last_q = float(q)
            if rows:
                return {
                    "symbol": symbol, "name": name, "rows": rows, "version": 3,
                    "fetchedAt": datetime.now().isoformat(), "source": "receipt.jsonl"
                }
        except Exception as e:
            print(f"[real_data] {symbol} receipt.jsonl 读取失败: {e}")

    # 方案 B: fallback 旧 macro_cache/warehouse_*.json (还剩 12 个文件)
    path = os.path.join(CACHE_DIR, f"warehouse_{symbol.lower()}.json")
    cached = _json_load(path)
    if cached and cached.get("rows") and _cache_age_hours(path) < 24:
        return cached

    # 方案 C: 直接 AKShare 抓 (最后兜底)
    ak = get_ak()
    if ak is None:
        return cached
    try:
        df = ak.futures_inventory_em(symbol=name)
        rows = []
        for _, r in df.iterrows():
            if _valid_num(r.get("库存")) and r.get("日期"):
                rows.append({"date": _date_str(r["日期"]), "value": float(r["库存"]), "change": float(r["增减"]) if _valid_num(r.get("增减")) else None})
        if rows:
            payload = {"symbol": symbol, "name": name, "rows": rows, "version": 2, "fetchedAt": datetime.now().isoformat()}
            _json_dump(path, payload)
            return payload
    except Exception as e:
        print(f"[real_data] {name} 库存失败: {e}")
    return cached


def real_inventory(mode="real"):
    """仓单历史归一化为指数；不同物理单位不直接相加。"""
    with ThreadPoolExecutor(max_workers=6) as pool:
        raw = list(pool.map(lambda x: _warehouse_inventory(x[0], x[1]), INVENTORY_SYMBOLS))
    sectors = {}
    for (symbol, _name, sector), data in zip(INVENTORY_SYMBOLS, raw):
        rows = (data or {}).get("rows") or []
        if len(rows) < 2:
            continue
        latest, previous = rows[-1], rows[-2]
        change_pct = round((latest["value"] / previous["value"] - 1) * 100, 2) if previous["value"] else None
        # 近20个交易日相对比较，避免近月交割造成的极端值决定整个窗口基准
        base = rows[-21]["value"] if len(rows) >= 21 and rows[-21]["value"] > 0 else next((r["value"] for r in rows[-66:] if r["value"] > 0), None)
        history = [{"date": r["date"], "value": round(r["value"] / base * 100, 2) if base else None, "inventory": r["value"]} for r in rows[-21:]]
        item = {"symbol": symbol, "name": data.get("name", _name), "inventory": latest["value"], "inventoryDate": latest["date"], "dailyChangePct": change_pct, "dailyChange": latest.get("change"), "history": history}
        sec = sectors.setdefault(sector, {"name": sector, "mappedSector": sector, "mappedSymbols": [], "items": [], "history": {}})
        sec["mappedSymbols"].append(symbol)
        sec["items"].append(item)
        for point in history:
            sec["history"].setdefault(point["date"], []).append(point["value"])
    out = []
    for sec in sectors.values():
        history = [{"date": d, "value": round(sum(vals) / len(vals), 2), "coverage": len(vals)} for d, vals in sorted(sec["history"].items()) if vals]
        latest, first = history[-1]["value"], history[0]["value"]
        delta = round(latest - first, 2) if first else None
        sec["history"] = history
        sec["nbsCode"] = sec["name"]
        sec["phase"] = "仓单回升" if (delta or 0) > 2 else ("仓单下降" if (delta or 0) < -2 else "仓单平稳")
        sec["changePct"] = delta
        sec["coverage"] = len(sec["items"])
        out.append(sec)
    cycle = real_china_cycle()
    return {"source": "real_eastmoney_warehouse_akshare_china", "asOf": max((x["inventoryDate"] for sec in out for x in sec["items"]), default=date.today().isoformat()), "mode": "warehouse_index", "chartType": "warehouse_normalized", "industries": out, "chinaCycle": cycle, "demandYoY": cycle.get("industrialProductionYoY"), "ppiYoY": cycle.get("ppiYoY"), "note": "库存为东方财富期货库存/仓单；每品种以近20交易日窗口首日=100归一化后板块等权，仅作方向比较，不可跨品种相加，也不等同统计局全社会工业库存。"}
