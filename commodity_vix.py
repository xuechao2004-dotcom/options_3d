import json
import glob
import math
import os
import threading
import time
import urllib.request
from datetime import datetime, timedelta
from typing import Callable, Dict, List, Optional, Tuple

from maintenance import safe_io


# 8766 不可达时的静态板块参考权重（按国内商品期权流动性分层）
FALLBACK_WEIGHTS = {
    "AU": 8.5, "AG": 6.0, "CU": 8.0, "AL": 4.5, "ZN": 3.5, "NI": 3.5,
    "SC": 7.5, "TA": 4.5, "MA": 4.5, "PP": 3.0, "L": 2.5, "RU": 3.5, "FU": 2.5,
    "I": 6.5, "RB": 6.0, "HC": 3.0, "JM": 3.5, "J": 2.5,
    "P": 5.0, "M": 5.5, "Y": 4.0, "OI": 3.0, "RM": 3.0,
    "SR": 3.5, "CF": 3.5, "C": 3.0, "LH": 2.5, "AP": 2.0,
    "SA": 4.0, "FG": 3.5, "LC": 4.5, "SI": 2.5,
}


# ==================== 品种交易时段（日盘 + 各自夜盘收盘时间） ====================
# 日盘统一：09:00-10:15、10:30-11:30、13:30-15:00
DAY_WINDOWS = [((9, 0), (10, 15)), ((10, 30), (11, 30)), ((13, 30), (15, 0))]

# 夜盘 21:00 开盘，按品种收盘时间分组；无夜盘品种不列入
NIGHT_CLOSE = {
    # 23:00 收盘
    "P": "23:00", "M": "23:00", "Y": "23:00", "A": "23:00", "B": "23:00",
    "RM": "23:00", "OI": "23:00",
    "I": "23:00", "JM": "23:00", "J": "23:00",
    "L": "23:00", "V": "23:00", "PP": "23:00", "PG": "23:00", "EB": "23:00",
    "EG": "23:00", "BZ": "23:00",
    "SR": "23:00", "CF": "23:00", "TA": "23:00", "MA": "23:00", "PF": "23:00",
    "PX": "23:00", "SH": "23:00", "SA": "23:00", "FG": "23:00", "UR": "23:00",
    "PR": "23:00",
    "RU": "23:00", "RB": "23:00", "BU": "23:00", "BR": "23:00", "FU": "23:00",
    "HC": "23:00", "SP": "23:00", "SS": "23:00",
    "NR": "23:00", "SI": "23:00", "LC": "23:00", "PS": "23:00",
    # 次日 01:00 收盘（有色金属）
    "CU": "01:00", "AL": "01:00", "ZN": "01:00", "PB": "01:00", "NI": "01:00",
    "SN": "01:00", "AO": "01:00", "BC": "01:00", "AD": "01:00",
    # 次日 02:30 收盘（贵金属 / 原油系）
    "AU": "02:30", "AG": "02:30", "SC": "02:30", "LU": "02:30",
    # 无夜盘：C, CS, JD, LH, LG, PK, AP, SM, SF, CJ
}


def _hm_minutes(hhmm: str) -> int:
    return int(hhmm[:2]) * 60 + int(hhmm[3:5])


def classify_series_session(ts: str) -> str:
    """按 HH:MM 分类交易会话；非有效交易时段返回 off（用于清洗盘后空心点）。"""
    try:
        t = _hm_minutes(str(ts))
    except Exception:
        return "off"
    if t >= 21 * 60 or t <= 2 * 60 + 30:
        return "night"
    if 9 * 60 <= t <= 10 * 60 + 15:
        return "am1"
    if 10 * 60 + 30 <= t <= 11 * 60 + 30:
        return "am2"
    if 13 * 60 + 30 <= t <= 15 * 60:
        return "pm"
    return "off"


def _series_offset(ts: str) -> int:
    """分时排序键：夜盘 21:00 起算，日盘 09:00-15:00 排在夜盘之后。"""
    try:
        total = _hm_minutes(str(ts))
    except Exception:
        return 0
    return total - 21 * 60 if total >= 20 * 60 + 50 else 180 + total


def _at(d, hm: Tuple[int, int]) -> datetime:
    return datetime(d.year, d.month, d.day, hm[0], hm[1])


def symbol_intervals_on_date(
    sym: str,
    d,
    is_trading_day_fn: Callable,
    night_closed_eve_fn: Optional[Callable] = None,
) -> List[Tuple[datetime, datetime]]:
    """某品种在日期 d 开盘的日盘/夜盘区间（夜盘可能跨到次日凌晨）。

    night_closed_eve_fn(d) 为 True 时（节假日前一交易日当晚）跳过夜盘区间。
    """
    if not is_trading_day_fn(d):
        return []
    out = [(_at(d, a), _at(d, b)) for a, b in DAY_WINDOWS]
    if night_closed_eve_fn is not None and night_closed_eve_fn(d):
        return out
    close_s = NIGHT_CLOSE.get(sym)
    if close_s:
        cm = _hm_minutes(close_s)
        start = _at(d, (21, 0))
        if cm >= 21 * 60:
            end = _at(d, (cm // 60, cm % 60))
        else:
            nd = d + timedelta(days=1)
            end = _at(nd, (cm // 60, cm % 60))
        out.append((start, end))
    return out


def is_symbol_open(
    sym: str,
    now: datetime,
    is_trading_day_fn: Callable,
    night_closed_eve_fn: Optional[Callable] = None,
) -> bool:
    """判断某品种当前是否处于自身交易时段（跟随各品种夜盘收盘时间）"""
    today = now.date()
    for s, e in symbol_intervals_on_date(sym, today, is_trading_day_fn, night_closed_eve_fn):
        if s <= now < e:
            return True
    # 昨日夜盘跨夜段（今日凌晨 00:00 之后）
    for s, e in symbol_intervals_on_date(sym, today - timedelta(days=1), is_trading_day_fn, night_closed_eve_fn):
        if s <= now < e:
            return True
    return False


def market_session_summary(
    catalog: List[dict],
    now: Optional[datetime] = None,
    is_trading_day_fn: Optional[Callable] = None,
    horizon_days: int = 4,
    night_closed_eve_fn: Optional[Callable] = None,
) -> dict:
    """全市场交易时段快照：状态、开市品种数、下次开盘/收盘时间"""
    now = now or datetime.now()
    is_td = is_trading_day_fn or (lambda d: d.weekday() < 5)
    open_syms = [it["symbol"] for it in catalog if is_symbol_open(it["symbol"], now, is_td, night_closed_eve_fn)]

    intervals: List[Tuple[datetime, datetime]] = []
    for off in range(-1, horizon_days + 1):
        d = (now + timedelta(days=off)).date()
        for it in catalog:
            intervals.extend(symbol_intervals_on_date(it["symbol"], d, is_td, night_closed_eve_fn))
    intervals.sort(key=lambda x: x[0])

    merged: List[List[datetime]] = []
    for s, e in intervals:
        if merged and s <= merged[-1][1]:
            if e > merged[-1][1]:
                merged[-1][1] = e
        else:
            merged.append([s, e])

    next_open = next_close = None
    for s, e in merged:
        if s <= now < e:
            next_close = e
        if s > now and next_open is None:
            next_open = s
        if next_open and next_close:
            break

    return {
        "phase": "OPEN" if open_syms else "CLOSED",
        "openCount": len(open_syms),
        "totalCount": len(catalog),
        "nextOpen": next_open.strftime("%m-%d %H:%M") if next_open else None,
        "nextClose": next_close.strftime("%m-%d %H:%M") if next_close else None,
        "serverTime": now.strftime("%Y-%m-%d %H:%M:%S"),
        "serverClock": now.strftime("%H:%M:%S"),
    }


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _b76_price(F: float, K: float, T: float, r: float, sigma: float, is_call: bool) -> float:
    t = max(T, 1e-5)
    s = max(sigma, 1e-4)
    sq = s * math.sqrt(t)
    d1 = (math.log(F / K) + 0.5 * s * s * t) / sq
    d2 = d1 - sq
    df = math.exp(-r * t)
    if is_call:
        return df * (F * _norm_cdf(d1) - K * _norm_cdf(d2))
    return df * (K * _norm_cdf(-d2) - F * _norm_cdf(-d1))


def compute_slice_cboe_variance(expiry: dict, r: float = 0.018) -> Tuple[Optional[float], str]:
    """单个到期月的 CBOE 无模型方差 sigma^2。

    options_bridge 的 strike 行只保留 OTM 一侧（K>=F 为 Call，K<F 为 Put），
    因此直接取该行 bidPx/askPx 中间价作为 Q(K)；缺失时用该行 iv 经 B76 合成。
    """
    F = float(expiry.get("forward") or 0.0)
    dte = float(expiry.get("dte") or 0.0)
    T = max(dte, 0.5) / 365.0
    strikes = expiry.get("strikes") or []
    if F <= 0 or len(strikes) < 3:
        return None, "insufficient"

    rows = sorted(
        [s for s in strikes if float(s.get("strike") or 0) > 0],
        key=lambda x: float(x["strike"])
    )
    ks = [float(s["strike"]) for s in rows]

    k0_idx = 0
    for idx, k in enumerate(ks):
        if k <= F:
            k0_idx = idx
    K0 = ks[k0_idx]

    otm_pts = []
    used_raw_quote = 0
    for s in rows:
        K = float(s["strike"])
        iv = float(s.get("iv") or 0.0)
        is_call = K >= K0
        q_val = None

        bid = float(s.get("bidPx") or 0.0)
        ask = float(s.get("askPx") or 0.0)
        if bid > 0 and ask > 0 and ask >= bid:
            q_val = 0.5 * (bid + ask)
            used_raw_quote += 1
        elif iv > 0.01 and iv <= 3.0:
            q_val = _b76_price(F, K, T, r, iv, is_call)

        if q_val and float(q_val) > 0:
            otm_pts.append((K, float(q_val), iv))

    if len(otm_pts) >= 5:
        df_inv = math.exp(r * T)
        contrib = 0.0
        n = len(otm_pts)
        for i, (K, Q, _) in enumerate(otm_pts):
            if i == 0:
                dK = otm_pts[1][0] - otm_pts[0][0]
            elif i == n - 1:
                dK = otm_pts[-1][0] - otm_pts[-2][0]
            else:
                dK = 0.5 * (otm_pts[i + 1][0] - otm_pts[i - 1][0])
            if dK > 0:
                contrib += (dK / (K * K)) * df_inv * Q

        sigma2 = (2.0 / T) * contrib - (1.0 / T) * ((F / K0 - 1.0) ** 2)
        if 0.0004 <= sigma2 <= 9.0:
            method = "cboe_raw" if used_raw_quote >= len(otm_pts) * 0.6 else "cboe_synth"
            return sigma2, method

    atm_row = min(rows, key=lambda x: abs(float(x["strike"]) - F))
    atm_iv = float(atm_row.get("iv") or 0.0)
    if 0.02 <= atm_iv <= 2.5:
        return atm_iv * atm_iv, "atm_fallback"
    return None, "failed"


def compute_symbol_vix30(surface_payload: dict) -> Optional[dict]:
    """参照 CBOE VIX 30 日恒定期限插值，计算单品种 VIX（百分比数值）。"""
    expiries = surface_payload.get("expiries") or []
    r = float(surface_payload.get("riskFreeRate") or 0.018)

    valid = [e for e in expiries if float(e.get("dte") or 0) >= 7]
    if not valid:
        valid = [e for e in expiries if float(e.get("dte") or 0) >= 2]
    if not valid:
        return None
    valid.sort(key=lambda x: float(x["dte"]))

    near_ex, next_ex = None, None
    for i in range(len(valid) - 1):
        if float(valid[i]["dte"]) <= 30.0 <= float(valid[i + 1]["dte"]):
            near_ex, next_ex = valid[i], valid[i + 1]
            break
    if near_ex is None:
        near_ex = valid[0]
        next_ex = valid[1] if len(valid) > 1 else valid[0]

    v1, m1 = compute_slice_cboe_variance(near_ex, r)
    if v1 is None:
        return None

    T30 = 30.0 / 365.0
    T1 = float(near_ex["dte"]) / 365.0

    if next_ex is near_ex:
        vix_val = 100.0 * math.sqrt(v1)
        method = m1
    else:
        v2, m2 = compute_slice_cboe_variance(next_ex, r)
        T2 = float(next_ex["dte"]) / 365.0
        if v2 is None or abs(T2 - T1) < 1e-5:
            vix_val = 100.0 * math.sqrt(v1)
            method = m1
        elif T1 <= T30 <= T2:
            var30 = (T1 * v1 * (T2 - T30) / (T2 - T1) + T2 * v2 * (T30 - T1) / (T2 - T1)) / T30
            vix_val = 100.0 * math.sqrt(max(1e-6, var30))
            method = m1 if m1 == m2 else "cboe_mixed"
        else:
            vix_val = 100.0 * math.sqrt(v1)
            method = f"{m1}_clamped"

    hv20_raw = float((surface_payload.get("hv") or {}).get("hv20") or 0.0)
    return {
        "symbol": surface_payload.get("symbol"),
        "name": surface_payload.get("name", ""),
        "exchange": surface_payload.get("exchange", ""),
        "vix": round(vix_val, 2),
        "nearContract": near_ex.get("contract"),
        "nearDte": int(near_ex.get("dte") or 0),
        "nextContract": next_ex.get("contract"),
        "nextDte": int(next_ex.get("dte") or 0),
        "method": method,
        "hv20": round(hv20_raw * 100.0, 2) if hv20_raw > 0 else None,
    }


class CommodityVixScheduler:
    """低优先级后台全量 VIX 定时计算器。

    - 绝不阻塞 /api/surface 交互请求（interactive_inflight 主动让路）
    - 全量轮询间隔可配置（options_bridge 当前设为 5 分钟），逐品种温和节流
    - 落盘 vix_snapshots/YYYY-MM-DD.jsonl
    """

    def __init__(
        self,
        symbol_catalog: List[dict],
        fetch_surface_fn: Callable[[str, bool], Optional[dict]],
        flow_bridge_url: str = "http://127.0.0.1:8766",
        interval_sec: int = 600,
        pace_sec: float = 0.45,
        snapshot_dir: str = "vix_snapshots",
        is_trading_day_fn: Optional[Callable] = None,
        night_closed_eve_fn: Optional[Callable] = None,
    ):
        self.symbol_catalog = symbol_catalog
        self.fetch_surface_fn = fetch_surface_fn
        self.flow_bridge_url = flow_bridge_url.rstrip("/")
        self.interval_sec = max(120, int(interval_sec))
        self.pace_sec = pace_sec
        self.snapshot_dir = snapshot_dir
        self.is_trading_day_fn = is_trading_day_fn or (lambda d: d.weekday() < 5)
        self.night_closed_eve_fn = night_closed_eve_fn
        os.makedirs(self.snapshot_dir, exist_ok=True)

        self._lock = threading.Lock()
        self._interactive_inflight = 0
        self._trigger_event = threading.Event()
        self._stop_event = threading.Event()
        self._force_scan = False
        self._session_cache: Tuple[float, Optional[dict]] = (0.0, None)

        self.scanning = False
        self.progress_done = 0
        self.progress_total = len(symbol_catalog)
        self.last_scan_started = None
        self.last_scan_finished = None
        self.prev_vix_map: Dict[str, float] = {}
        self.eod_components: Dict[str, dict] = {}
        self.eod_date = ""
        self.latest_payload: Optional[dict] = None
        self.intraday_history: List[dict] = []
        self.history_date = ""
        self.snapshot_date = ""
        self._close_done = set()

        self._load_today_history()
        self._load_latest_payload()
        self._load_eod_baseline()
        self._thread = threading.Thread(target=self._loop, name="CommodityVixWorker", daemon=True)

    def start(self):
        self._thread.start()

    def trigger_now(self, force: bool = True):
        """手动触发：force=True 时忽略交易时段，全量扫描全部品种"""
        self._force_scan = bool(force)
        self._trigger_event.set()

    def begin_interactive(self):
        with self._lock:
            self._interactive_inflight += 1

    def end_interactive(self):
        with self._lock:
            self._interactive_inflight = max(0, self._interactive_inflight - 1)

    def _wait_for_interactive_idle(self, max_wait: float = 12.0):
        waited = 0.0
        while waited < max_wait and not self._stop_event.is_set():
            with self._lock:
                busy = self._interactive_inflight > 0
            if not busy:
                return
            time.sleep(0.4)
            waited += 0.4

    def _fetch_flow_weights(self) -> Tuple[Dict[str, float], str]:
        try:
            req = urllib.request.Request(f"{self.flow_bridge_url}/api/flow?granularity=5&metric=deposit2x", method="GET")
            with urllib.request.urlopen(req, timeout=2.0) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            syms = data.get("symbols") or []
            raw = {s["symbol"].upper(): max(0.05, float(s.get("totalCapYi") or 0.05)) for s in syms if s.get("symbol")}
            if raw:
                return raw, "flow_deposit_2x"
        except Exception:
            pass
        return dict(FALLBACK_WEIGHTS), "static_liquidity"

    @staticmethod
    def _normalize_capped(raw: Dict[str, float], keys: List[str], cap: float = 0.10) -> Dict[str, float]:
        sub = {k: max(0.05, float(raw.get(k, 1.0))) for k in keys}
        tot = sum(sub.values()) or 1.0
        w = {k: v / tot for k, v in sub.items()}
        for _ in range(4):
            excess = 0.0
            free = []
            for k, v in w.items():
                if v > cap:
                    excess += v - cap
                    w[k] = cap
                else:
                    free.append(k)
            if excess <= 1e-6 or not free:
                break
            fs = sum(w[k] for k in free) or 1.0
            for k in free:
                w[k] += excess * (w[k] / fs)
        return w

    def _trading_day(self, now: Optional[datetime] = None):
        """夜盘归属下一交易日；凌晨 02:30 前归属当日（若当日非交易日则顺延）。"""
        now = now or datetime.now()
        d = now.date()
        hm = now.hour * 60 + now.minute

        def prev_td(x):
            x -= timedelta(days=1)
            for _ in range(10):
                if self.is_trading_day_fn(x):
                    return x
                x -= timedelta(days=1)
            return x

        def next_td(x):
            x += timedelta(days=1)
            for _ in range(10):
                if self.is_trading_day_fn(x):
                    return x
                x += timedelta(days=1)
            return x

        if hm >= 20 * 60 + 50:
            return next_td(d)
        if hm <= 2 * 60 + 30:
            return d if self.is_trading_day_fn(d) else next_td(d)
        return d if self.is_trading_day_fn(d) else prev_td(d)

    def _today_file(self) -> str:
        return os.path.join(self.snapshot_dir, f"{self._trading_day().strftime('%Y-%m-%d')}.jsonl")

    def _latest_payload_file(self) -> str:
        return os.path.join(self.snapshot_dir, "latest_payload.json")

    def _load_today_history(self):
        """优先当日归档；无数据时回退最近有效交易日，并清洗盘后/异常点。"""
        fp = self._today_file()
        if not (os.path.exists(fp) and os.path.getsize(fp) > 0):
            candidates = sorted(glob.glob(os.path.join(self.snapshot_dir, "????-??-??.jsonl")), reverse=True)
            fp = candidates[0] if candidates else ""
        if not fp or not os.path.exists(fp):
            return
        entries = []
        try:
            with open(fp, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    ts = str(obj.get("ts") or "")
                    if not ts:
                        continue
                    sess = str(obj.get("session") or "")
                    kind = str(obj.get("kind") or "sample")
                    if sess not in ("am1", "am2", "pm", "night", "close"):
                        sess = classify_series_session(ts)
                    # 旧版本落盘的盘后采样点（非交易时段且非收盘定格）直接丢弃
                    if sess == "off" and kind != "close":
                        continue
                    obj["session"] = sess
                    obj["kind"] = kind
                    entries.append(obj)
        except Exception:
            return
        dedup: Dict[str, dict] = {}
        for e in entries:
            dedup[str(e.get("ts"))] = e
        ordered = [dedup[k] for k in sorted(dedup.keys(), key=_series_offset)]
        self.intraday_history = ordered[-240:]
        self.history_date = str((ordered[-1].get("tradingDay") if ordered else "") or os.path.basename(fp)[:10])
        if self.intraday_history:
            last = self.intraday_history[-1]
            self.prev_vix_map = last.get("symbolVixMap") or {}

    def _load_latest_payload(self):
        fp = self._latest_payload_file()
        if os.path.exists(fp):
            try:
                with open(fp, "r", encoding="utf-8") as f:
                    data = json.load(f)
                payload = data.get("payload") or {}
                if payload.get("ready"):
                    payload.pop("scanner", None)
                    payload.pop("marketSession", None)
                    self.latest_payload = payload
                    self.snapshot_date = str(data.get("tradingDay") or data.get("snapshotDate") or payload.get("snapshotDate") or "")
                    if not self.last_scan_finished:
                        self.last_scan_finished = payload.get("timestamp")
                    return
            except Exception:
                pass
        # 兼容旧归档：无 latest_payload.json 时用最后一条分时归档重建完整快照
        if not self.intraday_history:
            return
        last = self.intraday_history[-1]
        try:
            cvix = float(last.get("cvix"))
        except Exception:
            return
        sector_of = {it["symbol"]: it.get("sector", "其他") for it in self.symbol_catalog}
        sector_map = last.get("sectors") or {}
        sectors = [
            {"sector": sec, "vix": round(float(v), 2), "weightPct": None, "count": None}
            for sec, v in sector_map.items() if isinstance(v, (int, float))
        ]
        sectors.sort(key=lambda x: x["vix"], reverse=True)
        sym_map = last.get("symbolVixMap") or {}
        components = [
            {
                "symbol": sym, "name": "", "exchange": "", "sector": sector_of.get(sym, "其他"),
                "vix": round(float(v), 2), "deltaVix": 0.0, "weightPct": None,
                "method": "persisted", "hv20": None,
            }
            for sym, v in sym_map.items() if isinstance(v, (int, float))
        ]
        components.sort(key=lambda x: x["vix"], reverse=True)
        sample_sufficient = self._payload_sample_sufficient(last)
        self.latest_payload = {
            "ready": True,
            "timestamp": (str(last.get("ts") or "") + ":00")[:8],
            "snapshotDate": str(last.get("tradingDay") or self.history_date),
            "tradingDay": str(last.get("tradingDay") or self.history_date),
            "cvix": round(cvix, 2),
            "equalVix": round(float(last.get("equalVix") or cvix), 2),
            "deltaCvix": last.get("deltaCvix") if sample_sufficient and last.get("deltaCvix") is not None else (0.0 if sample_sufficient else None),
            "regime": (last.get("regime") or self._regime_label(cvix)) if sample_sufficient else "样本不足",
            "sampleSufficient": sample_sufficient,
            "weightSource": "persisted_history",
            "coverage": str(last.get("coverage") or f"{len(components)}/{len(self.symbol_catalog)}"),
            "freshCoverage": str(last.get("freshCoverage") or last.get("coverage") or ""),
            "panelKind": last.get("panelKind") or ("eod" if last.get("kind") == "close" else "fixed"),
            "methodStats": {},
            "sectors": sectors,
            "components": components,
            "intradaySeries": [],
        }
        self.snapshot_date = self.latest_payload["snapshotDate"]
        self.last_scan_finished = self.last_scan_finished or self.latest_payload["timestamp"]

    def _load_eod_baseline(self):
        """加载最近一次收盘定格面板，供夜盘/未开盘品种沿用。"""
        candidates = []
        payload = self.latest_payload or {}
        stored = payload.get("eodComponents") or {}
        if isinstance(stored, dict) and stored:
            candidates.append((str(payload.get("eodDate") or ""), stored))
        elif payload.get("panelKind") == "eod" and payload.get("components"):
            candidates.append((str(payload.get("eodDate") or payload.get("snapshotDate") or ""), {
                c["symbol"]: c for c in payload["components"] if c.get("symbol")
            }))
        for entry in reversed(self.intraday_history):
            if entry.get("kind") != "close":
                continue
            sym_map = entry.get("symbolVixMap") or {}
            if sym_map:
                candidates.append((str(entry.get("tradingDay") or ""), {
                    sym: {
                        "symbol": sym, "name": "", "exchange": "",
                        "sector": next((it.get("sector", "其他") for it in self.symbol_catalog if it["symbol"] == sym), "其他"),
                        "vix": float(v), "deltaVix": 0.0, "weightPct": None,
                        "method": "eod_carry", "sourceMethod": "persisted", "hv20": None,
                    }
                    for sym, v in sym_map.items() if isinstance(v, (int, float))
                }))
            break

        # 旧版本没有 15:30 close 点：回退最近充分覆盖的 14:30~15:00 尾盘面板。
        # 该回退保留原交易日，不把历史基线伪装成今日实时值。
        min_panel = math.ceil(len(self.symbol_catalog) * 0.80)
        if not candidates or max(len(c) for _, c in candidates) < min_panel:
            files = sorted(glob.glob(os.path.join(self.snapshot_dir, "????-??-??.jsonl")), reverse=True)
            for fp in files:
                baseline_entry = None
                try:
                    with open(fp, "r", encoding="utf-8") as f:
                        for line in f:
                            try:
                                entry = json.loads(line)
                            except Exception:
                                continue
                            ts = str(entry.get("ts") or "")
                            is_close = entry.get("kind") == "close"
                            is_legacy_late_day = "14:30" <= ts <= "15:00"
                            if (is_close or is_legacy_late_day) and self._payload_sample_sufficient(entry):
                                baseline_entry = entry
                except Exception:
                    continue
                if baseline_entry:
                    sym_map = baseline_entry.get("symbolVixMap") or {}
                    candidates.append((str(baseline_entry.get("tradingDay") or os.path.basename(fp)[:10]), {
                        sym: {
                            "symbol": sym, "name": "", "exchange": "",
                            "sector": next((it.get("sector", "其他") for it in self.symbol_catalog if it["symbol"] == sym), "其他"),
                            "vix": float(v), "deltaVix": 0.0, "weightPct": None,
                            "method": "eod_carry",
                            "sourceMethod": "persisted_close" if baseline_entry.get("kind") == "close" else "persisted_late_day",
                            "hv20": None,
                        }
                        for sym, v in sym_map.items() if isinstance(v, (int, float))
                    }))
                    break
        if not candidates:
            return
        self.eod_date, components = max(candidates, key=lambda x: (len(x[1]) >= min_panel, x[0], len(x[1])))
        self.eod_components = {sym: dict(c) for sym, c in components.items()}

    @staticmethod
    def _regime_label(cvix: float) -> str:
        return "高波恐慌" if cvix >= 30 else ("波动抬升" if cvix >= 22 else ("温和常态" if cvix >= 15 else "低波压缩"))

    @staticmethod
    def _payload_sample_sufficient(payload: Optional[dict]) -> bool:
        if not payload:
            return False
        if isinstance(payload.get("sampleSufficient"), bool):
            return payload["sampleSufficient"]
        try:
            used, total = str(payload.get("coverage") or "").split("/", 1)
            return int(used) >= math.ceil(int(total) * 0.80)
        except Exception:
            return False

    def _eod_freeze_due(self) -> bool:
        """交易日 15:30 后、夜盘前补一次全品种收盘定格；每交易日仅一次。"""
        now = datetime.now()
        hm = now.hour * 60 + now.minute
        if not (15 * 60 + 30 <= hm < 20 * 60 + 50) or not self.is_trading_day_fn(now.date()):
            return False
        day = now.date().strftime("%Y-%m-%d")
        return self.eod_date != day and day not in self._close_done

    def _persist_latest_payload(self, payload: dict):
        """原子落盘完整最新快照，供重启/盘后直接回退，不伪造任何数值。

        走 safe_io：失败保留旧文件并记 logs/data_error.log，不再静默 except: pass。"""
        fp = self._latest_payload_file()
        data = {
            "tradingDay": self.snapshot_date,
            "savedAt": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "payload": payload,
        }
        text = json.dumps(data, ensure_ascii=False)
        ok = safe_io.atomic_save_text(fp, text)
        if not ok:
            print(f"[VIX] latest_payload 落盘失败（已记 logs/data_error.log，旧文件保留）: {fp}")

    def _append_snapshot(self, payload: dict, session: str = "off", kind: str = "sample") -> bool:
        """仅在有效交易时段写点；同一分钟去重，跨交易日自动重置内存序列。"""
        ts = str(payload.get("timestamp") or "")[:5]
        if not ts:
            return False
        trade_day = self._trading_day().strftime("%Y-%m-%d")
        with self._lock:
            if self.history_date and self.history_date != trade_day:
                self.intraday_history = []
                self.prev_vix_map = {}
                self.history_date = trade_day
            if not self.history_date:
                self.history_date = trade_day
            if any(x.get("ts") == ts for x in self.intraday_history):
                return False
        entry = {
            "ts": ts,
            "session": session or classify_series_session(ts),
            "kind": kind,
            "tradingDay": trade_day,
            "capturedAt": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "cvix": payload["cvix"],
            "equalVix": payload["equalVix"],
            "deltaCvix": payload.get("deltaCvix"),
            "regime": payload.get("regime"),
            "sampleSufficient": payload.get("sampleSufficient", False),
            "coverage": payload["coverage"],
            "freshCoverage": payload.get("freshCoverage"),
            "panelKind": payload.get("panelKind"),
            "sectors": {s["sector"]: s["vix"] for s in payload["sectors"]},
            "symbolVixMap": {c["symbol"]: c["vix"] for c in payload["components"]},
        }
        with self._lock:
            self.intraday_history.append(entry)
            if len(self.intraday_history) > 240:
                self.intraday_history = self.intraday_history[-240:]
        jsonl_path = os.path.join(self.snapshot_dir, f"{trade_day}.jsonl")
        try:
            with open(jsonl_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except Exception as e:
            # 磁盘写失败：回滚刚追加的内存条目，保证下次 tick 可重试
            # （L758 has_today 与 L760 close_done 都依赖落盘成功的返回值）
            with self._lock:
                if self.intraday_history and self.intraday_history[-1] is entry:
                    self.intraday_history.pop()
            safe_io.log_data_error(jsonl_path, f"vix jsonl append failed: {e}", entry)
            return False
        return True

    def _any_symbol_open(self) -> bool:
        now = datetime.now()
        return any(is_symbol_open(it["symbol"], now, self.is_trading_day_fn, self.night_closed_eve_fn) for it in self.symbol_catalog)

    def _run_full_scan(self, force: bool = False, eod_freeze: bool = False):
        now0 = datetime.now()
        # 自动轮次只重算当前开盘品种；其余品种从最近 EOD 面板补齐，集合与权重保持稳定。
        if force or eod_freeze:
            targets = list(self.symbol_catalog)
        else:
            targets = [
                it for it in self.symbol_catalog
                if is_symbol_open(it["symbol"], now0, self.is_trading_day_fn, self.night_closed_eve_fn)
            ]
        if not targets:
            self.last_scan_finished = datetime.now().strftime("%H:%M:%S")
            self.scanning = False
            return

        # 跨交易日：重置 prev_vix_map，避免首轮 ΔVIX 与上一交易日收盘混算
        trade_day_str = self._trading_day().strftime("%Y-%m-%d")
        if self.history_date and self.history_date != trade_day_str:
            self.prev_vix_map = {}

        self.scanning = True
        self.last_scan_started = now0.strftime("%H:%M:%S")
        self.progress_done = 0
        self.progress_total = len(targets)

        fresh_results = []
        sector_map = {item["symbol"]: item.get("sector", "其他") for item in self.symbol_catalog}
        method_stats = {"cboe_raw": 0, "cboe_synth": 0, "atm_fallback": 0}

        for item in targets:
            if self._stop_event.is_set():
                break
            # 核心：交互请求优先，后台扫描主动礼让
            self._wait_for_interactive_idle()
            sym = item["symbol"]
            try:
                surf = self.fetch_surface_fn(sym, False)
                if surf and surf.get("expiries"):
                    vix_info = compute_symbol_vix30(surf)
                    if vix_info:
                        vix_info["sector"] = sector_map.get(sym, "其他")
                        vix_info["dataStatus"] = "eod" if eod_freeze else (
                            "live" if is_symbol_open(sym, now0, self.is_trading_day_fn, self.night_closed_eve_fn) else "snapshot"
                        )
                        prev_v = self.prev_vix_map.get(sym)
                        vix_info["deltaVix"] = round(vix_info["vix"] - prev_v, 2) if prev_v is not None else 0.0
                        fresh_results.append(vix_info)
                        if "raw" in vix_info["method"]:
                            method_stats["cboe_raw"] += 1
                        elif "synth" in vix_info["method"] or "mixed" in vix_info["method"]:
                            method_stats["cboe_synth"] += 1
                        else:
                            method_stats["atm_fallback"] += 1
            except Exception:
                pass
            finally:
                self.progress_done += 1
                time.sleep(self.pace_sec)

        fresh_map = {r["symbol"]: r for r in fresh_results}
        results = []
        for item in self.symbol_catalog:
            sym = item["symbol"]
            if sym in fresh_map:
                results.append(fresh_map[sym])
                continue
            baseline = self.eod_components.get(sym)
            if not baseline:
                continue
            carried = dict(baseline)
            carried["sector"] = sector_map.get(sym, "其他")
            carried["sourceMethod"] = carried.get("sourceMethod") or carried.get("method")
            carried["method"] = "eod_carry"
            carried["dataStatus"] = "eod_carry"
            prev_v = self.prev_vix_map.get(sym)
            carried["deltaVix"] = round(float(carried["vix"]) - prev_v, 2) if prev_v is not None else 0.0
            results.append(carried)

        if results:
            total = len(self.symbol_catalog)
            min_panel = math.ceil(total * 0.80)
            eod_freeze_success = eod_freeze and len(fresh_results) >= min_panel
            if eod_freeze_success:
                updated_eod = dict(self.eod_components)
                for r in fresh_results:
                    saved = dict(r)
                    saved["dataStatus"] = "eod"
                    updated_eod[r["symbol"]] = saved
                self.eod_components = updated_eod
                self.eod_date = trade_day_str
                self._close_done.add(trade_day_str)

            raw_w, weight_src = self._fetch_flow_weights()
            keys = [r["symbol"] for r in results]
            norm_w = self._normalize_capped(raw_w, keys, cap=0.10)

            cvix_weighted = 0.0
            cvix_equal = sum(r["vix"] for r in results) / len(results)
            sec_acc: Dict[str, dict] = {}
            weight_sum = sum(norm_w.values()) or 1.0

            for r in results:
                w = norm_w[r["symbol"]]
                r["weightPct"] = round(w / weight_sum * 100.0, 2)
                cvix_weighted += w * r["vix"]

                sec = r["sector"]
                sa = sec_acc.setdefault(sec, {"wSum": 0.0, "wVix": 0.0, "cnt": 0})
                sa["wSum"] += w
                sa["wVix"] += w * r["vix"]
                sa["cnt"] += 1

            sectors = []
            for sec, sa in sec_acc.items():
                sectors.append({
                    "sector": sec,
                    "vix": round(sa["wVix"] / max(1e-6, sa["wSum"]), 2),
                    "weightPct": round(sa["wSum"] / weight_sum * 100.0, 1),
                    "count": sa["cnt"],
                })
            sectors.sort(key=lambda x: x["vix"], reverse=True)
            results.sort(key=lambda x: x["vix"], reverse=True)
            cvix_weighted = cvix_weighted / weight_sum

            sample_sufficient = len(results) >= min_panel and (not eod_freeze or eod_freeze_success)
            previous = self.latest_payload or {}
            prev_snap_day = str(previous.get("snapshotDate") or "")
            same_day_base = (not prev_snap_day) or prev_snap_day == trade_day_str
            prev_cvix = previous.get("cvix") if (
                same_day_base and self._payload_sample_sufficient(previous)
            ) else None
            if not sample_sufficient:
                delta_cvix = None
            elif prev_cvix is not None:
                delta_cvix = round(cvix_weighted - float(prev_cvix), 2)
            else:
                delta_cvix = 0.0

            method_stats["eodCarry"] = len(results) - len(fresh_results)
            payload = {
                "ready": True,
                "timestamp": datetime.now().strftime("%H:%M:%S"),
                "snapshotDate": trade_day_str,
                "tradingDay": trade_day_str,
                "cvix": round(cvix_weighted, 2),
                "equalVix": round(cvix_equal, 2),
                "deltaCvix": delta_cvix,
                "regime": self._regime_label(cvix_weighted) if sample_sufficient else "样本不足",
                "sampleSufficient": sample_sufficient,
                "weightSource": weight_src,
                "coverage": f"{len(results)}/{total}",
                "freshCoverage": f"{len(fresh_results)}/{total}",
                "coverageRatio": round(len(results) / max(1, total), 4),
                "panelKind": "eod" if eod_freeze_success else "fixed",
                "eodDate": self.eod_date,
                "eodComponents": self.eod_components,
                "methodStats": method_stats,
                "sectors": sectors,
                "components": results,
                "intradaySeries": [],
            }
            now_check = datetime.now()
            open_now = sum(
                1 for it in self.symbol_catalog
                if is_symbol_open(it["symbol"], now_check, self.is_trading_day_fn, self.night_closed_eve_fn)
            )
            ts5 = payload["timestamp"][:5]
            session = classify_series_session(ts5)
            if eod_freeze:
                # 只有本轮至少 80% 品种成功重算，才允许写入今日收盘定格。
                if eod_freeze_success:
                    self._append_snapshot(payload, session="close", kind="close")
            elif open_now > 0 and session != "off":
                self._append_snapshot(payload, session=session, kind="sample")
            elif open_now == 0:
                # 冷启动/盘后手动扫描：仅当当前交易日尚无任何点时补 1 个收盘定格点
                with self._lock:
                    has_today = bool(self.history_date == trade_day_str and self.intraday_history)
                if not has_today and trade_day_str not in self._close_done:
                    # 仅在落盘成功时标记 close_done，写失败回滚内存后下次 tick 可重试
                    if self._append_snapshot(payload, session="close", kind="close"):
                        self._close_done.add(trade_day_str)
            with self._lock:
                payload["intradaySeries"] = [
                    {
                        "ts": x.get("ts"),
                        "session": x.get("session") or classify_series_session(str(x.get("ts") or "")),
                        "cvix": x.get("cvix"),
                        "equalVix": x.get("equalVix"),
                        "kind": x.get("kind") or "sample",
                        "sampleSufficient": x.get("sampleSufficient", True),
                    }
                    for x in self.intraday_history
                ]
            payload["session"] = "close" if eod_freeze_success else (session if open_now > 0 else "close")
            self.prev_vix_map = {r["symbol"]: r["vix"] for r in results}
            self.snapshot_date = payload["snapshotDate"]
            with self._lock:
                self.latest_payload = payload
            self._persist_latest_payload(payload)

        self.last_scan_finished = datetime.now().strftime("%H:%M:%S")
        self.scanning = False

    def _loop(self):
        # 启动后延迟 8 秒再首次扫描，避免与刚打开页面的 /api/surface 抢资源
        self._trigger_event.wait(timeout=8.0)
        while not self._stop_event.is_set():
            triggered = self._trigger_event.is_set()
            self._trigger_event.clear()
            force = self._force_scan
            self._force_scan = False
            first = self.latest_payload is None
            eod_due = self._eod_freeze_due()
            # 15:30 后强制全量定格；其余自动轮次仅重算开盘品种并沿用 EOD 面板。
            if triggered or first or eod_due or self._any_symbol_open():
                self._run_full_scan(force=force or first or eod_due, eod_freeze=eod_due)
            self._trigger_event.wait(timeout=self.interval_sec)

    def _session_snapshot(self) -> dict:
        """交易时段快照（20 秒缓存，避免每次轮询重复计算）"""
        now = datetime.now()
        ts = time.time()
        cached_ts, cached = self._session_cache
        if cached and ts - cached_ts < 20.0:
            snap = dict(cached)
            snap["serverTime"] = now.strftime("%Y-%m-%d %H:%M:%S")
            snap["serverClock"] = now.strftime("%H:%M:%S")
            return snap
        snap = market_session_summary(self.symbol_catalog, now, self.is_trading_day_fn, night_closed_eve_fn=self.night_closed_eve_fn)
        self._session_cache = (ts, snap)
        return dict(snap)

    def get_status_payload(self) -> dict:
        with self._lock:
            base = dict(self.latest_payload) if self.latest_payload else {
                "ready": False,
                "timestamp": "--:--:--",
                "cvix": None,
                "equalVix": None,
                "deltaCvix": None,
                "regime": "首次扫描中",
                "sampleSufficient": False,
                "weightSource": "pending",
                "coverage": f"0/{len(self.symbol_catalog)}",
                "freshCoverage": f"0/{len(self.symbol_catalog)}",
                "methodStats": {},
                "sectors": [],
                "components": [],
                "intradaySeries": [],
            }
        if base.get("ready"):
            sufficient = self._payload_sample_sufficient(base)
            base["sampleSufficient"] = sufficient
            base.setdefault("freshCoverage", base.get("coverage"))
            if not sufficient:
                base["regime"] = "样本不足"
                base["deltaCvix"] = None
        with self._lock:
            history = list(self.intraday_history)
            history_date = self.history_date
            snapshot_date = self.snapshot_date
        trade_day = self._trading_day().strftime("%Y-%m-%d")
        base["intradaySeries"] = [
            {
                "ts": x.get("ts"),
                "session": x.get("session") or classify_series_session(str(x.get("ts") or "")),
                "cvix": x.get("cvix"),
                "equalVix": x.get("equalVix"),
                "kind": x.get("kind") or "sample",
                "sampleSufficient": x.get("sampleSufficient", self._payload_sample_sufficient(x)),
            }
            for x in history if isinstance(x.get("cvix"), (int, float))
        ]
        base["seriesDate"] = history_date
        base["snapshotDate"] = snapshot_date or base.get("snapshotDate") or ""
        snap_day = str(base["snapshotDate"] or history_date or "")
        base["fallback"] = bool(snap_day and snap_day != trade_day)
        base["historySource"] = "persisted" if history else "empty"
        base["scanner"] = {
            "scanning": self.scanning,
            "progressDone": self.progress_done,
            "progressTotal": self.progress_total,
            "intervalSec": self.interval_sec,
            "lastStarted": self.last_scan_started,
            "lastFinished": self.last_scan_finished or base.get("timestamp"),
        }
        base["marketSession"] = self._session_snapshot()
        base["isTrading"] = base["marketSession"].get("phase") == "OPEN"
        base["serverTime"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        return base
